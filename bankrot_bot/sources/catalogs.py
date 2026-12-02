from __future__ import annotations

import logging
from urllib.parse import urlparse

import httpx

from bankrot_bot.models import Lot
from bankrot_bot.sources.alfalot import fetch_alfalot_catalog
from bankrot_bot.sources.cdtrf import fetch_cdtrf_catalog

logger = logging.getLogger(__name__)


def parse_catalog_urls(raw: str | None) -> list[str]:
    """CATALOG_URLS: через запятую или перевод строки."""
    if not raw:
        return []
    parts: list[str] = []
    for chunk in raw.replace("\r", "\n").split("\n"):
        for piece in chunk.split(","):
            url = piece.strip()
            if url:
                parts.append(url)
    out: list[str] = []
    seen: set[str] = set()
    for url in parts:
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out


async def fetch_catalog_url(
    client: httpx.AsyncClient,
    catalog_url: str,
    *,
    max_pages: int = 5,
) -> list[Lot]:
    host = (urlparse(catalog_url).hostname or "").lower()
    if "alfalot.ru" in host:
        return await fetch_alfalot_catalog(client, catalog_url, max_pages=max_pages)
    if "cdtrf.ru" in host:
        return await fetch_cdtrf_catalog(client, catalog_url, max_pages=max_pages)
    logger.warning(
        "каталог пока не поддерживается (%s). Пришлите ссылку — подключим парсер.",
        host or catalog_url,
    )
    return []


async def fetch_all_catalogs(
    client: httpx.AsyncClient,
    catalog_urls: list[str],
    *,
    max_pages: int = 5,
) -> list[Lot]:
    lots: list[Lot] = []
    seen: set[str] = set()
    for url in catalog_urls:
        try:
            page_lots = await fetch_catalog_url(client, url, max_pages=max_pages)
        except Exception as exc:  # noqa: BLE001
            logger.exception("catalog failed %s: %s", url, exc)
            continue
        for lot in page_lots:
            if lot.dedupe_key in seen:
                continue
            seen.add(lot.dedupe_key)
            lots.append(lot)
    return lots
