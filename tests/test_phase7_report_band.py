"""Teste faza 7: raportul zilnic filtrat pe banda de colectare + auditul
raportului din 29.12.2026 (scăderi/cross-platform peste bandă, perechi
false de caroserie, duplicate, Volvo „Xc", trunchieri fără „…").

Fără rețea: DB-uri temporare cu exemplele concrete din raport.
"""

import datetime
import sqlite3

from collection_config import band_bounds
from cross_platform_matcher import distinguishing_tokens, find_cross_platform_duplicates
from db_helper import (
    get_db_stats,
    get_new_listings_today,
    get_price_drops,
    init_db,
    record_market_snapshot,
)
from liquidity_tracker import compute_and_update_liquidity, get_top_liquid_models
from main import parse_car_title
from market_reporter import band_label, truncate


def _listing(db, car_id, source="olx", title="Skoda Octavia 1.6 TDI",
             price=8000, year=2016, km=180000, fuel="Diesel", active=1,
             first_seen=None, last_seen=None, country="RO", url=None,
             price_drop_count=0):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO listings (car_id, source, url, title, location,"
        " price_eur, fuel_type, mileage_km, year, first_seen, last_seen,"
        " is_active, country, price_drop_count)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (car_id, source, url or f"https://example.test/{car_id}", title,
         "Bucuresti", price, fuel, km, year, first_seen or now,
         last_seen or now, active, country, price_drop_count),
    )
    conn.commit()
    conn.close()


def _history(db, car_id, price, when):
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO price_history (car_id, price_eur, recorded_at)"
        " VALUES (?,?,?)",
        (car_id, price, when),
    )
    conn.commit()
    conn.close()


def _make_db(tmp_path):
    db = str(tmp_path / "cars.db")
    init_db(db)
    return db


# --- Banda: sursa unică de adevăr -------------------------------------------
def test_band_bounds_and_label_from_config():
    lo, hi = band_bounds()
    assert (lo, hi) == (1000.0, 15000.0)
    assert band_label() == "1.000–15.000 €"


