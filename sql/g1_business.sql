CREATE SCHEMA IF NOT EXISTS dax_raw;
CREATE SCHEMA IF NOT EXISTS dax_normalized;

CREATE TABLE IF NOT EXISTS dax_raw.snapshots (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    case_id text NOT NULL,
    fixture_path text NOT NULL,
    fixture_sha256 text NOT NULL,
    input_sha256 text NOT NULL,
    oracle_sha256 text NOT NULL,
    rule_version text NOT NULL,
    status text NOT NULL DEFAULT 'staged'
        CHECK (status IN ('staged', 'approved', 'quarantined')),
    context jsonb NOT NULL,
    as_of timestamptz NOT NULL,
    payments_through timestamptz NOT NULL,
    refunds_through timestamptz NOT NULL,
    PRIMARY KEY (domain_id, snapshot_id)
);

-- 域和快照标识装载批次。数据自身携带的键、时间和来源保留在 payload。
-- 主键只识别文件中的行位置，允许不同位置存放相同或不完整的业务记录。
CREATE TABLE IF NOT EXISTS dax_raw.rows (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    relation_name text NOT NULL
        CHECK (relation_name IN ('orders', 'refunds', 'products', 'categories', 'regions', 'channels')),
    source_position integer NOT NULL CHECK (source_position > 0),
    payload jsonb NOT NULL,
    PRIMARY KEY (domain_id, snapshot_id, relation_name, source_position),
    FOREIGN KEY (domain_id, snapshot_id) REFERENCES dax_raw.snapshots (domain_id, snapshot_id)
);

CREATE TABLE IF NOT EXISTS dax_normalized.orders (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    order_id text NOT NULL,
    source_row_id text NOT NULL,
    product_id text NOT NULL,
    region_id text NOT NULL,
    channel_id text NOT NULL,
    paid_at timestamptz NOT NULL,
    is_payment_valid boolean NOT NULL,
    PRIMARY KEY (domain_id, snapshot_id, order_id),
    FOREIGN KEY (domain_id, snapshot_id) REFERENCES dax_raw.snapshots (domain_id, snapshot_id)
);

CREATE TABLE IF NOT EXISTS dax_normalized.refunds (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    refund_id text NOT NULL,
    source_row_id text NOT NULL,
    order_id text NOT NULL,
    refund_at timestamptz NOT NULL,
    status text NOT NULL,
    PRIMARY KEY (domain_id, snapshot_id, refund_id),
    FOREIGN KEY (domain_id, snapshot_id, order_id)
        REFERENCES dax_normalized.orders (domain_id, snapshot_id, order_id)
);

CREATE TABLE IF NOT EXISTS dax_normalized.products (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    product_id text NOT NULL,
    source_row_id text NOT NULL,
    category_id text,
    PRIMARY KEY (domain_id, snapshot_id, product_id),
    FOREIGN KEY (domain_id, snapshot_id) REFERENCES dax_raw.snapshots (domain_id, snapshot_id)
);

CREATE TABLE IF NOT EXISTS dax_normalized.categories (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    category_id text NOT NULL,
    source_row_id text NOT NULL,
    label text,
    PRIMARY KEY (domain_id, snapshot_id, category_id),
    FOREIGN KEY (domain_id, snapshot_id) REFERENCES dax_raw.snapshots (domain_id, snapshot_id)
);

CREATE TABLE IF NOT EXISTS dax_normalized.regions (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    region_id text NOT NULL,
    source_row_id text NOT NULL,
    label text,
    PRIMARY KEY (domain_id, snapshot_id, region_id),
    FOREIGN KEY (domain_id, snapshot_id) REFERENCES dax_raw.snapshots (domain_id, snapshot_id)
);

CREATE TABLE IF NOT EXISTS dax_normalized.channels (
    domain_id text NOT NULL,
    snapshot_id text NOT NULL,
    channel_id text NOT NULL,
    source_row_id text NOT NULL,
    label text,
    PRIMARY KEY (domain_id, snapshot_id, channel_id),
    FOREIGN KEY (domain_id, snapshot_id) REFERENCES dax_raw.snapshots (domain_id, snapshot_id)
);
