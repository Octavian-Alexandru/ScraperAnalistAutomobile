"""Teste faza 6: AutoScout24, BestAuto ritm, AutoUncle 404, cross-platform
strict, scăderi suspecte. Fără rețea (fixture + fetcher fals + DB temporar).
"""

import json
import os
import sqlite3

import pytest

from census import PLATFORMS, PlatformSpec, run_census_platform
from cross_platform_matcher import brand_model_key, find_cross_platform_duplicates
from market_reporter import md_link, price_drop_is_suspect, safe_url
from scraper_autoscout24 import normalize_autoscout_price, parse_autoscout_card

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "autoscout24_next_data.html")


# --- 1. AutoScout24 ---------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("€ 14,410", 14410),      # format englezesc actual (bugul din recensământ)
    ("12.990,-", 12990),      # format german istoric
    ("€ 1.234,56", 1234.56),
    ("€ 1,234.56", 1234.56),
    (14410, 14410),
    ("", None),
])
def test_autoscout_price_locales(text, expected):
    assert normalize_autoscout_price(text) == expected


def test_autoscout_extract_from_next_data_fixture():
    html = open(FIXTURE, encoding="utf-8").read()
    records = PLATFORMS["autoscout24_de"].extract(html)
    assert len(records) == 2
    first = records[0]
    assert first["price"] == 14410
    assert first["year"] == 2024
    assert first["mileage_km"] == 18331
    assert first["fuel_type"] == "Electric"
    assert first["url"].startswith("https://www.autoscout24.com/offers/")
    assert first["country"] == "DE"
    assert records[1]["fuel_type"] == "Benzina"
    assert records[1]["engine_size"] == pytest.approx(1.2)


def test_autoscout_card_fallback_fixture():
    from bs4 import BeautifulSoup

    html = open(FIXTURE, encoding="utf-8").read()
    card = BeautifulSoup(html, "html.parser").select_one("article")
    parsed = parse_autoscout_card(card, default_country="DE")
    assert parsed["price"] == 14410
    assert parsed["mileage_km"] == 18331
    assert parsed["year"] == 2024
    assert parsed["car_id"] == "d9c984dc-a2d2-4f88-91ee-9ce19b8e9272"


def test_autoscout_labels_and_http_mode():
    assert PLATFORMS["autoscout24_de"].display_name == "AutoScout24 (Germania)"
    assert PLATFORMS["autoscout24_at"].display_name == "AutoScout24 (Austria)"
    assert PLATFORMS["autoscout24_de"].fetch_mode == "http"


# --- 2. BestAuto: ritm lent + plafon ---------------------------------------
def test_bestauto_polite_pacing():
    spec = PLATFORMS["bestauto"]
    assert spec.delay_override[0] >= 8
    assert spec.max_pages_cap <= 25
    assert spec.wait_selector == "div.article-item"


def _fake_spec(**kwargs):
    return PlatformSpec(
        source="fake", name="fake",
        url_builder=lambda page, lo, hi: f"fake://x?page={page}",
        extract=lambda html: json.loads(html),
        server_price_filter=False, **kwargs,
    )


def _record(car_id, price=5000):
    return {"car_id": str(car_id), "title": f"Masina {car_id}", "price": price,
            "currency": "EUR", "url": f"https://example.test/{car_id}"}


def test_spec_max_pages_cap_applies():
    pages = {p: [_record(p)] for p in range(1, 10)}
    stats = run_census_platform(
        _fake_spec(max_pages_cap=2), max_pages=120, checkpoint={},
        fetcher=lambda url: (200, json.dumps(pages[int(url.split("page=")[1])])),
        concurrency=1, delay=(0, 0), save=False, sleep_fn=lambda _s: None,
    )
    assert stats["pages_done"] == 2
    assert stats["next_page"] == 3
    assert not stats["exhausted"]


# --- 3. AutoUncle: 404 după pagini reușite = complet ------------------------
def test_404_after_successful_pages_is_exhausted():
    def fetcher(url):
        page = int(url.split("page=")[1])
        if page <= 2:
            return 200, json.dumps([_record(page)])
        return 404, "not found"

    checkpoint = {}
    stats = run_census_platform(
        _fake_spec(), max_pages=120, checkpoint=checkpoint, fetcher=fetcher,
        concurrency=1, delay=(0, 0), save=False, sleep_fn=lambda _s: None,
    )
    assert stats["error"] is None
    assert stats["exhausted"] is True
    assert stats["next_page"] == 1
    assert stats["pages_done"] == 2
    assert checkpoint["fake"]["exhausted"] is True


