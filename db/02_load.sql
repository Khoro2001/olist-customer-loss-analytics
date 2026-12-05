-- =====================================================================================
-- Load logic: staging -> core
--
-- * Reference data (categories, products, sellers, customers) loads in one go.
-- * Orders and their items, payments and reviews load by purchase-date window, so the
--   warehouse can be built incrementally (month by month) or all at once with the same result.
-- * Every load is idempotent: re-running a window inserts nothing new and updates only rows
--   whose values changed.
-- * A row that breaks a rule is written to quality.rejected_row with the reason; it never
--   crashes the load and is never silently dropped.
-- =====================================================================================

CREATE FUNCTION core.is_id(p text) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$ SELECT p ~ '^[0-9a-f]{32}$' $$;

CREATE FUNCTION core.is_ts(p text) RETURNS boolean
LANGUAGE sql STABLE AS $$ SELECT p IS NULL OR pg_input_is_valid(p, 'timestamp') $$;

CREATE FUNCTION core.is_num(p text) RETURNS boolean
LANGUAGE sql STABLE AS $$ SELECT p IS NOT NULL AND pg_input_is_valid(p, 'numeric') $$;

CREATE UNIQUE INDEX rejected_once ON quality.rejected_row (source, source_key, reason);

-- ---------- reference data ------------------------------------------------------------
CREATE FUNCTION core.load_reference(p_run bigint) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE n_cat int; n_prod int; n_sell int; n_cust int;
BEGIN
    -- Categories: the source translation list misses two categories; keep the Portuguese name and flag it
    INSERT INTO core.category (category_name, category_name_en)
    SELECT DISTINCT p.product_category_name, coalesce(t.product_category_name_english, p.product_category_name)
      FROM staging.products p LEFT JOIN staging.category_translation t USING (product_category_name)
     WHERE p.product_category_name IS NOT NULL
    ON CONFLICT (category_name) DO UPDATE SET category_name_en = EXCLUDED.category_name_en
     WHERE core.category.category_name_en IS DISTINCT FROM EXCLUDED.category_name_en;
    GET DIAGNOSTICS n_cat = ROW_COUNT;
    INSERT INTO quality.issue (run_id, entity, entity_key, rule, detail)
    SELECT DISTINCT p_run, 'category', p.product_category_name, 'missing_translation', 'No English name in the source; Portuguese name used'
      FROM staging.products p LEFT JOIN staging.category_translation t USING (product_category_name)
     WHERE p.product_category_name IS NOT NULL AND t.product_category_name IS NULL
    ON CONFLICT DO NOTHING;

    -- Products
    INSERT INTO quality.rejected_row (run_id, source, source_key, reason, row_data)
    SELECT p_run, 'products', coalesce(product_id, '?'), 'invalid product_id', to_jsonb(p)
      FROM staging.products p WHERE NOT coalesce(core.is_id(product_id), false)
    ON CONFLICT DO NOTHING;
    INSERT INTO core.product (product_id, category_name, photos_qty, weight_g, length_cm, height_cm, width_cm)
    SELECT product_id, product_category_name, product_photos_qty::numeric::smallint, product_weight_g::numeric::int,
           nullif(product_length_cm::numeric, 0)::smallint, nullif(product_height_cm::numeric, 0)::smallint,
           nullif(product_width_cm::numeric, 0)::smallint
      FROM staging.products WHERE core.is_id(product_id)
    ON CONFLICT (product_id) DO UPDATE SET category_name = EXCLUDED.category_name, photos_qty = EXCLUDED.photos_qty,
        weight_g = EXCLUDED.weight_g, length_cm = EXCLUDED.length_cm, height_cm = EXCLUDED.height_cm, width_cm = EXCLUDED.width_cm
     WHERE (core.product.*) IS DISTINCT FROM (EXCLUDED.*);
    GET DIAGNOSTICS n_prod = ROW_COUNT;
    INSERT INTO quality.issue (run_id, entity, entity_key, rule, detail)
    SELECT p_run, 'product', product_id, 'no_category', 'Product has no category in the source'
      FROM staging.products WHERE product_category_name IS NULL AND core.is_id(product_id)
    ON CONFLICT DO NOTHING;

    -- Sellers
    INSERT INTO quality.rejected_row (run_id, source, source_key, reason, row_data)
    SELECT p_run, 'sellers', coalesce(seller_id, '?'),
           CASE WHEN NOT coalesce(core.is_id(seller_id), false) THEN 'invalid seller_id'
                WHEN seller_state NOT IN ('AC','AL','AM','AP','BA','CE','DF','ES','GO','MA','MG','MS','MT','PA','PB','PE',
                                          'PI','PR','RJ','RN','RO','RR','RS','SC','SE','SP','TO') THEN 'unknown state'
                ELSE 'invalid zip prefix' END, to_jsonb(s)
      FROM staging.sellers s
     WHERE NOT coalesce(core.is_id(seller_id), false) OR seller_zip_code_prefix !~ '^[0-9]{5}$'
        OR seller_state NOT IN ('AC','AL','AM','AP','BA','CE','DF','ES','GO','MA','MG','MS','MT','PA','PB','PE',
                                'PI','PR','RJ','RN','RO','RR','RS','SC','SE','SP','TO')
    ON CONFLICT DO NOTHING;
    INSERT INTO core.seller (seller_id, zip_prefix, city, state)
    SELECT seller_id, seller_zip_code_prefix, seller_city, seller_state FROM staging.sellers
     WHERE core.is_id(seller_id) AND seller_zip_code_prefix ~ '^[0-9]{5}$'
       AND seller_state IN ('AC','AL','AM','AP','BA','CE','DF','ES','GO','MA','MG','MS','MT','PA','PB','PE',
                            'PI','PR','RJ','RN','RO','RR','RS','SC','SE','SP','TO')
    ON CONFLICT (seller_id) DO UPDATE SET zip_prefix = EXCLUDED.zip_prefix, city = EXCLUDED.city, state = EXCLUDED.state
     WHERE (core.seller.*) IS DISTINCT FROM (EXCLUDED.*);
    GET DIAGNOSTICS n_sell = ROW_COUNT;

    -- Customers (people)
    INSERT INTO core.customer (customer_unique_id)
    SELECT DISTINCT customer_unique_id FROM staging.customers WHERE core.is_id(customer_unique_id)
    ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS n_cust = ROW_COUNT;

    RETURN jsonb_build_object('categories', n_cat, 'products', n_prod, 'sellers', n_sell, 'customers', n_cust);
