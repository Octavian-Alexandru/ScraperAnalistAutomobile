"""Teste faza 5: collection_config + motorul de recensământ (census).

Fără rețea: fetcher fals care servește pagini JSON, DB în tmp_path.
"""

import importlib
import json
import sqlite3
from urllib.parse import parse_qs, urlparse

import pytest

import census
import collection_config
from census import PlatformSpec, load_checkpoint, run_census, run_census_platform, save_checkpoint
from collection_config import filter_records_band, in_price_band


# ---------------------------------------------------------------------------
# Ajutoare
# ---------------------------------------------------------------------------
def make_spec(name="fake", source="fake"):
    return PlatformSpec(
        source=source,
        name=name,
        url_builder=lambda page, lo, hi: f"fake://list?page={page}",
        extract=lambda html: json.loads(html),
        server_price_filter=False,
        note="test",
    )


def record(car_id, price=5000, currency="EUR"):
    return {
        "car_id": str(car_id),
        "title": f"Masina {car_id}",
        "price": price,
        "currency": currency,
        "url": f"https://example.test/ad/{car_id}",
        "location": "Bucuresti",
        "seller": "Vanzator",
        "seller_type": "Particular",
        "fuel_type": "Diesel",
        "mileage_km": 150000,
        "year": 2018,
    }


class FakeFetcher:
    """Servește pagini după numărul din URL; înregistrează apelurile.

    ``pages``: dict page -> list[record] | (status, html) | callable(attempt)
    Paginile lipsă răspund cu listă goală (capăt de listă).
    """

    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.attempts = {}

    def __call__(self, url):
        page = int(parse_qs(urlparse(url).query)["page"][0])
        self.calls.append(page)
        self.attempts[page] = self.attempts.get(page, 0) + 1
        value = self.pages.get(page, [])
        if callable(value):
            return value(self.attempts[page])
        if isinstance(value, tuple):
            return value
        return 200, json.dumps(value)


def run_fake(pages, checkpoint=None, **kwargs):
    kwargs.setdefault("concurrency", 1)
    kwargs.setdefault("delay", (0, 0))
    kwargs.setdefault("save", False)
    kwargs.setdefault("sleep_fn", lambda _s: None)
    fetcher = FakeFetcher(pages)
    stats = run_census_platform(
        make_spec(), checkpoint=checkpoint if checkpoint is not None else {},
        fetcher=fetcher, **kwargs,
    )
    return stats, fetcher


# ---------------------------------------------------------------------------
# collection_config: bandă de preț
# ---------------------------------------------------------------------------
def test_in_price_band_boundaries():
    assert in_price_band(1000)
    assert in_price_band(15000)
    assert in_price_band(5000)
    assert not in_price_band(999.99)
    assert not in_price_band(15000.01)
    assert not in_price_band(None)
    assert not in_price_band(0)
    assert not in_price_band("abc")
    assert in_price_band(500, lo=100, hi=1000)
    assert not in_price_band(500, lo=1000, hi=2000)


def test_filter_records_band_eur_ron_and_invalid(monkeypatch):
    # Conversie deterministă, fără rețea: cursurile de rezervă (EUR=5.09 RON).
    import currency_helper

    monkeypatch.setattr(currency_helper, "fetch_live_bnr_rate", lambda c="EUR": None)
    monkeypatch.setattr(currency_helper, "get_cached_rate", lambda c: None)

    records = [
        record(1, price=5000, currency="EUR"),          # în bandă
        record(2, price=25450, currency="RON"),         # 25450/5.09 = 5000 EUR
        record(3, price=20000, currency="EUR"),         # peste bandă
        record(4, price=500, currency="EUR"),           # sub bandă
        record(5, price=None, currency="EUR"),          # fără preț valid
        record(6, price=0, currency="EUR"),             # preț invalid
        record(7, price="nu-i numar", currency="EUR"),  # preț invalid
        {"car_id": "8"},                                # fără câmpuri de preț
    ]
    kept, out = filter_records_band(records, 1000, 15000)
    assert [r["car_id"] for r in kept] == ["1", "2"]
    assert out == 6


