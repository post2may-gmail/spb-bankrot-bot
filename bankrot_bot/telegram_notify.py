from __future__ import annotations

import logging
from typing import Any

import httpx

from bankrot_bot.dates import format_deadline_ru
from bankrot_bot.models import Lot
from bankrot_bot.source_label import auction_form_label, source_label_from_url

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 1000
# Жёсткие таймауты: на Timeweb api.telegram.org иногда «висит» дольше обычного.
TG_TIMEOUT = httpx.Timeout(12.0, connect=5.0)


def format_lot_message(lot: Lot, *, short: bool = False) -> str:
    price = (
        f"{lot.price:,.0f} ₽".replace(",", " ")
        if lot.price is not None
        else "цена не указана"
    )
    area = f"{lot.area_sqm:g} м²" if lot.area_sqm is not None else "—"
    lines = [
        "🏘 <b>Квартира / жилое помещение — СПб, банкротство</b>",
        "",
        f"<b>{_esc(lot.title)}</b>",
        f"💰 {price}",
        f"📐 Площадь: {area}",
    ]
    if lot.address:
        lines.append(f"📍 {_esc(lot.address)}")
    deadline = format_deadline_ru(lot.applications_end_at)
    if deadline:
        lines.append(f"⏱ Заявки до: {_esc(deadline)}")
    form_label = auction_form_label(lot.auction_form)
    if form_label:
        lines.append(f"🏛 Форма: {_esc(form_label)}")
    source = source_label_from_url(lot.url, fallback=lot.source)
    if source:
        lines.append(f"Источник: {_esc(source)}")
    desc = (lot.description or "").strip()
    max_desc = 180 if short else 400
    if desc:
        short_desc = desc if len(desc) <= max_desc else desc[: max_desc - 1] + "…"
        lines.extend(["", _esc(short_desc)])
    lines.extend(["", f'<a href="{_esc(lot.url)}">Открыть лот</a>'])
    text = "\n".join(lines)
    if short and len(text) > CAPTION_LIMIT:
        text = text[: CAPTION_LIMIT - 1] + "…"
    return text


def _esc(text: str) -> str:
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, *, dry_run: bool = False) -> None:
        self.token = (token or "").strip().strip('"').strip("'")
        raw_chat = (chat_id or "").strip().strip('"').strip("'")
        self.chat_id = raw_chat
        self.dry_run = dry_run

    def _chat_id_value(self) -> int | str:
        if self.chat_id.lstrip("-").isdigit():
            try:
                return int(self.chat_id)
            except ValueError:
                return self.chat_id
        return self.chat_id

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _api(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    async def doctor(self) -> dict[str, Any]:
        """Проверка токена/чата без публикации лота."""
        if not self.configured:
            return {"ok": False, "error": "TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID пусты"}
        if self.dry_run:
            return {"ok": True, "dry_run": True}
        try:
            async with httpx.AsyncClient(timeout=TG_TIMEOUT) as client:
                me = await client.get(self._api("getMe"))
                me_data = me.json()
                if not me_data.get("ok"):
                    return {"ok": False, "step": "getMe", "error": me_data}
                chat = await client.get(
                    self._api("getChat"),
                    params={"chat_id": self._chat_id_value()},
                )
                chat_data = chat.json()
                if not chat_data.get("ok"):
                    return {
                        "ok": False,
                        "step": "getChat",
                        "bot": me_data.get("result"),
                        "error": chat_data,
                    }
                return {
                    "ok": True,
                    "bot": me_data.get("result"),
                    "chat": {
                        "id": (chat_data.get("result") or {}).get("id"),
                        "type": (chat_data.get("result") or {}).get("type"),
                        "title": (chat_data.get("result") or {}).get("title")
                        or (chat_data.get("result") or {}).get("username"),
                    },
                }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def send_lot(
        self,
        client: httpx.AsyncClient | None,
        lot: Lot,
        *,
        photos_only: bool = False,
    ) -> str | None:
        """Публикует лот текстом (без альбомов) — максимально надёжно на хостинге."""
        del client, photos_only  # совместимость вызова; фото временно отключены
        if self.dry_run or not self.configured:
            logger.info("dry-run / no telegram: skip publish %s", lot.dedupe_key)
            return None
        return await self._send_text(format_lot_message(lot))

    async def _send_text(self, text: str) -> str | None:
        async with httpx.AsyncClient(timeout=TG_TIMEOUT) as client:
            resp = await client.post(
                self._api("sendMessage"),
                json={
                    "chat_id": self._chat_id_value(),
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            data = resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram API error: {data}")
            return str(data.get("result", {}).get("message_id", "") or "") or None

    async def send_text(self, client: httpx.AsyncClient | None, text: str) -> None:
        del client
        if self.dry_run or not self.configured:
            return
        await self._send_text(text)

    async def delete_message(self, client: httpx.AsyncClient | None, message_id: str) -> None:
        del client
        if self.dry_run or not self.configured or not message_id:
            return
        raw_ids: list[int] = []
        for part in str(message_id).split(","):
            part = part.strip()
            if part.isdigit():
                raw_ids.append(int(part))
        if not raw_ids:
            return
        async with httpx.AsyncClient(timeout=TG_TIMEOUT) as http:
            for mid in raw_ids[:12]:
                resp = await http.post(
                    self._api("deleteMessage"),
                    json={"chat_id": self._chat_id_value(), "message_id": mid},
                )
                data = resp.json()
                if not data.get("ok"):
                    logger.debug("deleteMessage %s: %s", mid, data)
