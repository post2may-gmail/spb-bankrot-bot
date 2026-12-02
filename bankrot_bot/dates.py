from __future__ import annotations

from datetime import datetime, timezone


def parse_dt(value: str | None) -> datetime | None:
    """Парсит ISO-дату с таймзоной; naive считаем UTC."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _status_accepting(lot_status: str | None) -> bool:
    status = (lot_status or "").lower().replace("ё", "е")
    return "прием заяв" in status


def is_applications_open(
    *,
    lot_status: str | None,
    applications_end_at: str | None,
    now: datetime | None = None,
) -> bool:
    """True только при статусе «приём заявок» и не истёкшем дедлайне."""
    now = now or datetime.now(timezone.utc)
    if not _status_accepting(lot_status):
        return False
    end = parse_dt(applications_end_at)
    if end is not None and end <= now:
        return False
    return True


def format_deadline_ru(applications_end_at: str | None) -> str:
    dt = parse_dt(applications_end_at)
    if not dt:
        return ""
    try:
        from zoneinfo import ZoneInfo

        local = dt.astimezone(ZoneInfo("Europe/Moscow"))
    except Exception:  # noqa: BLE001
        local = dt.astimezone(timezone.utc)
    return local.strftime("%d.%m.%Y %H:%M") + " (МСК)"
