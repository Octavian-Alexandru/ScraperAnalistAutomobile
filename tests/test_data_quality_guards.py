"""
Teste de regresie pentru gardurile de calitate a datelor (analiza run #224):

1. Import: comparabile stricte + plafon sanity ROI (ofertele cu ROI uriaș sunt
   marcate „de verificat manual", nu prezentate ca profit).
2. Inactivare: o trecere nu poate inactiva în masă universul activ.
3. Lichiditate: prag minim de observații; mediana doar pe anunțuri inactive.
4. Sănătate scrapere: persistare + secțiune în raport (inclusiv dezactivate).
5. Alertă eșec + heartbeat raport (banner după pauză >48h).
"""

import datetime
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from db_helper import (
    get_connection,
    get_latest_scraper_health,
    init_db,
    mark_inactive_listings,
    record_pipeline_run,
    get_last_successful_run,
    record_scraper_health,
)


def _insert(db_path, car_id, title, price, year=2019, km=150000, fuel="Diesel",
            source="autovit", country="RO", is_active=1,
            first_seen="2026-12-01 10:00:00", last_seen="2026-12-27 10:00:00",
            url="https://example.invalid/anunt"):
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO listings
               (car_id, source, url, title, price_eur, fuel_type, mileage_km,
                year, first_seen, last_seen, is_active, country)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (car_id, source, url, title, price, fuel, km, year,
             first_seen, last_seen, is_active, country),
        )
        conn.commit()


def _ro_golf_comparables(db_path, n=6, price=14000, fuel="Diesel", km=150000):
    for i in range(n):
        _insert(db_path, f"ro_golf_{i}", "Volkswagen Golf 1.6 TDI", price + i * 100,
                km=km + i * 2000, fuel=fuel)


class TestImportSanity:
    def test_roi_urias_e_marcat_de_verificat_manual(self, tmp_path):
        from cross_border_arbitrage import find_top_import_arbitrage_deals

        db = str(tmp_path / "cars.db")
        _ro_golf_comparables(db)
        # Ofertă externă mult sub piață -> ROI peste plafon -> marcată.
        _insert(db, "pl_golf_ieftin", "Volkswagen Golf 1.6 TDI", 9000,
                km=155000, source="otomoto", country="PL")
        # Ofertă externă credibilă -> ROI sub plafon -> nemarcată, prima în listă.
        _insert(db, "pl_golf_ok", "Volkswagen Golf 1.6 TDI", 10800,
                km=152000, source="otomoto", country="PL")

        df = find_top_import_arbitrage_deals(db_path=db, min_profit_eur=1000, min_roi_pct=10)
        assert not df.empty
        by_id = {r["car_id"]: r for _, r in df.iterrows()}
        assert by_id["pl_golf_ieftin"]["needs_manual_review"]
        assert "sanity" in by_id["pl_golf_ieftin"]["review_reason"]
        assert not by_id["pl_golf_ok"]["needs_manual_review"]
        assert by_id["pl_golf_ok"]["comparable_count"] >= 5
        # Credibila e prima, deși profitul pretins al celeilalte e mai mare.
        assert df.iloc[0]["car_id"] == "pl_golf_ok"

    def test_comparabile_nepotrivite_sunt_respinse(self, tmp_path):
        from cross_border_arbitrage import get_real_market_median_price

        db = str(tmp_path / "cars.db")
        # Aceeași marcă/model/an, dar benzină și rulaj mic: nu sunt comparabile
        # pentru un diesel de 150.000 km.
        _ro_golf_comparables(db, fuel="Benzina", km=50000)
        result = get_real_market_median_price(
            "Volkswagen", "Golf", 2019, country="RO", db_path=db,
            min_samples=5, mileage_km=150000, fuel_type="Diesel",
        )
        assert result is None

    def test_cost_import_polonia_diferentiat(self):
        from import_cost_calculator import calculate_import_costs, get_country_region_key

        assert get_country_region_key("PL") == "PL"
        pl = calculate_import_costs(country_code="PL", car_purchase_price_eur=10000)
        de = calculate_import_costs(country_code="DE", car_purchase_price_eur=10000)
        pl_cost = pl["scenarios"]["platform_transport"]["total_cost_eur"]
        de_cost = de["scenarios"]["platform_transport"]["total_cost_eur"]
        assert pl_cost != 1015  # nu mai e valoarea plată implicită
        assert pl_cost < de_cost

    def test_config_vechi_nu_ascunde_cheile_noi(self, tmp_path, monkeypatch):
        import import_cost_calculator as icc

        cfg_file = tmp_path / "import_config.json"
        cfg_file.write_text(json.dumps({"platform_rates": {"DE_CENTRAL": 750.0}}))
        monkeypatch.setattr(icc, "CONFIG_FILE_PATH", str(cfg_file))
        cfg = icc.load_import_config()
        assert cfg["platform_rates"]["PL"] == 550.0
        assert cfg["platform_rates"]["DE_CENTRAL"] == 750.0