END $$;

-- ---------- orders and their children, for one purchase-date window -------------------
CREATE FUNCTION core.load_orders(p_run bigint, p_from timestamp, p_to timestamp) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    n_in int; n_rej int; n_ord int; n_item int; n_pay int; n_rev int; n_item_rej int; n_pay_rej int; n_rev_rej int;
BEGIN
    -- 1. Orders in the window, with the first rule each one breaks (NULL = valid)
    CREATE TEMP TABLE w_orders ON COMMIT DROP AS
    SELECT o.*, c.customer_unique_id, c.customer_zip_code_prefix, c.customer_city, c.customer_state,
           CASE
             WHEN NOT coalesce(core.is_id(o.order_id), false)              THEN 'invalid order_id'
             WHEN c.customer_id IS NULL                                    THEN 'unknown customer_id'
             WHEN o.order_status NOT IN ('created','approved','invoiced','processing','shipped','delivered','canceled','unavailable')
                                                                           THEN 'unknown status'
             WHEN NOT (core.is_ts(o.order_approved_at) AND core.is_ts(o.order_delivered_carrier_date)
                       AND core.is_ts(o.order_delivered_customer_date) AND core.is_ts(o.order_estimated_delivery_date))
                                                                           THEN 'unreadable date'
             WHEN o.order_delivered_customer_date::timestamp < o.order_purchase_timestamp::timestamp
                                                                           THEN 'delivered before purchase'
             WHEN o.order_estimated_delivery_date::date < o.order_purchase_timestamp::date
                                                                           THEN 'promised before purchase'
             WHEN c.customer_state NOT IN ('AC','AL','AM','AP','BA','CE','DF','ES','GO','MA','MG','MS','MT','PA','PB','PE',
                                           'PI','PR','RJ','RN','RO','RR','RS','SC','SE','SP','TO')
                                                                           THEN 'unknown state'
           END AS reason
      FROM staging.orders o
      LEFT JOIN staging.customers c USING (customer_id)
     WHERE core.is_ts(o.order_purchase_timestamp) AND o.order_purchase_timestamp IS NOT NULL
       AND o.order_purchase_timestamp::timestamp >= p_from AND o.order_purchase_timestamp::timestamp < p_to;
    GET DIAGNOSTICS n_in = ROW_COUNT;

    INSERT INTO quality.rejected_row (run_id, source, source_key, reason, row_data)
    SELECT p_run, 'orders', coalesce(order_id, '?'), reason, to_jsonb(w) - 'reason'
      FROM w_orders w WHERE reason IS NOT NULL
    ON CONFLICT DO NOTHING;
    SELECT count(*) INTO n_rej FROM w_orders WHERE reason IS NOT NULL;

    INSERT INTO core.orders (order_id, source_customer_id, customer_unique_id, status, purchased_at, approved_at,
                             handed_to_carrier_at, delivered_at, estimated_delivery_date, ship_zip_prefix, ship_city,
                             ship_state, loaded_run_id)
    SELECT order_id, customer_id, customer_unique_id, order_status, order_purchase_timestamp::timestamp,
           order_approved_at::timestamp, order_delivered_carrier_date::timestamp, order_delivered_customer_date::timestamp,
           order_estimated_delivery_date::date, customer_zip_code_prefix, customer_city, customer_state, p_run
      FROM w_orders WHERE reason IS NULL
    ON CONFLICT (order_id) DO UPDATE SET
        status = EXCLUDED.status, approved_at = EXCLUDED.approved_at, handed_to_carrier_at = EXCLUDED.handed_to_carrier_at,
        delivered_at = EXCLUDED.delivered_at, estimated_delivery_date = EXCLUDED.estimated_delivery_date,
        loaded_run_id = EXCLUDED.loaded_run_id
     WHERE (core.orders.status, core.orders.approved_at, core.orders.handed_to_carrier_at, core.orders.delivered_at,
            core.orders.estimated_delivery_date)
           IS DISTINCT FROM
           (EXCLUDED.status, EXCLUDED.approved_at, EXCLUDED.handed_to_carrier_at, EXCLUDED.delivered_at,
            EXCLUDED.estimated_delivery_date);
    GET DIAGNOSTICS n_ord = ROW_COUNT;

    -- 2. Order items
    CREATE TEMP TABLE w_items ON COMMIT DROP AS
    SELECT i.*,
           CASE
             WHEN NOT EXISTS (SELECT 1 FROM core.orders o WHERE o.order_id = i.order_id) THEN 'order not loaded'
             WHEN NOT EXISTS (SELECT 1 FROM core.product p WHERE p.product_id = i.product_id) THEN 'unknown product'
             WHEN NOT EXISTS (SELECT 1 FROM core.seller s WHERE s.seller_id = i.seller_id) THEN 'unknown seller'
             WHEN NOT (core.is_num(i.price) AND core.is_num(i.freight_value)) THEN 'unreadable amount'
             WHEN i.price::numeric <= 0 OR i.freight_value::numeric < 0 THEN 'invalid amount'
             WHEN NOT core.is_ts(i.shipping_limit_date) OR i.shipping_limit_date IS NULL THEN 'unreadable date'
           END AS reason
      FROM staging.order_items i
     WHERE i.order_id IN (SELECT order_id FROM w_orders);
    INSERT INTO quality.rejected_row (run_id, source, source_key, reason, row_data)
    SELECT p_run, 'order_items', order_id || '#' || order_item_id, reason, to_jsonb(w) - 'reason'
      FROM w_items w WHERE reason IS NOT NULL
    ON CONFLICT DO NOTHING;
    SELECT count(*) INTO n_item_rej FROM w_items WHERE reason IS NOT NULL;
    INSERT INTO core.order_item (order_id, item_seq, product_id, seller_id, shipping_limit_at, price, freight)
    SELECT order_id, order_item_id::smallint, product_id, seller_id, shipping_limit_date::timestamp,
           price::numeric, freight_value::numeric
      FROM w_items WHERE reason IS NULL
    ON CONFLICT (order_id, item_seq) DO UPDATE SET product_id = EXCLUDED.product_id, seller_id = EXCLUDED.seller_id,
        shipping_limit_at = EXCLUDED.shipping_limit_at, price = EXCLUDED.price, freight = EXCLUDED.freight
     WHERE (core.order_item.*) IS DISTINCT FROM (EXCLUDED.*);
    GET DIAGNOSTICS n_item = ROW_COUNT;

    -- 3. Payments
    CREATE TEMP TABLE w_pay ON COMMIT DROP AS
    SELECT p.*,
           CASE
             WHEN NOT EXISTS (SELECT 1 FROM core.orders o WHERE o.order_id = p.order_id) THEN 'order not loaded'
             WHEN p.payment_type NOT IN ('credit_card','boleto','voucher','debit_card','not_defined') THEN 'unknown payment type'
             WHEN NOT core.is_num(p.payment_value) OR p.payment_value::numeric < 0 THEN 'invalid amount'
           END AS reason
      FROM staging.payments p
     WHERE p.order_id IN (SELECT order_id FROM w_orders);
    INSERT INTO quality.rejected_row (run_id, source, source_key, reason, row_data)
    SELECT p_run, 'payments', order_id || '#' || payment_sequential, reason, to_jsonb(w) - 'reason'
      FROM w_pay w WHERE reason IS NOT NULL
    ON CONFLICT DO NOTHING;
    SELECT count(*) INTO n_pay_rej FROM w_pay WHERE reason IS NOT NULL;
    INSERT INTO core.payment (order_id, payment_seq, payment_type, installments, amount)
    SELECT order_id, payment_sequential::smallint, payment_type, payment_installments::smallint, payment_value::numeric
      FROM w_pay WHERE reason IS NULL
    ON CONFLICT (order_id, payment_seq) DO UPDATE SET payment_type = EXCLUDED.payment_type,
        installments = EXCLUDED.installments, amount = EXCLUDED.amount
     WHERE (core.payment.*) IS DISTINCT FROM (EXCLUDED.*);
    GET DIAGNOSTICS n_pay = ROW_COUNT;

    -- 4. Reviews
    CREATE TEMP TABLE w_rev ON COMMIT DROP AS
    SELECT r.*,
           CASE
             WHEN NOT coalesce(core.is_id(r.review_id), false) THEN 'invalid review_id'
             WHEN NOT EXISTS (SELECT 1 FROM core.orders o WHERE o.order_id = r.order_id) THEN 'order not loaded'
             WHEN r.review_score NOT IN ('1','2','3','4','5') THEN 'score outside 1-5'
             WHEN NOT core.is_ts(r.review_creation_date) OR NOT core.is_ts(r.review_answer_timestamp) THEN 'unreadable date'
           END AS reason
      FROM staging.reviews r
     WHERE r.order_id IN (SELECT order_id FROM w_orders);
    INSERT INTO quality.rejected_row (run_id, source, source_key, reason, row_data)
    SELECT p_run, 'reviews', coalesce(review_id, '?') || '#' || coalesce(order_id, '?'), reason, to_jsonb(w) - 'reason'
      FROM w_rev w WHERE reason IS NOT NULL
    ON CONFLICT DO NOTHING;
    SELECT count(*) INTO n_rev_rej FROM w_rev WHERE reason IS NOT NULL;
    INSERT INTO core.review (review_id, order_id, score, has_comment, comment, created_date, answered_at)
    SELECT review_id, order_id, review_score::smallint,
           nullif(trim(coalesce(review_comment_message, '')), '') IS NOT NULL,
           nullif(trim(coalesce(review_comment_title || ': ', '') || coalesce(review_comment_message, '')), ''),
           review_creation_date::date, review_answer_timestamp::timestamp
      FROM w_rev WHERE reason IS NULL
    ON CONFLICT (review_id, order_id) DO UPDATE SET score = EXCLUDED.score, comment = EXCLUDED.comment,
        has_comment = EXCLUDED.has_comment, answered_at = EXCLUDED.answered_at
     WHERE (core.review.score, core.review.comment, core.review.answered_at)
           IS DISTINCT FROM (EXCLUDED.score, EXCLUDED.comment, EXCLUDED.answered_at);
    GET DIAGNOSTICS n_rev = ROW_COUNT;

    -- 5. Suspicious but loaded: flag for a human to look at
    INSERT INTO quality.issue (run_id, entity, entity_key, rule, detail)
    SELECT p_run, 'order', o.order_id, x.rule, x.detail
      FROM core.orders o
      CROSS JOIN LATERAL (VALUES
        ('delivered_without_date', o.status = 'delivered' AND o.delivered_at IS NULL, 'Marked delivered but no delivery date'),
        ('carrier_before_purchase', o.handed_to_carrier_at < o.purchased_at, 'Handed to carrier before it was bought'),
        ('delivered_before_carrier', o.delivered_at < o.handed_to_carrier_at, 'Delivered before the carrier collected it'),
        ('canceled_but_delivered', o.status = 'canceled' AND o.delivered_at IS NOT NULL, 'Cancelled after delivery'),
        ('no_items', NOT EXISTS (SELECT 1 FROM core.order_item i WHERE i.order_id = o.order_id), 'Order has no items'),
        ('no_payment', NOT EXISTS (SELECT 1 FROM core.payment p WHERE p.order_id = o.order_id), 'Order has no payment'),
        ('payment_mismatch',
           abs(coalesce((SELECT sum(price + freight) FROM core.order_item i WHERE i.order_id = o.order_id), 0)
             - coalesce((SELECT sum(amount) FROM core.payment p WHERE p.order_id = o.order_id), 0)) > 1
           AND EXISTS (SELECT 1 FROM core.order_item i WHERE i.order_id = o.order_id),
           'Payments differ from items plus freight by more than R$1'),
        ('multiple_reviews', (SELECT count(*) FROM core.review r WHERE r.order_id = o.order_id) > 1,
           'More than one review; the latest answer is used in analysis')
      ) AS x(rule, hit, detail)
     WHERE o.purchased_at >= p_from AND o.purchased_at < p_to AND x.hit
    ON CONFLICT DO NOTHING;

    RETURN jsonb_build_object('orders_in_window', n_in, 'orders_rejected', n_rej, 'orders_upserted', n_ord,
                              'items_upserted', n_item, 'items_rejected', n_item_rej,
                              'payments_upserted', n_pay, 'payments_rejected', n_pay_rej,
                              'reviews_upserted', n_rev, 'reviews_rejected', n_rev_rej);
END $$;
