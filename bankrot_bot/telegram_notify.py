from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from bankrot_bot.dates import format_deadline_ru
from bankrot_bot.models import Lot
from bankrot_bot.photos import collect_downloadable_photos, normalize_photo_urls
from bankrot_bot.source_label import auction_form_label, source_label_from_url

logger = logging.getLogger(__name__)

# У Telegram caption у media group — до 1024 символов.
CAPTION_LIMIT = 1000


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
        # Убираем случайные кавычки/пробелы из секретов Timeweb.
        raw_chat = (chat_id or "").strip().strip('"').strip("'")
        self.chat_id = raw_chat
        self.dry_run = dry_run

    def _chat_id_value(self) -> int | str:
        """Telegram принимает int для числовых chat_id."""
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

    async def send_lot(
        self,
        client: httpx.AsyncClient,
        lot: Lot,
        *,
        photos_only: bool = False,
    ) -> str | None:
        if self.dry_run or not self.configured:
            logger.info("dry-run / no telegram: skip publish %s", lot.dedupe_key)
            return None

        photo_urls = normalize_photo_urls(lot.photos, limit=10)
        if photo_urls:
            files = await collect_downloadable_photos(client, photo_urls, limit=10)
            if files:
                try:
                    return await self._send_media_group_files(client, lot, files)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "media group upload failed for %s (%s files), try URL fallback: %s",
                        lot.dedupe_key,
                        len(files),
                        exc,
                    )
                    try:
                        return await self._send_media_group_urls(client, lot, photo_urls)
                    except Exception as exc2:  # noqa: BLE001
                        logger.warning(
                            "media group URL failed for %s: %s",
                            lot.dedupe_key,
                            exc2,
                        )
            else:
                logger.info(
                    "no downloadable photos for %s (had %s urls)",
                    lot.dedupe_key,
                    len(photo_urls),
                )

        if photos_only:
            return None
        return await self._send_text(client, format_lot_message(lot))

    async def _send_text(self, client: httpx.AsyncClient, text: str) -> str | None:
        resp = await client.post(
            self._api("sendMessage"),
            json={
                "chat_id": self._chat_id_value(),
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=30.0,
        )
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error: {data}")
        return str(data.get("result", {}).get("message_id", "") or "") or None

    async def _send_media_group_files(
        self,
        client: httpx.AsyncClient,
        lot: Lot,
        files: list[tuple[bytes, str]],
    ) -> str | None:
        """Альбом как у каналов: файлы upload, не чужие URL (их Telegram часто не открывает)."""
        caption = format_lot_message(lot, short=True)
        media: list[dict[str, Any]] = []
        form_files: list[tuple[str, tuple[str, bytes, str]]] = []
        for i, (blob, ext) in enumerate(files[:10]):
            attach = f"photo{i}"
            mime = {
                "jpg": "image/jpeg",
                "png": "image/png",
                "webp": "image/webp",
            }.get(ext, "image/jpeg")
            item: dict[str, Any] = {"type": "photo", "media": f"attach://{attach}"}
            if i == 0:
                item["caption"] = caption
                item["parse_mode"] = "HTML"
            media.append(item)
            form_files.append((attach, (f"{attach}.{ext}", blob, mime)))

        data = {
            "chat_id": str(self._chat_id_value()),
            "media": json.dumps(media, ensure_ascii=False),
        }
        resp = await client.post(
            self._api("sendMediaGroup"),
            data=data,
            files=form_files,
            timeout=120.0,
        )
        payload = resp.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram sendMediaGroup(files) error: {payload}")
        return self._media_group_ids(payload)

    async def _send_media_group_urls(
        self,
        client: httpx.AsyncClient,
        lot: Lot,
        photos: list[str],
    ) -> str | None:
        caption = format_lot_message(lot, short=True)
        media: list[dict[str, Any]] = []
        for i, photo_url in enumerate(photos[:10]):
            item: dict[str, Any] = {"type": "photo", "media": photo_url}
            if i == 0:
                item["caption"] = caption
                item["parse_mode"] = "HTML"
            media.append(item)

        resp = await client.post(
            self._api("sendMediaGroup"),
            json={"chat_id": self._chat_id_value(), "media": media},
            timeout=60.0,
        )
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram sendMediaGroup error: {data}")
        return self._media_group_ids(data)

    @staticmethod
    def _media_group_ids(data: dict[str, Any]) -> str | None:
        """Все message_id альбома через запятую — чтобы потом удалить целиком."""
        results = data.get("result") or []
        if not results:
            return None
        if not isinstance(results, list):
            results = [results]
        ids = [str(item.get("message_id")) for item in results if item.get("message_id")]
        return ",".join(ids) if ids else None

    async def send_text(self, client: httpx.AsyncClient, text: str) -> None:
        if self.dry_run or not self.configured:
            return
        await self._send_text(client, text)

    async def delete_message(self, client: httpx.AsyncClient, message_id: str) -> None:
        """Удаляет одно сообщение или весь альбом (id через запятую / соседние id)."""
        if self.dry_run or not self.configured or not message_id:
            return
        raw_ids: list[int] = []
        for part in str(message_id).split(","):
            part = part.strip()
            if part.isdigit():
                raw_ids.append(int(part))
        if not raw_ids:
            return
        # На случай старых записей, где сохранён только первый id альбома.
        expanded: list[int] = []
        for mid in raw_ids:
            for offset in range(0, 10):
                expanded.append(mid + offset)
        seen: set[int] = set()
        for mid in expanded:
            if mid in seen:
                continue
            seen.add(mid)
            resp = await client.post(
                self._api("deleteMessage"),
                json={"chat_id": self._chat_id_value(), "message_id": mid},
                timeout=20.0,
            )
            data = resp.json()
            if not data.get("ok"):
                logger.debug("deleteMessage %s: %s", mid, data)
