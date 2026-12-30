-- Synthetic retail warehouse for the data incident triage agent.
-- Everything here is invented. Rebuilt from scratch on every seed.

DROP SCHEMA IF EXISTS source CASCADE;
DROP SCHEMA IF EXISTS staging CASCADE;
DROP SCHEMA IF EXISTS target CASCADE;
DROP SCHEMA IF EXISTS ops CASCADE;

CREATE SCHEMA source;   -- what the suppliers sent, file by file
CREATE SCHEMA staging;  -- what the nightly load read from those files
CREATE SCHEMA target;   -- what reports read
CREATE SCHEMA ops;      -- arrival manifest, load control, run log

-- ---------------------------------------------------------------- source
CREATE TABLE source.products_extract (
    file_date    date        NOT NULL,
    product_id   varchar(10) NOT NULL,
    product_name varchar(80) NOT NULL,
    category     varchar(40) NOT NULL,
    unit_price   numeric(8, 2) NOT NULL,
    created_on   date        NOT NULL
);

CREATE TABLE source.stores_extract (
    file_date  date        NOT NULL,
    store_id   varchar(10) NOT NULL,
    store_name varchar(80) NOT NULL,
    region     varchar(40) NOT NULL
);

CREATE TABLE source.sales_extract (
    file_date  date        NOT NULL,
    sale_id    bigint      NOT NULL,
    sale_date  date        NOT NULL,
    store_id   varchar(10) NOT NULL,
    product_id varchar(10) NOT NULL,
    quantity   integer     NOT NULL,
    amount     numeric(10, 2) NOT NULL
);

-- --------------------------------------------------------------- staging
CREATE TABLE staging.stg_products (
    file_date    date        NOT NULL,
    product_id   varchar(10) NOT NULL,
    product_name varchar(80) NOT NULL,
    category     varchar(40) NOT NULL,
    unit_price   numeric(8, 2) NOT NULL,
    created_on   date        NOT NULL,
    run_id       varchar(60) NOT NULL,
    loaded_at    timestamp   NOT NULL
);

CREATE TABLE staging.stg_stores (
    file_date  date        NOT NULL,
    store_id   varchar(10) NOT NULL,
    store_name varchar(80) NOT NULL,
    region     varchar(40) NOT NULL,
    run_id     varchar(60) NOT NULL,
    loaded_at  timestamp   NOT NULL
);

CREATE TABLE staging.stg_sales (
    file_date  date        NOT NULL,
    sale_id    bigint      NOT NULL,
    sale_date  date        NOT NULL,
    store_id   varchar(10) NOT NULL,
    product_id varchar(10) NOT NULL,
    quantity   integer     NOT NULL,
    amount     numeric(10, 2) NOT NULL,
    run_id     varchar(60) NOT NULL,
    loaded_at  timestamp   NOT NULL
);

-- ---------------------------------------------------------------- target
-- Key 0 in each dimension is the Unknown member. A sale whose product or
-- store is not in the dimension at load time is filed under key 0.
CREATE TABLE target.dim_product (
    product_key  integer     PRIMARY KEY,
    product_id   varchar(10) NOT NULL UNIQUE,
    product_name varchar(80) NOT NULL,
    category     varchar(40) NOT NULL,
    unit_price   numeric(8, 2) NOT NULL,
    created_on   date,
    loaded_at    timestamp   NOT NULL
);

CREATE TABLE target.dim_store (
    store_key  integer     PRIMARY KEY,
    store_id   varchar(10) NOT NULL UNIQUE,
    store_name varchar(80) NOT NULL,
    region     varchar(40) NOT NULL,
    loaded_at  timestamp   NOT NULL
);

-- No unique constraint on sale_id, on purpose. Many analytical warehouses do
-- not enforce keys on fact tables, which is what lets a double load through.
CREATE TABLE target.fact_sales (
    sale_id     bigint    NOT NULL,
    sale_date   date      NOT NULL,
    store_key   integer   NOT NULL,
    product_key integer   NOT NULL,
    quantity    integer   NOT NULL,
    amount      numeric(10, 2) NOT NULL,
    run_id      varchar(60) NOT NULL,
    loaded_at   timestamp NOT NULL
);
CREATE INDEX fact_sales_date_idx ON target.fact_sales (sale_date);

-- ------------------------------------------------------------------- ops
-- One row per file the suppliers are expected to send each day.
CREATE TABLE ops.arrival_manifest (
    feed        varchar(20) NOT NULL,
    file_date   date        NOT NULL,
    file_name   varchar(80) NOT NULL,
    expected_by timestamp   NOT NULL,
    arrived     boolean     NOT NULL,
    arrived_at  timestamp,
    row_count   integer,
    PRIMARY KEY (feed, file_date)
);

-- One row per target table. in_nightly_scope = false means the table has
-- been taken out of the nightly load.
CREATE TABLE ops.load_control (
    table_name        varchar(40) PRIMARY KEY,
    feed              varchar(20) NOT NULL,
    source_table      varchar(40) NOT NULL,
    staging_table     varchar(40) NOT NULL,
    in_nightly_scope  boolean     NOT NULL,
    scope_changed_at  timestamp,
    scope_changed_by  varchar(60),
    scope_change_note varchar(200),
    cadence_hours     integer     NOT NULL,
    last_load_at      timestamp
);

-- One row per load attempt. The columns follow the kind of fields Azure Data
-- Factory and Fabric report for a run: id, start, end, duration, status, rows
-- read, rows written, rows skipped and error.
CREATE TABLE ops.run_log (
    run_id       varchar(60) NOT NULL,
    table_name   varchar(40) NOT NULL,
    file_date    date        NOT NULL,
    started_at   timestamp   NOT NULL,
    ended_at     timestamp   NOT NULL,
    duration_seconds integer NOT NULL,
    status       varchar(20) NOT NULL,
    rows_read    integer     NOT NULL,
    rows_written integer     NOT NULL,
    rows_skipped integer     NOT NULL,
    message      varchar(200) NOT NULL,
    error        varchar(200)
);
CREATE INDEX run_log_table_idx ON ops.run_log (table_name, file_date);

-- The simulated current time. Tools read this instead of the wall clock, so
-- a seeded case gives the same answers whenever it is run.
CREATE TABLE ops.clock (
    as_of timestamp NOT NULL
);
