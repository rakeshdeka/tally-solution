PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS imports (
    content_hash TEXT PRIMARY KEY NOT NULL,
    raw_xml BLOB NOT NULL,
    details TEXT NOT NULL CHECK (json_valid(details))
);

CREATE TABLE IF NOT EXISTS vouchers (
    content_hash TEXT NOT NULL REFERENCES imports(content_hash) ON DELETE CASCADE,
    voucher_index INTEGER NOT NULL CHECK (voucher_index >= 0),
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    PRIMARY KEY (content_hash, voucher_index)
) WITHOUT ROWID;