def test_collection_config_env_overrides(monkeypatch):
    monkeypatch.setenv("PRICE_MIN_EUR", "2000")
    monkeypatch.setenv("PRICE_MAX_EUR", "9000")
    monkeypatch.setenv("CENSUS_MAX_PAGES_PER_RUN", "7")
    monkeypatch.setenv("CENSUS_PAGE_CONCURRENCY", "99")  # limitat la 3
    monkeypatch.setenv("CENSUS_PAGE_DELAY_MIN", "0.5")
    monkeypatch.setenv("CENSUS_PAGE_DELAY_MAX", "1.5")
    monkeypatch.setenv("CENSUS_CHECKPOINT_PATH", "x/cp.json")
    monkeypatch.setenv("CENSUS_SNAPSHOT_DIR", "x/snaps")
    try:
        cfg = importlib.reload(collection_config)
        assert cfg.PRICE_MIN_EUR == 2000.0
        assert cfg.PRICE_MAX_EUR == 9000.0
        assert cfg.CENSUS_MAX_PAGES_PER_RUN == 7
        assert cfg.CENSUS_PAGE_CONCURRENCY == 3
        assert cfg.CENSUS_PAGE_DELAY_MIN == 0.5
        assert cfg.CENSUS_PAGE_DELAY_MAX == 1.5
        assert cfg.CHECKPOINT_PATH == "x/cp.json"
        assert cfg.SNAPSHOT_DIR == "x/snaps"
    finally:
        monkeypatch.delenv("PRICE_MIN_EUR")
        monkeypatch.delenv("PRICE_MAX_EUR")
        monkeypatch.delenv("CENSUS_MAX_PAGES_PER_RUN")
        monkeypatch.delenv("CENSUS_PAGE_CONCURRENCY")
        monkeypatch.delenv("CENSUS_PAGE_DELAY_MIN")
        monkeypatch.delenv("CENSUS_PAGE_DELAY_MAX")
        monkeypatch.delenv("CENSUS_CHECKPOINT_PATH")
        monkeypatch.delenv("CENSUS_SNAPSHOT_DIR")
        importlib.reload(collection_config)


def test_collection_config_defaults():
    assert collection_config.PRICE_MIN_EUR == 1000.0
    assert collection_config.PRICE_MAX_EUR == 15000.0
    assert collection_config.CENSUS_MAX_PAGES_PER_RUN == 120
    assert collection_config.CENSUS_PAGE_CONCURRENCY == 3
    assert collection_config.CENSUS_PAGE_DELAY_MIN == 1.0
    assert collection_config.CENSUS_PAGE_DELAY_MAX == 2.5
    assert collection_config.CHECKPOINT_PATH == "results/census_checkpoint.json"
    assert collection_config.SNAPSHOT_DIR == "results/snapshots"


# ---------------------------------------------------------------------------
# Checkpoint
# ---------------------------------------------------------------------------
def test_checkpoint_load_save_roundtrip(tmp_path):
    path = str(tmp_path / "sub" / "cp.json")
    assert load_checkpoint(path) == {}  # lipsă -> start nou
    data = {"olx": {"next_page": 5, "exhausted": False}}
    save_checkpoint(path, data)
    assert load_checkpoint(path) == data
    # Scriere atomică: nu rămâne fișier temporar.
    assert [p.name for p in (tmp_path / "sub").iterdir()] == ["cp.json"]


def test_checkpoint_corrupt_is_empty(tmp_path):
    path = tmp_path / "cp.json"
    path.write_text("{nu e json", encoding="utf-8")
    assert load_checkpoint(str(path)) == {}
    path.write_text("[1, 2]", encoding="utf-8")
    assert load_checkpoint(str(path)) == {}


