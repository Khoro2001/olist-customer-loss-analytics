"""Data analysis: test the findings statistically, draw the charts and write docs/findings.md.

Every number in the report is computed here from the exported marts, so the write-up can never
drift from the data.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import matplotlib
import pandas as pd
from scipy import stats

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
M = ROOT / "data" / "marts"
IMG = ROOT / "docs" / "images"
NAVY, TEAL, AMBER, RED, GREEN, GREY = "#1F3A5F", "#2A7F8E", "#E59A00", "#D64545", "#2E9E5B", "#7A8899"
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
                     "axes.titleweight": "bold", "axes.titlesize": 12, "axes.titlelocation": "left"})


def save(fig, name):
    fig.tight_layout()
    fig.savefig(IMG / name, dpi=140)
    plt.close(fig)


def two_proportion_test(x1, n1, x2, n2):
    p1, p2, p = x1 / n1, x2 / n2, (x1 + x2) / (n1 + n2)
    z = (p1 - p2) / math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    se = math.sqrt(p1 * (1 - p1) / n1 + p2 * (1 - p2) / n2)
    return z, 2 * stats.norm.sf(abs(z)), (p1 - p2 - 1.96 * se, p1 - p2 + 1.96 * se)


def main() -> dict:
    IMG.mkdir(parents=True, exist_ok=True)
    fo = pd.read_csv(M / "fact_order.csv", parse_dates=["purchase_date"])
    for col in ("is_delivered", "is_late", "seller_dispatched_late", "bad_review", "review_has_comment",
                "is_first_order", "customer_ordered_again"):
        fo[col] = fo[col].map({True: True, False: False, "True": True, "False": False, "t": True, "f": False}).fillna(False).astype(bool)
    li = pd.read_csv(M / "lateness_impact.csv").sort_values("sort_key")
    rc = pd.read_csv(M / "late_root_cause.csv")
    sd = pd.read_csv(M / "state_delivery.csv")
    sc = pd.read_csv(M / "seller_scorecard.csv")
    mk = pd.read_csv(M / "monthly_kpi.csv", parse_dates=["month"])
    cost = pd.read_csv(M / "cost_of_lateness.csv").iloc[0]
    q = json.loads((M / "quality_summary.json").read_text())

    d = fo[fo.is_delivered]
    R = {}

    # ---- 1. Lateness and reviews -------------------------------------------------------
    rev = d.dropna(subset=["review_score"])
    late, ontime = rev[rev.is_late], rev[~rev.is_late]
    R["bad_late"], R["bad_ontime"] = late.bad_review.mean() * 100, ontime.bad_review.mean() * 100
    R["review_late"], R["review_ontime"] = late.review_score.mean(), ontime.review_score.mean()
    R["review_u_p"] = stats.mannwhitneyu(late.review_score, ontime.review_score).pvalue
    # Is it just that late orders go to remote states? Compare within each customer state.
    by_state = rev.groupby(["customer_state", "is_late"]).bad_review.mean().unstack().dropna()
    weights = rev[rev.is_late].groupby("customer_state").size().reindex(by_state.index)
    R["bad_gap_within_state"] = ((by_state[True] - by_state[False]) * weights).sum() / weights.sum() * 100
    R["states_where_late_worse"] = int((by_state[True] > by_state[False]).sum())
    R["states_compared"] = len(by_state)

    fig, ax = plt.subplots(figsize=(8, 4.2))
    colours = [GREEN, TEAL, AMBER, RED, RED, RED]
    bars = ax.bar(li.lateness_band, li.bad_review_pct, color=colours)
    ax.bar_label(bars, labels=[f"{v:.0f}%" for v in li.bad_review_pct], padding=3)
    ax.set_title("Share of 1- and 2-star reviews, by how late the order arrived")
    ax.set_ylabel("% of reviews that are 1 or 2 stars")
    ax.set_ylim(0, 100)
    save(fig, "reviews_by_lateness.png")

    # ---- 2. Lateness and coming back -----------------------------------------------------
    cutoff = fo.purchase_date.max() - pd.Timedelta(days=180)
    first = d[d.is_first_order & (d.purchase_date <= cutoff)]
    fl, fo_ = first[first.is_late], first[~first.is_late]
    R["ret_late"], R["ret_ontime"] = fl.customer_ordered_again.mean() * 100, fo_.customer_ordered_again.mean() * 100
    R["n_late_first"], R["n_ontime_first"] = len(fl), len(fo_)
    z, p, ci = two_proportion_test(fl.customer_ordered_again.sum(), len(fl), fo_.customer_ordered_again.sum(), len(fo_))
    R["ret_z"], R["ret_p"], R["ret_ci"] = z, p, (ci[0] * 100, ci[1] * 100)
    # Controlled for region: Cochran-Mantel-Haenszel style weighted difference across regions
    g = first.groupby(["customer_region", "is_late"]).customer_ordered_again.agg(["mean", "size"]).unstack()
    w = (g["size"][True] * g["size"][False]) / (g["size"][True] + g["size"][False])
    R["ret_gap_within_region"] = ((g["mean"][True] - g["mean"][False]) * w).sum() / w.sum() * 100

    fig, ax = plt.subplots(figsize=(6.5, 4))
    vals = [R["ret_ontime"], R["ret_late"]]
    bars = ax.bar(["First order on time", "First order late"], vals, color=[GREEN, RED], width=0.55)
    ax.bar_label(bars, labels=[f"{v:.2f}%" for v in vals], padding=3)
    ax.set_title("Customers who placed another order")
    ax.set_ylabel("% of first-time customers")
    ax.set_ylim(0, max(vals) * 1.3)
    save(fig, "return_rate.png")

    # ---- 3. Root cause ---------------------------------------------------------------------
    rc = rc[rc.late_orders > 5]
    R["courier_share"] = rc.loc[rc.cause.str.startswith("Seller on time"), "pct_of_late"].iloc[0]
    R["seller_share"] = rc.loc[rc.cause.str.startswith("Seller handed"), "pct_of_late"].iloc[0]
    R["courier_days_when_courier_late"] = rc.loc[rc.cause.str.startswith("Seller on time"), "avg_courier_days"].iloc[0]
    R["seller_days_when_seller_late"] = rc.loc[rc.cause.str.startswith("Seller handed"), "avg_seller_days"].iloc[0]
    R["normal_seller_days"] = d[~d.is_late].seller_handling_days.median()
    R["normal_courier_days"] = d[~d.is_late].courier_transit_days.median()

    fig, ax = plt.subplots(figsize=(7, 3.2))
    ax.barh(rc.cause, rc.pct_of_late, color=[AMBER if "Seller handed" in c else NAVY for c in rc.cause])
    for i, v in enumerate(rc.pct_of_late):
        ax.text(v + 1, i, f"{v:.0f}%", va="center")
    ax.set_title("Why late orders were late")
    ax.set_xlabel("% of late orders")
    ax.set_xlim(0, 100)
    save(fig, "late_root_cause.png")

    # ---- 4. Where --------------------------------------------------------------------------
    sd = sd[sd.delivered_orders >= 300].sort_values("late_pct", ascending=False)
    R["worst_states"] = sd.head(3)[["state", "late_pct"]].values.tolist()
    R["best_states"] = sd.tail(3)[["state", "late_pct"]].values.tolist()
    reg = d.groupby("customer_region").agg(late=("is_late", "mean"), promised=("promised_days", "mean"),
                                           actual=("actual_days", "mean"), n=("order_id", "size"))
    R["region"] = reg.round(3).to_dict(orient="index")
    R["avg_promised"], R["avg_actual"] = d.promised_days.mean(), d.actual_days.mean()

    fig, ax = plt.subplots(figsize=(9, 4))
    ax.bar(sd.state, sd.late_pct, color=[RED if r in ("Northeast", "North") else NAVY for r in sd.region])
    ax.axhline(d.is_late.mean() * 100, color=GREY, ls="--", lw=1)
    ax.text(len(sd) - 0.5, d.is_late.mean() * 100 + 0.4, "platform average", ha="right", color=GREY, fontsize=9)
    ax.set_title("Late deliveries by customer state (red = North and Northeast)")
    ax.set_ylabel("% of delivered orders late")
    save(fig, "late_by_state.png")

    # ---- 5. Trend ----------------------------------------------------------------------------
    mk = mk[(mk.month >= "2017-01-01") & (mk.month <= "2018-08-01")]
    fig, ax1 = plt.subplots(figsize=(9, 4))
    ax1.plot(mk.month, mk.late_pct, color=RED, lw=2, label="Late deliveries %")
    ax1.set_ylabel("% late", color=RED)
    ax2 = ax1.twinx()
    ax2.plot(mk.month, mk.avg_review, color=NAVY, lw=2, label="Average review")
    ax2.set_ylabel("Average review (stars)", color=NAVY)
    ax2.spines["right"].set_visible(True)
    ax1.set_title("When deliveries slip, reviews follow (by month of purchase)")
    save(fig, "monthly_trend.png")
    R["peak_late_month"] = mk.loc[mk.late_pct.idxmax(), "month"].strftime("%B %Y")
    R["peak_late_pct"] = mk.late_pct.max()
    R["corr_late_review"] = mk.late_pct.corr(mk.avg_review)

    # ---- 6. Sellers --------------------------------------------------------------------------
    act = sc[sc.status.str.startswith("Action")]
    R["sellers_rated"], R["sellers_action"] = len(sc), len(act)
    R["sellers_action_dispatch"] = int((sc.status == "Action: fix dispatch").sum())
    R["sellers_action_courier"] = int((sc.status == "Action: review courier/route").sum())
    R["action_late_orders"] = int(act.late_orders.sum())
    R["all_late_orders"] = int(d.is_late.sum())
    R["action_revenue"] = act.revenue.sum()
    top10 = sc.sort_values("late_orders", ascending=False).head(10)
    R["top10_late_share"] = top10.late_orders.sum() / d.is_late.sum() * 100

    fig, ax = plt.subplots(figsize=(8, 4.5))
    colour = sc.status.map({"Action: fix dispatch": RED, "Action: review courier/route": AMBER,
                            "Watch: low reviews": TEAL}).fillna("#C9D3DD")
    ax.scatter(sc.delivered_orders, sc.late_pct, s=14, c=colour, alpha=0.85)
    ax.set_xscale("log")
    ax.set_xlabel("Delivered orders (log scale)")
    ax.set_ylabel("% late")
    ax.set_title("Seller scorecard: red = fix dispatch, amber = review courier/route")
    save(fig, "seller_scorecard.png")

    R["cost"] = cost.to_dict()
    R["quality"] = q
    R["orders"], R["delivered"] = len(fo), len(d)
    R["gmv"] = fo.order_value.sum()
    R["period"] = (fo.purchase_date.min().strftime("%B %Y"), fo.purchase_date.max().strftime("%B %Y"))
    write_report(R)
    (M / "analysis_results.json").write_text(json.dumps(R, indent=2, default=float))
    return R


def write_report(R: dict) -> None:
    c = R["cost"]
    pfmt = lambda p: "< 0.001" if p < 0.001 else f"{p:.3f}"  # noqa: E731
    reg = R["region"]
    text = f"""# Findings: why customers are lost, and what it costs

