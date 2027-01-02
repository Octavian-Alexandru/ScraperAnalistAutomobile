"""P2 — scoring onest (02.01.2027).

1. Bonusul ROI mare cere comparabile suficiente; sub minimul de 5
   încrederea e scăzută, marcată, și candidatul nu intră în Top 5
   credibil.
2. Revânzarea e preț de tranzacție estimat (cerut ML −5…−8%),
   interval, nu ML brut punctual.
3. „Stă mult la vânzare" (Duster Extreme ~2 luni la ~11.000 €) e
   plafon de piață, nu sweet spot; rulajul mult peste comparabile
   (Clio IV GrandTour 237k km evaluat ML 8.794 € vs unul cu 141k km
   la 5.990 €) e penalizat și semnalat.
"""

import datetime
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from deal_scorer import (
    MIN_COMPARABLES_CONFIDENCE,
    compute_deal_score,
    high_mileage_penalty,
    resale_price_interval,
)
from market_reporter import (
    comparable_median_km,
    days_since_first_seen,
    format_arbitrage_row,
    split_arbitrage_deals,
)

CLIO = dict(brand="Renault", model="Clio", year=2018,
            fuel_type="Benzina", seller_type="Particular")


class TestResaleInterval:
    def test_interval_is_asking_minus_5_to_8_pct(self):
        interval = resale_price_interval(10000)
        assert interval["low_eur"] == 9200
        assert interval["high_eur"] == 9500
        assert interval["central_eur"] == 9350

    def test_profit_uses_transaction_price_not_ml_brut(self):
        res = compute_deal_score(
            predicted_market_price=10000, asked_price=6000,
            mileage_km=140000, days_on_market=7, comparable_count=10,
            **CLIO)
        fin = res["financials"]
        assert fin["ml_asking_price_eur"] == 10000
        assert fin["resale_price_low_eur"] == 9200
        assert fin["resale_price_high_eur"] == 9500
        # Profitul central e între capetele intervalului și sub
        # profitul calculat pe ML brut (10000 - 6000 - costuri).
        assert fin["net_profit_low_eur"] < fin["net_profit_margin"]
        assert fin["net_profit_margin"] < fin["net_profit_high_eur"]
        brut = 10000 - 6000 - fin["maintenance_cost"] - 300
        assert fin["net_profit_margin"] < brut
        assert res["resale_price_interval_eur"] == [9200, 9500]


class TestRoiBonusNeedsComparables:
    def _deal(self, comparable_count):
        # ROI ~25,8%: peste pragul de bonus, sub plafonul de puncte.
        return compute_deal_score(
            predicted_market_price=8000, asked_price=4000,
            mileage_km=140000, days_on_market=7,
            comparable_count=comparable_count, **CLIO)

    def test_bonus_only_with_enough_comparables(self):
        enough = self._deal(MIN_COMPARABLES_CONFIDENCE)
        few = self._deal(2)
        unknown = self._deal(None)
        assert enough["financials"]["net_roi_pct"] >= 20
        bonus = (enough["score_breakdown"]["net_profit_points"]
                 - few["score_breakdown"]["net_profit_points"])
        assert bonus == 5.0
        # Necunoscut != suficient: fără bonus, dar nici „scăzută".
        assert (unknown["score_breakdown"]["net_profit_points"]
                == few["score_breakdown"]["net_profit_points"])
        assert unknown["confidence_level"] == "neevaluată"
        assert not unknown["low_confidence"]

    def test_low_confidence_flagged_and_capped(self):
        strong = dict(predicted_market_price=12000, asked_price=6000,
                      brand="Renault", model="Clio", year=2020,
                      mileage_km=90000, fuel_type="Benzina",
                      seller_type="Particular", has_vin=True,
                      days_on_market=7)
        credible = compute_deal_score(comparable_count=10, **strong)
        low = compute_deal_score(comparable_count=2, **strong)
        assert credible["tier_class"] == "super_deal"
        assert low["low_confidence"]
        assert low["confidence_level"] == "scăzută"
        assert any("încredere scăzută" in f for f in low["flags"])
        # Fără piață reală în spate, nu „CUMPĂRĂ ACUM".
        assert low["deal_score"] <= 79
        assert low["tier_class"] != "super_deal"


class TestStaleListing:
    def _duster(self, days):
        return compute_deal_score(
            predicted_market_price=14000, asked_price=11000,
            brand="Dacia", model="Duster", year=2021, mileage_km=90000,
            fuel_type="Benzina", seller_type="Dealer",
            days_on_market=days, comparable_count=12, has_vin=True)

    def test_two_months_is_ceiling_not_sweet_spot(self):
        fresh = self._duster(7)
        stale = self._duster(60)
        assert (stale["score_breakdown"]["days_on_market_points"]
                < fresh["score_breakdown"]["days_on_market_points"])
        assert stale["deal_score"] < fresh["deal_score"] - 5
        assert any("stă mult la vânzare" in f for f in stale["flags"])
        assert not fresh["flags"]

    def test_unknown_age_is_neutral_not_fresh(self):
        unknown = compute_deal_score(
            predicted_market_price=14000, asked_price=11000,
            brand="Dacia", model="Duster", year=2021, mileage_km=90000,
            fuel_type="Benzina", seller_type="Dealer",
            days_on_market=None, comparable_count=12)
        assert unknown["days_on_market"] is None
        assert unknown["score_breakdown"]["days_on_market_points"] == 10.0


