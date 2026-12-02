from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from bankrot_bot.config import DB_PATH, DATA_DIR
from bankrot_bot.models import Lot, utc_now_iso


SCHEMA = """
CREATE TABLE IF NOT EXISTS lots (
    dedupe_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    price REAL,
    address TEXT NOT NULL DEFAULT '',
    area_sqm REAL,
    region TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    auction_form TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    photos_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'new',
    telegram_message_id TEXT,
    first_seen_at TEXT NOT NULL,
    published_to_tg_at TEXT,
    raw_json TEXT NOT NULL DEFAULT '{}',
    lot_status TEXT NOT NULL DEFAULT '',
    applications_end_at TEXT
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats_json TEXT NOT NULL DEFAULT '[]',
    new_count INTEGER NOT NULL DEFAULT 0,
    published_count INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path | None = None) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.path = path or DB_PATH
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init(self) -> None:
        with self.connection() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(lots)").fetchall()
        }
        if "lot_status" not in cols:
            conn.execute("ALTER TABLE lots ADD COLUMN lot_status TEXT NOT NULL DEFAULT ''")
        if "applications_end_at" not in cols:
            conn.execute("ALTER TABLE lots ADD COLUMN applications_end_at TEXT")

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def upsert_lot(self, lot: Lot) -> str:
        """Вставляет или дополняет лот.

        Возвращает:
          - ``new`` — впервые в базе, нужно публиковать;
          - ``photos`` — уже был, но появились фото (можно дослать альбом);
          - ``exists`` — уже есть, метаданные обновлены.
        """
        now = utc_now_iso()
        with self.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM lots WHERE dedupe_key = ?",
                (lot.dedupe_key,),
            ).fetchone()
            if existing:
                return self._merge_existing_row(conn, dict(existing), lot)

            twin = conn.execute(
                """
                SELECT * FROM lots
                WHERE lower(title) = lower(?)
                   OR (
                        address != '' AND ? != ''
                        AND lower(address) = lower(?)
                        AND ifnull(price, -1) = ifnull(?, -1)
                   )
                LIMIT 1
                """,
                (lot.title, lot.address, lot.address, lot.price),
            ).fetchone()
            if twin:
                return self._merge_existing_row(conn, dict(twin), lot)

            conn.execute(
                """
                INSERT INTO lots (
                    dedupe_key, source, external_id, title, description, url,
                    price, address, area_sqm, region, category, auction_form,
                    published_at, photos_json, status, first_seen_at, raw_json,
                    lot_status, applications_end_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?)
                """,
                (
                    lot.dedupe_key,
                    lot.source,
                    lot.external_id,
                    lot.title,
                    lot.description,
                    lot.url,
                    lot.price,
                    lot.address,
                    lot.area_sqm,
                    lot.region,
                    lot.category,
                    lot.auction_form,
                    lot.published_at,
                    json.dumps(lot.photos, ensure_ascii=False),
                    now,
                    json.dumps(lot.to_dict(), ensure_ascii=False),
                    lot.lot_status or "",
                    lot.applications_end_at,
                ),
            )
            return "new"

    def _merge_existing_row(
        self,
        conn: sqlite3.Connection,
        row: dict[str, Any],
        lot: Lot,
    ) -> str:
        old_photos = json.loads(row.get("photos_json") or "[]")
        if not isinstance(old_photos, list):
            old_photos = []
        merged: list[str] = []
        seen: set[str] = set()
        for url in list(old_photos) + list(lot.photos or []):
            if not isinstance(url, str) or not url or url in seen:
                continue
            seen.add(url)
            merged.append(url)
        photos_grew = len(merged) > len(old_photos)
        conn.execute(
            """
            UPDATE lots
            SET photos_json = ?,
                raw_json = ?,
                title = ?,
                description = ?,
                url = CASE WHEN ? != '' THEN ? ELSE url END,
                price = COALESCE(?, price),
                address = CASE WHEN ? != '' THEN ? ELSE address END,
                area_sqm = COALESCE(?, area_sqm),
                auction_form = CASE WHEN ? != '' THEN ? ELSE auction_form END,
                lot_status = ?,
                applications_end_at = ?
            WHERE dedupe_key = ?
            """,
            (
                json.dumps(merged, ensure_ascii=False),
                json.dumps(lot.to_dict(), ensure_ascii=False),
                lot.title or row.get("title") or "",
                lot.description or row.get("description") or "",
                lot.url or "",
                lot.url or "",
                lot.price,
                lot.address or "",
                lot.address or "",
                lot.area_sqm,
                lot.auction_form or "",
                lot.auction_form or "",
                lot.lot_status or row.get("lot_status") or "",
                lot.applications_end_at or row.get("applications_end_at"),
                row["dedupe_key"],
            ),
        )
        lot.photos = merged
        lot.dedupe_key = row["dedupe_key"]
        return "photos" if photos_grew else "exists"

    def mark_published(self, dedupe_key: str, message_id: str | None = None) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE lots
                SET status = 'published',
                    published_to_tg_at = ?,
                    telegram_message_id = COALESCE(?, telegram_message_id)
                WHERE dedupe_key = ?
                """,
                (utc_now_iso(), message_id, dedupe_key),
            )

    def mark_skipped(self, dedupe_key: str, reason: str = "skipped") -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE lots SET status = ? WHERE dedupe_key = ?",
                (reason, dedupe_key),
            )

    def delete_lot(self, dedupe_key: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM lots WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
            if not row:
                return None
            data = dict(row)
            conn.execute("DELETE FROM lots WHERE dedupe_key = ?", (dedupe_key,))
            return data

    def clear_all_lots(self) -> list[dict[str, Any]]:
        """Удаляет все лоты. Возвращает удалённые строки (для очистки Telegram)."""
        with self.connection() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM lots").fetchall()]
            conn.execute("DELETE FROM lots")
            return rows

    def list_lots(
        self,
        *,
        limit: int = 50,
        status: str | None = None,
        include_hidden: bool = False,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM lots"
        params: list[Any] = []
        clauses: list[str] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        elif not include_hidden:
            clauses.append("status NOT IN ('filtered_out', 'not_realty')")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY first_seen_at DESC LIMIT ?"
        params.append(limit)
        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(row) for row in rows]

    def counts(self) -> dict[str, int]:
        with self.connection() as conn:
            total = conn.execute("SELECT COUNT(*) AS c FROM lots").fetchone()["c"]
            published = conn.execute(
                "SELECT COUNT(*) AS c FROM lots WHERE status = 'published'"
            ).fetchone()["c"]
            pending = conn.execute(
                "SELECT COUNT(*) AS c FROM lots WHERE status = 'new'"
            ).fetchone()["c"]
            return {"total": total, "published": published, "pending": pending}

    def save_scan_run(
        self,
        *,
        started_at: str,
        finished_at: str,
        stats: list[dict[str, Any]],
        new_count: int,
        published_count: int,
        error: str | None = None,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO scan_runs (
                    started_at, finished_at, stats_json, new_count, published_count, error
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    started_at,
                    finished_at,
                    json.dumps(stats, ensure_ascii=False),
                    new_count,
                    published_count,
                    error,
                ),
            )

    def latest_scan(self) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            data = dict(row)
            data["stats"] = json.loads(data.pop("stats_json") or "[]")
            return data

    def pending_for_publish(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM lots
                WHERE status = 'new'
                ORDER BY first_seen_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]


def row_to_lot(row: dict[str, Any]) -> Lot:
    photos = []
    try:
        photos = json.loads(row.get("photos_json") or "[]")
    except json.JSONDecodeError:
        photos = []
    return Lot(
        source=row.get("source") or "",
        external_id=row.get("external_id") or "",
        title=row.get("title") or "",
        description=row.get("description") or "",
        url=row.get("url") or "",
        price=row.get("price"),
        address=row.get("address") or "",
        area_sqm=row.get("area_sqm"),
        region=row.get("region") or "",
        category=row.get("category") or "",
        auction_form=row.get("auction_form") or "",
        published_at=row.get("published_at"),
        photos=photos if isinstance(photos, list) else [],
        dedupe_key=row.get("dedupe_key") or "",
        lot_status=row.get("lot_status") or "",
        applications_end_at=row.get("applications_end_at"),
    )
