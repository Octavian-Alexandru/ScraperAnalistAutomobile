"""Teste faza 8 (29.12.2026, run #235): 403 AutoUncle/BestAuto, numărare
AutoScout24 DE/AT, perechi cross-platform la plafonul de -40%.
Fără rețea (fetcher fals + DB temporar).
"""

import json
import sqlite3

from census import PLATFORMS, PlatformSpec, run_census_platform
from cross_platform_matcher import find_cross_platform_duplicates
from market_reporter import format_scraper_health_section
from run_daily_pipeline import attribute_new_listings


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


# --- 1. AutoUncle: blocat pe prima pagină reluată -> checkpoint resetat -----
def test_403_on_resumed_first_page_resets_checkpoint():
    # Run #235: checkpoint AutoUncle la pagina 101 (dincolo de capătul
    # listei; live 404, CI 403). Fără reset, fiecare noapte reia pagina
    # 101 și recensământul rămâne blocat definitiv.
    checkpoint = {"fake": {"next_page": 101, "exhausted": False}}
    stats = run_census_platform(
        _fake_spec(), max_pages=120, checkpoint=checkpoint,
        fetcher=lambda url: (403, "blocked"),
        concurrency=1, delay=(0, 0), save=False, sleep_fn=lambda _s: None,
    )
    assert stats["error"] == "http_403"          # blocarea e raportată onest
    assert stats["pages_done"] == 0
    assert stats["next_page"] == 1               # următoarea rulare: proaspăt
    assert stats["checkpoint_reset"] is True
    assert checkpoint["fake"]["next_page"] == 1


def test_403_mid_census_keeps_checkpoint():
    # Blocare după progres real: pagina rămâne de reluat, nu resetăm.
    checkpoint = {"fake": {"next_page": 50, "exhausted": False}}

    def fetcher(url):
        page = int(url.split("page=")[1])
        if page == 50:
            return 200, json.dumps([_record(50)])
        return 403, "blocked"

    stats = run_census_platform(
        _fake_spec(), max_pages=120, checkpoint=checkpoint, fetcher=fetcher,
        concurrency=1, delay=(0, 0), save=False, sleep_fn=lambda _s: None,
    )
    assert stats["error"] == "http_403"
    assert stats["pages_done"] == 1
    assert stats["next_page"] == 51
    assert not stats.get("checkpoint_reset")


def test_403_on_fresh_first_page_stays_at_page_1():
    stats = run_census_platform(
        _fake_spec(), max_pages=5, checkpoint={},
        fetcher=lambda url: (403, "blocked"),
        concurrency=1, delay=(0, 0), save=False, sleep_fn=lambda _s: None,
    )
    assert stats["error"] == "http_403"
    assert stats["next_page"] == 1
    assert not stats.get("checkpoint_reset")


# --- 2. BestAuto: ritm foarte lent + o reîncercare politicoasă la 403 -------
def test_bestauto_pacing_phase8():
    spec = PLATFORMS["bestauto"]
    # Run #235: 403 după 1 pagină chiar și la 8-15s între pagini.
    assert spec.delay_override[0] >= 30
    assert spec.max_pages_cap <= 10
    assert spec.block_retry_delay >= 60


def test_block_retry_once_then_success():
    calls = {"n": 0}
    sleeps = []

    def fetcher(url):
        calls["n"] += 1
        if calls["n"] == 1:
            return 403, "blocked"
        return 200, json.dumps([_record(1)])

    stats = run_census_platform(
        _fake_spec(block_retry_delay=60.0), max_pages=1, checkpoint={},
        fetcher=fetcher, concurrency=1, delay=(0, 0), save=False,
        sleep_fn=sleeps.append,
    )
    assert stats["error"] is None
    assert stats["pages_done"] == 1
    assert sleeps == [60.0]  # o singură pauză lungă, nu insistare


def test_block_retry_still_blocked_stops_cleanly():
    calls = {"n": 0}
    stats = run_census_platform(
        _fake_spec(block_retry_delay=60.0), max_pages=5, checkpoint={},
        fetcher=lambda url: (calls.__setitem__("n", calls["n"] + 1), (403, "x"))[1],
        concurrency=1, delay=(0, 0), save=False, sleep_fn=lambda _s: None,
    )
    assert stats["error"] == "http_403"
    assert calls["n"] == 2  # inițial + o reîncercare, atât


# --- 3. Numărare: treceri surori cu același source --------------------------
def test_attribute_new_listings_sister_passes_not_doubled():
    # Raportul #235: AutoScout24 DE și AT arătau ambele „Noi 4.243".
    records = [
        {"platform": "AutoScout24 (Germania)", "source": "autoscout24",
         "status": "ok", "listings_new": 2100, "listings_new_attributed": True},
        {"platform": "AutoScout24 (Austria)", "source": "autoscout24",
         "status": "ok", "listings_new": 2143, "listings_new_attributed": True},
        {"platform": "Autovit", "source": "autovit", "status": "ok",
         "listings_new": 0},
        {"platform": "Publi24", "source": "publi24", "status": "disabled",
         "listings_new": 0},
    ]
    attribute_new_listings(
        records, {"autoscout24": 4243, "autovit": 300, "publi24": 50}
    )
    assert records[0]["listings_new"] == 2100
    assert records[1]["listings_new"] == 2143
    assert records[0]["listings_new"] + records[1]["listings_new"] == 4243
    assert records[2]["listings_new"] == 300   # sursă unică: totalul ei
    assert records[3]["listings_new"] == 0     # dezactivat: nu primește noi


