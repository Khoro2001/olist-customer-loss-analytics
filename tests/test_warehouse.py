"""Warehouse tests. They build real PostgreSQL databases from the downloaded source files."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date

import psycopg
import pytest

from pipeline import download, run

ADMIN = os.environ.get("OLIST_ADMIN_DSN", "host=/tmp/pg user=postgres dbname=postgres")
pytestmark = pytest.mark.skipif(not all((download.RAW / f).exists() for f in download.SOURCES["files"]),
                                reason="source files not downloaded (run python -m pipeline.download)")


def dsn(db):
    parts = dict(p.split("=") for p in ADMIN.split())
    parts["dbname"] = db
    return " ".join(f"{k}={v}" for k, v in parts.items())


def fresh_db(name):
    with psycopg.connect(ADMIN, autocommit=True) as a:
        a.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        a.execute(f"CREATE DATABASE {name}")
    con = psycopg.connect(dsn(name))
    con.execute("SET client_min_messages = warning")
    run.build_schema(con)
    con.execute("INSERT INTO quality.run_log (mode) VALUES ('test')")
    run.stage(con)
    con.commit()
    return con


def fingerprint(con):
    """Row counts and money totals across the core and mart layers."""
    return con.execute("""
        SELECT (SELECT count(*) FROM core.orders), (SELECT count(*) FROM core.order_item),
               (SELECT count(*) FROM core.payment), (SELECT count(*) FROM core.review),
               (SELECT sum(price) FROM core.order_item), (SELECT sum(amount) FROM core.payment),
               (SELECT md5(string_agg(order_id || status || coalesce(delivered_at::text, ''), ',' ORDER BY order_id)) FROM core.orders),
               (SELECT count(*) FROM quality.issue)""").fetchone()


@pytest.fixture(scope="module")
def monthly_db():
    con = fresh_db("olist_test_monthly")
    run.load(con, 1, "monthly")
    con.execute("SELECT mart.refresh()")
    con.commit()
    yield con
    con.close()


@pytest.fixture
def monthly(monthly_db):
    """The shared monthly-loaded database; anything a test changes is rolled back afterwards."""
    yield monthly_db
    monthly_db.rollback()


@pytest.fixture(scope="module")
def full():
    con = fresh_db("olist_test_full")
    run.load(con, 1, "full")
    con.commit()
    yield con
    con.close()


# ---------- extract -------------------------------------------------------------------
def test_checksum_mismatch_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(download, "RAW", tmp_path)
    src = tmp_path / "src"
    src.mkdir()
    (src / "x.csv").write_text("tampered\n")
    spec = {"sha256": hashlib.sha256(b"original\n").hexdigest(), "bytes": 9, "url": "unused"}
    with pytest.raises(ValueError, match="checksum mismatch"):
        download.fetch("x.csv", spec, local_dir=src)
    assert not (tmp_path / "x.csv").exists()          # the bad file is not left behind


# ---------- load ----------------------------------------------------------------------
def test_monthly_load_equals_one_full_load(monthly, full):
    assert fingerprint(monthly) == fingerprint(full)


def test_reloading_a_month_changes_nothing(monthly):
    r = monthly.execute("SELECT core.load_orders(1, '2017-11-01', '2017-12-01')").fetchone()[0]
    monthly.rollback()
    assert r["orders_in_window"] > 7000
    assert (r["orders_upserted"], r["items_upserted"], r["payments_upserted"], r["reviews_upserted"]) == (0, 0, 0, 0)


def test_a_changed_source_row_is_updated(monthly):
    oid = monthly.execute("SELECT order_id FROM staging.orders WHERE order_status = 'shipped' "
                          "AND order_purchase_timestamp LIKE '2018-08%' LIMIT 1").fetchone()[0]
    monthly.execute("UPDATE staging.orders SET order_status = 'delivered', order_delivered_customer_date = '2018-09-30 12:00:00' "
                    "WHERE order_id = %s", (oid,))
    r = monthly.execute("SELECT core.load_orders(1, '2018-08-01', '2018-09-01')").fetchone()[0]
    status = monthly.execute("SELECT status FROM core.orders WHERE order_id = %s", (oid,)).fetchone()[0]
    monthly.rollback()
    assert r["orders_upserted"] == 1 and status == "delivered"


def test_bad_rows_are_rejected_with_a_reason(monthly):
    bad, cust = "f" * 32, monthly.execute("SELECT customer_id FROM staging.customers LIMIT 1").fetchone()[0]
    monthly.execute("""INSERT INTO staging.orders VALUES
        (%s, %s, 'delivered', '2018-09-10 10:00:00', NULL, NULL, '2018-09-01 10:00:00', '2018-09-30 00:00:00'),
        (%s, %s, 'teleported', '2018-09-10 10:00:00', NULL, NULL, NULL, '2018-09-30 00:00:00')""",
                    (bad, cust, "e" * 32, cust))
    good = monthly.execute("SELECT order_id FROM staging.orders WHERE order_purchase_timestamp LIKE '2018-09%%' "
                           "AND order_id <> %s AND order_id NOT LIKE 'eee%%' LIMIT 1", (bad,)).fetchone()[0]
    monthly.execute("INSERT INTO staging.order_items VALUES (%s, '99', %s, %s, '2018-09-12 00:00:00', '-5.00', '1.00')",
                    (good, "0" * 32, "0" * 32))
    monthly.execute("INSERT INTO staging.reviews VALUES (%s, %s, '9', NULL, NULL, '2018-09-20', '2018-09-21 10:00:00')",
                    ("a" * 32, good))
    monthly.execute("SELECT core.load_orders(1, '2018-09-01', '2018-10-01')")
    reasons = dict(monthly.execute("SELECT source_key, reason FROM quality.rejected_row").fetchall())
    loaded = monthly.execute("SELECT count(*) FROM core.orders WHERE order_id IN (%s, %s)", (bad, "e" * 32)).fetchone()[0]
    monthly.rollback()
    assert reasons[bad] == "delivered before purchase"
    assert reasons["e" * 32] == "unknown status"
    assert reasons[f"{good}#99"] == "unknown product"
    assert reasons[f"{'a' * 32}#{good}"] == "score outside 1-5"
    assert loaded == 0


def test_database_constraints_block_bad_data_written_directly(monthly):
    oid = monthly.execute("SELECT order_id FROM core.orders LIMIT 1").fetchone()[0]
    with pytest.raises(psycopg.errors.CheckViolation):
        monthly.execute("UPDATE core.order_item SET price = -1 WHERE order_id = %s", (oid,))
    monthly.rollback()
    with pytest.raises(psycopg.errors.CheckViolation):
        monthly.execute("UPDATE core.orders SET ship_state = 'XX' WHERE order_id = %s", (oid,))
    monthly.rollback()


# ---------- marts and analysis ---------------------------------------------------------
def test_warehouse_checks_pass(monthly):
    assert all(v == 0 for v in run.check(monthly).values())


def test_bad_reviews_rise_with_lateness(monthly):
    rows = monthly.execute("SELECT lateness_band, bad_review_pct FROM mart.lateness_impact ORDER BY sort_key").fetchall()
    pct = dict(rows)
    assert pct["Early"] < pct["1-3 days late"] < pct["4-7 days late"] < pct["8-14 days late"]


def test_retention_window_gives_customers_time_to_return(monthly):
    last, cutoff_max = monthly.execute("""SELECT (SELECT max(purchase_date) FROM mart.fact_order),
                                                 (SELECT max(purchase_date) FROM mart.fact_order WHERE is_first_order AND is_delivered
                                                  AND purchase_date <= (SELECT max(purchase_date) - 180 FROM mart.fact_order))""").fetchone()
    assert (last - cutoff_max).days >= 180


def test_scorecard_only_rates_sellers_with_enough_orders(monthly):
    assert monthly.execute("SELECT min(delivered_orders) FROM mart.seller_scorecard").fetchone()[0] >= 30
    assert monthly.execute("SELECT count(*) FROM mart.seller_scorecard WHERE status LIKE 'Action%'").fetchone()[0] > 0


def test_root_causes_cover_every_late_order(monthly):
    total = monthly.execute("SELECT sum(late_orders) FROM mart.late_root_cause").fetchone()[0]
    late = monthly.execute("SELECT count(*) FROM mart.fact_order WHERE is_delivered AND is_late").fetchone()[0]
    assert total == late
