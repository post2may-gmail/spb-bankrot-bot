from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any
from urllib.parse import urlparse

import httpx

from bankrot_bot.db import Database, row_to_lot
from bankrot_bot.filters import passes_lot_filters
from bankrot_bot.http_client import make_client
from bankrot_bot.models import Lot, ScanStats, utc_now_iso
from bankrot_bot.photos import normalize_photo_urls, scrape_photos_from_etp
from bankrot_bot.sources.catalogs import fetch_all_catalogs
from bankrot_bot.telegram_notify import TelegramNotifier

logger = logging.getLogger(__name__)

# Режим ленты. catalogs_v2 — служебное сообщение в Telegram про ручную очистку старых постов.
FEED_MODE_KEY = "feed_mode"
FEED_MODE_CATALOGS = "catalogs_v2"
NOTICE_KEY = "catalogs_v2_notice_sent"

ALLOWED_CATALOG_SOURCES = {"alfalot.ru"}


class Scanner:
    def __init__(
        self,
        db: Database,
        notifier: TelegramNotifier,
        *,
        max_pages: int = 3,
        catalog_urls: list[str] | None = None,
    ) -> None:
        self.db = db
        self.notifier = notifier
        self.max_pages = max_pages
        self.catalog_urls = catalog_urls or []
        self.last_stats: list[dict[str, Any]] = []
        self.running = False

    async def run_once(self) -> dict[str, Any]:
        if self.running:
            return {"ok": False, "error": "scan already running"}
        self.running = True
        started = utc_now_iso()
        stats: list[ScanStats] = []
        new_count = 0
        published_count = 0
        error: str | None = None
        catalog_seen: set[str] = set()
        reset_cleared = 0
        try:
            async with make_client() as client:
                if self.db.get_meta(FEED_MODE_KEY) != FEED_MODE_CATALOGS:
                    # Не трогаем уже актуальные alfalot-лоты в БД — только помечаем режим.
                    # Старые посты в Telegram без сохранённых message_id бот API удалить не может.
                    if self.db.get_meta(FEED_MODE_KEY) != "catalogs_v1":
                        reset_cleared = await self._reset_legacy_feed(client)
                    self.db.set_meta(FEED_MODE_KEY, FEED_MODE_CATALOGS)
                    logger.info(
                        "feed mode -> %s (reset_cleared=%s)",
                        FEED_MODE_CATALOGS,
                        reset_cleared,
                    )

                if not self.catalog_urls:
                    raise RuntimeError("CATALOG_URLS пуст — задайте хотя бы один каталог ЭТП")

                if self.db.get_meta(NOTICE_KEY) != "1":
                    await self.notifier.send_text(
                        client,
                        (
                            "🔄 <b>Лента обновлена</b>\n\n"
                            "Публикуем только жилые лоты с прямых ЭТП (сейчас — Alfalot), "
                            "со статусом «Прием заявок» и адресом «Санкт-Петербург».\n\n"
                            "⚠️ Сообщения <b>выше этого</b> — старая выдача (tbankrot/fedresurs). "
                            "Их нужно удалить вручную в чате/канале: бот не видит историю "
                            "старых постов без их id.\n\n"
                            "Ниже — актуальные объекты."
                        ),
                    )
                    self.db.set_meta(NOTICE_KEY, "1")

                st = ScanStats(source="catalogs")
                try:
                    lots = await fetch_all_catalogs(
                        client,
                        self.catalog_urls,
                        max_pages=self.max_pages,
                    )
                    st.fetched = len(lots)
                    st.matched = sum(1 for lot in lots if passes_lot_filters(lot)[0])
                    for lot in lots:
                        catalog_seen.add(lot.dedupe_key)
                    n_new, n_pub, skipped = await self._ingest(client, lots)
                    st.new = n_new
                    st.published = n_pub
                    st.skipped_share = skipped["share"]
                    st.skipped_rent = skipped["rent"]
                    st.skipped_other = (
                        skipped["other"]
                        + skipped.get("not_realty", 0)
                        + skipped.get("not_apartment", 0)
                        + skipped.get("region", 0)
                        + skipped.get("not_accepting", 0)
                    )
                    new_count += n_new
                    published_count += n_pub
                except Exception as exc:  # noqa: BLE001
                    logger.exception("catalogs failed")
                    st.error = str(exc)
                stats.append(st)

                purged = await self._purge_stale(client, catalog_seen=catalog_seen)
                if purged:
                    logger.info("purged %s lots (filters / deadline / left catalog)", purged)
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            logger.exception("scan failed")
        finally:
            self.running = False

        finished = utc_now_iso()
        payload = [asdict(s) for s in stats]
        self.last_stats = payload
        self.db.save_scan_run(
            started_at=started,
            finished_at=finished,
            stats=payload,
            new_count=new_count,
            published_count=published_count,
            error=error,
        )
        self.db.set_meta("last_scan_at", finished)
        return {
            "ok": error is None,
            "started_at": started,
            "finished_at": finished,
            "new_count": new_count,
            "published_count": published_count,
            "stats": payload,
            "reset_cleared": reset_cleared,
            "error": error,
        }

    async def _reset_legacy_feed(self, client: httpx.AsyncClient) -> int:
        """Полная очистка старых лотов (агрегаторы) перед каталожным режимом."""
        rows = self.db.clear_all_lots()
        for row in rows:
            msg_id = row.get("telegram_message_id")
            if msg_id and str(msg_id).isdigit():
                try:
                    await self.notifier.delete_message(client, str(msg_id))
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "telegram delete failed for %s: %s",
                        row.get("dedupe_key"),
                        exc,
                    )
        return len(rows)

    async def _purge_stale(
        self,
        client: httpx.AsyncClient,
        *,
        catalog_seen: set[str],
    ) -> int:
        """Убирает лоты вне каталогов / с истёкшим приёмом заявок."""
        removed = 0
        for row in self.db.list_lots(limit=5000):
            lot = row_to_lot(row)
            reason = ""
            if lot.source not in ALLOWED_CATALOG_SOURCES:
                reason = "legacy_source"
            elif self._url_is_blocked(lot.url):
                reason = "blocked_url"
            else:
                ok, filter_reason = passes_lot_filters(lot)
                if not ok:
                    reason = filter_reason
                elif catalog_seen and lot.dedupe_key not in catalog_seen:
                    reason = "left_catalog"
            if not reason:
                continue
            deleted = self.db.delete_lot(lot.dedupe_key)
            removed += 1
            logger.info("removed lot %s (%s)", lot.dedupe_key, reason)
            msg_id = (deleted or {}).get("telegram_message_id") if deleted else None
            if msg_id and str(msg_id).isdigit():
                try:
                    await self.notifier.delete_message(client, str(msg_id))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("telegram delete failed for %s: %s", lot.dedupe_key, exc)
        return removed

    @staticmethod
    def _url_is_blocked(url: str) -> bool:
        host = (urlparse(url or "").hostname or "").lower()
        blocked = (
            "tbankrot.ru",
            "fedresurs.ru",
            "torgiopen.ru",
            "torgi.gov.ru",
        )
        return any(b in host for b in blocked)

    async def _ensure_photos(self, client: httpx.AsyncClient, lot: Lot) -> Lot:
        photos = normalize_photo_urls(lot.photos, limit=10)
        if photos:
            lot.photos = photos
            return lot
        # Только со страницы самой ЭТП (без зеркал fedresurs/torgiopen).
        scraped = await scrape_photos_from_etp(client, lot.url, limit=10)
        lot.photos = normalize_photo_urls(scraped, limit=10)
        return lot

    async def _ingest(
        self,
        client: httpx.AsyncClient,
        lots: list[Lot],
    ) -> tuple[int, int, dict[str, int]]:
        skipped = {
            "share": 0,
            "rent": 0,
            "not_realty": 0,
            "not_apartment": 0,
            "region": 0,
            "not_accepting": 0,
            "other": 0,
        }
        new_count = 0
        published_count = 0
        for lot in lots:
            if self._url_is_blocked(lot.url):
                skipped["other"] += 1
                continue
            ok, reason = passes_lot_filters(lot)
            if not ok:
                skipped[reason if reason in skipped else "other"] += 1
                continue
            lot = await self._ensure_photos(client, lot)
            result = self.db.upsert_lot(lot)
            if result == "exists":
                continue
            if result == "new":
                new_count += 1
            try:
                msg_id = await self.notifier.send_lot(
                    client,
                    lot,
                    photos_only=(result == "photos"),
                )
                if not msg_id and result == "photos":
                    continue
                if self.notifier.configured and not self.notifier.dry_run:
                    self.db.mark_published(lot.dedupe_key, msg_id)
                    published_count += 1
                elif self.notifier.dry_run:
                    self.db.mark_published(lot.dedupe_key, "dry-run")
                    published_count += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("publish failed for %s: %s", lot.dedupe_key, exc)
        return new_count, published_count, skipped
