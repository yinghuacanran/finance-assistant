from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from .models import AccountType, DedupStatus, Direction, SourceType, Transaction


def compute_fingerprint(tx: Transaction) -> str:
    """生成幂等指纹，防止同一个文件或同一条通知重复入库。"""
    key_parts = [
        tx.account.value,
        tx.source_type.value,
        tx.external_id.strip() if tx.external_id else tx.tx_time.strftime("%Y-%m-%d %H:%M:%S"),
        tx.direction.value,
        f"{tx.original_currency}:{tx.original_amount:.2f}",
        tx.merchant.strip().lower(),
        tx.card_last4.strip(),
    ]
    raw = "|".join(key_parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class FinanceDB:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
        except sqlite3.DatabaseError:
            pass
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_time TEXT NOT NULL,
                account TEXT NOT NULL,
                direction TEXT NOT NULL,
                amount_cny REAL NOT NULL,
                original_amount REAL NOT NULL,
                original_currency TEXT NOT NULL DEFAULT 'CNY',
                fx_rate REAL NOT NULL DEFAULT 1.0,
                fx_is_estimated INTEGER NOT NULL DEFAULT 0,
                merchant TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                payment_method TEXT NOT NULL DEFAULT '',
                card_last4 TEXT NOT NULL DEFAULT '',
                external_id TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '',
                is_internal_transfer INTEGER NOT NULL DEFAULT 0,
                source_type TEXT NOT NULL DEFAULT 'file',
                source_file TEXT NOT NULL DEFAULT '',
                dedup_status TEXT NOT NULL DEFAULT 'active',
                merged_into_id INTEGER,
                linked_account TEXT NOT NULL DEFAULT '',
                raw_text TEXT NOT NULL DEFAULT '',
                fingerprint TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE INDEX IF NOT EXISTS idx_tx_time ON transactions(tx_time);
            CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account);
            CREATE INDEX IF NOT EXISTS idx_tx_dedup ON transactions(dedup_status);

            CREATE TABLE IF NOT EXISTS import_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_name TEXT NOT NULL,
                parser_type TEXT NOT NULL,
                total_rows INTEGER NOT NULL,
                inserted_rows INTEGER NOT NULL,
                skipped_rows INTEGER NOT NULL,
                imported_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS synced_emails (
                email_key TEXT PRIMARY KEY,
                subject TEXT NOT NULL DEFAULT '',
                synced_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            """
        )
        self.conn.commit()

    def insert_transaction(self, tx: Transaction) -> Tuple[Optional[int], bool]:
        """幂等插入交易，返回 (row_id, is_inserted)。"""
        if not tx.fingerprint:
            tx.fingerprint = compute_fingerprint(tx)
        cur = self.conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO transactions (
                    tx_time, account, direction, amount_cny, original_amount,
                    original_currency, fx_rate, fx_is_estimated, merchant,
                    description, payment_method, card_last4, external_id,
                    category, is_internal_transfer, source_type, source_file,
                    dedup_status, merged_into_id, linked_account, raw_text, fingerprint
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tx.tx_time.strftime("%Y-%m-%d %H:%M:%S"),
                    tx.account.value,
                    tx.direction.value,
                    round(tx.amount_cny, 2),
                    round(tx.original_amount, 2),
                    tx.original_currency.upper(),
                    tx.fx_rate,
                    1 if tx.fx_is_estimated else 0,
                    tx.merchant,
                    tx.description,
                    tx.payment_method,
                    tx.card_last4,
                    tx.external_id,
                    tx.category,
                    1 if tx.is_internal_transfer else 0,
                    tx.source_type.value,
                    tx.source_file,
                    tx.dedup_status.value,
                    tx.merged_into_id,
                    tx.linked_account,
                    tx.raw_text,
                    tx.fingerprint,
                ),
            )
            self.conn.commit()
            tx.id = cur.lastrowid
            return cur.lastrowid, True
        except sqlite3.IntegrityError:
            return None, False

    def log_import(
        self, source_name: str, parser_type: str, total_rows: int, inserted_rows: int, skipped_rows: int
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO import_logs (source_name, parser_type, total_rows, inserted_rows, skipped_rows)
            VALUES (?, ?, ?, ?, ?)
            """,
            (source_name, parser_type, total_rows, inserted_rows, skipped_rows),
        )
        self.conn.commit()

    def _row_to_tx(self, row: sqlite3.Row) -> Transaction:
        return Transaction(
            id=row["id"],
            tx_time=datetime.strptime(row["tx_time"], "%Y-%m-%d %H:%M:%S"),
            account=AccountType(row["account"]),
            direction=Direction(row["direction"]),
            amount_cny=float(row["amount_cny"]),
            original_amount=float(row["original_amount"]),
            original_currency=row["original_currency"],
            fx_rate=float(row["fx_rate"]),
            fx_is_estimated=bool(row["fx_is_estimated"]),
            merchant=row["merchant"],
            description=row["description"],
            payment_method=row["payment_method"],
            card_last4=row["card_last4"],
            external_id=row["external_id"],
            category=row["category"],
            is_internal_transfer=bool(row["is_internal_transfer"]),
            source_type=SourceType(row["source_type"]),
            source_file=row["source_file"],
            dedup_status=DedupStatus(row["dedup_status"]),
            merged_into_id=row["merged_into_id"],
            linked_account=row["linked_account"],
            raw_text=row["raw_text"],
            fingerprint=row["fingerprint"],
        )

    def list_transactions(
        self,
        start_dt: Optional[datetime] = None,
        end_dt: Optional[datetime] = None,
        only_active: bool = False,
    ) -> List[Transaction]:
        clauses = []
        params: list = []
        if start_dt is not None:
            clauses.append("tx_time >= ?")
            params.append(start_dt.strftime("%Y-%m-%d %H:%M:%S"))
        if end_dt is not None:
            clauses.append("tx_time <= ?")
            params.append(end_dt.strftime("%Y-%m-%d %H:%M:%S"))
        if only_active:
            clauses.append("dedup_status = 'active'")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM transactions {where} ORDER BY tx_time ASC, id ASC",
            params,
        ).fetchall()
        return [self._row_to_tx(r) for r in rows]

    def mark_dedup(
        self,
        duplicate_id: int,
        primary_id: int,
        status: DedupStatus,
        linked_account: Optional[str] = None,
    ) -> None:
        cur = self.conn.cursor()
        cur.execute(
            "UPDATE transactions SET dedup_status = ?, merged_into_id = ? WHERE id = ?",
            (status.value, primary_id, duplicate_id),
        )
        if linked_account:
            cur.execute(
                "UPDATE transactions SET linked_account = ? WHERE id = ? AND (linked_account = '' OR linked_account IS NULL)",
                (linked_account, primary_id),
            )
        self.conn.commit()

    def is_email_synced(self, email_key: str) -> bool:
        if not email_key:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM synced_emails WHERE email_key = ? LIMIT 1", (email_key,)
        ).fetchone()
        return row is not None

    def mark_email_synced(self, email_key: str, subject: str = "") -> None:
        if not email_key:
            return
        self.conn.execute(
            "INSERT OR IGNORE INTO synced_emails (email_key, subject) VALUES (?, ?)",
            (email_key, subject),
        )
        self.conn.commit()