class TestInactiveGuard:
    def _seed(self, db, n_old=100, n_recent=20):
        old = (datetime.datetime.now() - datetime.timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
        recent = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for i in range(n_old):
            _insert(db, f"old_{i}", "Volkswagen Golf", 9000, last_seen=old)
        for i in range(n_recent):
            _insert(db, f"new_{i}", "Volkswagen Golf", 9000, source="olx", last_seen=recent)

    def test_inactivarea_in_masa_e_anulata(self, tmp_path):
        db = str(tmp_path / "cars.db")
        self._seed(db)
        # 100/120 active ar fi inactivate dintr-o dată -> gardul anulează.
        assert mark_inactive_listings(days_threshold=14, db_path=db) == 0

    def test_inactivare_doar_pe_surle_scanate(self, tmp_path):
        db = str(tmp_path / "cars.db")
        self._seed(db)
        # Sursa olx nu are anunțuri vechi: nimic inactivat.
        assert mark_inactive_listings(days_threshold=14, db_path=db, sources=["olx"]) == 0
        # Cu prag de fracțiune relaxat explicit, sursa scanată se inactivează.
        assert mark_inactive_listings(
            days_threshold=14, db_path=db, sources=["autovit"], max_fraction=0.95
        ) == 100


class TestLiquidity:
    def test_prag_minim_si_mediana_doar_pe_inactive(self, tmp_path):
        from liquidity_tracker import (
            INSUFFICIENT_TIER,
            compute_and_update_liquidity,
            get_top_liquid_models,
        )

        db = str(tmp_path / "cars.db")
        # 12 vândute după 40 de zile + 3 active proaspete (1 zi).
        for i in range(12):
            _insert(db, f"sold_{i}", "Volkswagen Golf 1.6 TDI", 12000, is_active=0,
                    first_seen="2026-11-01 10:00:00", last_seen="2026-12-11 10:00:00")
        for i in range(3):
            _insert(db, f"act_{i}", "Volkswagen Golf 1.6 TDI", 12000, is_active=1,
                    first_seen="2026-12-26 10:00:00", last_seen="2026-12-27 10:00:00")
        # Segment cu doar 5 inactive: date insuficiente.
        for i in range(5):
            _insert(db, f"gle_{i}", "Mercedes-Benz GLE 350d", 60000, year=2023,
                    is_active=0, first_seen="2026-12-20 10:00:00",
                    last_seen="2026-12-21 10:00:00")

        compute_and_update_liquidity(db)
        top = get_top_liquid_models(limit=10, db_path=db)
        golf = top[top["model"] == "Golf"]
        assert not golf.empty
        # Mediana e 40 de zile (doar vândutele), nu 1 zi.
        assert golf.iloc[0]["median_days_to_sell"] == 40
        assert golf.iloc[0]["liquidity_score"] < 85
        # Segmentul cu eșantion mic nu apare în top.
        assert top[top["model"] == "GLE"].empty

        with get_connection(db) as conn:
            row = conn.execute(
                "SELECT liquidity_tier, liquidity_score FROM model_liquidity WHERE model='GLE'"
            ).fetchone()
        assert row["liquidity_tier"] == INSUFFICIENT_TIER
        assert row["liquidity_score"] is None


class TestScraperHealth:
    def test_persistare_si_sectiune_raport(self, tmp_path):
        from market_reporter import format_scraper_health_section

        db = str(tmp_path / "cars.db")
        records = [
            {"platform": "Autovit", "source": "autovit", "status": "ok",
             "listings_processed": 120, "listings_new": 5, "duration_sec": 42.0, "error": None},
            {"platform": "Mobile.de (Germania)", "source": "mobile_de", "status": "failed",
             "listings_processed": 0, "listings_new": 0, "duration_sec": 9.0,
             "error": "403 Forbidden"},
            {"platform": "Publi24", "source": "publi24", "status": "disabled",
             "listings_processed": 0, "listings_new": 0, "duration_sec": None, "error": None},
        ]
        record_scraper_health(records, "2026-12-27 13:37:00", db)
        latest = get_latest_scraper_health(db)
        assert {r["platform"] for r in latest} == {"Autovit", "Mobile.de (Germania)", "Publi24"}

        section = "\n".join(format_scraper_health_section(latest))
        assert "Sănătate Scrapere" in section
        assert "Dezactivat" in section
        assert "403 Forbidden" in section


class TestFailureAlertAndHeartbeat:
    def test_format_mesaj_esec(self):
        from failure_notifier import format_failure_message

        msg = format_failure_message({
            "workflow": "Daily Car Market Pipeline", "job": "day-arbitrage",
            "branch": "master", "commit": "abc1234def",
            "run_url": "https://github.com/x/y/actions/runs/1",
            "error": "pytest exit 1",
        })
        assert "PIPELINE EȘUAT" in msg
        assert "abc1234" in msg
        assert "actions/runs/1" in msg
        assert "pytest exit 1" in msg

    def test_notify_foloseste_dispatcherul(self, monkeypatch):
        import alert_dispatcher
        import failure_notifier

        sent = {}

        def fake_dispatch(subject, message, metadata=None):
            sent["subject"] = subject
            sent["message"] = message
            return {"dispatched": True, "results": {"telegram": True}}

        monkeypatch.setattr(alert_dispatcher, "dispatch_alert_with_fallback", fake_dispatch)
        result = failure_notifier.notify_pipeline_failure({"job": "night_full"})
        assert result["dispatched"]
        assert "night_full" in sent["message"]

    def test_heartbeat_gap_raport(self, tmp_path):
        from market_reporter import previous_report_gap_days

        (tmp_path / "daily_market_report_2026-10-31.md").write_text("vechi")
        (tmp_path / "daily_market_report_2026-12-27.md").write_text("azi")
        gap = previous_report_gap_days(str(tmp_path), today=datetime.date(2026, 12, 27))
        assert gap == 57

    def test_heartbeat_pipeline_runs(self, tmp_path):
        db = str(tmp_path / "cars.db")
        record_pipeline_run("2026-12-27 13:37:00", "success", mode="day_fast",
                            finished_at="2026-12-27 13:44:00", db_path=db)
        last = get_last_successful_run(db)
        assert last["mode"] == "day_fast"


class TestReportIntegration:
    def test_raport_cu_banner_sanatate_si_import_separat(self, tmp_path):
        from market_reporter import generate_daily_market_report

        db = str(tmp_path / "cars.db")
        _ro_golf_comparables(db)
        _insert(db, "pl_golf_ieftin", "Volkswagen Golf 1.6 TDI", 9000,
                km=155000, source="otomoto", country="PL")
        out = tmp_path / "results"
        out.mkdir()
        old = datetime.date.today() - datetime.timedelta(days=57)
        (out / f"daily_market_report_{old.isoformat()}.md").write_text("vechi")

        health = [
            {"platform": "Otomoto (Polonia)", "source": "otomoto", "status": "ok",
             "listings_processed": 50, "listings_new": 1, "duration_sec": 30.0, "error": None},
            {"platform": "Lajumate", "source": "lajumate", "status": "disabled",
             "listings_processed": 0, "listings_new": 0, "duration_sec": None, "error": None},
        ]
        path = generate_daily_market_report(
            db_path=db, output_dir=str(out), send_discord=False,
            send_telegram=False, scraper_health=health,
        )
        content = open(path, encoding="utf-8").read()
        assert "au trecut 57 zile de la raportul precedent" in content
        assert "Sănătate Scrapere" in content
        assert "Dezactivat" in content
        # Titlul importului reflectă țara reală (PL), nu DE/AT/NL.
        assert "Top Oportunități de Import (PL)" in content
        assert "De verificat manual" in content
