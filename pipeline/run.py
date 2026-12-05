"""Run the pipeline: download -> stage -> load core (incrementally by month) -> marts -> checks -> export.

Usage:
    python -m pipeline.run                 # build everything from scratch, loading month by month
    python -m pipeline.run --mode full     # same, but load all orders in one window
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import psycopg

from pipeline import download

ROOT = Path(__file__).resolve().parents[1]
DSN = os.environ.get("OLIST_DSN", "host=/tmp/pg user=postgres dbname=olist_dev")
MARTS = ROOT / "data" / "marts"
STAGING = {
    "customers": "olist_customers_dataset.csv", "sellers": "olist_sellers_dataset.csv",
    "products": "olist_products_dataset.csv", "category_translation": "product_category_name_translation.csv",
    "orders": "olist_orders_dataset.csv", "order_items": "olist_order_items_dataset.csv",
    "payments": "olist_order_payments_dataset.csv", "reviews": "olist_order_reviews_dataset.csv",
}
EXPORTS = ["fact_order", "dim_seller", "dim_product", "dim_date", "lateness_impact",
           "retention_impact", "late_root_cause", "state_delivery", "seller_scorecard", "monthly_kpi", "cost_of_lateness"]

# Checks that must hold after every build; any failure stops the pipeline before export
CHECKS = {
    "every staged order is in core or rejected":
        """SELECT (SELECT count(*) FROM staging.orders)
                - (SELECT count(*) FROM core.orders)
                - (SELECT count(DISTINCT source_key) FROM quality.rejected_row WHERE source = 'orders')""",
    "every staged item is in core or rejected":
        """SELECT (SELECT count(*) FROM staging.order_items) - (SELECT count(*) FROM core.order_item)
                - (SELECT count(DISTINCT source_key) FROM quality.rejected_row WHERE source = 'order_items')""",
    "order fact has one row per order":
        "SELECT (SELECT count(*) FROM core.orders) - (SELECT count(*) FROM mart.fact_order)",
    "item revenue in the mart matches core":
        "SELECT round((SELECT sum(price) FROM core.order_item) - (SELECT sum(price) FROM mart.fact_order_item))",
    "every delivered order has a lateness band":
        "SELECT count(*) FROM mart.fact_order WHERE is_delivered AND lateness_band IS NULL",
    "no review score outside 1-5": "SELECT count(*) FROM core.review WHERE score NOT BETWEEN 1 AND 5",
}


def months(start: date, end: date):
    d = date(start.year, start.month, 1)
    while d <= end:
        nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
        yield d, nxt
        d = nxt


def build_schema(con) -> None:
    for path in sorted((ROOT / "db").glob("*.sql")):
        con.execute(path.read_text())


def stage(con) -> dict:
    counts = {}
    for table, name in STAGING.items():
        with con.cursor().copy(f"COPY staging.{table} FROM STDIN WITH (FORMAT csv, HEADER true)") as cp:
            with (download.RAW / name).open("rb") as f:
                while chunk := f.read(1 << 20):
                    cp.write(chunk)
        counts[table] = con.execute(f"SELECT count(*) FROM staging.{table}").fetchone()[0]
    return counts


def load(con, run_id: int, mode: str) -> list:
    results = [{"window": "reference", **con.execute("SELECT core.load_reference(%s)", (run_id,)).fetchone()[0]}]
    lo, hi = con.execute("SELECT min(order_purchase_timestamp::timestamp)::date, max(order_purchase_timestamp::timestamp)::date "
                         "FROM staging.orders").fetchone()
    windows = [(lo, date(hi.year + 1, 1, 1))] if mode == "full" else list(months(lo, hi))
    for a, b in windows:
        r = con.execute("SELECT core.load_orders(%s, %s, %s)", (run_id, a, b)).fetchone()[0]
        results.append({"window": f"{a:%Y-%m}" if mode != "full" else "all", **r})
        con.commit()
    return results


def check(con) -> dict:
    results = {name: int(con.execute(sql).fetchone()[0]) for name, sql in CHECKS.items()}
    failed = {k: v for k, v in results.items() if v != 0}
    if failed:
        raise RuntimeError(f"Warehouse checks failed: {failed}")
    return results


def export(con) -> dict:
    MARTS.mkdir(parents=True, exist_ok=True)
    sizes = {}
    for name in EXPORTS:
        cur = con.execute(f"SELECT * FROM mart.{name}")
        df = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
        df.to_csv(MARTS / f"{name}.csv", index=False)
        sizes[name] = len(df)
    quality = {
        "rejected_rows": dict(con.execute("SELECT source || ': ' || reason, count(*) FROM quality.rejected_row GROUP BY 1").fetchall()),
        "issues": dict(con.execute("SELECT rule, count(*) FROM quality.issue GROUP BY 1 ORDER BY 2 DESC").fetchall()),
        "core_rows": {t: con.execute(f"SELECT count(*) FROM core.{t}").fetchone()[0]
                      for t in ("orders", "order_item", "payment", "review", "customer", "seller", "product")},
    }
    (MARTS / "quality_summary.json").write_text(json.dumps(quality, indent=2))
    return sizes


def main(mode: str = "monthly", dsn: str = DSN) -> dict:
    print("1. Download and verify sources")
    download.main()
    with psycopg.connect(dsn) as con:
        con.execute("SET client_min_messages = warning")
        print("2. Build schemas")
        build_schema(con)
        run_id = con.execute("INSERT INTO quality.run_log (mode) VALUES (%s) RETURNING run_id", (mode,)).fetchone()[0]
        con.commit()
        try:
            print("3. Stage raw files")
            staged = stage(con)
            print(f"4. Load core ({mode})")
            loads = load(con, run_id, mode)
            print("5. Refresh marts")
            con.execute("SELECT mart.refresh()")
            print("6. Check the warehouse")
            checks = check(con)
            print("7. Export marts")
            exported = export(con)
            details = {"staged": staged, "windows": len(loads) - 1, "checks": checks, "exported": exported}
            con.execute("UPDATE quality.run_log SET status = 'success', finished_at = clock_timestamp(), details = %s "
                        "WHERE run_id = %s", (json.dumps(details), run_id))
            con.commit()
            print(json.dumps({"checks": checks, "exported": exported}, indent=2))
            return details
        except Exception as exc:
            con.rollback()
            con.execute("UPDATE quality.run_log SET status = 'failed', finished_at = clock_timestamp(), details = %s "
                        "WHERE run_id = %s", (json.dumps({"error": str(exc)}), run_id))
            con.commit()
            raise


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["monthly", "full"], default="monthly")
    args = ap.parse_args()
    try:
        main(args.mode)
    except Exception as exc:  # noqa: BLE001
        print(f"Pipeline failed: {exc}")
        sys.exit(1)
