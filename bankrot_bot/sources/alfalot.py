from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from bankrot_bot.models import Lot

logger = logging.getLogger(__name__)

LOTS_SCRIPT_RE = re.compile(r"<script[^>]*>(\{\"lots\":.*?)(?:</script>)", re.S | re.I)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_lots_payload(html: str) -> dict[str, Any] | None:
    m = LOTS_SCRIPT_RE.search(html or "")
    if not m:
        return None
    raw = m.group(1)
    # Обрезаем до валидного JSON (скрипт может иметь хвост).
    for end in range(len(raw), max(len(raw) - 5000, 500), -1):
        try:
            data = json.loads(raw[:end])
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("lots"), list):
            return data
    # Полный перебор с шагом, если короткий хвост не помог.
    for end in range(min(len(raw), 200_000), 500, -50):
        try:
            data = json.loads(raw[:end])
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("lots"), list):
            return data
    return None


def _address_from_item(item: dict[str, Any]) -> str:
    for ext in item.get("extension") or []:
        if not isinstance(ext, dict):
            continue
        fields = ext.get("fields") or {}
        if isinstance(fields, dict):
            addr = str(fields.get("field6") or "").strip()
            if addr:
                return addr
    location = str(item.get("location") or "").strip()
    return location


def _area_from_item(item: dict[str, Any]) -> float | None:
    for ext in item.get("extension") or []:
        if not isinstance(ext, dict):
            continue
        fields = ext.get("fields") or {}
        if isinstance(fields, dict) and fields.get("field1") not in (None, ""):
            area = _num(fields.get("field1"))
            if area is not None:
                return area
    title = str(item.get("title") or "")
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м|м²|м2)", title, re.I)
    if m:
        return _num(m.group(1).replace(",", "."))
    return None


def _photos_from_item(item: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for p in item.get("photos") or []:
        if isinstance(p, str) and p.startswith("http"):
            out.append(p)
        elif isinstance(p, dict):
            for key in ("url", "src", "original", "large", "medium"):
                val = p.get(key)
                if isinstance(val, str) and val.startswith("http"):
                    out.append(val)
                    break
    return out


def item_to_lot(item: dict[str, Any]) -> Lot | None:
    if not isinstance(item, dict):
        return None
    external_id = str(item.get("id") or "").strip()
    if not external_id:
        return None
    title = str(item.get("title") or "").strip() or f"Лот {external_id}"
    address = _address_from_item(item)
    status = str(item.get("status") or "").strip()
    bid_end = str(item.get("bid_end_date") or item.get("expiration_time") or "") or None
    url = str(item.get("url") or "").strip()
    if not url:
        url = f"https://alfalot.ru/showcase/lot/{external_id}"
    category = "Недвижимость"
    cat = item.get("category")
    if isinstance(cat, dict):
        category = str(cat.get("title") or category)
    price = _num(item.get("current_price") if item.get("current_price") is not None else item.get("price"))
    auction_form = str(item.get("auction_type") or "")
    description = " ".join(
        part
        for part in (
            title,
            address,
            f"Статус: {status}" if status else "",
            f"Приём заявок до: {bid_end}" if bid_end else "",
        )
        if part
    )
    return Lot(
        source="alfalot.ru",
        external_id=external_id,
        title=title,
        description=description[:1500],
        url=url,
        price=price,
        address=address,
        area_sqm=_area_from_item(item),
        region="Санкт-Петербург",
        category=category,
        auction_form=auction_form,
        photos=_photos_from_item(item),
        lot_status=status,
        applications_end_at=bid_end,
        raw_text=description,
        dedupe_key=f"alfalot:{external_id}",
    )


def _with_page(url: str, page: int) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs["page"] = [str(page)]
    # нормализуем пары
    pairs: list[tuple[str, str]] = []
    for key, values in qs.items():
        for v in values:
            pairs.append((key, v))
    return urlunparse(parsed._replace(query=urlencode(pairs)))


async def fetch_alfalot_catalog(
    client: httpx.AsyncClient,
    catalog_url: str,
    *,
    max_pages: int = 5,
) -> list[Lot]:
    """Читает витрину alfalot.ru (в HTML встроен JSON lots)."""
    results: list[Lot] = []
    seen: set[str] = set()
    last_page = max_pages
    for page in range(1, max_pages + 1):
        url = catalog_url if page == 1 else _with_page(catalog_url, page)
        logger.info("alfalot catalog page=%s %s", page, url[:120])
        try:
            resp = await client.get(url, timeout=40.0)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("alfalot page %s failed: %s", page, exc)
            break
        payload = _extract_lots_payload(resp.text)
        if not payload:
            logger.warning("alfalot: no lots JSON on page %s", page)
            break
        items = payload.get("lots") or []
        pagination = payload.get("pagination") or {}
        try:
            last_page = int(pagination.get("last_page") or last_page)
        except (TypeError, ValueError):
            pass
        if not items:
            break
        for item in items:
            lot = item_to_lot(item)
            if not lot or lot.dedupe_key in seen:
                continue
            seen.add(lot.dedupe_key)
            results.append(lot)
        if page >= last_page:
            break
    return results
