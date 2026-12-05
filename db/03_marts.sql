-- =====================================================================================
-- Mart layer: a star schema for BI, plus analysis views that answer the business question
--   "Why are we losing customers, and what is it costing us?"
-- Facts and dimensions are materialized views, refreshed by mart.refresh() after each load.
-- =====================================================================================

CREATE FUNCTION mart.region(p_state text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN p_state IN ('AC','AM','AP','PA','RO','RR','TO') THEN 'North'
        WHEN p_state IN ('AL','BA','CE','MA','PB','PE','PI','RN','SE') THEN 'Northeast'
        WHEN p_state IN ('DF','GO','MS','MT') THEN 'Central-West'
        WHEN p_state IN ('ES','MG','RJ','SP') THEN 'Southeast'
        WHEN p_state IN ('PR','RS','SC') THEN 'South' END
$$;

-- ---------- dimensions ----------------------------------------------------------------
CREATE MATERIALIZED VIEW mart.dim_date AS
SELECT d::date AS date, extract(year FROM d)::int AS year, extract(quarter FROM d)::int AS quarter,
       extract(month FROM d)::int AS month, date_trunc('month', d)::date AS month_start,
       to_char(d, 'YYYY-MM') AS month_label, extract(isodow FROM d)::int AS weekday,
       to_char(d, 'Dy') AS weekday_name
FROM generate_series('2016-01-01'::date, '2018-12-31'::date, interval '1 day') d;
CREATE UNIQUE INDEX ON mart.dim_date (date);

CREATE MATERIALIZED VIEW mart.dim_seller AS
SELECT seller_id, city, state, mart.region(state) AS region FROM core.seller;
CREATE UNIQUE INDEX ON mart.dim_seller (seller_id);

CREATE MATERIALIZED VIEW mart.dim_product AS
SELECT p.product_id, coalesce(c.category_name_en, 'unknown') AS category, p.weight_g,
       CASE WHEN p.weight_g < 500 THEN 'Under 0.5 kg' WHEN p.weight_g < 2000 THEN '0.5-2 kg'
            WHEN p.weight_g < 10000 THEN '2-10 kg' WHEN p.weight_g IS NOT NULL THEN '10 kg+' ELSE 'unknown' END AS weight_band
FROM core.product p LEFT JOIN core.category c USING (category_name);
CREATE UNIQUE INDEX ON mart.dim_product (product_id);

-- ---------- order fact (one row per order) ---------------------------------------------
CREATE MATERIALIZED VIEW mart.fact_order AS
WITH items AS (
    SELECT order_id, count(*) AS items, count(DISTINCT seller_id) AS sellers,
           sum(price) AS goods_value, sum(freight) AS freight_value, max(shipping_limit_at) AS shipping_limit_at
    FROM core.order_item GROUP BY 1
),
pay AS (SELECT order_id, sum(amount) AS paid_value FROM core.payment GROUP BY 1),
rev AS (   -- the latest answer counts when an order has several reviews
    SELECT DISTINCT ON (order_id) order_id, score, has_comment
    FROM core.review ORDER BY order_id, answered_at DESC
),
seq AS (
    SELECT order_id,
           row_number() OVER (PARTITION BY customer_unique_id ORDER BY purchased_at, order_id) AS order_seq,
           lead(purchased_at) OVER (PARTITION BY customer_unique_id ORDER BY purchased_at, order_id) AS next_order_at
    FROM core.orders
)
SELECT
    o.order_id, o.customer_unique_id, o.purchased_at::date AS purchase_date, o.status,
    o.ship_state AS customer_state, mart.region(o.ship_state) AS customer_region,
    coalesce(i.items, 0) AS items, coalesce(i.sellers, 0) AS sellers,
    coalesce(i.goods_value, 0) AS goods_value, coalesce(i.freight_value, 0) AS freight_value,
    coalesce(i.goods_value, 0) + coalesce(i.freight_value, 0) AS order_value,
    coalesce(p.paid_value, 0) AS paid_value,
    (o.status = 'delivered' AND o.delivered_at IS NOT NULL) AS is_delivered,
    o.estimated_delivery_date - o.purchased_at::date AS promised_days,
    round(extract(epoch FROM o.delivered_at - o.purchased_at) / 86400.0, 1) AS actual_days,
    o.delivered_at::date - o.estimated_delivery_date AS days_late,
    (o.delivered_at::date > o.estimated_delivery_date) AS is_late,
    CASE WHEN o.delivered_at IS NULL THEN NULL
         WHEN o.delivered_at::date < o.estimated_delivery_date THEN 'Early'
         WHEN o.delivered_at::date = o.estimated_delivery_date THEN 'On the day'
         WHEN o.delivered_at::date - o.estimated_delivery_date <= 3 THEN '1-3 days late'
         WHEN o.delivered_at::date - o.estimated_delivery_date <= 7 THEN '4-7 days late'
         WHEN o.delivered_at::date - o.estimated_delivery_date <= 14 THEN '8-14 days late'
         ELSE '15+ days late' END AS lateness_band,
    -- where the time went: the seller (until the courier collects) vs the courier (until delivery)
    round(extract(epoch FROM o.handed_to_carrier_at - o.approved_at) / 86400.0, 1) AS seller_handling_days,
    round(extract(epoch FROM o.delivered_at - o.handed_to_carrier_at) / 86400.0, 1) AS courier_transit_days,
    (o.handed_to_carrier_at > i.shipping_limit_at) AS seller_dispatched_late,
    r.score AS review_score, (r.score <= 2) AS bad_review, r.has_comment AS review_has_comment,
    s.order_seq, (s.order_seq = 1) AS is_first_order,
    (s.next_order_at IS NOT NULL) AS customer_ordered_again,
    round(extract(epoch FROM s.next_order_at - o.purchased_at) / 86400.0) AS days_to_next_order
FROM core.orders o
LEFT JOIN items i USING (order_id)
LEFT JOIN pay p USING (order_id)
LEFT JOIN rev r USING (order_id)
JOIN seq s USING (order_id);
CREATE UNIQUE INDEX ON mart.fact_order (order_id);
CREATE INDEX ON mart.fact_order (purchase_date);

-- ---------- order item fact (one row per item) -----------------------------------------
CREATE MATERIALIZED VIEW mart.fact_order_item AS
SELECT i.order_id, i.item_seq, i.product_id, i.seller_id, f.purchase_date, i.price, i.freight,
       f.customer_state, f.is_delivered, f.is_late, f.days_late,
       (o.handed_to_carrier_at > i.shipping_limit_at) AS seller_dispatched_late,
       f.review_score, f.bad_review
FROM core.order_item i
JOIN core.orders o USING (order_id)
JOIN mart.fact_order f USING (order_id);
CREATE UNIQUE INDEX ON mart.fact_order_item (order_id, item_seq);
CREATE INDEX ON mart.fact_order_item (seller_id);

CREATE FUNCTION mart.refresh() RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    REFRESH MATERIALIZED VIEW mart.dim_date;
    REFRESH MATERIALIZED VIEW mart.dim_seller;
    REFRESH MATERIALIZED VIEW mart.dim_product;
    REFRESH MATERIALIZED VIEW mart.fact_order;
    REFRESH MATERIALIZED VIEW mart.fact_order_item;
    ANALYZE mart.fact_order, mart.fact_order_item;
END $$;

-- ======================================================================================
-- Analysis views
-- ======================================================================================

-- Q1. How does lateness affect the review?
CREATE VIEW mart.lateness_impact AS
SELECT lateness_band,
       min(days_late) AS sort_key,
       count(*) AS delivered_orders,
       count(review_score) AS reviewed_orders,
       round(avg(review_score), 2) AS avg_review,
       round(100.0 * avg(bad_review::int), 1) AS bad_review_pct
FROM mart.fact_order
WHERE is_delivered
GROUP BY lateness_band
ORDER BY sort_key;

-- Q2. Do customers come back after a late first order?
-- Only first orders placed at least 180 days before the data ends, so everyone had time to return.
CREATE VIEW mart.retention_impact AS
WITH cutoff AS (SELECT max(purchase_date) - 180 AS d FROM mart.fact_order)
SELECT CASE WHEN is_late THEN 'First order late' ELSE 'First order on time' END AS first_experience,
       count(*) AS customers,
       count(*) FILTER (WHERE customer_ordered_again) AS returned,
       round(100.0 * avg(customer_ordered_again::int), 2) AS return_rate_pct
FROM mart.fact_order, cutoff
WHERE is_first_order AND is_delivered AND purchase_date <= cutoff.d
GROUP BY 1;

-- Q3. Whose fault is the lateness: the seller or the courier?
CREATE VIEW mart.late_root_cause AS
SELECT CASE WHEN seller_dispatched_late IS NULL THEN 'No courier pickup recorded'
            WHEN seller_dispatched_late THEN 'Seller handed over late'
            ELSE 'Seller on time, courier late' END AS cause,
       count(*) AS late_orders,
       round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS pct_of_late,
       round(avg(seller_handling_days), 1) AS avg_seller_days,
       round(avg(courier_transit_days), 1) AS avg_courier_days,
       round(avg(days_late), 1) AS avg_days_late
FROM mart.fact_order
WHERE is_delivered AND is_late
GROUP BY 1;

-- Q4. Where is it worst? (customer state)
CREATE VIEW mart.state_delivery AS
SELECT customer_state AS state, customer_region AS region,
       count(*) AS delivered_orders,
       round(100.0 * avg(is_late::int), 1) AS late_pct,
       round(avg(promised_days), 1) AS avg_promised_days,
       round(avg(actual_days), 1) AS avg_actual_days,
       round(avg(review_score), 2) AS avg_review
FROM mart.fact_order WHERE is_delivered
GROUP BY 1, 2;

-- Q5. Which sellers need attention? (sellers with at least 30 delivered orders)
CREATE VIEW mart.seller_scorecard AS
WITH s AS (
    SELECT i.seller_id,
           count(DISTINCT i.order_id) AS delivered_orders,
           sum(i.price) AS revenue,
           count(DISTINCT i.order_id) FILTER (WHERE i.is_late) AS late_orders,
           count(DISTINCT i.order_id) FILTER (WHERE i.seller_dispatched_late) AS dispatched_late_orders,
           avg(i.review_score) AS avg_review,
           count(DISTINCT i.order_id) FILTER (WHERE i.bad_review) AS bad_review_orders
    FROM mart.fact_order_item i
    WHERE i.is_delivered
    GROUP BY 1
),
platform AS (SELECT avg(is_late::int) AS late_rate FROM mart.fact_order WHERE is_delivered)
SELECT s.seller_id, d.state, d.region, s.delivered_orders, round(s.revenue, 2) AS revenue,
       s.late_orders, round(100.0 * s.late_orders / s.delivered_orders, 1) AS late_pct,
       round(100.0 * s.dispatched_late_orders / s.delivered_orders, 1) AS dispatched_late_pct,
       round(s.avg_review, 2) AS avg_review,
       round(100.0 * s.bad_review_orders / s.delivered_orders, 1) AS bad_review_pct,
       CASE WHEN s.late_orders::numeric / s.delivered_orders >= 2 * p.late_rate
                 AND s.dispatched_late_orders::numeric / s.delivered_orders >= 0.10 THEN 'Action: fix dispatch'
            WHEN s.late_orders::numeric / s.delivered_orders >= 2 * p.late_rate THEN 'Action: review courier/route'
            WHEN s.avg_review < 3.8 THEN 'Watch: low reviews'
            ELSE 'OK' END AS status,
       rank() OVER (ORDER BY s.late_orders DESC) AS late_orders_rank
FROM s JOIN mart.dim_seller d USING (seller_id), platform p
WHERE s.delivered_orders >= 30;

-- Monthly trend
CREATE VIEW mart.monthly_kpi AS
SELECT date_trunc('month', purchase_date)::date AS month,
       count(*) AS orders,
       count(*) FILTER (WHERE is_delivered) AS delivered_orders,
       round(sum(order_value), 2) AS order_value,
       count(*) FILTER (WHERE is_first_order) AS new_customers,
       round(100.0 * avg(is_late::int) FILTER (WHERE is_delivered), 1) AS late_pct,
       round(avg(review_score), 2) AS avg_review,
       round(100.0 * avg(bad_review::int), 1) AS bad_review_pct,
       round(100.0 * avg((status IN ('canceled', 'unavailable'))::int), 2) AS cancelled_pct
FROM mart.fact_order
GROUP BY 1;

-- Q6. What does lateness cost? (conservative, directly measurable effects only)
CREATE VIEW mart.cost_of_lateness AS
WITH d AS (SELECT * FROM mart.fact_order WHERE is_delivered),
rates AS (
    SELECT avg(bad_review::int) FILTER (WHERE NOT is_late) AS bad_on_time,
           avg(bad_review::int) FILTER (WHERE is_late)     AS bad_late
    FROM d WHERE review_score IS NOT NULL
),
ret AS (
    SELECT max(return_rate_pct) FILTER (WHERE first_experience = 'First order on time') / 100 AS on_time,
           max(return_rate_pct) FILTER (WHERE first_experience = 'First order late') / 100 AS late,
           max(customers) FILTER (WHERE first_experience = 'First order late') AS late_first_customers
    FROM mart.retention_impact
),
repeat_value AS (   -- what a returning customer spends on later orders
    SELECT avg(later) AS avg_repeat_spend FROM (
        SELECT customer_unique_id, sum(order_value) AS later
        FROM mart.fact_order WHERE order_seq > 1 GROUP BY 1) x
)
SELECT
    (SELECT count(*) FROM d)                                       AS delivered_orders,
    (SELECT count(*) FROM d WHERE is_late)                         AS late_orders,
    round(100.0 * (SELECT avg(is_late::int) FROM d), 1)            AS late_pct,
    round(100 * rates.bad_on_time, 1)                              AS bad_review_pct_on_time,
    round(100 * rates.bad_late, 1)                                 AS bad_review_pct_late,
    round((SELECT count(*) FROM d WHERE is_late AND review_score IS NOT NULL) * (rates.bad_late - rates.bad_on_time))
                                                                   AS extra_bad_reviews_from_lateness,
    round(100 * ret.on_time, 2)                                    AS return_rate_pct_on_time,
    round(100 * ret.late, 2)                                       AS return_rate_pct_late,
    round(100 * (1 - ret.late / ret.on_time), 1)                   AS return_rate_drop_pct,
    ret.late_first_customers,
    round(ret.late_first_customers * (ret.on_time - ret.late))     AS customers_lost,
    round(rv.avg_repeat_spend, 2)                                  AS avg_repeat_spend,
    round(ret.late_first_customers * (ret.on_time - ret.late) * rv.avg_repeat_spend, 2) AS repeat_revenue_lost
FROM rates, ret, repeat_value rv;
