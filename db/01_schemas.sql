-- =====================================================================================
-- Warehouse layers
--   staging  raw text, exactly as in the source files (reloaded on every run)
--   core     cleaned, typed and constrained model in third normal form
--   quality  rejected rows, data-quality issues and the run log
--   mart     star schema and analysis tables for BI (built from core)
-- =====================================================================================
DROP SCHEMA IF EXISTS mart CASCADE;
DROP SCHEMA IF EXISTS core CASCADE;
DROP SCHEMA IF EXISTS quality CASCADE;
DROP SCHEMA IF EXISTS staging CASCADE;
CREATE SCHEMA staging;
CREATE SCHEMA core;
CREATE SCHEMA quality;
CREATE SCHEMA mart;

-- ---------- staging: one text column per source column -------------------------------
CREATE TABLE staging.customers  (customer_id text, customer_unique_id text, customer_zip_code_prefix text,
                                 customer_city text, customer_state text);
CREATE TABLE staging.sellers    (seller_id text, seller_zip_code_prefix text, seller_city text, seller_state text);
CREATE TABLE staging.products   (product_id text, product_category_name text, product_name_lenght text,
                                 product_description_lenght text, product_photos_qty text, product_weight_g text,
                                 product_length_cm text, product_height_cm text, product_width_cm text);
CREATE TABLE staging.category_translation (product_category_name text, product_category_name_english text);
CREATE TABLE staging.orders     (order_id text, customer_id text, order_status text, order_purchase_timestamp text,
                                 order_approved_at text, order_delivered_carrier_date text,
                                 order_delivered_customer_date text, order_estimated_delivery_date text);
CREATE TABLE staging.order_items (order_id text, order_item_id text, product_id text, seller_id text,
                                  shipping_limit_date text, price text, freight_value text);
CREATE TABLE staging.payments   (order_id text, payment_sequential text, payment_type text,
                                 payment_installments text, payment_value text);
CREATE TABLE staging.reviews    (review_id text, order_id text, review_score text, review_comment_title text,
                                 review_comment_message text, review_creation_date text, review_answer_timestamp text);

-- ---------- core ---------------------------------------------------------------------
CREATE DOMAIN core.hash_id AS char(32) CHECK (VALUE ~ '^[0-9a-f]{32}$');
CREATE DOMAIN core.br_state AS char(2) CHECK (VALUE IN
    ('AC','AL','AM','AP','BA','CE','DF','ES','GO','MA','MG','MS','MT','PA','PB','PE',
     'PI','PR','RJ','RN','RO','RR','RS','SC','SE','SP','TO'));

CREATE TABLE core.category (
    category_name    text PRIMARY KEY,
    category_name_en text NOT NULL
);

CREATE TABLE core.product (
    product_id          core.hash_id PRIMARY KEY,
    category_name       text REFERENCES core.category,
    photos_qty          smallint CHECK (photos_qty >= 0),
    weight_g            integer  CHECK (weight_g >= 0),
    length_cm           smallint CHECK (length_cm > 0),
    height_cm           smallint CHECK (height_cm > 0),
    width_cm            smallint CHECK (width_cm > 0)
);

CREATE TABLE core.seller (
    seller_id  core.hash_id PRIMARY KEY,
    zip_prefix char(5)  NOT NULL CHECK (zip_prefix ~ '^[0-9]{5}$'),
    city       text     NOT NULL,
    state      core.br_state NOT NULL
);

-- A person (customer_unique_id). The source gives every order its own customer_id,
-- so the delivery address is stored on the order, where it belongs.
CREATE TABLE core.customer (
    customer_unique_id core.hash_id PRIMARY KEY
);

