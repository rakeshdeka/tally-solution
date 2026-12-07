"""Store complete Tally imports and read their normalized JSON from SQLite."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path


class SQLiteImportRepository:
    def __init__(self, database):
        self.database = Path(database).resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with closing(self._connect()) as db:
            db.executescript(schema)

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.text_factory = bytes
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def get_details(self, content_hash):
        with closing(self._connect()) as db:
            row = db.execute("SELECT details FROM imports WHERE content_hash = ?", (content_hash,)).fetchone()
            return row[0] if row else None

    def list_vouchers(self, content_hash):
        with closing(self._connect()) as db:
            exists = db.execute("SELECT 1 FROM imports WHERE content_hash = ?", (content_hash,)).fetchone()
            if not exists:
                return None
            rows = db.execute(
                "SELECT payload FROM vouchers WHERE content_hash = ? ORDER BY voucher_index", (content_hash,)
            )
            return [payload for (payload,) in rows]

    def save(self, content_hash, raw, details, vouchers):
        """Insert the complete import or return the winning import's JSON on conflict."""
        details_json = json.dumps(details, separators=(",", ":"))
        rows = [
            (content_hash, index, json.dumps(voucher, separators=(",", ":")))
            for index, voucher in enumerate(vouchers)
        ]
        with closing(self._connect()) as db, db:
            inserted = db.execute(
                "INSERT INTO imports VALUES (?, ?, ?) ON CONFLICT(content_hash) DO NOTHING",
                (content_hash, raw, details_json),
            ).rowcount
            if inserted:
                db.executemany("INSERT INTO vouchers VALUES (?, ?, ?)", rows)
                return None
            row = db.execute("SELECT details FROM imports WHERE content_hash = ?", (content_hash,)).fetchone()
            return row[0]
