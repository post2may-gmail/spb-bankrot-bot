from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
from typing import Any
from urllib.parse import urlparse

import httpx

from bankrot_bot.dates import format_deadline_ru
from bankrot_bot.models import Lot
from bankrot_bot.source_label import auction_form_label, source_label_from_url

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 1000
# Жёсткие таймауты: на Timeweb api.telegram.org иногда «висит» дольше обычного.
TG_TIMEOUT = httpx.Timeout(15.0, connect=6.0)
DEFAULT_API_BASE = "https://api.telegram.org"
# Публичные A-записи Bot API — запасной путь, если DNS/маршрут до имени недоступен.
FALLBACK_IPS = (
    "149.154.166.110",
    "149.154.167.220",
    "149.154.167.50",
    "149.154.167.99",
)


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


def _exc_text(exc: BaseException) -> str:
    msg = str(exc).strip() or repr(exc)
    return f"{type(exc).__name__}: {msg}"


def _resolve_proxy() -> str | None:
    for key in ("TELEGRAM_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        val = (os.getenv(key) or "").strip()
        if val:
            return val
    return None


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        dry_run: bool = False,
        api_base: str | None = None,
        proxy: str | None = None,
    ) -> None:
        self.token = (token or "").strip().strip('"').strip("'")
        raw_chat = (chat_id or "").strip().strip('"').strip("'")
        self.chat_id = raw_chat
        self.dry_run = dry_run
        base = (api_base or os.getenv("TELEGRAM_API_BASE") or DEFAULT_API_BASE).strip()
        self.api_base = base.rstrip("/") or DEFAULT_API_BASE
        self.proxy = (proxy if proxy is not None else _resolve_proxy()) or None
        self._api_host = urlparse(self.api_base).hostname or "api.telegram.org"
        self._preferred_via: str | None = None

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

    def _api_path(self, method: str) -> str:
        return f"/bot{self.token}/{method}"

    def _api(self, method: str) -> str:
        return f"{self.api_base}{self._api_path(method)}"

    def _client_kwargs(self, *, force_ipv4: bool = False) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"timeout": TG_TIMEOUT}
        if self.proxy:
            kwargs["proxy"] = self.proxy
        if force_ipv4 and not self.proxy:
            # На части хостингов IPv6 до Telegram «чёрная дыра».
            kwargs["transport"] = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
        return kwargs

    async def warmup(self) -> str:
        """Находит рабочий канал до Bot API и запоминает его для send*."""
        if self._preferred_via:
            return self._preferred_via
        probes = await self._probe_network()
        # Сначала IP-каналы: на Timeweb DNS-имя часто чёрная дыра, а один из IP жив.
        ranked = sorted(
            (p for p in probes if p.get("ok")),
            key=lambda p: (0 if str(p.get("via", "")).startswith("ip:") else 1),
        )
        if not ranked:
            raise RuntimeError(
                "api.telegram.org недоступен; задайте TELEGRAM_PROXY или TELEGRAM_API_BASE"
            )
        self._preferred_via = str(ranked[0]["via"])
        logger.info("telegram warmup via %s", self._preferred_via)
        return self._preferred_via

    async def doctor(self) -> dict[str, Any]:
        """Проверка токена/чата и доступности api.telegram.org."""
        if not self.configured:
            return {
                "ok": False,
                "error": "TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID пусты",
            }
        if self.dry_run:
            return {"ok": True, "dry_run": True}
        probes = await self._probe_network()
        working = next(
            (
                p
                for p in sorted(
                    probes,
                    key=lambda x: (0 if str(x.get("via", "")).startswith("ip:") else 1),
                )
                if p.get("ok")
            ),
            None,
        )
        if not working:
            return {
                "ok": False,
                "error": (
                    "Хостинг не достучался до api.telegram.org. "
                    "Добавьте TELEGRAM_PROXY (http/socks5h) или TELEGRAM_API_BASE "
                    "(Cloudflare Worker из tools/telegram-proxy-worker.js)."
                ),
                "proxy": self.proxy or "",
                "api_base": self.api_base,
                "probes": probes,
            }
        self._preferred_via = str(working.get("via"))
        try:
            me = await self._call("getMe", {}, prefer=self._preferred_via)
            if not me.get("ok"):
                return {
                    "ok": False,
                    "step": "getMe",
                    "error": me,
                    "via": self._preferred_via,
                    "probes": probes,
                }
            chat = await self._call(
                "getChat",
                {"chat_id": self._chat_id_value()},
                prefer=self._preferred_via,
            )
            if not chat.get("ok"):
                return {
                    "ok": False,
                    "step": "getChat",
                    "bot": me.get("result"),
                    "error": chat,
                    "via": self._preferred_via,
                    "probes": probes,
                }
            return {
                "ok": True,
                "via": self._preferred_via,
                "proxy": self.proxy or "",
                "bot": me.get("result"),
                "chat": {
                    "id": (chat.get("result") or {}).get("id"),
                    "type": (chat.get("result") or {}).get("type"),
                    "title": (chat.get("result") or {}).get("title")
                    or (chat.get("result") or {}).get("username"),
                },
                "probes": probes,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": _exc_text(exc),
                "via": self._preferred_via,
                "probes": probes,
            }

    async def _probe_network(self) -> list[dict[str, Any]]:
        probes: list[dict[str, Any]] = []
        strategies: list[tuple[str, dict[str, Any] | None]] = [
            ("httpx", {}),
            ("httpx_ipv4", {"force_ipv4": True}),
        ]
        if self.proxy:
            strategies.insert(0, ("httpx_proxy", {}))
        for name, extra in strategies:
            extra = extra or {}
            force_ipv4 = bool(extra.get("force_ipv4"))
            try:
                async with httpx.AsyncClient(
                    **self._client_kwargs(force_ipv4=force_ipv4)
                ) as client:
                    resp = await client.get(f"{self.api_base}/")
                    probes.append(
                        {
                            "via": name,
                            "ok": resp.status_code < 500,
                            "status": resp.status_code,
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                probes.append({"via": name, "ok": False, "error": _exc_text(exc)})

        for ip in FALLBACK_IPS[:3]:
            try:
                status, _ = await self._raw_https(
                    ip,
                    "GET",
                    "/",
                    body=None,
                    timeout=6.0,
                )
                probes.append(
                    {
                        "via": f"ip:{ip}",
                        "ok": status < 500,
                        "status": status,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                probes.append(
                    {"via": f"ip:{ip}", "ok": False, "error": _exc_text(exc)}
                )
        return probes

    async def _call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        prefer: str | None = None,
    ) -> dict[str, Any]:
        errors: list[str] = []
        order = self._strategy_order(prefer or self._preferred_via)
        for via in order:
            try:
                if via.startswith("ip:"):
                    ip = via.split(":", 1)[1]
                    status, data = await self._raw_https_json(
                        ip,
                        "POST",
                        self._api_path(method),
                        payload,
                    )
                    if status >= 500:
                        raise RuntimeError(f"HTTP {status}: {data}")
                    if isinstance(data, dict):
                        self._preferred_via = via
                        return data
                    raise RuntimeError(f"bad response: {data!r}")
                force_ipv4 = via == "httpx_ipv4"
                async with httpx.AsyncClient(
                    **self._client_kwargs(force_ipv4=force_ipv4)
                ) as client:
                    resp = await client.post(self._api(method), json=payload)
                    data = resp.json()
                    if not isinstance(data, dict):
                        raise RuntimeError(f"bad response: {data!r}")
                    self._preferred_via = via
                    return data
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{via}: {_exc_text(exc)}")
                logger.warning("telegram %s via %s failed: %s", method, via, exc)
        raise RuntimeError(" | ".join(errors[-4:]) or "telegram unreachable")

    def _strategy_order(self, prefer: str | None) -> list[str]:
        # На Timeweb Apps DNS-имя api.telegram.org часто чёрная дыра,
        # а прямое HTTPS на один из IP Bot API проходит — ставим IP раньше httpx.
        base: list[str] = []
        if self.proxy:
            base.append("httpx_proxy")
        base.extend(f"ip:{ip}" for ip in FALLBACK_IPS)
        base.extend(["httpx_ipv4", "httpx"])
        ordered: list[str] = []
        if prefer:
            ordered.append(prefer)
        for item in base:
            if item not in ordered:
                ordered.append(item)
        return ordered

    async def _raw_https_json(
        self,
        ip: str,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
    ) -> tuple[int, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode(
            "utf-8"
        )
        status, raw = await self._raw_https(ip, method, path, body=body, timeout=15.0)
        try:
            return status, json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return status, raw.decode("utf-8", errors="replace")[:500]

    async def _raw_https(
        self,
        ip: str,
        method: str,
        path: str,
        *,
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:
        host = self._api_host
        headers = [
            f"{method} {path or '/'} HTTP/1.1",
            f"Host: {host}",
            "User-Agent: spb-bankrot-bot/1.0",
            "Accept: application/json",
            "Connection: close",
        ]
        if body is not None:
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(body)}")
        else:
            headers.append("Content-Length: 0")
        request = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        if body:
            request += body

        ctx = ssl.create_default_context()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, 443, ssl=ctx, server_hostname=host),
            timeout=timeout,
        )
        try:
            writer.write(request)
            await writer.drain()
            chunks: list[bytes] = []
            while True:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=timeout)
                if not chunk:
                    break
                chunks.append(chunk)
                if sum(len(c) for c in chunks) > 2_000_000:
                    break
            raw = b"".join(chunks)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

        if b"\r\n\r\n" not in raw:
            raise RuntimeError("empty/invalid HTTP response")
        head, resp_body = raw.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        parts = status_line.split(" ")
        status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        # Упрощённо: без распаковки chunked/gzip — Bot API обычно identity + Content-Length.
        if b"Transfer-Encoding: chunked" in head.lower():
            resp_body = _dechunk(resp_body)
        return status, resp_body

    async def send_lot(
        self,
        client: httpx.AsyncClient | None,
        lot: Lot,
        *,
        photos_only: bool = False,
    ) -> str | None:
        """Публикует лот текстом (без альбомов) — максимально надёжно на хостинге."""
        del client, photos_only
        if self.dry_run or not self.configured:
            logger.info("dry-run / no telegram: skip publish %s", lot.dedupe_key)
            return None
        return await self._send_text(format_lot_message(lot))

    async def _send_text(self, text: str) -> str | None:
        data = await self._call(
            "sendMessage",
            {
                "chat_id": self._chat_id_value(),
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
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
        for mid in raw_ids[:12]:
            try:
                data = await self._call(
                    "deleteMessage",
                    {"chat_id": self._chat_id_value(), "message_id": mid},
                )
                if not data.get("ok"):
                    logger.debug("deleteMessage %s: %s", mid, data)
            except Exception as exc:  # noqa: BLE001
                logger.debug("deleteMessage %s failed: %s", mid, exc)


def _dechunk(data: bytes) -> bytes:
    out = bytearray()
    pos = 0
    while pos < len(data):
        nl = data.find(b"\r\n", pos)
        if nl < 0:
            break
        try:
            size = int(data[pos:nl], 16)
        except ValueError:
            break
        pos = nl + 2
        if size == 0:
            break
        out.extend(data[pos : pos + size])
        pos += size + 2
    return bytes(out)
