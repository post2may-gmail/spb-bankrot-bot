from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict
from typing import Any
from urllib.parse import urlparse

from bankrot_bot.db import Database, row_to_lot
from bankrot_bot.filters import passes_lot_filters
from bankrot_bot.http_client import make_client
from bankrot_bot.models import Lot, ScanStats, utc_now_iso
from bankrot_bot.sources.catalogs import fetch_all_catalogs
from bankrot_bot.telegram_notify import TelegramNotifier

logger = logging.getLogger(__name__)

FEED_MODE_KEY = "feed_mode"
FEED_MODE_CATALOGS = "catalogs_v5"
NOTICE_KEY = "catalogs_v5_notice_sent"
LAST_TG_ERROR_KEY = "last_telegram_error"

SCAN_LOCK_TIMEOUT_SEC = 90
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
        self._publish_running = False

    def _acquire_lock(self) -> bool:
        now = time.monotonic()
        if self.running and now - self._running_since < SCAN_LOCK_TIMEOUT_SEC:
            return False
        if self.running:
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
            return {
                "ok": False,
                "error": "scan already running",
                "counts": self.db.counts(),
            }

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
                raise RuntimeError("CATALOG_URLS пуст")

            # --- Быстрая фаза: только каталоги → SQLite (без Telegram/фото) ---
            async with make_client() as client:
                st = ScanStats(source="catalogs")
                lots: list[Lot] = []
                try:
                    lots = await asyncio.wait_for(
                        fetch_all_catalogs(
                            client,
                            self.catalog_urls,
                            max_pages=self.max_pages,
                        ),
                        timeout=90.0,
                    )
                    st.fetched = len(lots)
                    st.matched = sum(1 for lot in lots if passes_lot_filters(lot)[0])
                except Exception as exc:  # noqa: BLE001
                    logger.exception("catalogs failed")
                    st.error = str(exc)
                    error = str(exc)

                matched = [lot for lot in lots if passes_lot_filters(lot)[0]]
                need_reset = self.db.get_meta(FEED_MODE_KEY) != FEED_MODE_CATALOGS

                if need_reset and matched:
                    # Не трогаем Telegram delete здесь — только БД.
                    reset_cleared = len(self.db.clear_all_lots())
                    self.db.set_meta(FEED_MODE_KEY, FEED_MODE_CATALOGS)
                    self.db.set_meta(NOTICE_KEY, "0")
                    logger.info(
                        "feed mode -> %s reset_cleared=%s matched=%s",
                        FEED_MODE_CATALOGS,
                        reset_cleared,
                        len(matched),
                    )
                elif need_reset and not matched:
                    msg = (
                        f"каталоги не дали лотов (fetched={st.fetched}, "
                        f"err={st.error}) — базу не очищали"
                    )
                    logger.error(msg)
                    error = error or msg

                for lot in matched:
                    catalog_seen.add(lot.dedupe_key)
                    result = self.db.upsert_lot(lot)
                    if result == "new":
                        new_count += 1

                st.new = new_count
                skipped = {
                    "share": 0,
                    "rent": 0,
                    "not_apartment": 0,
                    "region": 0,
                    "not_accepting": 0,
                    "other": 0,
                }
                for lot in lots:
                    ok, reason = passes_lot_filters(lot)
                    if not ok:
                        skipped[reason if reason in skipped else "other"] += 1
                st.skipped_share = skipped["share"]
                st.skipped_rent = skipped["rent"]
                st.skipped_other = (
                    skipped["other"]
                    + skipped["not_apartment"]
                    + skipped["region"]
                    + skipped["not_accepting"]
                )
                stats.append(st)

                if catalog_seen:
                    purged = self._purge_stale_db(catalog_seen=catalog_seen)
                    if purged:
                        logger.info("purged %s lots from DB", purged)

            # Фиксируем результат скана ДО Telegram — панель всегда актуальна.
            finished_scan = utc_now_iso()
            payload = [asdict(s) for s in stats]
            self.last_stats = payload
            self.db.save_scan_run(
                started_at=started,
                finished_at=finished_scan,
                stats=payload,
                new_count=new_count,
                published_count=0,
                error=error,
            )
            self.db.set_meta("last_scan_at", finished_scan)
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            logger.exception("scan failed")
            self.db.save_scan_run(
                started_at=started,
                finished_at=utc_now_iso(),
                stats=[asdict(s) for s in stats],
                new_count=new_count,
                published_count=0,
                error=error,
            )
        finally:
            self._release_lock()

        # --- Медленная фаза: Telegram, вне lock ---
        try:
            published_count = await self.publish_pending(tg_errors)
        except Exception as exc:  # noqa: BLE001
            logger.exception("publish pending failed")
            tg_errors.append(str(exc))

        if tg_errors:
            self.db.set_meta(LAST_TG_ERROR_KEY, " | ".join(tg_errors[-5:]))
        elif published_count:
            self.db.set_meta(LAST_TG_ERROR_KEY, "")

        return {
            "ok": error is None,
            "started_at": started,
            "finished_at": utc_now_iso(),
            "new_count": new_count,
            "published_count": published_count,
            "stats": [asdict(s) for s in stats],
            "reset_cleared": reset_cleared,
            "error": error,
            "telegram_errors": tg_errors[-8:],
            "counts": self.db.counts(),
        }

    async def publish_pending(self, tg_errors: list[str] | None = None) -> int:
        """Досылает status=new в Telegram. Можно вызывать отдельно."""
        tg_errors = tg_errors if tg_errors is not None else []
        if self._publish_running:
            tg_errors.append("publish already running")
            return 0
        if not self.notifier.configured:
            tg_errors.append("telegram not configured")
            return 0
        if self.notifier.dry_run:
            tg_errors.append("dry_run")
            return 0
        self._publish_running = True
        published = 0
        try:
            # Один раз прогреваем рабочий канал до api.telegram.org (на Timeweb — часто только IP).
            try:
                await self.notifier.warmup()
            except Exception as exc:  # noqa: BLE001
                tg_errors.append(f"warmup: {exc}")

            if self.db.get_meta(NOTICE_KEY) != "1":
                try:
                    await self.notifier.send_text(
                        None,
                        (
                            "🔄 <b>Лента обновлена</b>\n\n"
                            "Источники: Alfalot + CDTRF.\n"
                            "Жилые помещения, «Санкт-Петербург», «Прием заявок».\n"
                            "Ниже — актуальные объекты."
                        ),
                    )
                    self.db.set_meta(NOTICE_KEY, "1")
                except Exception as exc:  # noqa: BLE001
                    tg_errors.append(f"notice: {exc}")
                    # Не блокируем лоты из‑за notice.
                    self.db.set_meta(NOTICE_KEY, "1")

            for row in self.db.pending_for_publish(limit=50):
                lot = row_to_lot(row)
                ok, _ = passes_lot_filters(lot)
                if not ok:
                    continue
                try:
                    msg_id = await self.notifier.send_lot(None, lot)
                    if msg_id:
                        self.db.mark_published(lot.dedupe_key, msg_id)
                        published += 1
                        await asyncio.sleep(0.35)
                    else:
                        tg_errors.append(f"{lot.dedupe_key}: empty message_id")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("TG publish failed %s: %s", lot.dedupe_key, exc)
                    tg_errors.append(f"{lot.dedupe_key}: {exc}")
                    # Если Telegram недоступен — прекращаем пачку, чтобы не висеть минутами.
                    err_name = type(exc).__name__
                    err_l = str(exc).lower()
                    if (
                        "Connect" in err_name
                        or "Timeout" in err_name
                        or "unreachable" in err_l
                        or "api.telegram.org" in err_l
                    ):
                        tg_errors.append("stop: telegram network error")
                        break
                    await asyncio.sleep(1.0)
        finally:
            self._publish_running = False
            if tg_errors:
                self.db.set_meta(LAST_TG_ERROR_KEY, " | ".join(tg_errors[-5:]))
            elif published:
                self.db.set_meta(LAST_TG_ERROR_KEY, "")
        return published

    def _purge_stale_db(self, *, catalog_seen: set[str]) -> int:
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
            self.db.delete_lot(lot.dedupe_key)
            removed += 1
            logger.info("removed lot %s (%s)", lot.dedupe_key, reason)
        return removed

    @staticmethod
    def _url_is_blocked(url: str) -> bool:
        host = (urlparse(url or "").hostname or "").lower()
        blocked = ("tbankrot.ru", "fedresurs.ru", "torgiopen.ru", "torgi.gov.ru")
        return any(b in host for b in blocked)
