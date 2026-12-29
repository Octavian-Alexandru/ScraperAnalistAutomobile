# FILE: tests/test_phase5_snapshots.py
"""
Teste faza 5: snapshot-uri + agregate zilnice + secțiuni raport.

1. db_helper: tabela market_daily, record_market_snapshot (upsert, mediană
   doar active >= 500 EUR, noi, scăderi), get_market_daily_history.
2. snapshots: write/load Parquet (doar active), prune (zilnic 90 zile, apoi
   doar luni), export market_daily, compare intrări/ieșiri + mediană.
3. market_reporter: secțiunile 8 (evoluție) și 9 (acoperire recensământ),
   funcții pure + integrare în raport cu date injectate.
"""

import datetime
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from db_helper import (
    get_connection, get_market_daily_history, init_db, record_market_snapshot,
)
from market_reporter import (
    format_census_coverage_section, format_market_evolution_section,
    generate_daily_market_report,
)
from snapshots import (
    SNAPSHOT_COLUMNS, compare_snapshots, export_market_daily, load_snapshot,
    prune_snapshots, write_daily_snapshot,
)

SNAP_DAY = "2026-12-20"


def _insert(db, car_id, source, price, is_active=1, first_seen=f"{SNAP_DAY} 10:00:00",
            title="Volkswagen Golf 2019", year=2019):
    init_db(db)
    with get_connection(db) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO listings
               (car_id, source, url, title, location, price_eur, fuel_type,
                mileage_km, year, first_seen, last_seen, is_active, country)
               VALUES (?, ?, 'https://example.invalid/a', ?, 'Bucuresti', ?,
                       'Diesel', 150000, ?, ?, ?, ?, 'RO')""",
            (car_id, source, title, price, year, first_seen, first_seen, is_active),
        )
        conn.commit()


def _price_history(db, car_id, price, recorded_at):
    init_db(db)
    with get_connection(db) as conn:
        conn.execute(
            "INSERT INTO price_history (car_id, price_eur, recorded_at) VALUES (?, ?, ?)",
            (car_id, price, recorded_at),
        )
        conn.commit()


def _seed_market(db):
    # autovit active în bandă: 1000, 3000, 8000 (mediana 3000, media 4000)
    _insert(db, "autovit_1", "autovit", 1000)
    _insert(db, "autovit_2", "autovit", 3000)
    _insert(db, "autovit_3", "autovit", 8000, first_seen="2026-12-01 10:00:00")
    # sub bandă (faza 7): activ, dar exclus din toate agregatele
    _insert(db, "autovit_4", "autovit", 100)
    # inactiv peste bandă: exclus din toate agregatele (faza 7)
    _insert(db, "autovit_5", "autovit", 99999, is_active=0)
    # olx active: 2000, 6000 (mediana/media 4000)
    _insert(db, "olx_1", "olx", 2000)
    _insert(db, "olx_2", "olx", 6000, first_seen="2026-12-01 10:00:00")
    # sursă fără anunțuri active: nu primește linie proprie
    _insert(db, "publi24_1", "publi24", 5000, is_active=0,
            first_seen="2026-12-01 10:00:00")

    # Scăderi azi: autovit_2 (3500 -> 3000) și olx_2 (7000 -> 6500 -> 6000,
    # două scăderi dar un singur anunț distinct).
    _price_history(db, "autovit_2", 3500, "2026-12-19 10:00:00")
    _price_history(db, "autovit_2", 3000, f"{SNAP_DAY} 10:00:00")
    _price_history(db, "olx_2", 7000, "2026-12-19 10:00:00")
    _price_history(db, "olx_2", 6500, f"{SNAP_DAY} 09:00:00")
    _price_history(db, "olx_2", 6000, f"{SNAP_DAY} 15:00:00")
    # Prima înregistrare azi nu e scădere; creșterea nu e scădere.
    _price_history(db, "autovit_1", 1000, f"{SNAP_DAY} 10:00:00")
    _price_history(db, "olx_1", 1500, "2026-12-19 10:00:00")
    _price_history(db, "olx_1", 2000, f"{SNAP_DAY} 10:00:00")


class TestRecordMarketSnapshot:
    def test_agregate_per_sursa_si_all(self, tmp_path):
        db = str(tmp_path / "cars.db")
        _seed_market(db)
        rows = record_market_snapshot(db_path=db, snapshot_date=SNAP_DAY, mode="day_fast")
        by_source = {r["source"]: r for r in rows}
        assert set(by_source) == {"ALL", "autovit", "olx"}

        all_row = by_source["ALL"]
        assert all_row["snapshot_date"] == SNAP_DAY
        assert all_row["mode"] == "day_fast"
        # Faza 7: agregatele sunt doar pe banda 1.000–15.000 €.
        assert all_row["active_listings"] == 5
        assert all_row["total_listings"] == 6
        # noi azi în bandă: autovit_1, _2 + olx_1 (_4 sub bandă, _5 peste)
        assert all_row["new_listings_today"] == 3
        # mediana ALL pe [1000, 2000, 3000, 6000, 8000]
        assert all_row["median_price_eur"] == 3000
        assert all_row["avg_price_eur"] == 4000
        assert all_row["price_drops_today"] == 2

        autovit = by_source["autovit"]
        assert autovit["active_listings"] == 3
        assert autovit["total_listings"] == 3
        assert autovit["new_listings_today"] == 2
        assert autovit["median_price_eur"] == 3000
        assert autovit["avg_price_eur"] == 4000
        assert autovit["price_drops_today"] == 1

        olx = by_source["olx"]
        assert olx["active_listings"] == 2
        assert olx["median_price_eur"] == 4000
        assert olx["price_drops_today"] == 1

    def test_upsert_aceeasi_zi_nu_dubleaza(self, tmp_path):
        db = str(tmp_path / "cars.db")
        _seed_market(db)
        record_market_snapshot(db_path=db, snapshot_date=SNAP_DAY, mode="day_fast")
        # Prețul se schimbă și rerulăm în aceeași zi: linia se suprascrie.
        with get_connection(db) as conn:
            conn.execute("UPDATE listings SET price_eur = 10000 WHERE car_id = 'olx_2'")
            conn.commit()
        rows = record_market_snapshot(db_path=db, snapshot_date=SNAP_DAY, mode="deep")

        with get_connection(db) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM market_daily WHERE snapshot_date = ?", (SNAP_DAY,)
            ).fetchone()[0]
        assert count == 3
        all_row = next(r for r in rows if r["source"] == "ALL")
        assert all_row["mode"] == "deep"
        # mediana pe [1000, 2000, 3000, 8000, 10000], media 4800
        assert all_row["median_price_eur"] == 3000
        assert all_row["avg_price_eur"] == 4800

    def test_db_gol_doar_all_cu_zerouri(self, tmp_path):
        db = str(tmp_path / "cars.db")
        init_db(db)
        rows = record_market_snapshot(db_path=db, snapshot_date=SNAP_DAY)
        assert len(rows) == 1
        assert rows[0]["source"] == "ALL"
        assert rows[0]["active_listings"] == 0
        assert rows[0]["median_price_eur"] is None
        assert rows[0]["avg_price_eur"] is None


class TestMarketDailyHistory:
    def test_istoric_ordonat_si_filtrat_pe_zile(self, tmp_path):
        db = str(tmp_path / "cars.db")
        init_db(db)
        today = datetime.date.today()
        with get_connection(db) as conn:
            for offset, source in [(0, "olx"), (2, "ALL"), (1, "ALL"), (0, "ALL"), (200, "ALL")]:
                day = (today - datetime.timedelta(days=offset)).isoformat()
                conn.execute(
                    "INSERT INTO market_daily (snapshot_date, source, active_listings) "
                    "VALUES (?, ?, ?)",
                    (day, source, 100 - offset),
                )
            conn.commit()

        history = get_market_daily_history(days=90, db_path=db)
        assert [(r["snapshot_date"], r["source"]) for r in history] == [
            ((today - datetime.timedelta(days=2)).isoformat(), "ALL"),
            ((today - datetime.timedelta(days=1)).isoformat(), "ALL"),
            (today.isoformat(), "ALL"),
            (today.isoformat(), "olx"),
        ]

    def test_eroare_returneaza_lista_goala(self, tmp_path):
        assert get_market_daily_history(db_path=str(tmp_path)) == []
        assert get_market_daily_history(days=0, db_path=str(tmp_path / "x.db")) == []


class TestSnapshots:
    def test_write_load_doar_active_si_suprascriere(self, tmp_path):
        db = str(tmp_path / "cars.db")
        _seed_market(db)
        out_dir = tmp_path / "snapshots"

        path = write_daily_snapshot(db, out_dir=str(out_dir), snapshot_date=SNAP_DAY)
        assert path == str(out_dir / f"{SNAP_DAY}.parquet")
        df = load_snapshot(path)
        assert list(df.columns) == SNAPSHOT_COLUMNS
        assert len(df) == 6  # doar active
        assert "autovit_5" not in set(df["car_id"])

        # Aceeași zi: suprascrie, nu adaugă alt fișier.
        _insert(db, "olx_3", "olx", 4500)
        path2 = write_daily_snapshot(db, out_dir=str(out_dir), snapshot_date=SNAP_DAY)
        assert path2 == path
        assert len(load_snapshot(path)) == 7
        assert [p.name for p in out_dir.iterdir()] == [f"{SNAP_DAY}.parquet"]

    def test_write_db_lipsa_returneaza_none(self, tmp_path):
        assert write_daily_snapshot(str(tmp_path / "nu_exista.db"),
                                    out_dir=str(tmp_path / "s")) is None
        assert export_market_daily(str(tmp_path / "nu_exista.db"),
                                   path=str(tmp_path / "m.parquet")) is None

    def test_export_market_daily(self, tmp_path):
        db = str(tmp_path / "cars.db")
        _seed_market(db)
        record_market_snapshot(db_path=db, snapshot_date=SNAP_DAY, mode="day_fast")
        path = export_market_daily(db, path=str(tmp_path / "results" / "market_daily.parquet"))
        df = pd.read_parquet(path)
        assert set(df["source"]) == {"ALL", "autovit", "olx"}
        assert set(df["snapshot_date"]) == {SNAP_DAY}

    def test_prune_pastreaza_zilnic_90_si_lunea_dupa(self, tmp_path):
        out_dir = tmp_path / "snapshots"
        out_dir.mkdir()
        today = datetime.date(2026, 12, 28)
        monday = today - datetime.timedelta(days=today.weekday())
        old_monday = monday - datetime.timedelta(weeks=20)
        names = {
            "recent": today - datetime.timedelta(days=1),
            "boundary_90": today - datetime.timedelta(days=90),
            "old_monday": old_monday,
            "old_tuesday": old_monday + datetime.timedelta(days=1),
            "old_sunday": old_monday + datetime.timedelta(days=6),
        }
        for day in names.values():
            (out_dir / f"{day.isoformat()}.parquet").write_bytes(b"x")
        # Fișiere care nu trebuie atinse niciodată de prune.
        (out_dir / "note.txt").write_text("nu sterge")
        (out_dir / "2026-13-01.parquet").write_bytes(b"x")  # dată invalidă
        (out_dir / "2020-01-07.parquet").mkdir()  # director, nu fișier

        deleted = prune_snapshots(str(out_dir), keep_daily_days=90, today=today)

        assert deleted == sorted([
            str(out_dir / f"{names['old_tuesday'].isoformat()}.parquet"),
            str(out_dir / f"{names['old_sunday'].isoformat()}.parquet"),
        ])
        for key in ("recent", "boundary_90", "old_monday"):
            assert (out_dir / f"{names[key].isoformat()}.parquet").exists(), key
        assert (out_dir / "note.txt").exists()
        assert (out_dir / "2026-13-01.parquet").exists()
        assert (out_dir / "2020-01-07.parquet").is_dir()

    def test_prune_director_lipsa(self, tmp_path):
        assert prune_snapshots(str(tmp_path / "nu_exista")) == []


class TestCompareSnapshots:
    def test_entries_exits_si_mediana(self):
        current = pd.DataFrame({
            "source": ["olx", "olx", "autovit"],
            "car_id": ["a", "b", "c"],
            "price_eur": [3300, 4400, 5500],
        })
        previous = pd.DataFrame({
            "source": ["olx", "olx", "autovit"],
            "car_id": ["a", "b", "d"],
            "price_eur": [2000, 4000, 6000],
        })
        result = compare_snapshots(current, previous)
        assert result == {
            "active_now": 3,
            "active_then": 3,
            "median_now": 4400,
            "median_then": 4000,
            "median_change_pct": 10.0,
            "entries": 1,
            "exits": 1,
        }

    def test_acelasi_car_id_alta_sursa_e_intrare_si_iesire(self):
        current = pd.DataFrame({"source": ["olx"], "car_id": ["a"], "price_eur": [3000]})
        previous = pd.DataFrame({"source": ["autovit"], "car_id": ["a"], "price_eur": [3000]})
        result = compare_snapshots(current, previous)
        assert result["entries"] == 1
        assert result["exits"] == 1

    def test_snapshot_gol(self):
        empty = pd.DataFrame(columns=SNAPSHOT_COLUMNS)
        current = pd.DataFrame({"source": ["olx"], "car_id": ["a"], "price_eur": [3000]})
        result = compare_snapshots(current, empty)
        assert result["active_then"] == 0
        assert result["median_then"] is None
        assert result["median_change_pct"] is None
        assert result["entries"] == 1
        assert result["exits"] == 0


def _all_row(day, active, median, new=0, drops=0):
    return {
        "snapshot_date": day, "source": "ALL", "active_listings": active,
        "median_price_eur": median, "new_listings_today": new,
        "price_drops_today": drops,
    }


class TestEvolutionSection:
    def test_fara_date_placeholder_onest(self):
        section = "\n".join(format_market_evolution_section([]))
        assert "## 8. 📈 Evoluția Pieței" in section
        assert "Date insuficiente" in section
        assert "0 zile" in section

    def test_o_singura_zi_placeholder(self):
        history = [_all_row("2026-12-28", 1000, 5000),
                   {"snapshot_date": "2026-12-28", "source": "olx",
                    "active_listings": 400, "median_price_eur": 4500}]
        section = "\n".join(format_market_evolution_section(history))
        assert "Date insuficiente" in section
        assert "1 zi" in section

    def test_doua_zile_compara_cu_cea_mai_veche(self):
        history = [
            _all_row("2026-12-25", 1000, 5000),
            _all_row("2026-12-28", 1100, 5500, new=12, drops=3),
        ]
        section = "\n".join(format_market_evolution_section(history))
        assert "Acum 3 zile (cea mai veche disponibilă)" in section
        assert "+100 (+10.0%)" in section
        assert "+10.0%" in section
        assert "12 anunțuri noi, 3 cu scăderi de preț" in section
        # Un singur reper pentru ambele ținte (7/30): o singură linie de comparație.
        assert section.count("cea mai veche disponibilă") == 1

    def test_comparatie_7_si_30_zile(self):
        history = [
            _all_row("2026-11-28", 900, 5000),
            _all_row("2026-12-21", 1000, 5000),
            _all_row("2026-12-28", 1100, 5500),
            # Liniile per sursă nu intră în comparație.
            {"snapshot_date": "2026-12-28", "source": "olx",
             "active_listings": 400, "median_price_eur": 4500},
        ]
        section = "\n".join(format_market_evolution_section(history))
        assert "Acum 7 zile" in section
        assert "Acum 30 zile" in section
        assert "+100 (+10.0%)" in section
        assert "+200 (+22.2%)" in section


class TestCensusCoverageSection:
    def test_fara_records_placeholder(self):
        section = "\n".join(format_census_coverage_section(None))
        assert "## 9. 🗂️ Acoperire Recensământ (filtru 1.000–15.000 €)" in section
        assert "Niciun recensământ" in section

    def test_stari_complet_continua_blocat(self):
        records = [
            {"platform": "OLX", "pages_done": 120, "listings_in_band": 3000,
             "out_of_band": 500, "exhausted": True, "next_page": None, "error": None},
            {"platform": "Autovit", "pages_done": 40, "listings_in_band": 1000,
             "out_of_band": 200, "exhausted": False, "next_page": 41, "error": None},
            {"platform": "Publi24", "pages_done": 3, "listings_in_band": 10,
             "out_of_band": 0, "exhausted": False, "next_page": 4,
             "error": "403 anti-bot"},
        ]
        section = "\n".join(format_census_coverage_section(records))
        assert "| OLX | 120 | 3,000 | 500 | ✅ complet |" in section
        assert "continuă de la pagina 41" in section
        assert "blocat: 403 anti-bot" in section


class TestReportIntegration:
    def test_raport_cu_evolutie_si_acoperire_injectate(self, tmp_path):
        db = str(tmp_path / "cars.db")
        _insert(db, "olx_1", "olx", 5000)
        history = [
            _all_row("2026-12-21", 1000, 5000),
            _all_row("2026-12-28", 1100, 5500, new=12, drops=3),
        ]
        census = [
            {"platform": "OLX", "pages_done": 120, "listings_in_band": 3000,
             "out_of_band": 500, "exhausted": True, "next_page": None, "error": None},
        ]
        path = generate_daily_market_report(
            db_path=db, output_dir=str(tmp_path / "results"),
            send_discord=False, send_telegram=False,
            market_history=history, census_records=census,
        )
        content = open(path, encoding="utf-8").read()
        assert "## 8. 📈 Evoluția Pieței" in content
        assert "Acum 7 zile" in content
        assert "## 9. 🗂️ Acoperire Recensământ (filtru 1.000–15.000 €)" in content
        assert "| OLX | 120 | 3,000 | 500 | ✅ complet |" in content
        # Secțiunile noi sunt înainte de footer, în ordine.
        assert content.index("## 8.") < content.index("## 9.") < content.index("Raport generat")

    def test_raport_fara_injectare_citeste_istoricul_din_db(self, tmp_path):
        db = str(tmp_path / "cars.db")
        _insert(db, "olx_1", "olx", 5000)
        record_market_snapshot(db_path=db)  # azi: o singură zi de istoric
        path = generate_daily_market_report(
            db_path=db, output_dir=str(tmp_path / "results"),
            send_discord=False, send_telegram=False,
        )
        content = open(path, encoding="utf-8").read()
        assert "## 8. 📈 Evoluția Pieței" in content
        assert "Date insuficiente" in content
        assert "## 9. 🗂️ Acoperire Recensământ" in content