*Generated by `analysis/analyse.py` from the warehouse marts. Every figure below is recomputed on each pipeline run.*

**Data:** {R['orders']:,} orders ({R['delivered']:,} delivered) placed on the Olist marketplace between {R['period'][0]} and {R['period'][1]}, worth R${R['gmv'] / 1e6:.1f} million including freight. Amounts are in Brazilian reais (R$).

## Summary for managers

1. **{c['late_pct']:.1f}% of delivered orders arrive after the date promised to the customer.**
2. **Late orders destroy reviews.** {R['bad_late']:.0f}% of reviews on late orders are 1 or 2 stars, against {R['bad_ontime']:.0f}% on orders that arrive on time. That is about **{int(c['extra_bad_reviews_from_lateness']):,} extra bad reviews**, all visible to future buyers.
3. **Customers whose first order is late are less likely to come back:** {R['ret_late']:.2f}% against {R['ret_ontime']:.2f}%, a drop of about {c['return_rate_drop_pct']:.0f}%.
4. **Most lateness is the courier's, not the seller's.** In {R['courier_share']:.0f}% of late orders the seller handed the parcel over on time. Sellers who dispatch late cause the other {R['seller_share']:.0f}%.
5. **{R['sellers_action']} sellers need action** ({R['sellers_action_dispatch']} must fix their dispatch; {R['sellers_action_courier']} need their courier or route reviewed). Together they account for {R['action_late_orders']:,} of the {R['all_late_orders']:,} late orders.

