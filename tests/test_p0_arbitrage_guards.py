"""P0 — gărzi arbitraj după faza 10.

1. Cost import scăzut din profit pentru surse externe (PL ~1.100 €).
2. Km inconsistent titlu/descriere vs câmp structurat -> manual review
   (Passat Variant 2023: 25.800 vs 258.000; Volvo V40 D3: 169k vs 156k).
3. Preț-anomalie <60% din mediana comparabilelor aceleiași surse
   (Qashqai Tekna+ 2022 PL și Sorento PHEV 2021 PL, ambele 11.236 €)
   -> manual review + penalizare descriere scurtă/fără VIN.
4. Valoare ML plafonată la percentila 75 a comparabilelor reale.
"""

import os
import sqlite3
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from arbitrage_guards import (
    evaluate_guards,
    get_comparable_prices,
    import_cost_eur,
    km_discrepancy,
    parse_km_mentions,
    percentile,
    resolve_origin_country,
)
from maintenance_estimator import calculate_net_profit
from market_reporter import split_arbitrage_deals


class TestImportCostInProfit:
    def test_otomoto_pl_cost_around_1100(self):
        cost = import_cost_eur(source="otomoto", country="PL",
                               asked_price=11236)
        assert 1000 <= cost <= 1300

    def test_external_sources_resolved_domestic_not(self):
        assert resolve_origin_country("otomoto", None) == "PL"
        assert resolve_origin_country("willhaben", None) == "AT"
        assert resolve_origin_country("autoscout24", "AT") == "AT"
        assert resolve_origin_country("olx", "RO") is None
        assert resolve_origin_country("autouncle", "RO") is None
        assert import_cost_eur(source="olx", country="RO") == 0.0

    def test_pl_profit_reduced_by_import_cost(self):
        comun = dict(predicted_market_price=15000, asked_price=11236,
                     brand="Nissan", model="Qashqai", year=2022,
                     mileage_km=80000, fuel_type="Benzina")
        intern = calculate_net_profit(**comun, source="olx", country="RO")
        extern = calculate_net_profit(**comun, source="otomoto", country="PL")
        assert intern["import_cost_eur"] == 0
        assert extern["import_cost_eur"] >= 1000
        assert abs(extern["net_profit_margin"] - (
            intern["net_profit_margin"] - extern["import_cost_eur"])) < 0.01
        assert extern["total_investment"] > intern["total_investment"]
        assert extern["net_roi_pct"] < intern["net_roi_pct"]


class TestKmDiscrepancy:
    def test_parse_formats(self):
        assert parse_km_mentions("Przebieg 258 000 km") == [258000]
        assert parse_km_mentions("rulaj 156.000 km") == [156000]
        assert parse_km_mentions("Volvo V40 D3 169k km") == [169000]
        assert parse_km_mentions("viteza maxima 210 km/h") == []

    def test_passat_10x_missing_zero_goes_manual(self):
        reason = km_discrepancy(
            structured_km=25800,
            title="Volkswagen Passat Variant 2023",
            description="Przebieg: 258.000 km, serwis ASO")
        assert reason and "258,000" in reason

    def test_volvo_title_vs_description(self):
        # 169k vs 156k = 7,7%: sub pragul de 10% față de câmp, dar
        # titlul și descrierea se contrazic între ele.
        reason = km_discrepancy(
            structured_km=169000,
            title="Volvo V40 D3 169k km",
            description="Rulaj real 156.000 km, carte service")
        assert reason and "titlu" in reason

    def test_consistent_km_no_flag(self):
        assert km_discrepancy(156000, "Volvo V40 156.000 km",
                              "Rulaj 156.500 km") is None
        assert km_discrepancy(80000, "Golf 2019", "Fara detalii") is None


# Comparabile PL plauzibile pentru modelele din cazurile reale: mediana
# ~20.000 €, deci 11.236 € e sub 60% din mediană.
_QASHQAI_PL = [17500, 18900, 19800, 20500, 21900, 23400, 24900]
_SORENTO_PL = [18900, 20400, 21700, 22900, 24500, 26800, 28900]