# ---------------------------------------------------------------------------
# Motorul de recensământ
# ---------------------------------------------------------------------------
def test_census_paginates_until_empty_page():
    checkpoint = {}
    stats, fetcher = run_fake(
        {1: [record(1), record(2)], 2: [record(3)], 3: []}, checkpoint=checkpoint
    )
    assert fetcher.calls == [1, 2, 3]
    assert stats["start_page"] == 1
    assert stats["pages_done"] == 3  # inclusiv pagina goală de capăt
    assert stats["exhausted"] is True
    assert stats["next_page"] == 1
    assert stats["listings_in_band"] == 3
    assert stats["out_of_band"] == 0
    assert stats["new_ids"] == 3
    assert stats["error"] is None
    entry = checkpoint["fake"]
    assert entry["next_page"] == 1
    assert entry["exhausted"] is True
    assert entry["last_run_pages"] == 3
    assert entry["last_run_listings"] == 3
    assert entry["updated_at"]


def test_census_cap_and_resume_from_checkpoint():
    pages = {p: [record(p)] for p in range(1, 5)}
    pages[5] = []
    checkpoint = {}

    stats, _ = run_fake(pages, checkpoint=checkpoint, max_pages=2)
    assert stats["pages_done"] == 2
    assert stats["exhausted"] is False
    assert stats["next_page"] == 3
    assert checkpoint["fake"]["next_page"] == 3

    stats, fetcher = run_fake(pages, checkpoint=checkpoint, max_pages=10)
    assert stats["start_page"] == 3
    assert fetcher.calls == [3, 4, 5]
    assert stats["exhausted"] is True
    assert stats["next_page"] == 1
    assert stats["listings_in_band"] == 2


def test_census_exhausted_checkpoint_restarts_from_page_one():
    checkpoint = {"fake": {"next_page": 9, "exhausted": True}}
    stats, fetcher = run_fake({1: [record(1)], 2: []}, checkpoint=checkpoint)
    assert stats["start_page"] == 1
    assert fetcher.calls == [1, 2]


def test_census_403_stops_cleanly_and_keeps_checkpoint():
    checkpoint = {}
    pages = {1: [record(1)], 2: (403, "blocked"), 3: [record(3)]}
    stats, fetcher = run_fake(pages, checkpoint=checkpoint)
    assert fetcher.calls == [1, 2]
    assert stats["error"] == "http_403"
    assert stats["pages_done"] == 1
    assert stats["exhausted"] is False
    assert stats["next_page"] == 2
    assert stats["listings_in_band"] == 1
    assert checkpoint["fake"]["next_page"] == 2

    # Reluarea după deblocare pornește de la pagina oprită.
    stats, fetcher = run_fake(
        {2: [record(2)], 3: []}, checkpoint=checkpoint
    )
    assert stats["start_page"] == 2
    assert stats["exhausted"] is True


def test_census_429_stops_cleanly():
    stats, _ = run_fake({1: (429, "slow down")})
    assert stats["error"] == "http_429"
    assert stats["next_page"] == 1
    assert stats["pages_done"] == 0


def test_census_retries_once_on_5xx_then_succeeds():
    sleeps = []
    pages = {
        1: lambda attempt: (500, "err") if attempt == 1 else (200, json.dumps([record(1)])),
        2: [],
    }
    stats, fetcher = run_fake(pages, sleep_fn=sleeps.append)
    assert fetcher.attempts[1] == 2
    assert sleeps  # backoff înainte de reîncercare
    assert stats["error"] is None
    assert stats["exhausted"] is True
    assert stats["listings_in_band"] == 1


def test_census_persistent_5xx_stops_with_error():
    stats, fetcher = run_fake({1: (503, "down")})
    assert fetcher.attempts[1] == 2  # o singură reîncercare
    assert stats["error"] == "http_503"
    assert stats["next_page"] == 1
    assert stats["exhausted"] is False


def test_census_duplicate_page_stops():
    pages = {1: [record(1), record(2)], 2: [record(2), record(1)], 3: [record(3)]}
    stats, fetcher = run_fake(pages)
    assert fetcher.calls == [1, 2]
    assert stats["exhausted"] is True
    assert stats["next_page"] == 1
    assert stats["listings_in_band"] == 2  # duplicatele nu se numără de două ori
    assert stats["new_ids"] == 2


