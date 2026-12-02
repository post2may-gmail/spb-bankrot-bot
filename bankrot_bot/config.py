from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from bankrot_bot.sources.catalogs import parse_catalog_urls

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "lots.db"

DEFAULT_ALFALOT = (
    "https://alfalot.ru/showcase/list/realty"
    "?regions=78&status=%D0%9F%D1%80%D0%B8%D0%B5%D0%BC+%D0%B7%D0%B0%D1%8F%D0%B2%D0%BE%D0%BA"
)
DEFAULT_CDTRF = (
    "https://torgi.cdtrf.ru/"
    "?RecieveReq=true&Categories=21&RegionIds=78&TradeKind=Bankruptcy&PageNum=1"
)
DEFAULT_CATALOG_URL = f"{DEFAULT_ALFALOT},{DEFAULT_CDTRF}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")
    # Если Timeweb/провайдер режет api.telegram.org — HTTP или socks5h://proxy:port
    telegram_proxy: str = Field(default="", alias="TELEGRAM_PROXY")
    telegram_api_base: str = Field(default="https://api.telegram.org", alias="TELEGRAM_API_BASE")
    port: int = Field(default=8765, alias="PORT")
    scan_interval_sec: int = Field(default=300, alias="SCAN_INTERVAL_SEC")
    max_pages_per_source: int = Field(default=3, alias="MAX_PAGES_PER_SOURCE")
    dry_run: bool = Field(default=False, alias="DRY_RUN")
    host: str = Field(default="0.0.0.0", alias="HOST")
    # Прямые каталоги ЭТП (через запятую или с новой строки).
    catalog_urls: str = Field(default=DEFAULT_CATALOG_URL, alias="CATALOG_URLS")

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token.strip() and self.telegram_chat_id.strip())

    @property
    def catalog_url_list(self) -> list[str]:
        # Всегда держим базовые витрины + то, что задано в CATALOG_URLS.
        return parse_catalog_urls(
            ",".join([DEFAULT_ALFALOT, DEFAULT_CDTRF, self.catalog_urls or ""])
        )


def get_settings() -> Settings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return Settings()
