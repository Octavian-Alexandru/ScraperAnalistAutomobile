"""Faza 9: DB-ul comis nu mai împinge push-ul peste limita GitHub.

Regresie #238: pipeline-ul de noapte a reușit (1h30), dar pasul de
commit/push a eșuat — data/cars.db plecase de la 95,4 MB pe master
(99.999.744 bytes, indecșii grei ~33 MB) și recensământul l-a dus
peste 100 MB. Toate datele rulării s-au pierdut cu runner-ul.
"""
import os
import sqlite3

from db_optimizer import HEAVY_INDEXES, compact_database, ensure_db_under_limit


def _make_db(path, rows=3000):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE listings (car_id TEXT PRIMARY KEY, url TEXT, "
        "source TEXT, country TEXT, vin TEXT, is_active INTEGER, "
        "last_seen TEXT, year INTEGER, price_eur REAL, description TEXT)")
    conn.execute(
        "CREATE TABLE price_history (id INTEGER PRIMARY KEY, car_id TEXT, "
        "price_eur REAL, recorded_at TEXT)")
    conn.executemany(
        "INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(f"id{i}", f"https://example.com/listing/{i}-" + "x" * 80,
          "olx", "RO", None, 0, "2026-01-01", 2015, 5000.0, "desc " * 40)
         for i in range(rows)])
    for index, cols in [
        ("idx_listings_url", "url"), ("idx_listings_country", "country"),
        ("idx_listings_source", "source"), ("idx_listings_vin", "vin"),
        ("idx_listings_active", "is_active"),
        ("idx_listings_last_seen", "last_seen"),
        ("idx_listings_year_price", "year, price_eur"),
    ]:
        conn.execute(f"CREATE INDEX {index} ON listings({cols})")
    conn.execute("CREATE INDEX idx_price_history_car ON price_history(car_id)")
    conn.execute(
        "CREATE INDEX idx_price_history_date ON price_history(recorded_at)")
    conn.commit()
    conn.close()


def _indexes(path):
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
    return names


def test_compact_drops_heavy_indexes_and_shrinks(tmp_path):
    db = str(tmp_path / "cars.db")
    _make_db(db)
    before = os.path.getsize(db)
    result = compact_database(db, archive=False)
    indexes = _indexes(db)
    for heavy in HEAVY_INDEXES:
        assert heavy not in indexes
    assert "idx_price_history_car" in indexes
    assert set(result["dropped_indexes"]) == set(HEAVY_INDEXES)
    assert os.path.getsize(db) < before


def test_init_db_does_not_recreate_heavy_indexes(tmp_path, monkeypatch):
    import db_helper
    db = str(tmp_path / "cars.db")
    _make_db(db)
    monkeypatch.setattr(db_helper, "DB_PATH", db)
    db_helper.init_db(db)
    indexes = _indexes(db)
    for heavy in HEAVY_INDEXES:
        assert heavy not in indexes
    assert "idx_price_history_car" in indexes


def test_ensure_db_under_limit_escalates_and_reports(tmp_path):
    db = str(tmp_path / "cars.db")
    _make_db(db)
    # Limită artificial mică: gardul trebuie să escaladeze (compact +
    # arhivare descrieri inactive) și să raporteze onest rezultatul.
    result = ensure_db_under_limit(db, hard_limit_mb=0.01)
    assert result["steps"], "gardul nu a escaladat peste limită"
    assert result["under_limit"] is False  # onest, nu pretinde succes
    for heavy in HEAVY_INDEXES:
        assert heavy not in _indexes(db)


def test_ensure_db_under_limit_noop_when_small(tmp_path):
    db = str(tmp_path / "cars.db")
    _make_db(db, rows=10)
    result = ensure_db_under_limit(db, hard_limit_mb=90)
    assert result["under_limit"] is True
    assert result["steps"] == []
