from __future__ import annotations

import asyncio
import json
import logging
import re
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from bankrot_bot.models import Lot
from bankrot_bot.photos import normalize_photo_urls

logger = logging.getLogger(__name__)

PAYLOAD_RE = re.compile(r"\[\[\"ShallowReactive\".*?(?=</script>)", re.S)
LOTIMAGE_RE = re.compile(
    r"https?://webapi\.torgi\.cdtrf\.ru/LotImage/public\?[^\"'\s<>)]+",
    re.I,
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
ADDR_RE = re.compile(
    r"(?is)(?:расположенн\w*\s+по\s+адресу|адрес[аеу]?)\s*:\s*(.+?)(?:"
    r"кадастров|общ(?:ей|ая)\s+площад|площадь|этаж|комнат|$)"
)
AREA_RE = re.compile(
    r"(?i)(?:площад\w*|пл\.?)\s*:?\s*(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м|м²|м2)"
)


def _resolve_devalue(table: list[Any], idx: Any, stack: set[int] | None = None) -> Any:
    """Разворачивает Nuxt/devalue payload (числа в объектах = ссылки в table)."""
    if stack is None:
        stack = set()
    if isinstance(idx, dict):
        return {k: _resolve_devalue(table, v, stack) for k, v in idx.items()}
    if isinstance(idx, list):
        if idx and isinstance(idx[0], str) and idx[0] in {
            "Reactive",
            "ShallowReactive",
            "Ref",
            "ShallowRef",
        }:
            return _resolve_devalue(table, idx[1], stack)
        return [_resolve_devalue(table, v, stack) for v in idx]
    if not isinstance(idx, int):
        return idx
    if idx in stack or idx < 0 or idx >= len(table):
        return None
    stack.add(idx)
    try:
        val = table[idx]
        # Примитив, лежащий в table[i], — это уже значение, а не новая ссылка.
        if isinstance(val, (str, bool, float)) or val is None:
            return val
        if isinstance(val, int):
            return val
        return _resolve_devalue(table, val, stack)
    finally:
        stack.discard(idx)


def _extract_trades_payload(html: str) -> dict[str, Any] | None:
    m = PAYLOAD_RE.search(html or "")
    if not m:
        return None
    try:
        table = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(table, list) or len(table) < 2:
        return None
    # table[0] = ["ShallowReactive", 1] → корень в индексе 1
    root = _resolve_devalue(table, 1)
    if not isinstance(root, dict):
        return None
    data = root.get("data")
    if not isinstance(data, dict):
        return None
    trades = data.get("trades")
    return trades if isinstance(trades, dict) else None


def _extract_trade_card(html: str) -> dict[str, Any] | None:
    """Карточка /trades/{id}: data.<key> с lot.lotInfo и статусом."""
    m = PAYLOAD_RE.search(html or "")
    if not m:
        return None
    try:
        table = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(table, list) or len(table) < 2:
        return None
    root = _resolve_devalue(table, 1)
    if not isinstance(root, dict):
        return None
    data = root.get("data")
    if not isinstance(data, dict):
        return None
    for value in data.values():
        if isinstance(value, dict) and isinstance(value.get("lot"), dict):
            return value
    return None


def _strip_html(text: str) -> str:
    plain = HTML_TAG_RE.sub(" ", unescape(text or ""))
    return re.sub(r"\s+", " ", plain).strip()


def _address_from_lot_info(lot_info: str) -> str:
    text = _strip_html(lot_info)
    m = ADDR_RE.search(text)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip(" .,;")
    # fallback: кусок начиная с «Санкт-Петербург»
    m2 = re.search(r"(?i)(?:г\.\s*)?санкт[-\s]?петербург.+$", text)
    if m2:
        return m2.group(0)[:220].strip(" .,;")
    return ""


def _area_from_text(text: str) -> float | None:
    m = AREA_RE.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "."))
    except ValueError:
        return None


