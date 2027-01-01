"""Faza 10 — regresie raport 31.12.2026.

Top 5 arbitraj era integral AutoUncle cu ROI 28–62%: cilindreea lipsea
(titluri cu CP, nu litri) și era umplută cu 2.0 litri implicit, iar
arbitrajul intern nu avea plafonul de sanity ROI 25% de la import.
Eșantionul head(50) era monopolizat de platforma revenită din blocaj.
"""

import math
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from main import fill_engine_size, infer_engine_size, infer_fuel_type
from market_reporter import (
    ARBITRAGE_SANITY_MAX_ROI_PCT,
    split_arbitrage_deals,
    stratified_eval_sample,
)


class TestEngineSizeFromPower:
    def test_fabia_95cp_is_1_liter_not_2(self):
        row = {"title": "Skoda Fabia Selection 95 CP", "description": ""}
        assert infer_engine_size(row) == 1.0

    def test_polo_95cp_is_1_liter(self):
        row = {"title": "Volkswagen Polo 95 CP Comfortline", "description": ""}
        assert infer_engine_size(row) == 1.0

    def test_kw_converted_to_cp_band(self):
        row = {"title": "Skoda Octavia 110 kW", "description": ""}
        assert infer_engine_size(row) == 1.8  # ~150 CP

    def test_explicit_liters_win_over_power(self):
        row = {"title": "Volkswagen Golf 2.0 TDI 150 CP", "description": ""}
        assert infer_engine_size(row) == 2.0

    def test_no_power_no_liters_stays_nan(self):
        row = {"title": "Skoda Fabia Selection", "description": ""}
        assert math.isnan(infer_engine_size(row))


class TestFuelUnknownHonest:
    def test_unknown_fuel_not_diesel(self):
        row = {"fuel_type": "", "title": "Skoda Fabia Selection 95 CP",
               "description": ""}
        assert infer_fuel_type(row) == "Necunoscut"

    def test_known_fuel_still_inferred(self):
        row = {"fuel_type": "", "title": "Skoda Fabia 1.0 TSI",
               "description": ""}
        assert infer_fuel_type(row) == "Benzina"


class TestFillEngineSize:
    def test_median_per_model_not_2_liters(self):
        df = pd.DataFrame({
            "Brand": ["Skoda", "Skoda", "Skoda"],
            "Model": ["Fabia", "Fabia", "Fabia"],
            "engine_size": [1.0, 1.0, float("nan")],
        })
        out = fill_engine_size(df)
        assert out.loc[2, "engine_size"] == 1.0

    def test_all_unknown_stays_nan(self):
        df = pd.DataFrame({
            "Brand": ["Skoda"], "Model": ["Fabia"],
            "engine_size": [float("nan")],
        })
        out = fill_engine_size(df)
        assert math.isnan(out.loc[0, "engine_size"])


def _deal(title, roi, score=90, profit=1000):
    return {"title": title, "price": 13900, "pred_price": 24636,
            "deal_score": score, "badge": "", "net_profit": profit,
            "roi_pct": roi, "url": ""}


class TestSanitySplit:
    def test_fabia_2025_roi62_goes_manual_not_top(self):
        deals = [_deal("Skoda Fabia Selection 2025", 62.4, score=99),
                 _deal("Toyota Yaris 2019", 28.4, score=95),
                 _deal("Volkswagen Golf 2018", 18.0, score=80)]
        credible, manual = split_arbitrage_deals(deals)
        assert [d["title"] for d in credible] == ["Volkswagen Golf 2018"]
        assert {d["title"] for d in manual} == {
            "Skoda Fabia Selection 2025", "Toyota Yaris 2019"}

    def test_roi_exactly_at_cap_is_credible(self):
        credible, manual = split_arbitrage_deals(
            [_deal("Golf", ARBITRAGE_SANITY_MAX_ROI_PCT)])
        assert len(credible) == 1 and manual == []

    def test_same_car_republished_takes_one_slot(self):
        # Raport 31.12.2026 seara: același Opel Corsa F 11.190 € de
        # 4 ori în Top 5 (URL-uri diferite, același dealer).
        corsa = _deal("Opel Corsa F 1.2 Elegance", 18.6, score=75)
        corsa["price"] = 11190
        dupes = [dict(corsa, url=f"https://example.test/{i}")
                 for i in range(4)]
        other = _deal("Peugeot RCZ 2012", 22.2, score=78)
        credible, _ = split_arbitrage_deals(dupes + [other])
        assert [d["title"] for d in credible] == [
            "Peugeot RCZ 2012", "Opel Corsa F 1.2 Elegance"]

    def test_negative_profit_excluded_everywhere(self):
        credible, manual = split_arbitrage_deals(
            [_deal("Golf", 10.0, profit=-100)])
        assert credible == [] and manual == []


class TestStratifiedSample:
    def test_returned_platform_cannot_monopolize(self):
        # 400 anunțuri AutoUncle cele mai noi + 50 OLX mai vechi:
        # vechiul head(50) ar fi fost 100% AutoUncle.
        rows = ([{"source": "autouncle", "n": i} for i in range(400)] +
                [{"source": "olx", "n": 400 + i} for i in range(50)])
        df = pd.DataFrame(rows)
        sample = stratified_eval_sample(df, total=300, min_per_source=20)
        assert len(sample) == 300
        assert (sample["source"] == "olx").sum() >= 20

    def test_small_input_unchanged(self):
        df = pd.DataFrame([{"source": "olx", "n": 1}])
        assert len(stratified_eval_sample(df)) == 1

    def test_order_preserved_newest_first(self):
        rows = ([{"source": "autouncle", "n": i} for i in range(400)] +
                [{"source": "olx", "n": 400 + i} for i in range(50)])
        sample = stratified_eval_sample(pd.DataFrame(rows), total=300,
                                        min_per_source=20)
        assert list(sample["n"]) == sorted(sample["n"])
