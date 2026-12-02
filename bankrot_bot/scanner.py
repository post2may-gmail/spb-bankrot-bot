from __future__ import annotations

import asyncio
import logging
import time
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

FEED_MODE_KEY = "feed_mode"
FEED_MODE_CATALOGS = "catalogs_v4"
NOTICE_KEY = "catalogs_v4_notice_sent"
LAST_TG_ERROR_KEY = "last_telegram_error"

# Если скан «залип», через это время разрешаем новый проход.
SCAN_LOCK_TIMEOUT_SEC = 180

ALLOWED_CATALOG_SOURCES = {"alfalot.ru", "cdtrf.ru"}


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
        self._running_since = 0.0

    def _acquire_lock(self) -> bool:
        now = time.monotonic()
        if self.running:
            if now - self._running_since < SCAN_LOCK_TIMEOUT_SEC:
                return False
            logger.warning(
                "scan lock stale (%.0fs) — force unlock",
                now - self._running_since,
            )
        self.running = True
        self._running_since = now
        return True

    def _release_lock(self) -> None:
        self.running = False
        self._running_since = 0.0

    async def run_once(self) -> dict[str, Any]:
        if not self._acquire_lock():
            return {"ok": False, "error": "scan already running"}
        started = utc_now_iso()
        stats: list[ScanStats] = []
        new_count = 0
        published_count = 0
        error: str | None = None
        catalog_seen: set[str] = set()
        reset_cleared = 0
        tg_errors: list[str] = []
        try:
            if not self.catalog_urls:
                raise RuntimeError("CATALOG_URLS пуст — задайте хотя бы один каталог ЭТП")

            async with make_client() as client:
                # 1) Досылаем в Telegram всё, что зависло в status=new.
                pending_pub = await self._publish_pending(client, tg_errors)
                published_count += pending_pub

                st = ScanStats(source="catalogs")
                lots: list[Lot] = []
                try:
                    lots = await asyncio.wait_for(
                        fetch_all_catalogs(
                            client,
                            self.catalog_urls,
                            max_pages=self.max_pages,
                        ),
                        timeout=120.0,
                    )
                    st.fetched = len(lots)
                    st.matched = sum(1 for lot in lots if passes_lot_filters(lot)[0])
                except Exception as exc:  # noqa: BLE001
                    logger.exception("catalogs failed")
                    st.error = str(exc)
                    error = str(exc)

                matched_lots = [lot for lot in lots if passes_lot_filters(lot)[0]]
                need_reset = self.db.get_meta(FEED_MODE_KEY) != FEED_MODE_CATALOGS
                empty_db = self.db.counts()["total"] == 0

                if need_reset and matched_lots:
                    reset_cleared = await self._reset_legacy_feed(client)
                    self.db.set_meta(FEED_MODE_KEY, FEED_MODE_CATALOGS)
                    self.db.set_meta(NOTICE_KEY, "0")
                    logger.info(
                        "feed mode -> %s (reset_cleared=%s, matched=%s)",
                        FEED_MODE_CATALOGS,
                        reset_cleared,
                        len(matched_lots),
                    )
                elif need_reset and not matched_lots:
                    logger.error(
                        "skip DB reset: catalogs returned 0 matched lots "
                        "(fetched=%s, error=%s)",
                        st.fetched,
                        st.error,
                    )
                    if not error:
                        error = "каталоги не вернули подходящих лотов — база не очищена"
                elif empty_db and not matched_lots and not error:
                    error = "база пуста и каталоги не вернули лотов"

                if matched_lots and self.db.get_meta(NOTICE_KEY) != "1":
                    try:
                        await asyncio.wait_for(
                            self.notifier.send_text(
                                client,
                                (
                                    "🔄 <b>Лента обновлена</b>\n\n"
                                    "Источники: Alfalot + CDTRF.\n"
                                    "Только жилые помещения, адрес «Санкт-Петербург», "
                                    "статус «Прием заявок».\n\n"
                                    "Ниже — актуальные объекты."
                                ),
                            ),
                            timeout=30.0,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("telegram notice failed: %s", exc)
                        tg_errors.append(f"notice: {exc}")
                    self.db.set_meta(NOTICE_KEY, "1")

                if matched_lots:
                    for lot in matched_lots:
                        catalog_seen.add(lot.dedupe_key)
                    n_new, n_pub, skipped = await self._ingest(
                        client, lots, tg_errors
                    )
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
                stats.append(st)

                if catalog_seen:
                    purged = await self._purge_stale(client, catalog_seen=catalog_seen)
                    if purged:
                        logger.info(
                            "purged %s lots (filters / deadline / left catalog)",
                            purged,
                        )

                # Ещё раз досылаем new — на случай ошибок в середине ingest.
                published_count += await self._publish_pending(client, tg_errors)

                if tg_errors:
                    self.db.set_meta(LAST_TG_ERROR_KEY, " | ".join(tg_errors[-5:]))
                elif published_count:
                    self.db.set_meta(LAST_TG_ERROR_KEY, "")
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            logger.exception("scan failed")
        finally:
            self._release_lock()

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
            "telegram_errors": tg_errors[-5:],
            "counts": self.db.counts(),
        }

    async def _publish_pending(
        self,
        client: httpx.AsyncClient,
        tg_errors: list[str],
    ) -> int:
        """Публикует лоты со статусом new, которые ещё не ушли в Telegram."""
        if not self.notifier.configured or self.notifier.dry_run:
            return 0
        published = 0
        for row in self.db.pending_for_publish(limit=100):
            lot = row_to_lot(row)
            ok, _ = passes_lot_filters(lot)
            if not ok:
                continue
            try:
                lot = await asyncio.wait_for(
                    self._ensure_photos(client, lot), timeout=40.0
                )
                msg_id = await asyncio.wait_for(
                    self.notifier.send_lot(client, lot),
                    timeout=60.0,
                )
                if msg_id:
                    self.db.mark_published(lot.dedupe_key, msg_id)
                    published += 1
                    await asyncio.sleep(1.1)  # анти-flood Telegram
                else:
                    tg_errors.append(f"{lot.dedupe_key}: empty message_id")
            except Exception as exc:  # noqa: BLE001
                logger.warning("pending publish failed for %s: %s", lot.dedupe_key, exc)
                tg_errors.append(f"{lot.dedupe_key}: {exc}")
                await asyncio.sleep(1.5)
        return published

    async def _reset_legacy_feed(self, client: httpx.AsyncClient) -> int:
        rows = self.db.clear_all_lots()
        for row in rows:
            msg_id = row.get("telegram_message_id")
            if not msg_id:
                continue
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
                elif lot.dedupe_key not in catalog_seen:
                    reason = "left_catalog"
            if not reason:
                continue
            deleted = self.db.delete_lot(lot.dedupe_key)
            removed += 1
            logger.info("removed lot %s (%s)", lot.dedupe_key, reason)
            msg_id = (deleted or {}).get("telegram_message_id") if deleted else None
            if msg_id:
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
        try:
            scraped = await scrape_photos_from_etp(client, lot.url, limit=10)
            lot.photos = normalize_photo_urls(scraped, limit=10)
        except Exception as exc:  # noqa: BLE001
            logger.debug("photo scrape failed for %s: %s", lot.dedupe_key, exc)
        return lot

    async def _ingest(
        self,
        client: httpx.AsyncClient,
        lots: list[Lot],
        tg_errors: list[str],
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
            try:
                lot = await asyncio.wait_for(
                    self._ensure_photos(client, lot), timeout=40.0
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("ensure photos timeout/fail %s: %s", lot.dedupe_key, exc)
            result = self.db.upsert_lot(lot)
            if result == "exists":
                continue
            if result == "new":
                new_count += 1
            if not self.notifier.configured:
                continue
            if self.notifier.dry_run:
                self.db.mark_published(lot.dedupe_key, "dry-run")
                published_count += 1
                continue
            try:
                msg_id = await asyncio.wait_for(
                    self.notifier.send_lot(
                        client,
                        lot,
                        photos_only=(result == "photos"),
                    ),
                    timeout=60.0,
                )
                if msg_id:
                    self.db.mark_published(lot.dedupe_key, msg_id)
                    published_count += 1
                    await asyncio.sleep(1.1)
                elif result != "photos":
                    tg_errors.append(f"{lot.dedupe_key}: empty message_id")
            except Exception as exc:  # noqa: BLE001
                logger.warning("publish failed for %s: %s", lot.dedupe_key, exc)
                tg_errors.append(f"{lot.dedupe_key}: {exc}")
                await asyncio.sleep(1.5)
        return new_count, published_count, skipped