def _as_moscow_iso(value: str | None) -> str | None:
    """Даты CDTRF без таймзоны — это МСК."""
    text = (value or "").strip()
    if not text:
        return None
    if re.search(r"(Z|[+-]\d{2}:\d{2})$", text):
        return text
    # 2027-01-18T21:00:00 → +03:00
    if "T" in text:
        return text + "+03:00"
    return text


def _photos_for_trade(html: str, trade_id: int, lot_id: int | None) -> list[str]:
    found = LOTIMAGE_RE.findall(html or "")
    out: list[str] = []
    for url in found:
        url = url.replace("&amp;", "&").rstrip(");,\"'")
        if f"TradeId={trade_id}" not in url:
            continue
        if lot_id is not None and f"LotId={lot_id}" not in url and "LotId=" in url:
            # допускаем фото лота без жёсткого фильтра, если TradeId совпал
            pass
        out.append(url)
    return normalize_photo_urls(out, limit=10)


def _item_to_lot(item: dict[str, Any], *, listing_html: str = "") -> Lot | None:
    if not isinstance(item, dict):
        return None
    trade_id = item.get("tradeId")
    if trade_id is None:
        return None
    trade_id_i = int(trade_id)
    lot_id = item.get("tradeLotId")
    lot_id_i = int(lot_id) if lot_id is not None else None
    title = str(item.get("name") or "").strip() or f"Лот {trade_id_i}"
    status = str(item.get("tradeStatusDescription") or "").strip()
    bid_end = _as_moscow_iso(str(item.get("requestTimeEnd") or "") or None)
    bid_start = _as_moscow_iso(str(item.get("requestTimeBegin") or "") or None)
    price = item.get("actualPrice")
    try:
        price_f = float(price) if price is not None else None
    except (TypeError, ValueError):
        price_f = None
    url = f"https://torgi.cdtrf.ru/trades/{trade_id_i}"
    address = ""
    # Часто адрес уже в названии.
    if "санкт-петербург" in title.lower() or "петербург" in title.lower():
        address = title
    photos = _photos_for_trade(listing_html, trade_id_i, lot_id_i)
    form = str(item.get("tradeTypeDescription") or item.get("tradeFormDescription") or "")
    description = " ".join(
        part
        for part in (
            title,
            f"Статус: {status}" if status else "",
            f"Приём заявок: {bid_start or '—'} — {bid_end or '—'}",
            f"Организатор: {item.get('orgParticipantName') or ''}",
        )
        if part
    )
    external = str(lot_id_i or trade_id_i)
    return Lot(
        source="cdtrf.ru",
        external_id=external,
        title=title,
        description=description[:1500],
        url=url,
        price=price_f,
        address=address,
        region="Санкт-Петербург",
        category="Недвижимость",
        auction_form=form,
        photos=photos,
        lot_status=status,
        applications_end_at=bid_end,
        raw_text=description,
        dedupe_key=f"cdtrf:{trade_id_i}:{external}",
    )