CREATE TABLE core.orders (
    order_id                core.hash_id PRIMARY KEY,
    source_customer_id      core.hash_id NOT NULL UNIQUE,
    customer_unique_id      core.hash_id NOT NULL REFERENCES core.customer,
    status                  text NOT NULL CHECK (status IN ('created','approved','invoiced','processing','shipped',
                                                            'delivered','canceled','unavailable')),
    purchased_at            timestamp NOT NULL,
    approved_at             timestamp,
    handed_to_carrier_at    timestamp,
    delivered_at            timestamp,
    estimated_delivery_date date NOT NULL,
    ship_zip_prefix         char(5) NOT NULL CHECK (ship_zip_prefix ~ '^[0-9]{5}$'),
    ship_city               text NOT NULL,
    ship_state              core.br_state NOT NULL,
    loaded_run_id           bigint NOT NULL,
    CHECK (estimated_delivery_date >= purchased_at::date),
    CHECK (delivered_at IS NULL OR delivered_at >= purchased_at)
);
CREATE INDEX orders_purchased_idx ON core.orders (purchased_at);
CREATE INDEX orders_customer_idx  ON core.orders (customer_unique_id, purchased_at);

CREATE TABLE core.order_item (
    order_id          core.hash_id NOT NULL REFERENCES core.orders ON DELETE CASCADE,
    item_seq          smallint     NOT NULL CHECK (item_seq >= 1),
    product_id        core.hash_id NOT NULL REFERENCES core.product,
    seller_id         core.hash_id NOT NULL REFERENCES core.seller,
    shipping_limit_at timestamp    NOT NULL,
    price             numeric(10,2) NOT NULL CHECK (price > 0),
    freight           numeric(10,2) NOT NULL CHECK (freight >= 0),
    PRIMARY KEY (order_id, item_seq)
);
CREATE INDEX order_item_seller_idx ON core.order_item (seller_id);

CREATE TABLE core.payment (
    order_id     core.hash_id NOT NULL REFERENCES core.orders ON DELETE CASCADE,
    payment_seq  smallint     NOT NULL CHECK (payment_seq >= 1),
    payment_type text         NOT NULL CHECK (payment_type IN ('credit_card','boleto','voucher','debit_card','not_defined')),
    installments smallint     NOT NULL CHECK (installments >= 0),
    amount       numeric(10,2) NOT NULL CHECK (amount >= 0),
    PRIMARY KEY (order_id, payment_seq)
);

-- review_id is not unique in the source (one survey can cover several orders), so the key is the pair
CREATE TABLE core.review (
    review_id    core.hash_id NOT NULL,
    order_id     core.hash_id NOT NULL REFERENCES core.orders ON DELETE CASCADE,
    score        smallint     NOT NULL CHECK (score BETWEEN 1 AND 5),
    has_comment  boolean      NOT NULL,
    comment      text,
    created_date date         NOT NULL,
    answered_at  timestamp    NOT NULL,
    PRIMARY KEY (review_id, order_id),
    CHECK (answered_at >= created_date)
);
CREATE INDEX review_order_idx ON core.review (order_id);

-- ---------- quality --------------------------------------------------------------------
CREATE TABLE quality.run_log (
    run_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at   timestamptz,
    mode          text NOT NULL,
    status        text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'success', 'failed')),
    details       jsonb NOT NULL DEFAULT '{}'
);

-- Rows that broke a rule: kept with the reason instead of silently dropped or crashing the load
CREATE TABLE quality.rejected_row (
    rejected_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id      bigint NOT NULL REFERENCES quality.run_log,
    source      text   NOT NULL,
    source_key  text   NOT NULL,
    reason      text   NOT NULL,
    row_data    jsonb  NOT NULL
);

-- Rows that were loaded but look suspicious (worth a human look; they do not block anything)
CREATE TABLE quality.issue (
    issue_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id     bigint NOT NULL REFERENCES quality.run_log,
    entity     text   NOT NULL,
    entity_key text   NOT NULL,
    rule       text   NOT NULL,
    detail     text   NOT NULL,
    UNIQUE (entity, entity_key, rule)
);
