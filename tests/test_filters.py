from datetime import datetime, timedelta, timezone

from bankrot_bot.dates import is_applications_open
from bankrot_bot.filters import (
    address_has_spb,
    has_shared_ownership,
    is_apartment,
    is_rent,
    passes_lot_filters,
)
from bankrot_bot.models import Lot
from bankrot_bot.photos import normalize_photo_urls
from bankrot_bot.sources.alfalot import item_to_lot
from bankrot_bot.sources.tbankrot import parse_listing_html


def test_share_words():
    assert has_shared_ownership("Продаётся доля в квартире")
    assert has_shared_ownership("общая долевая собственность")
    assert has_shared_ownership("1/2 долей в праве")
    assert not has_shared_ownership("Квартира целиком без обременений")


def test_rent_words():
    assert is_rent("Аренда части нежилого помещения")
    assert not is_rent("Продажа квартиры на торгах")


def test_apartment_only():
    assert is_apartment("Квартира 45 м2 в Красном Селе")
    assert is_apartment("Жилое помещение, площадь 30,8 м2")
    assert not is_apartment("Парковочное место 13.78 м²")
    assert not is_apartment("Нежилое помещение на Салова")
    assert not is_apartment("Картина маслом")


def test_address_requires_full_spb_word():
    assert address_has_spb("Санкт-Петербург, Невский пр.")
    assert address_has_spb("г. Санкт-Петербург, ул. Вербная")
    assert not address_has_spb("СПб, Невский")
    assert not address_has_spb("Ленинградская область")


def test_applications_open():
    future = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert is_applications_open(lot_status="Прием заявок", applications_end_at=future)
    assert is_applications_open(lot_status="Приём заявок", applications_end_at=future)
    assert not is_applications_open(lot_status="Прием заявок", applications_end_at=past)
    assert not is_applications_open(lot_status="Торги объявлены", applications_end_at=future)
    assert not is_applications_open(lot_status="", applications_end_at=future)


def test_passes_filters():
    future = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    ok = Lot(
        source="t",
        external_id="1",
        title="Квартира 50 м²",
        description="Продажа целиком",
        url="https://example.com/1",
        address="Санкт-Петербург, Невский пр.",
        lot_status="Прием заявок",
        applications_end_at=future,
    )
    assert passes_lot_filters(ok)[0] is True

    living = Lot(
        source="t",
        external_id="1b",
        title="Жилое помещение 32 м²",
        description="Жилое помещение целиком",
        url="https://example.com/1b",
        address="Санкт-Петербург",
        lot_status="Прием заявок",
        applications_end_at=future,
    )
    assert passes_lot_filters(living)[0] is True

    spb_short = Lot(
        source="t",
        external_id="1c",
        title="Квартира 32 м²",
        description="Продажа",
        url="https://example.com/1c",
        address="СПб, Невский",
        lot_status="Прием заявок",
        applications_end_at=future,
    )
    assert passes_lot_filters(spb_short) == (False, "region")

    expired = Lot(
        source="t",
        external_id="1d",
        title="Квартира 32 м²",
        description="Продажа",
        url="https://example.com/1d",
        address="Санкт-Петербург",
        lot_status="Прием заявок",
        applications_end_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    )
    assert passes_lot_filters(expired) == (False, "not_accepting")

    parking = Lot(
        source="t",
        external_id="2",
        title="Парковочное место",
        description="машино-место",
        url="https://example.com/2",
        address="Санкт-Петербург",
        lot_status="Прием заявок",
        applications_end_at=future,
    )
    assert passes_lot_filters(parking) == (False, "not_apartment")

    share = Lot(
        source="t",
        external_id="3",
        title="Доля в квартире",
        description="долевой собственник",
        url="https://example.com/3",
        address="Санкт-Петербург",
        lot_status="Прием заявок",
        applications_end_at=future,
    )
    assert passes_lot_filters(share) == (False, "share")


def test_normalize_photos():
    urls = normalize_photo_urls(
        [
            "https://cdn.example/a.jpg",
            "https://tbankrot.ru/img/blur/blur_1.jpg",
            "https://cdn.example/a.jpg",
            "https://cdn.example/akt_priemki.jpg",
            "https://cdn.example/b.png",
            "https://tbankrot.ru/img/cat/cat_2.png",
            "https://webapi.torgi.cdtrf.ru/LotImage/public?LotImageSize=Medium&ImageId=abc-1&LotId=1&TradeId=2",
            "https://webapi.torgi.cdtrf.ru/LotImage/public?LotImageSize=Large&ImageId=abc-1&LotId=1&TradeId=2",
        ],
        limit=10,
    )
    assert urls[0] == "https://cdn.example/a.jpg"
    assert urls[1] == "https://cdn.example/b.png"
    assert len(urls) == 3
    assert "LotImageSize=Large" in urls[2]
    assert "ImageId=abc-1" in urls[2]


def test_parse_tbankrot_snippet():
    html = """
    <div class="lot_title">
      <a href="/item?id=8232068" class="lot_num ">8232068</a>
      <span class="lot_number">Лот 1</span>
    </div>
    <div class="lot_description">
      Квартира 45.4 м², Санкт-Петербург
      Адрес:Санкт-Петербург, ул. Спирина
      5 580 000,00 ₽
    </div>
    """
    lots = parse_listing_html(html)
    assert len(lots) == 1
    assert lots[0].external_id == "8232068"
    assert lots[0].price == 5580000.0
    assert lots[0].area_sqm == 45.4


def test_cdtrf_item_to_lot():
    from bankrot_bot.sources.cdtrf import _item_to_lot

    lot = _item_to_lot(
        {
            "tradeId": 398758,
            "tradeLotId": 399293,
            "name": "Квартира по адресу: г. Санкт-Петербург, поселок Шушары",
            "tradeStatusDescription": "Прием заявок",
            "requestTimeEnd": "2027-01-18T21:00:00",
            "requestTimeBegin": "2026-12-01T10:00:00",
            "actualPrice": 5857000,
            "tradeTypeDescription": "Аукцион",
            "images": [],
        }
    )
    assert lot is not None
    assert lot.source == "cdtrf.ru"
    assert lot.applications_end_at.endswith("+03:00")
    assert passes_lot_filters(lot)[0] is True


def test_alfalot_item_to_lot():
    item = {
        "id": 105172,
        "title": "Помещение Жилое помещение 55.4 кв.м в Санкт-Петербург",
        "location": "Санкт-Петербург",
        "price": 9900000,
        "current_price": "9900000.00",
        "status": "Прием заявок",
        "bid_end_date": "2027-01-12T17:00:00+03:00",
        "auction_type": "Открытый аукцион",
        "url": "https://bankrupt.alfalot.ru/public/auctions/lots/view/552509/",
        "photos": [],
        "category": {"id": 1, "title": "Недвижимость"},
        "extension": [
            {
                "type": "rosreestr",
                "fields": {
                    "field1": "55.40",
                    "field6": (
                        "Российская Федерация, г. Санкт-Петербург, "
                        "ул. Вербная, д. 20/2 литера А, кв. 397"
                    ),
                },
            }
        ],
    }
    lot = item_to_lot(item)
    assert lot is not None
    assert lot.source == "alfalot.ru"
    assert lot.lot_status == "Прием заявок"
    assert "Санкт-Петербург" in lot.address
    assert lot.area_sqm == 55.4
    assert passes_lot_filters(lot)[0] is True