# --- Secțiunea 3: scăderi ----------------------------------------------------
def test_price_drops_above_band_from_report_disappear(tmp_path):
    # Exemplele exacte din raportul 29.12.2026, toate peste bandă.
    db = _make_db(tmp_path)
    now = datetime.datetime.now()
    recent = (now - datetime.timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    older = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    for car_id, title, old, new in [
        ("cx60", "Mazda CX-60", 32990, 24990),
        ("m2", "BMW M2 Standard", 87444, 81426),
        ("q7", "Audi Q7 3.0 TDI Quattro Tiptronic", 24991, 19990),
    ]:
        _listing(db, car_id, source="autovit", title=title, price=new)
        _history(db, car_id, old, older)
        _history(db, car_id, new, recent)
    assert get_price_drops(days=3, min_drop_eur=200, db_path=db).empty


def test_price_drop_into_band_stays_visible(tmp_path):
    db = _make_db(tmp_path)
    now = datetime.datetime.now()
    _listing(db, "a", title="Skoda Octavia 1.6 TDI", price=14000)
    _history(db, "a", 16000, (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"))
    _history(db, "a", 14000, now.strftime("%Y-%m-%d %H:%M:%S"))
    drops = get_price_drops(days=3, min_drop_eur=200, db_path=db)
    assert len(drops) == 1
    assert drops.iloc[0]["new_price"] == 14000


def test_price_drops_duplicate_listing_shown_once(tmp_path):
    # Golf 6 OLX apărea de două ori în raport (aceeași mașină, prețuri
    # vechi diferite 10.200 / 9.000, același preț nou 4.100).
    db = _make_db(tmp_path)
    now = datetime.datetime.now()
    older = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    recent = now.strftime("%Y-%m-%d %H:%M:%S")
    for car_id, old in [("g1", 10200), ("g2", 9000)]:
        _listing(db, car_id, source="olx",
                 title="Volkswagen Golf VW Golf 6 1.4TSI Navig", price=4100)
        _history(db, car_id, old, older)
        _history(db, car_id, 4100, recent)
    drops = get_price_drops(days=3, min_drop_eur=200, db_path=db)
    assert len(drops) == 1
    assert drops.iloc[0]["old_price"] == 10200  # scăderea cea mai mare


# --- Secțiunea 5: cross-platform ---------------------------------------------
def test_cross_platform_above_band_from_report_disappears(tmp_path):
    db = _make_db(tmp_path)
    _listing(db, "c1", source="otomoto", title="Porsche Cayenne",
             price=117532, year=2023, km=50000, fuel="Benzina")
    _listing(db, "c2", source="willhaben",
             title="Porsche Cayenne Turbo E-Hybrid Absolute Vollausstattung",
             price=165990, year=2023, km=50000, fuel="Benzina")
    assert find_cross_platform_duplicates(db_path=db).empty


def test_cross_platform_body_mismatch_rejected_in_band(tmp_path):
    # Aceeași pereche falsă ca în raport (A5 Limousine vs A5 Cabrio),
    # dar la prețuri în bandă, ca gardul de caroserie să fie cel testat.
    db = _make_db(tmp_path)
    _listing(db, "a1", source="otomoto",
             title="Audi A5 Limousine TFSI S tronic",
             price=12000, year=2019, km=120000, fuel="Benzina")
    _listing(db, "a2", source="willhaben",
             title="Audi A5 Cabrio 40 TFSI Quattro S line S tronic",
             price=14900, year=2019, km=121000, fuel="Benzina")
    assert find_cross_platform_duplicates(db_path=db).empty
    assert distinguishing_tokens("Audi A5 Cabrio") == {"cabrio"}


def test_cross_platform_powertrain_mismatch_rejected_in_band(tmp_path):
    db = _make_db(tmp_path)
    _listing(db, "p1", source="otomoto", title="Porsche Cayenne",
             price=11000, year=2016, km=180000, fuel="Benzina")
    _listing(db, "p2", source="willhaben",
             title="Porsche Cayenne Coupe Turbo S E-Hybrid Carbon",
             price=14500, year=2016, km=181000, fuel="Benzina")
    assert find_cross_platform_duplicates(db_path=db).empty


# --- Secțiunile 1/2/8: statistici, anunțuri noi, evoluție --------------------
def test_db_stats_in_band_counts(tmp_path):
    db = _make_db(tmp_path)
    _listing(db, "in", price=9000, price_drop_count=1)
    _listing(db, "out", price=24990, price_drop_count=2)
    _listing(db, "under", price=800)
    stats = get_db_stats(db)
    assert stats["active_listings"] == 3
    assert stats["active_in_band_listings"] == 1
    assert stats["cars_with_price_drops_in_band"] == 1


def test_new_listings_today_only_in_band(tmp_path):
    db = _make_db(tmp_path)
    _listing(db, "in", price=9000)
    _listing(db, "out", price=60000)
    df = get_new_listings_today(db_path=db)
    assert list(df["car_id"]) == ["in"]


def test_market_snapshot_aggregates_only_in_band(tmp_path):
    db = _make_db(tmp_path)
    today = datetime.date.today().isoformat()
    _listing(db, "in1", price=6000, first_seen=f"{today} 10:00:00")
    _listing(db, "in2", price=10000, first_seen=f"{today} 10:00:00")
    _listing(db, "out", price=165990, first_seen=f"{today} 10:00:00")
    rows = record_market_snapshot(db_path=db, snapshot_date=today)
    all_row = rows[0]
    assert all_row["source"] == "ALL"
    assert all_row["active_listings"] == 2
    assert all_row["median_price_eur"] == 8000
    assert all_row["new_listings_today"] == 2


# --- Secțiunea 4: lichiditate --------------------------------------------------
def test_liquidity_only_in_band_and_stale_segments_removed(tmp_path):
    db = _make_db(tmp_path)
    base = datetime.datetime.now() - datetime.timedelta(days=30)
    # Segment peste bandă (BMW X5 din raport): 12 inactive, 9 zile.
    for i in range(12):
        _listing(
            db, f"x5_{i}", title="BMW X5 xDrive30d", price=32000, year=2016,
            active=0,
            first_seen=base.strftime("%Y-%m-%d %H:%M:%S"),
            last_seen=(base + datetime.timedelta(days=9)).strftime("%Y-%m-%d %H:%M:%S"),
        )
    # Segment în bandă: Skoda Octavia, 12 inactive, 9 zile.
    for i in range(12):
        _listing(
            db, f"oct_{i}", title="Skoda Octavia 1.6 TDI", price=8000,
            year=2016, active=0,
            first_seen=base.strftime("%Y-%m-%d %H:%M:%S"),
            last_seen=(base + datetime.timedelta(days=9)).strftime("%Y-%m-%d %H:%M:%S"),
        )
    compute_and_update_liquidity(db)
    top = get_top_liquid_models(limit=5, db_path=db)
    assert list(top["brand"]) == ["Škoda"]

    # Recalcul fără segmentul Skoda: rândul vechi trebuie să dispară.
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM listings WHERE car_id LIKE 'oct_%'")
    conn.commit()
    conn.close()
    compute_and_update_liquidity(db)
    assert get_top_liquid_models(limit=5, db_path=db).empty


def test_volvo_models_not_merged_as_xc():
    assert parse_car_title("Volvo XC 60 D4 2019")[1] == "XC60"
    assert parse_car_title("Volvo XC 90 D5 2018")[1] == "XC90"
    assert parse_car_title("Volvo XC40 T3 2020")[1] == "XC40"


# --- Secțiunea 6: import -------------------------------------------------------
def test_import_candidates_only_in_band(tmp_path):
    from cross_border_arbitrage import find_top_import_arbitrage_deals

    db = _make_db(tmp_path)
    # Candidat extern peste bandă: nu trebuie evaluat deloc.
    _listing(db, "de_out", source="autoscout24", title="BMW X5 xDrive30d",
             price=45000, year=2020, km=90000, country="DE")
    df = find_top_import_arbitrage_deals(db_path=db, min_profit_eur=1,
                                         min_roi_pct=1, limit=5)
    assert df.empty


# --- Raport cap-coadă ----------------------------------------------------------
def test_generated_report_has_no_above_band_listings(tmp_path):
    from market_reporter import generate_daily_market_report

    db = _make_db(tmp_path)
    now = datetime.datetime.now()
    older = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    recent = now.strftime("%Y-%m-%d %H:%M:%S")
    _listing(db, "cx60", source="autovit", title="Mazda CX-60", price=24990)
    _history(db, "cx60", 32990, older)
    _history(db, "cx60", 24990, recent)
    _listing(db, "c1", source="otomoto", title="Porsche Cayenne",
             price=117532, year=2023, km=50000, fuel="Benzina")
    _listing(db, "c2", source="willhaben", title="Porsche Cayenne Turbo",
             price=165990, year=2023, km=50000, fuel="Benzina")
    _listing(db, "in", title="Skoda Octavia 1.6 TDI", price=8000)
    _history(db, "in", 9000, older)
    _history(db, "in", 8000, recent)

    out = tmp_path / "results"
    path = generate_daily_market_report(
        db_path=db, output_dir=str(out), send_discord=False,
        send_telegram=False, scraper_health=[], market_history=[],
        census_records=[],
    )
    text = open(path, encoding="utf-8").read()
    assert "24,990" not in text and "117,532" not in text
    assert "165,990" not in text
    assert "Skoda Octavia" in text
    assert "bandă 1.000–15.000 €" in text


# --- Trunchieri vizibile -------------------------------------------------------
def test_truncate_adds_ellipsis():
    assert truncate("Mercedes-Benz Klasa B 200 (CDI) Automat", 30) == \
        "Mercedes-Benz Klasa B 200 (CD…"
    assert truncate("Scurt", 30) == "Scurt"