def test_404_on_first_page_is_error():
    stats = run_census_platform(
        _fake_spec(), max_pages=5, checkpoint={},
        fetcher=lambda url: (404, "nope"),
        concurrency=1, delay=(0, 0), save=False, sleep_fn=lambda _s: None,
    )
    assert stats["error"] == "http_404"
    assert stats["exhausted"] is False


# --- 4. Cross-platform strict ------------------------------------------------
@pytest.mark.parametrize("title,key", [
    ("Volvo XC 60 D4 VEA Start-Stop Summum", ("volvo", "xc60")),
    ("Volvo XC 90 D5", ("volvo", "xc90")),
    ("BMW Seria 2 216d GT Luxury Line", ("bmw", "seria2")),
    ("BMW Seria 4 430d xDrive", ("bmw", "seria4")),
    ("Audi A6 Avant 3.0 TDI", ("audi", "a6")),
    ("Skoda Octavia 1.6 TDI", ("skoda", "octavia")),
    ("VW Golf 7 R-Line", ("volkswagen", "golf7")),
])
def test_brand_model_key(title, key):
    assert brand_model_key(title) == key


def _make_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE listings (car_id TEXT PRIMARY KEY, source TEXT, url TEXT,"
        " title TEXT, seller TEXT, location TEXT, price_eur REAL,"
        " original_price REAL, currency TEXT, fuel_type TEXT, description TEXT,"
        " mileage_km INTEGER, year INTEGER, seller_type TEXT, first_seen TEXT,"
        " last_seen TEXT, is_active INTEGER DEFAULT 1, initial_price_eur REAL,"
        " price_drop_count INTEGER DEFAULT 0)"
    )
    conn.executemany(
        "INSERT INTO listings (car_id, source, url, title, location, price_eur,"
        " fuel_type, mileage_km, year, is_active) VALUES (?,?,?,?,?,?,?,?,?,1)",
        rows,
    )
    conn.commit()
    conn.close()
    return str(path)


def test_cross_platform_false_pairs_from_report_do_not_match(tmp_path):
    # Perechile false din raportul 28.12.2026: același an/km, modele diferite.
    db = _make_db(tmp_path / "cars.db", [
        ("1", "autovit", "https://a.test/1", "Volvo XC 60 D4 VEA Start-Stop Summum",
         "Bucuresti", 11800, "Diesel", 180000, 2018),
        ("2", "otomoto", "https://a.test/2", "Volvo XC 90 D4",
         "Varsovia", 20308, "Diesel", 180000, 2018),
        ("3", "otomoto", "https://a.test/3", "BMW Seria 2 216d GT Luxury Line",
         "Varsovia", 7686, "Diesel", 150000, 2017),
        ("4", "autovit", "https://a.test/4", "BMW Seria 4 430d xDrive AT",
         "Bucuresti", 15490, "Diesel", 150000, 2017),
    ])
    assert find_cross_platform_duplicates(db_path=db).empty


def test_cross_platform_true_pair_matches_with_confidence(tmp_path):
    db = _make_db(tmp_path / "cars.db", [
        ("1", "olx", "https://a.test/1", "Skoda Octavia 1.6 TDI GreenLine",
         "Bucuresti", 5490, "Diesel", 210000, 2016),
        ("2", "plusauto", "https://a.test/2", "Skoda Octavia 1.6 TDI",
         "Bucuresti", 6990, "Diesel", 211000, 2016),
        # Același model, dar km foarte diferiți: nu e aceeași mașină.
        ("3", "autovit", "https://a.test/3", "Skoda Octavia 1.6 TDI",
         "Cluj", 9900, "Diesel", 90000, 2016),
    ])
    matches = find_cross_platform_duplicates(db_path=db)
    assert len(matches) == 1
    row = matches.iloc[0]
    assert row["cheapest_price_eur"] == 5490
    assert row["expensive_price_eur"] == 6990
    assert row["confidence"] == "ridicată"


# --- 5. Scăderi suspecte + linkuri sigure ------------------------------------
def test_price_drop_suspect_rules():
    assert price_drop_is_suspect({"drop_pct": 73.2, "new_price": 2550}) is True
    assert price_drop_is_suspect({"drop_pct": 20.0, "new_price": 800}) is True
    assert price_drop_is_suspect({"drop_pct": 24.2, "new_price": 24990}) is False


@pytest.mark.parametrize("url", [None, "", "nan", float("nan"), "None"])
def test_safe_url_rejects_nan(url):
    assert safe_url(url) == ""
    assert md_link("Titlu", url) == "Titlu"


def test_md_link_real_url():
    assert md_link("Titlu", "https://olx.ro/x") == "[Titlu](https://olx.ro/x)"