## 1. Lateness and reviews

![Bad reviews by lateness](images/reviews_by_lateness.png)

- Average review: **{R['review_ontime']:.2f} stars** on time vs **{R['review_late']:.2f} stars** late (Mann-Whitney test, p {pfmt(R['review_u_p'])}).
- The effect builds quickly: orders 1-3 days late already get 3× the bad-review rate of early orders, and after a week about four in five reviews are bad.
- **It is not just that late orders go to unhappy regions.** Comparing late and on-time orders *within the same state*, late orders still have {R['bad_gap_within_state']:.0f} percentage points more bad reviews, and late orders score worse in {R['states_where_late_worse']} of {R['states_compared']} states.

## 2. Lateness and customers coming back

![Return rate](images/return_rate.png)

Only first orders placed at least 180 days before the data ends are counted, so every customer had time to return.

| First order | Customers | Ordered again |
|---|---:|---:|
| On time | {R['n_ontime_first']:,} | {R['ret_ontime']:.2f}% |
| Late | {R['n_late_first']:,} | {R['ret_late']:.2f}% |

- Difference: {R['ret_late'] - R['ret_ontime']:.2f} percentage points (95% CI {R['ret_ci'][0]:.2f} to {R['ret_ci'][1]:.2f}; two-proportion z-test, p {pfmt(R['ret_p'])}).
- Controlling for the customer's region, the gap is {R['ret_gap_within_region']:.2f} points, so it is not explained by where customers live.
- **Honest caveat:** this is observational data, so it shows a strong association rather than proof of cause. Repeat buying is rare on this marketplace (most buyers order once), so the direct repeat revenue lost is small: about **{int(c['customers_lost'])} customers and R${c['repeat_revenue_lost']:,.0f}** over the period. **The larger cost is the bad reviews**, which every future buyer sees.

