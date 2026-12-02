from __future__ import annotations

import logging
import re
from html import unescape
from urllib.parse import parse_qs, unquote, urlparse, urlunparse, urlencode

import httpx

logger = logging.getLogger(__name__)

SKIP_URL_RE = re.compile(
    r"(?i)("
    r"blur|logo|favicon|icon|sprite|avatar|placeholder|"
    r"/img/cat/|/img/a_|/img/close|/img/tb_|"
    r"акт|akt[_-]?|приемк|приёмк|document|\.pdf($|\?)|"
    r"%d0%b0%d0%ba%d1%82"  # «акт» url-encoded
    r")"
)

CADASTRE_RE = re.compile(r"\b\d{2}:\d{2}:\d{6,7}:\d+\b")
CDTRF_TRADE_RE = re.compile(
    r"https?://(?:www\.)?torgi\.cdtrf\.ru/trades/(\d+)",
    re.I,
)
LOTIMAGE_RE = re.compile(
    r"https?://webapi\.torgi\.cdtrf\.ru/LotImage/public\?[^\"'\s<>)]+",
    re.I,
)

IMAGE_MAGIC = (
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"RIFF", "webp"),  # webp starts RIFF....WEBP
)


def prefer_large_cdtrf(url: str) -> str:
    """Medium → Large для ЦДТ РФ — как в нормальных Telegram-каналах."""
    if "webapi.torgi.cdtrf.ru/LotImage" not in url:
        return url
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs["LotImageSize"] = ["Large"]
    # убрать cache-bust хвосты вида ); из кривого HTML
    clean_q = []
    for key, values in qs.items():
        for v in values:
            v = v.rstrip(");,\"'")
            clean_q.append((key, v))
    return urlunparse(parsed._replace(query=urlencode(clean_q)))


def normalize_photo_urls(urls: list[str] | None, *, limit: int = 10) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in urls or []:
        if not isinstance(raw, str):
            continue
        url = unescape(raw.strip()).rstrip(");,\"'")
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith(("http://", "https://")):
            continue
        decoded = unquote(url)
        if SKIP_URL_RE.search(url) or SKIP_URL_RE.search(decoded):
            continue
        url = prefer_large_cdtrf(url)
        # дедуп по ImageId для cdtrf (Medium/Large/одна и та же)
        key = url
        m = re.search(r"ImageId=([0-9a-fA-F-]{16,})", url)
        if m:
            key = f"cdtrf:{m.group(1).lower()}"
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
        if len(out) >= limit:
            break
    return out


def extract_cadastre(*texts: str) -> str | None:
    blob = " ".join(t for t in texts if t)
    m = CADASTRE_RE.search(blob)
    return m.group(0) if m else None


async def enrich_photos_from_torgiopen(
    client: httpx.AsyncClient,
    *,
    query: str,
    limit: int = 10,
) -> list[str]:
    """Подтягивает фото похожего лота из открытого зеркала (если у агрегатора фото закрыты)."""
    q = (query or "").strip()
    if len(q) < 6:
        return []
    q = re.sub(r"\s+", " ", q)[:80]
    try:
        resp = await client.get(
            "https://torgiopen.ru/api/lots",
            params={
                "region": "78",
                "category": "real_estate",
                "channel": "bankruptcy",
                "q": q,
                "pageSize": 8,
                "page": 1,
            },
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.debug("photo enrich failed for %r: %s", q, exc)
        return []
    for item in data.get("items") or []:
        photos = normalize_photo_urls(item.get("photos") or [], limit=limit)
        if photos:
            return photos
        # если в API пусто, но есть ссылка на торги ЦДТ — спарсим страницу
        for src in item.get("sources") or []:
            if not isinstance(src, dict):
                continue
            candidate = str(src.get("sourceUrl") or "")
            scraped = await scrape_photos_from_etp(client, candidate, limit=limit)
            if scraped:
                return scraped
        primary = str(item.get("primarySourceUrl") or "")
        scraped = await scrape_photos_from_etp(client, primary, limit=limit)
        if scraped:
            return scraped
    return []


async def scrape_photos_from_etp(
    client: httpx.AsyncClient,
    url: str,
    *,
    limit: int = 10,
) -> list[str]:
    """Галерея с карточки ЭТП (ЦДТ и похожие), как в каналах с альбомами."""
    if not url:
        return []
    m = CDTRF_TRADE_RE.search(url)
    if m:
        trade_url = f"https://torgi.cdtrf.ru/trades/{m.group(1)}"
        try:
            resp = await client.get(trade_url, timeout=25.0)
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            logger.debug("cdtrf scrape failed %s: %s", trade_url, exc)
            return []
        found = LOTIMAGE_RE.findall(resp.text)
        return normalize_photo_urls(found, limit=limit)
    return []


async def download_photo_bytes(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int = 9_500_000,
) -> tuple[bytes, str] | None:
    """Скачивает картинку для upload в Telegram. None если недоступна/не картинка."""
    headers = {
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": _referer_for(url),
    }
    try:
        resp = await client.get(url, headers=headers, timeout=25.0, follow_redirects=True)
        if resp.status_code != 200:
            logger.debug("photo HTTP %s for %s", resp.status_code, url[:120])
            return None
        data = resp.content
        if not data or len(data) < 800 or len(data) > max_bytes:
            return None
        ext = _image_ext(data, resp.headers.get("content-type", ""))
        if not ext:
            return None
        return data, ext
    except Exception as exc:  # noqa: BLE001
        logger.debug("photo download failed %s: %s", url[:120], exc)
        return None


async def collect_downloadable_photos(
    client: httpx.AsyncClient,
    urls: list[str],
    *,
    limit: int = 10,
) -> list[tuple[bytes, str]]:
    """Скачивает до limit валидных фото; битые/403 пропускает."""
    out: list[tuple[bytes, str]] = []
    for url in normalize_photo_urls(urls, limit=limit * 2):
        got = await download_photo_bytes(client, url)
        if not got:
            continue
        out.append(got)
        if len(out) >= limit:
            break
    return out


def _referer_for(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "cdtrf.ru" in host:
        return "https://torgi.cdtrf.ru/"
    if "m-ets.ru" in host:
        return "https://m-ets.ru/"
    if "torgi.gov.ru" in host:
        return "https://torgi.gov.ru/"
    if "lot-online" in host:
        return "https://www.lot-online.ru/"
    return url


def _image_ext(data: bytes, content_type: str) -> str | None:
    ct = (content_type or "").lower()
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "webp"
    if "jpeg" in ct or "jpg" in ct:
        return "jpg"
    if "png" in ct:
        return "png"
    if "webp" in ct:
        return "webp"
    return None