def test_census_out_of_band_counted_and_not_saved(tmp_path):
    db_path = str(tmp_path / "cars.db")
    pages = {
        1: [
            record(1, price=5000),
            record(2, price=20000),   # peste bandă
            record(3, price=None),    # fără preț valid
        ],
        2: [],
    }
    stats, _ = run_fake(pages, save=True, db_path=db_path)
    assert stats["listings_in_band"] == 1
    assert stats["out_of_band"] == 2

    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT car_id, source FROM listings").fetchall()
    conn.close()
    assert rows == [("fake_1", "fake")]


def test_census_save_false_touches_no_db(tmp_path):
    db_path = tmp_path / "cars.db"
    stats, _ = run_fake({1: [record(1)], 2: []}, save=False, db_path=str(db_path))
    assert stats["listings_in_band"] == 1
    assert not db_path.exists()


def test_census_concurrency_batches_respect_cap():
    pages = {p: [record(p)] for p in range(1, 10)}
    stats, fetcher = run_fake(pages, max_pages=4, concurrency=3)
    assert sorted(fetcher.calls) == [1, 2, 3, 4]  # plafonul nu e depășit
    assert stats["pages_done"] == 4
    assert stats["next_page"] == 5
    assert stats["exhausted"] is False
    assert stats["listings_in_band"] == 4


def test_run_census_saves_checkpoint_after_platform(tmp_path, monkeypatch):
    monkeypatch.setitem(census.PLATFORMS, "fake", make_spec())
    checkpoint_path = str(tmp_path / "cp.json")
    fetcher = FakeFetcher({1: [record(1)], 2: []})
    results = run_census(
        sources=["fake"],
        checkpoint_path=checkpoint_path,
        fetcher=fetcher,
        concurrency=1,
        delay=(0, 0),
        save=False,
        sleep_fn=lambda _s: None,
    )
    assert len(results) == 1
    assert results[0]["platform"] == "fake"
    saved = load_checkpoint(checkpoint_path)
    assert saved["fake"]["exhausted"] is True
    assert saved["fake"]["last_run_listings"] == 1


def test_run_census_unknown_source_raises():
    with pytest.raises(ValueError):
        run_census(sources=["nu-exista"], save=False)


# ---------------------------------------------------------------------------
# Platforme reale: URL-uri, filtre server-side, extractoare
# ---------------------------------------------------------------------------
def test_platforms_cover_the_ten_active_sources():
    sources = {spec.source for spec in census.PLATFORMS.values()}
    assert sources == {
        "autouncle", "autovit", "olx", "bestauto", "plusauto", "carzz",
        "lajumate", "autoscout24", "willhaben", "otomoto",
    }
    client_side = {
        spec.name for spec in census.PLATFORMS.values() if not spec.server_price_filter
    }
    assert client_side == {"plusauto", "carzz", "lajumate"}
    # AutoScout24: două treceri (DE/AT), același source pentru DB.
    assert census.PLATFORMS["autoscout24_de"].source == "autoscout24"
    assert census.PLATFORMS["autoscout24_at"].source == "autoscout24"