def test_census_listings_new_per_pass(tmp_path):
    # Fiecare trecere își numără inserările proprii din save_scraped_data.
    db = str(tmp_path / "cars.db")
    spec_de = PlatformSpec(
        source="autoscout24", name="autoscout24_de",
        url_builder=lambda page, lo, hi: f"fake://de?page={page}",
        extract=lambda html: json.loads(html), server_price_filter=False,
    )
    spec_at = PlatformSpec(
        source="autoscout24", name="autoscout24_at",
        url_builder=lambda page, lo, hi: f"fake://at?page={page}",
        extract=lambda html: json.loads(html), server_price_filter=False,
    )
    pages_de = {1: [_record("de1"), _record("de2")]}
    pages_at = {1: [_record("at1")]}
    stats_de = run_census_platform(
        spec_de, max_pages=1, checkpoint={}, db_path=db,
        fetcher=lambda url: (200, json.dumps(pages_de[1])),
        concurrency=1, delay=(0, 0), sleep_fn=lambda _s: None,
    )
    stats_at = run_census_platform(
        spec_at, max_pages=1, checkpoint={}, db_path=db,
        fetcher=lambda url: (200, json.dumps(pages_at[1])),
        concurrency=1, delay=(0, 0), sleep_fn=lambda _s: None,
    )
    assert stats_de["listings_new"] == 2
    assert stats_at["listings_new"] == 1


def test_partial_status_label_in_report():
    lines = format_scraper_health_section([{
        "platform": "BestAuto", "status": "partial",
        "listings_processed": 24, "listings_new": 3,
        "duration_sec": None, "error": "http_403",
    }])
    text = "\n".join(lines)
    assert "Parțial" in text
    assert "http_403" in text


# --- 4. Cross-platform: perechile generice la -40% din raportul #235 --------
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


def test_cross_platform_generic_cap_pairs_from_report_rejected(tmp_path):
    # Perechi ca în raportul #235: același model, prețuri 9.000 vs 15.000
    # (-40,0%), dar an/km/titlu de mașini diferite.
    db = _make_db(tmp_path / "cars.db", [
        ("1", "autovit", "https://a.test/1", "Audi A6 Limuzina 3.0 TDI quattro S tronic",
         "Bucuresti", 9000, "Diesel", 240000, 2014),
        ("2", "willhaben", "https://a.test/2", "Audi A6 S line S6 Optik",
         "Wien", 15000, "Diesel", 205000, 2015),
        ("3", "willhaben", "https://a.test/3", "VW Tiguan 2.0 TDI",
         "Graz", 9000, "Diesel", 190000, 2012),
        ("4", "autouncle", "https://a.test/4", "VW Tiguan 2.0 TDI 4Motion DSG Highline",
         "Cluj", 15000, "Diesel", 165000, 2013),
        ("5", "autovit", "https://a.test/5", "Skoda Octavia",
         "Iasi", 8999, "Diesel", 220000, 2016),
        ("6", "autoscout24", "https://a.test/6", "Skoda Octavia 2.0 TDI DPF Premium",
         "Berlin", 14990, "Diesel", 185000, 2017),
    ])
    assert find_cross_platform_duplicates(db_path=db).empty


def test_cross_platform_strong_evidence_big_savings_still_matches(tmp_path):
    # Aceeași mașină, dovadă puternică: același an, km aproape identic,
    # cilindree egală, titluri suprapuse — economia mare e credibilă.
    db = _make_db(tmp_path / "cars.db", [
        ("1", "olx", "https://a.test/1", "Skoda Octavia 1.6 TDI GreenLine Ambition",
         "Bucuresti", 8000, "Diesel", 210000, 2016),
        ("2", "plusauto", "https://a.test/2", "Skoda Octavia 1.6 TDI GreenLine Ambition",
         "Bucuresti", 12000, "Diesel", 210500, 2016),
    ])
    matches = find_cross_platform_duplicates(db_path=db)
    assert len(matches) == 1
    assert matches.iloc[0]["savings_pct"] == 33.3
    assert matches.iloc[0]["confidence"] == "ridicată"


def test_cross_platform_picks_identity_closest_not_max_diff(tmp_path):
    # Candidatul generic scump (diferență maximă) nu mai câștigă în fața
    # aceleiași mașini la diferență moderată.
    db = _make_db(tmp_path / "cars.db", [
        ("1", "olx", "https://a.test/1", "Skoda Octavia 1.6 TDI GreenLine",
         "Bucuresti", 8000, "Diesel", 210000, 2016),
        ("2", "plusauto", "https://a.test/2", "Skoda Octavia 1.6 TDI GreenLine",
         "Bucuresti", 9500, "Diesel", 210300, 2016),
        ("3", "autovit", "https://a.test/3", "Skoda Octavia 1.6 TDI Style",
         "Cluj", 13000, "Diesel", 185000, 2017),
    ])
    matches = find_cross_platform_duplicates(db_path=db)
    assert len(matches) == 1
    row = matches.iloc[0]
    assert row["cheapest_price_eur"] == 8000
    assert row["expensive_price_eur"] == 9500
