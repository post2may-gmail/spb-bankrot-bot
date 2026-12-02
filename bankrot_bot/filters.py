from __future__ import annotations

import re

from bankrot_bot.dates import is_applications_open
from bankrot_bot.models import Lot

# Долевая собственность: слова из ТЗ + типичные формы прилагательного.
SHARE_WORD_RE = re.compile(
    r"(?i)(?<![а-яёa-z])("
    r"доля|доли|долей|"
    r"долев(?:ой|ая|ое|ые|ого|ому|ым|ом|ую|ыми|ых)"
    r")(?![а-яёa-z])"
)

# Дроби вида 1/20, 1 /3 рядом с долей / жильём / «в праве».
# Не трогаем даты 12/10/2026 и номера дел А56-33221/2025.
SHARE_FRACTION_RE = re.compile(
    r"(?i)(?:"
    r"\d{1,2}\s*/\s*\d{1,3}\s*(?:дол[яией]|долев\w*|в\s+праве)|"
    r"(?:дол[яие]|долев\w*)[^\n\d]{0,16}\d{1,2}\s*/\s*\d{1,3}|"
    r"\d{1,2}\s*/\s*\d{1,3}\s+(?:жил\w*|кварт\w*|помещен\w*|комнат\w*)"
    r")"
)

# Аренда / найм — не продажа.
RENT_RE = re.compile(
    r"(?i)(?<![а-яёa-z])("
    r"аренда|аренды|аренду|аренде|арендой|арендовать|"
    r"найм|наём|найма|сдач[аиеу]|сдан[оаы]?"
    r")(?![а-яёa-z])"
)

# В адресе обязательно полное «Санкт-Петербург» (не только «СПб»).
SPB_ADDRESS_RE = re.compile(r"(?i)санкт[-\s]?петербург")

# Только квартиры / жилые помещения (как на торгах).
APARTMENT_RE = re.compile(
    r"(?i)(?<![а-яёa-z])("
    r"квартир[аыуеой]|"
    r"жилое\s+помещен\w*|"
    # «3-к кв.» / «1 комн. кв.» — часто в коротких заголовках ЭТП
    r"\d+\s*-?\s*к\.?\s*кв\.?(?!\s*м)|"
    r"\d+\s*-?\s*комн\.?\s*кв\.?"
    r")(?![а-яёa-z])"
)

# Явно не квартира, даже если где-то мелькнуло слово.
NOT_APARTMENT_RE = re.compile(
    r"(?i)("
    r"машино[-\s]?мест|парков\w*\s+мест|гараж|"
    r"земельн|участ\w*\s+\d|"
    r"нежил(?:ое|ого|ому)\s+помещен|"
    r"право\s+требован|"
    r"картин[аыуе]|живопис|автомобил|дебиторск|"
    r"уставн\w+\s+капитал|продажа\s+(?:ооо|ао|зао|пао)"
    r")"
)


def has_shared_ownership(text: str) -> bool:
    t = text or ""
    if SHARE_WORD_RE.search(t):
        return True
    if SHARE_FRACTION_RE.search(t):
        return True
    return False


def is_rent(text: str) -> bool:
    return bool(RENT_RE.search(text or ""))


def address_has_spb(address: str) -> bool:
    """Адрес должен содержать слово «Санкт-Петербург»."""
    return bool(SPB_ADDRESS_RE.search(address or ""))


def is_apartment(text: str) -> bool:
    t = text or ""
    # «Право требования на квартиру» и т.п. — не сам объект недвижимости.
    if NOT_APARTMENT_RE.search(t):
        return False
    return bool(APARTMENT_RE.search(t))


def passes_lot_filters(lot: Lot) -> tuple[bool, str]:
    """Проверяет лот после выборки источника. Возвращает (ok, reason)."""
    blob = " ".join(
        part
        for part in (lot.title, lot.description, lot.address, lot.raw_text, lot.category)
        if part
    )
    if has_shared_ownership(blob):
        return False, "share"
    if not is_apartment(blob):
        return False, "not_apartment"
    if is_rent(blob):
        return False, "rent"
    # Адрес (или текст карточки, если адрес ещё не вынесен отдельно) — «Санкт-Петербург».
    if not address_has_spb(lot.address) and not address_has_spb(blob):
        return False, "region"
    if not is_applications_open(
        lot_status=lot.lot_status,
        applications_end_at=lot.applications_end_at,
    ):
        return False, "not_accepting"
    return True, "ok"