def _query(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def test_server_side_price_filter_urls():
    lo, hi = 1000, 15000

    q = _query(census.PLATFORMS["autovit"].url_builder(2, lo, hi))
    assert q["search[filter_float_price:from]"] == "1000"
    assert q["search[filter_float_price:to]"] == "15000"
    assert q["page"] == "2"

    q = _query(census.PLATFORMS["olx"].url_builder(1, lo, hi))
    assert q["search[filter_float_price:from]"] == "1000"
    assert q["search[filter_float_price:to]"] == "15000"
    assert q["currency"] == "EUR"

    q = _query(census.PLATFORMS["bestauto"].url_builder(1, lo, hi))
    assert q["minprice"] == "1000"
    assert q["maxprice"] == "15000"

    q = _query(census.PLATFORMS["autouncle"].url_builder(1, lo, hi))
    assert q["s[min_price]"] == "1000"
    assert q["s[max_price]"] == "15000"

    q = _query(census.PLATFORMS["autoscout24_de"].url_builder(3, lo, hi))
    assert q["cy"] == "D"
    assert q["pricefrom"] == "1000"
    assert q["priceto"] == "15000"
    assert q["sort"] == "age"
    assert q["desc"] == "1"
    q = _query(census.PLATFORMS["autoscout24_at"].url_builder(1, lo, hi))
    assert q["cy"] == "A"

    q = _query(census.PLATFORMS["willhaben"].url_builder(1, lo, hi))
    assert q["PRICE_FROM"] == "1000"
    assert q["PRICE_TO"] == "15000"

    # Otomoto: banda EUR convertită în PLN cu marjă ±10% (curs ~4.28).
    q = _query(census.PLATFORMS["otomoto"].url_builder(1, lo, hi))
    pln_from = int(q["search[filter_float_price:from]"])
    pln_to = int(q["search[filter_float_price:to]"])
    assert pln_from < lo * census.EUR_TO_PLN_APPROX
    assert pln_to > hi * census.EUR_TO_PLN_APPROX
    assert q["search[order]"] == "created_at:desc"


def test_extract_bestauto_via_playwright_adapter():
    html = """
    <div class="article-item" data-articleid="123">
      <h2 class="article-title"><a href="/auto/x-123.html">VW Golf</a></h2>
      <span class="new-price">7.500</span>
    </div>
    """
    records = census.PLATFORMS["bestauto"].extract(html)
    assert len(records) == 1
    assert records[0]["car_id"] == "123"
    assert records[0]["price"] == 7500


def test_extract_willhaben_next_data():
    payload = {
        "props": {"pageProps": {"searchResult": {"advertSummaryList": {
            "advertSummary": [{
                "id": 999,
                "attributes": {"attribute": [
                    {"name": "HEADING", "values": ["Skoda Octavia"]},
                    {"name": "PRICE", "values": ["8900"]},
                    {"name": "SEO_URL", "values": ["d/skoda-999"]},
                ]},
            }]
        }}}}
    }
    html = f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'
    records = census.PLATFORMS["willhaben"].extract(html)
    assert len(records) == 1
    assert records[0]["price"] == 8900.0
    assert records[0]["currency"] == "EUR"


def test_extract_otomoto_next_data(monkeypatch):
    # Conversia PLN->EUR din parser, deterministă și fără rețea.
    import currency_helper

    monkeypatch.setattr(currency_helper, "fetch_live_bnr_rate", lambda c="EUR": None)
    monkeypatch.setattr(currency_helper, "get_cached_rate", lambda c: None)
    node = {
        "id": "ABC123",
        "title": "Toyota Corolla",
        "url": "/oferta/toyota-corolla-ABC123",
        "price": {"amount": {"units": 42800, "currencyCode": "PLN"}},
        "parameters": [],
    }
    inner = {"advertSearch": {"edges": [{"node": node}]}}
    payload = {"props": {"pageProps": {"urqlState": {
        "k": {"data": json.dumps(inner)}
    }}}}
    html = f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'
    records = census.PLATFORMS["otomoto"].extract(html)
    assert len(records) == 1
    assert records[0]["currency"] == "EUR"  # parserul convertește PLN->EUR
    assert 9000 < records[0]["price"] < 11000


def test_extract_empty_html_is_empty_list():
    for spec in census.PLATFORMS.values():
        assert spec.extract("<html><body></body></html>") == []


def test_prima_pagina_goala_nu_e_recensamant_complet():
    """HTTP 200 fără carduri pe prima pagină = blocare soft/JS, nu epuizat."""
    from census import PlatformSpec, run_census_platform

    spec = PlatformSpec(
        source="test", name="test",
        url_builder=lambda p, lo, hi: f"https://example.test/?page={p}",
        extract=lambda html: [],
        server_price_filter=True,
    )
    stats = run_census_platform(
        spec, max_pages=5, checkpoint={},
        fetcher=lambda url: (200, "<html></html>"),
        save=False, sleep_fn=lambda s: None, delay=(0, 0),
    )
    assert stats["exhausted"] is False
    assert stats["error"] == "empty_first_page"
    assert stats["next_page"] == 1