class TestPriceAnomaly:
    def test_qashqai_tekna_pl_11236_flagged(self):
        guards = evaluate_guards(
            title="Nissan Qashqai Tekna+ 2022", description="Okazja!",
            structured_km=80000, price=11236, predicted_price=19000,
            same_source_prices=_QASHQAI_PL)
        assert any("preț-anomalie" in r and "verificare VIN" in r
                   for r in guards["manual_reasons"])

    def test_sorento_phev_pl_11236_flagged(self):
        guards = evaluate_guards(
            title="Kia Sorento PHEV 2021",
            description="Sprzedam, wiecej info telefonicznie. " * 5,
            structured_km=95000, price=11236, predicted_price=21000,
            vin="KNAPK81HBM5000000",
            same_source_prices=_SORENTO_PL)
        assert any("preț-anomalie" in r for r in guards["manual_reasons"])
        # Descriere lungă + VIN: fără penalizare suplimentară.
        assert guards["score_penalty"] == 0

    def test_short_description_and_no_vin_penalized(self):
        guards = evaluate_guards(
            title="Nissan Qashqai Tekna+ 2022", description="Okazja!",
            structured_km=80000, price=11236, predicted_price=19000,
            same_source_prices=_QASHQAI_PL)
        assert guards["score_penalty"] == 15
        assert any("descriere foarte scurtă" in r
                   for r in guards["manual_reasons"])
        assert any("fără VIN" in r for r in guards["manual_reasons"])

    def test_normal_price_not_flagged(self):
        guards = evaluate_guards(
            title="Nissan Qashqai 2022", description="x" * 200,
            structured_km=80000, price=18500, predicted_price=19500,
            same_source_prices=_QASHQAI_PL)
        assert guards["manual_reasons"] == []

    def test_too_few_comparables_no_flag(self):
        guards = evaluate_guards(
            title="Nissan Qashqai 2022", description="x" * 200,
            structured_km=80000, price=9000, predicted_price=19000,
            same_source_prices=[20000, 21000])
        assert guards["manual_reasons"] == []


class TestMlCap:
    def test_percentile75(self):
        assert percentile([10000, 12000, 14000, 16000, 20000], 75) == 16000

    def test_ml_above_p75_capped_and_flagged(self):
        comparables = [10000, 11000, 12000, 13000, 14000, 15000, 16000]
        guards = evaluate_guards(
            title="Golf 2019", description="x" * 200, structured_km=90000,
            price=10500, predicted_price=22000,
            comparable_prices=comparables)
        assert guards["capped_predicted_price"] == percentile(comparables, 75)
        assert guards["capped_predicted_price"] < 22000
        assert any("plafonată la p75" in f for f in guards["flags"])
        # Plafonarea singură nu retrogradează: profitul se recalculează
        # pe valoarea plafonată.
        assert guards["manual_reasons"] == []

    def test_ml_below_p75_unchanged(self):
        guards = evaluate_guards(
            title="Golf 2019", description="x" * 200, structured_km=90000,
            price=10500, predicted_price=13500,
            comparable_prices=[10000, 11000, 12000, 13000, 14000, 15000])
        assert guards["capped_predicted_price"] == 13500
        assert guards["flags"] == []


def _deal(title, score=90, roi=15.0, manual_reasons=None):
    return {"title": title, "price": 11236, "pred_price": 15000,
            "deal_score": score, "badge": "", "net_profit": 1500,
            "roi_pct": roi, "url": "", "manual_reasons": manual_reasons or []}


class TestSplitWithGuards:
    def test_anomaly_and_km_out_of_top5(self):
        deals = [
            _deal("Nissan Qashqai Tekna+ 2022", score=99,
                  manual_reasons=["preț-anomalie: risc avarie/scam"]),
            _deal("Volkswagen Passat Variant 2023", score=97,
                  manual_reasons=["km inconsistent"]),
            _deal("Volkswagen Golf 2019", score=80),
        ]
        credible, manual = split_arbitrage_deals(deals)
        assert [d["title"] for d in credible] == ["Volkswagen Golf 2019"]
        assert {d["title"] for d in manual} == {
            "Nissan Qashqai Tekna+ 2022", "Volkswagen Passat Variant 2023"}


class TestComparableQuery:
    def test_same_source_and_km_band(self, tmp_path):
        db = str(tmp_path / "cars.db")
        conn = sqlite3.connect(db)
        conn.execute("""
            CREATE TABLE listings (
                car_id TEXT, source TEXT, title TEXT, price_eur REAL,
                mileage_km INTEGER, year INTEGER, is_active INTEGER)
        """)
        rows = [
            ("a", "otomoto", "Nissan Qashqai Tekna+ 2022", 11236, 80000, 2022, 1),
            ("b", "otomoto", "Nissan Qashqai Acenta 2022", 19800, 85000, 2022, 1),
            ("c", "otomoto", "Nissan Qashqai N-Connecta 2022", 20500, 78000, 2022, 1),
            ("d", "olx", "Nissan Qashqai 2022", 17000, 82000, 2022, 1),
            ("e", "otomoto", "Nissan Juke 2022", 13000, 70000, 2022, 1),
            ("f", "otomoto", "Nissan Qashqai 2019", 12000, 150000, 2019, 1),
        ]
        conn.executemany("INSERT INTO listings VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

        same_source = get_comparable_prices(
            db, "Nissan", "Qashqai", 2022, source="otomoto",
            year_window=0, exclude_car_id="a")
        assert same_source == [19800.0, 20500.0]

        km_band = get_comparable_prices(
            db, "Nissan", "Qashqai", 2022, mileage_km=80000,
            km_band_pct=0.30, year_window=1, exclude_car_id="a")
        assert km_band == [17000.0, 19800.0, 20500.0]
