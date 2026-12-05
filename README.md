# Why Are We Losing Customers? Olist Delivery and Review Analytics

**An end-to-end analytics platform on 99,441 real orders from Olist, a Brazilian online marketplace. It covers data engineering, database development, data analysis and business intelligence in one project, built to answer a question any online retailer cares about: why are we losing customers, and what is it costing us?**

🔗 **Live dashboard:** https://khoro2001.github.io/olist-customer-loss-analytics/
📄 **Full findings report:** [docs/findings.md](docs/findings.md)

![Dashboard](docs/images/dashboard_overview.png)

---

## The answer

| Finding | Evidence |
|---|---|
| **6.8% of delivered orders arrive after the promised date** | 6,534 of 96,470 delivered orders |
| **Lateness destroys reviews** | 63% of reviews on late orders are 1 or 2 stars, against 10% on time: about **3,484 extra bad reviews**. After a week late, about 4 in 5 reviews are bad. |
| **…even within the same region** | Comparing orders to the same state, late orders still get 53 percentage points more bad reviews, and score worse in 26 of 27 states |
| **Late first orders mean fewer returning customers** | 2.86% of customers come back after a late first order, against 3.84% after an on-time one: **26% fewer** (p < 0.001). The gap holds within each region. |
| **Most lateness is the courier's** | In **72%** of late orders the seller handed over on time. The other 28% are sellers dispatching late (13 days on average, against a typical 2). |
| **The Northeast suffers most** | 13% of orders late, about twice the average. Alagoas reaches 21%, while Paraná and São Paulo are at 4%. |
| **A short seller action list** | 52 sellers flagged: 33 to fix their dispatch, 19 to review their courier or route |

**What it costs, honestly stated:** repeat buying is rare on this marketplace, so the measurable lost repeat revenue is small (about 51 customers, R$8,000). The bigger cost is the 3,484 extra bad reviews visible to every future buyer. The report says so plainly rather than inflating the number.

**Recommendations:** hold couriers to service levels on Northeast routes first, enforce dispatch deadlines for the 33 flagged sellers, warn customers before an order goes late (the first late day is when reviews drop), and track all of this weekly in the dashboard.

---

## How it is built

```
 8 source files ──► EXTRACT ──► STAGING ──► CORE (3NF) ──► MARTS ──► ANALYSIS ──► DASHBOARD / POWER BI
 (pinned commit,    checksum    raw text    typed, keyed,   star       statistics,
  SHA-256 each)     verified    COPY        constrained;    schema     charts,
                                            bad rows →      (mat.      findings.md
                                            quality.*       views)
                     └─────────────── tests and warehouse checks gate every step ───────────────┘
```

### 1. Data engineering
- **Verified extraction.** The source is pinned to one exact commit, and every file has a SHA-256 checksum in [`pipeline/sources.json`](pipeline/sources.json). A file that doesn't match is deleted and the run stops, so the warehouse can never be built from data that changed silently.
- **Incremental, idempotent loading.** Orders load one purchase month at a time. Re-running a month inserts nothing and updates only rows whose values changed. A test proves that a month-by-month load produces exactly the same warehouse as a single full load.
- **Bad data is quarantined, not lost.** Rows that break a rule (unknown product, impossible dates, a score outside 1–5, a negative price) go to `quality.rejected_row` with the reason. Suspicious but usable rows are loaded and flagged in `quality.issue`. The real data had none to reject but **10 kinds of issue**, including 775 orders with no items, 250 payment mismatches and 166 orders "collected by the courier" before they were bought.
- **Automation.** GitHub Actions rebuilds everything in a fresh PostgreSQL container on every change and monthly: download, verify, test, load, check, analyse and publish.

### 2. Database development (PostgreSQL 16)
| Layer | Contents |
|---|---|
| `staging` | One table per source file, all text, loaded with `COPY` |
| `core` | Third normal form. Keys and foreign keys, domains for IDs and Brazilian states, check constraints (positive prices, scores 1–5, delivery after purchase). Delivery addresses live on the order, because the source creates a new customer ID per order. |
| `quality` | Run log, rejected rows with reasons, flagged issues |
| `mart` | Star schema as materialized views (`fact_order`, `fact_order_item`, `dim_date`, `dim_seller`, `dim_product`) and 7 analysis views |

Load logic is written in PL/pgSQL (`core.load_reference`, `core.load_orders`). It validates rows with `pg_input_is_valid`, upserts with `ON CONFLICT … DO UPDATE … WHERE IS DISTINCT FROM` so unchanged rows aren't touched, and reports counts for each window.