def apply_trade_card(lot: Lot, html: str) -> Lot:
    """Дополняет лот данными с /trades/{id}: lotInfo часто содержит квартиру/адрес."""
    card = _extract_trade_card(html)
    lot_info = ""
    status = lot.lot_status
    form = lot.auction_form
    title = lot.title
    if card:
        lot_node = card.get("lot") if isinstance(card.get("lot"), dict) else {}
        lot_info = str(lot_node.get("lotInfo") or lot_node.get("description") or "")
        title = str(lot_node.get("name") or card.get("name") or title).strip() or title
        status = str(card.get("tradeStatusDescription") or status).strip() or status
        form = str(card.get("tradeTypeDescription") or form).strip() or form
        location = str(lot_node.get("location") or "").strip()
        if location and not lot.address:
            lot.address = location
        # цены на карточке иногда строкой с запятой
        price_begin = lot_node.get("priceBegin")
        if lot.price is None and price_begin not in (None, ""):
            try:
                lot.price = float(str(price_begin).replace(" ", "").replace(",", "."))
            except ValueError:
                pass
    if not lot_info:
        # og:description как запасной источник
        m = re.search(
            r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)',
            html or "",
            re.I,
        )
        if not m:
            m = re.search(
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:description["\']',
                html or "",
                re.I,
            )
        if m:
            lot_info = m.group(1)

    plain = _strip_html(lot_info)
    if plain:
        addr = _address_from_lot_info(plain)
        if addr:
            lot.address = addr
        area = _area_from_text(plain)
        if area is not None:
            lot.area_sqm = area
        # Если заголовок витрины пустой/общий — подставим начало lotInfo.
        if plain and (
            "имущества должника" in title.lower()
            or title.lower().startswith("продажа имущества")
            or len(title) < 20
        ):
            lot.title = plain[:180]
        lot.description = plain[:1500]
        lot.raw_text = f"{title} {plain} {lot.address}".strip()
    else:
        lot.raw_text = f"{lot.raw_text} {lot.title} {lot.address}".strip()

    trade_id = None
    m_id = re.search(r"/trades/(\d+)", lot.url or "")
    if m_id:
        trade_id = int(m_id.group(1))
    photos = _photos_for_trade(
        html,
        trade_id or 0,
        int(lot.external_id) if str(lot.external_id).isdigit() else None,
    )
    if photos:
        lot.photos = photos
    if status:
        lot.lot_status = status
    if form:
        lot.auction_form = form
    if title and not lot.title:
        lot.title = title
    return lot


async def enrich_cdtrf_lots(
    client: httpx.AsyncClient,
    lots: list[Lot],
    *,
    concurrency: int = 4,
) -> list[Lot]:
    """Обходит карточки /trades/{id} — в витрине часто кривой name без квартиры/адреса."""
    sem = asyncio.Semaphore(concurrency)

    async def one(lot: Lot) -> Lot:
        async with sem:
            try:
                resp = await client.get(lot.url, timeout=35.0)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                logger.warning("cdtrf card failed %s: %s", lot.url, exc)
                return lot
            return apply_trade_card(lot, resp.text)

    if not lots:
        return lots
    return list(await asyncio.gather(*[one(lot) for lot in lots]))


def _with_page(url: str, page: int) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs["PageNum"] = [str(page)]
    pairs: list[tuple[str, str]] = []
    for key, values in qs.items():
        for v in values:
            pairs.append((key, v))
    return urlunparse(parsed._replace(query=urlencode(pairs)))


async def fetch_cdtrf_catalog(
    client: httpx.AsyncClient,
    catalog_url: str,
    *,
    max_pages: int = 5,
) -> list[Lot]:
    """Витрина torgi.cdtrf.ru (SSR Nuxt payload) + обогащение карточками торгов."""
    results: list[Lot] = []
    seen: set[str] = set()
    last_page = max_pages
    for page in range(1, max_pages + 1):
        url = catalog_url if page == 1 else _with_page(catalog_url, page)
        logger.info("cdtrf catalog page=%s %s", page, url[:140])
        try:
            resp = await client.get(url, timeout=40.0)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("cdtrf page %s failed: %s", page, exc)
            break
        trades = _extract_trades_payload(resp.text)
        if not trades:
            logger.warning("cdtrf: no trades payload on page %s", page)
            break
        items = trades.get("items") or []
        total = int(trades.get("totalCount") or len(items) or 0)
        # На странице обычно до ~20 карточек.
        per_page = max(len(items), 1)
        last_page = max(1, (total + per_page - 1) // per_page)
        for item in items:
            if not isinstance(item, dict):
                continue
            lot = _item_to_lot(item, listing_html=resp.text)
            if not lot or lot.dedupe_key in seen:
                continue
            seen.add(lot.dedupe_key)
            results.append(lot)
        if page >= last_page or not items:
            break

    if results:
        logger.info("cdtrf enriching %s trade cards", len(results))
        results = await enrich_cdtrf_lots(client, results)
    return results