class TestHighMileage:
    def test_penalty_tiers(self):
        assert high_mileage_penalty(141000, 141000) == 0
        assert high_mileage_penalty(180000, 141000) == 4.0
        # Cazul Clio: 237k vs mediană ~141k -> raport 1,68.
        assert high_mileage_penalty(237000, 141000) == 8.0
        assert high_mileage_penalty(260000, 141000) == 12.0
        # Fără comparabile: doar rulajul absolut extrem contează.
        assert high_mileage_penalty(237000, None) == 0
        assert high_mileage_penalty(260000, None) == 5.0

    def test_clio_237k_flagged_and_penalized(self):
        res = compute_deal_score(
            predicted_market_price=8794, asked_price=6500,
            mileage_km=237000, days_on_market=7, comparable_count=8,
            comparable_median_km=141000, **CLIO)
        assert res["score_breakdown"]["high_mileage_penalty_points"] == -8.0
        assert any("km mult peste comparabile" in f for f in res["flags"])


def _deal(title, roi=15.0, score=85, **extra):
    deal = {"title": title, "price": 8000, "pred_price": 11000,
            "deal_score": score, "badge": "", "net_profit": 1200,
            "roi_pct": roi, "url": ""}
    deal.update(extra)
    return deal


class TestTop5ConfidenceGate:
    def test_low_confidence_not_in_credible_top(self):
        credible, manual = split_arbitrage_deals([
            _deal("Renault Clio 2018", score=90, low_confidence=True,
                  comparable_count=2),
            _deal("Dacia Duster 2021", score=80, low_confidence=False,
                  comparable_count=12),
        ])
        assert [d["title"] for d in credible] == ["Dacia Duster 2021"]
        assert [d["title"] for d in manual] == ["Renault Clio 2018"]


class TestReportRow:
    def test_row_shows_intervals_and_comparables(self):
        row = format_arbitrage_row(_deal(
            "Renault Clio 2018", comparable_count=8,
            resale_low_eur=10120, resale_high_eur=10450,
            net_profit_low_eur=800, net_profit_high_eur=1130))
        assert "10,120–10,450 €" in row
        assert "+800…+1,130 €" in row
        assert row.rstrip().endswith("| 8 |")

    def test_days_since_first_seen(self):
        today = datetime.date(2027, 1, 2)
        assert days_since_first_seen("2026-11-03 10:00:00", today) == 60
        assert days_since_first_seen("2027-01-02", today) == 0
        assert days_since_first_seen(None, today) is None
        assert days_since_first_seen("nu-i dată", today) is None


class TestComparableMedianKm:
    def _insert(self, db, car_id, km, fuel="Benzina", price=7000,
                title="Renault Clio GrandTour 0.9 TCe"):
        from db_helper import get_connection, init_db

        init_db(db)
        with get_connection(db) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO listings
                   (car_id, source, url, title, price_eur, fuel_type,
                    mileage_km, year, first_seen, last_seen, is_active,
                    country)
                   VALUES (?, 'autovit', 'https://example.invalid/x', ?,
                           ?, ?, ?, 2018, '2026-12-01', '2026-12-20', 1,
                           'RO')""",
                (car_id, title, price, fuel, km),
            )
            conn.commit()

    def test_median_broad_no_km_filter(self, tmp_path):
        db = str(tmp_path / "cars.db")
        for i, km in enumerate([120000, 135000, 141000, 150000, 160000]):
            self._insert(db, f"clio_{i}", km, price=6500 + i * 100)
        # Dieselul nu e comparabil pentru benzină; candidatul însuși
        # și republicarea identică nu umflă eșantionul.
        self._insert(db, "clio_diesel", 300000, fuel="Diesel")
        self._insert(db, "candidat", 237000, price=6500)
        self._insert(db, "republicat", 141000, price=6700)
        cache = {}
        median = comparable_median_km(
            db, "Renault", "Clio", 2018, fuel_type="Benzina",
            exclude_car_id="candidat", cache=cache)
        assert median == 141000
        # Același cache, alt candidat exclus: mediana se recalculează
        # din lista largă, fără interogare nouă.
        median2 = comparable_median_km(
            db, "Renault", "Clio", 2018, fuel_type="Benzina",
            exclude_car_id="clio_2", cache=cache)
        assert median2 == 150000

    def test_too_few_comparables_no_median(self, tmp_path):
        db = str(tmp_path / "cars.db")
        self._insert(db, "clio_0", 120000)
        self._insert(db, "clio_1", 130000)
        assert comparable_median_km(db, "Renault", "Clio", 2018,
                                    fuel_type="Benzina") is None