**Warehouse checks** run after every build, and any failure stops the export:
- every staged order and item is either in core or rejected;
- the order fact has exactly one row per order;
- item revenue in the mart matches core to the cent;
- every delivered order has a lateness band;
- no review score falls outside 1–5.

### 3. Data analysis
[`analysis/analyse.py`](analysis/analyse.py) computes every figure in the [findings report](docs/findings.md) from the marts, so the write-up can't drift from the data:
- **Mann-Whitney test** on review scores, late vs on time
- **Two-proportion z-test with a 95% confidence interval** on the return rate
- **Stratified comparisons** (within state, within region) to rule out the obvious confounder, which is that remote regions get more late orders
- **Root-cause split** of every late order into seller time and courier time
- Clear labelling of what is association, not proven cause

### 4. Business intelligence
- **Live dashboard** (GitHub Pages): the answer in one paragraph, key figures, charts, a filterable seller action list and the data-quality panel.
- **Power BI report** (PBIP, stored as text in `powerbi/`):
  - **Overview:** region slicer, late and bad-review rates, the lateness–review chart, return rates and the monthly trend.
  - **Delivery:** promised vs actual days, late rate by state, root-cause breakdown.
  - **Sellers:** the scorecard with a status slicer.
  
  The model links `fact_order` to `dim_date`, with DAX measures such as `Late %`, `Bad Review % When Late` and `Return Rate`.

---

## Testing

Eleven `pytest` tests run against real PostgreSQL databases built from the source files:

| Test | Proves |
|---|---|
| checksum mismatch is refused | a tampered file is rejected and deleted |
| monthly load equals one full load | incremental loading is correct (counts, money totals and a hash of every order) |
| reloading a month changes nothing | idempotency |
| a changed source row is updated | change detection works |
| bad rows are rejected with a reason | quarantine rules (impossible dates, unknown status, unknown product, score 9) |
| constraints block bad data written directly | the database protects itself, not just the loader |
| warehouse checks pass | reconciliation between layers |
| bad reviews rise with lateness | the analysis view behaves as expected |
| retention window is fair | every customer counted had 180+ days to return |
| scorecard only rates sellers with 30+ orders | no conclusions from tiny samples |
| root causes cover every late order | the breakdown adds up |

---

## Tech stack

| Area | Tools |
|---|---|
| Data source | Brazilian E-Commerce Public Dataset by Olist (pinned, SHA-256 verified) |
| Database | PostgreSQL 16 (PL/pgSQL load functions, domains, constraints, materialized views) |
| Pipeline | Python 3.12 (psycopg 3, pandas, requests) |
| Analysis | SciPy (Mann-Whitney, two-proportion z-test), pandas, Matplotlib |
| Testing | pytest against real PostgreSQL databases |
| CI | GitHub Actions with a PostgreSQL service container (download, verify, test, build, analyse, publish) |
| Dashboard | HTML, CSS and JavaScript with Chart.js and PapaParse, hosted on GitHub Pages |
| BI | Power BI Project (PBIP): TMDL semantic model, PBIR report, DAX measures |

---

## Repository structure

```
olist-customer-loss-analytics/
├── pipeline/
│   ├── sources.json      # pinned source files and SHA-256 checksums
│   ├── download.py       # extract + verify
│   └── run.py            # stage → load (monthly or full) → marts → checks → export
├── db/
│   ├── 01_schemas.sql    # staging, core (3NF + constraints), quality
│   ├── 02_load.sql       # PL/pgSQL load functions with validation and quarantine
│   └── 03_marts.sql      # star schema and analysis views
├── analysis/analyse.py   # statistics, charts, findings.md
├── tests/                # 11 warehouse tests
├── data/marts/           # exported marts (refreshed by the pipeline)
├── docs/                 # dashboard, findings report, charts
├── powerbi/              # Power BI project, generator, theme
└── .github/workflows/pipeline.yml
```

## Skills demonstrated

**Data engineering:** verified extraction, staging, incremental idempotent loads, quarantine, orchestration, CI
**Database development:** 3NF modelling, domains and constraints, PL/pgSQL, upserts with change detection, materialized views, indexes, reconciliation checks
**Data analysis:** business framing, hypothesis tests, confidence intervals, stratification against confounders, honest limits
**Business intelligence:** star schema, DAX measures, a Power BI report, a live dashboard and an action list for managers

## Data and licence

Data: [Brazilian E-Commerce Public Dataset by Olist](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce): real orders, anonymised by Olist. Licensed **CC BY-NC-SA 4.0**; used here for non-commercial portfolio purposes with attribution. Amounts are in Brazilian reais (R$).

Code: MIT. See [LICENSE](LICENSE).