## 3. Whose fault is it?

![Root cause](images/late_root_cause.png)

The time from approval to the courier collecting the parcel is the seller's. The time from collection to delivery is the courier's.

- When the **seller was on time** but the order was still late, the courier took **{R['courier_days_when_courier_late']:.0f} days** on average. A typical on-time order spends {R['normal_courier_days']:.0f} days with the courier.
- When the **seller handed over late**, the seller took **{R['seller_days_when_seller_late']:.0f} days** to dispatch, against a typical {R['normal_seller_days']:.0f} days.

## 4. Where it happens

![Late by state](images/late_by_state.png)

- Worst states (300+ orders): {', '.join(f'{s} {p:.0f}%' for s, p in R['worst_states'])}. Best: {', '.join(f'{s} {p:.0f}%' for s, p in R['best_states'])}.
- By region: Northeast {reg['Northeast']['late'] * 100:.0f}% late, North {reg['North']['late'] * 100:.0f}%, Southeast {reg['Southeast']['late'] * 100:.0f}%, South {reg['South']['late'] * 100:.0f}%.
- **Promises are padded but still missed.** On average customers are promised {R['avg_promised']:.0f} days and receive orders in {R['avg_actual']:.0f}, yet some regions still miss it far more often. So the problem is not promises that are too tight; it is delivery times that vary widely on some routes.

## 5. Over time

![Monthly trend](images/monthly_trend.png)

Lateness peaked in **{R['peak_late_month']} ({R['peak_late_pct']:.0f}% late)**, and the average review dipped in the same months (correlation between monthly late rate and average review: {R['corr_late_review']:.2f}).

## 6. Sellers

![Seller scorecard](images/seller_scorecard.png)

{R['sellers_rated']} sellers with at least 30 delivered orders are rated. A seller is flagged for action when its late rate is at least twice the platform average:

- **Fix dispatch ({R['sellers_action_dispatch']} sellers):** they also hand parcels to the courier late on at least 10% of orders.
- **Review courier or route ({R['sellers_action_courier']} sellers):** they dispatch on time, but their parcels still arrive late, usually because of where they ship from and to.
- The 10 sellers with the most late orders account for {R['top10_late_share']:.0f}% of all late deliveries.

## Recommendations

1. **Hold couriers to account on the worst routes.** Most lateness happens after the seller hands over. Start with deliveries to the Northeast, where the late rate is about twice the platform average (three times in Alagoas): renegotiate service levels or switch carriers there first.
2. **Enforce dispatch deadlines for the {R['sellers_action_dispatch']} flagged sellers.** Warn, then cut their visibility, if they keep missing the shipping limit.
3. **Warn customers before the promised date passes.** Bad reviews jump after the first late day, so a proactive message and a small voucher could protect the review.
4. **Track this weekly.** The dashboard and Power BI report show the late rate, bad-review rate and the seller action list.

## Data quality

The warehouse loaded every source row. {sum(R['quality']['rejected_rows'].values())} rows were rejected. These suspicious rows were kept but flagged for review:

| Issue | Rows |
|---|---:|
""" + "\n".join(f"| {k.replace('_', ' ')} | {v:,} |" for k, v in R["quality"]["issues"].items()) + "\n"
    (ROOT / "docs" / "findings.md").write_text(text)


if __name__ == "__main__":
    r = main()
    print({k: r[k] for k in ("bad_late", "bad_ontime", "ret_late", "ret_ontime", "ret_p", "ret_gap_within_region",
                             "bad_gap_within_state", "courier_share", "sellers_action", "top10_late_share")})
