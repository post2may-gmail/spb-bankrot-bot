from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

import httpx

from bankrot_bot.db import Database, row_to_lot
from bankrot_bot.filters import passes_lot_filters
from bankrot_bot.http_client import make_client
from bankrot_bot.models import Lot, ScanStats, utc_now_iso
from bankrot_bot.photos import (
    enrich_photos_from_torgiopen,
    extract_cadastre,
    normalize_photo_urls,
    scrape_photos_from_etp,
)
from bankrot_bot.sources.catalogs import fetch_all_catalogs
from bankrot_bot.sources.tbankrot import fetch_tbankrot_lots
from bankrot_bot.sources.torgi import fetch_torgi_lots
from bankrot_bot.telegram_notify import TelegramNotifier

logger = logging.getLogger(__name__)


SAMPLE_LOTS: list[Lot] = [
    Lot(
        source="sample",
        external_id="demo-1",
        title="Квартира 45.4 м², Санкт-Петербург, Красное Село",
        description=(
            "Квартира площадью 45,4 кв.м., кадастровый № 78:40:0901301:1277. "
            "Адрес: Санкт-Петербург, г. Красное Село, ул. Спирина, д.14. "
            "Торги по банкротству, продажа целиком."
        ),
        url="https://tbankrot.ru/item?id=8232068",
        price=3_250_000,
        address="Санкт-Петербург, г. Красное Село, ул. Спирина, д.14",
        area_sqm=45.4,
        auction_form="публичное предложение",
        lot_status="Прием заявок",
        applications_end_at="2099-01-01T12:00:00+03:00",
    ),
]


class Scanner:
    def __init__(
        self,
        db: Database,
        notifier: TelegramNotifier,
        *,
        max_pages: int = 3,
        use_sample_fallback: bool = True,
        catalog_urls: list[str] | None = None,
        enable_tbankrot: bool = False,
        enable_torgi: bool = False,
    ) -> None:
        self.db = db
        self.notifier = notifier
        self.max_pages = max_pages
        self.use_sample_fallback = use_sample_fallback
        self.catalog_urls = catalog_urls or []
        self.enable_tbankrot = enable_tbankrot
        self.enable_torgi = enable_torgi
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
        try:
            async with make_client() as client:
                # 1) Прямые каталоги ЭТП (основной источник).
                if self.catalog_urls:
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

                # 2) Опциональные агрегаторы.
                optional: list[tuple[str, Any]] = []
                if self.enable_torgi:
                    optional.append(("torgi", fetch_torgi_lots))
                if self.enable_tbankrot:
                    optional.append(("tbankrot", fetch_tbankrot_lots))
                for name, fetcher in optional:
                    st = ScanStats(source=name)
                    try:
                        lots = await fetcher(client, max_pages=self.max_pages)
                        st.fetched = len(lots)
                        st.matched = sum(1 for lot in lots if passes_lot_filters(lot)[0])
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
                        logger.exception("source %s failed", name)
                        st.error = str(exc)
                    stats.append(st)

                if new_count == 0 and self.use_sample_fallback:
                    existing = self.db.counts()["total"]
                    if existing == 0 and not self.catalog_urls:
                        logger.info("seeding sample lots for empty database")
                        n_new, n_pub, _ = await self._ingest(client, SAMPLE_LOTS)
                        new_count += n_new
                        published_count += n_pub
                        stats.append(
                            ScanStats(
                                source="sample",
                                fetched=len(SAMPLE_LOTS),
                                matched=len(SAMPLE_LOTS),
                                new=n_new,
                                published=n_pub,
                            )
                        )

                # Удаляем просроченные / неподходящие / исчезнувшие из каталога.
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
            "error": error,
        }

    async def _purge_stale(
        self,
        client: httpx.AsyncClient,
        *,
        catalog_seen: set[str],
    ) -> int:
        """Убирает лоты: не проходят фильтр, дедлайн прошёл, или пропали из каталога."""
        removed = 0
        catalog_sources = {"alfalot.ru"}
        for row in self.db.list_lots(limit=5000):
            lot = row_to_lot(row)
            reason = ""
            ok, filter_reason = passes_lot_filters(lot)
            if not ok:
                reason = filter_reason
            elif (
                self.catalog_urls
                and lot.source in catalog_sources
                and catalog_seen
                and lot.dedupe_key not in catalog_seen
            ):
                # Каталог «Прием заявок» больше не отдаёт этот лот.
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

    async def _ensure_photos(self, client: httpx.AsyncClient, lot: Lot) -> Lot:
        photos = normalize_photo_urls(lot.photos, limit=10)
        if len(photos) >= 3:
            lot.photos = photos
            return lot

        scraped = await scrape_photos_from_etp(client, lot.url, limit=10)
        for url in scraped:
            if url not in photos:
                photos.append(url)

        cad = extract_cadastre(lot.title, lot.description, lot.address, lot.raw_text)
        queries: list[str] = []
        if cad:
            queries.append(cad)
        addr_title = " ".join(part for part in (lot.title, lot.address) if part).strip()
        if addr_title:
            queries.append(addr_title[:80])
        if lot.address and lot.address not in queries:
            queries.append(lot.address[:80])

        for query in queries:
            if len(photos) >= 10:
                break
            enriched = await enrich_photos_from_torgiopen(client, query=query, limit=10)
            for url in enriched:
                if url not in photos:
                    photos.append(url)
            if enriched:
                logger.info(
                    "enriched %s photos for %s via %r",
                    len(enriched),
                    lot.dedupe_key,
                    query[:40],
                )
                break

        lot.photos = normalize_photo_urls(photos, limit=10)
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
