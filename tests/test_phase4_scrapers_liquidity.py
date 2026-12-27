"""
Teste de regresie faza 4 (analiza run #225):

1. Lajumate: ruta nouă /anunturi/.../autoturisme?page=N și cardurile /ad/
   (vechea rută redirecționa spre homepage -> „0 rezultate").
2. Platforme blocate anti-bot: dezactivate explicit, cu motiv, nu rulate
   la fiecare pipeline; cererea explicită per platformă le retestează.
3. Lichiditate: observațiile de o singură zi (artefact de paginare) nu
   mai domină mediana — „1 zi, 99/100" cu sute de observații.
4. Import: baza prețului RO etichetată onest (comparabile vs model ML).
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from db_helper import get_connection, init_db

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "lajumate_cards.html")


def _insert(db_path, car_id, title, price, year=2019, is_active=0,
            first_seen="2026-11-01 12:00:00", last_seen="2026-12-11 12:00:00"):
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO listings
               (car_id, source, url, title, price_eur, fuel_type, mileage_km,
                year, first_seen, last_seen, is_active, country)
               VALUES (?, 'autovit', 'https://example.invalid/a', ?, ?, 'Diesel',
                       150000, ?, ?, ?, ?, 'RO')""",
            (car_id, title, price, year, first_seen, last_seen, is_active),
        )
        conn.commit()


class TestLajumateParser:
    def test_carduri_noi_din_fixture(self):
        from scraper_lajumate import extract_lajumate_cards, parse_lajumate_card

        with open(FIXTURE, encoding="utf-8") as f:
            cards = extract_lajumate_cards(f.read())
        assert len(cards) == 2

        parsed = [parse_lajumate_card(c) for c in cards]
        sandero, golf = parsed
        assert sandero["car_id"] == "17311511"
        assert sandero["title"] == "Dacia sandero 2016 benzina"
        assert sandero["price"] == 3000
        assert sandero["currency"] == "EUR"
        assert sandero["year"] == 2016
        assert sandero["location"] == "Rediu"
        assert sandero["url"].endswith("/ad/dacia-sandero-2016-benzina-17311511")
        assert golf["price"] == 8750
        assert golf["location"] == "Bucuresti"


class TestBlockedScrapers:
    def test_blocate_dezactivate_cu_motiv_la_run_all(self):
        from run_daily_pipeline import BLOCKED_SCRAPERS, partition_scraper_registry

        enabled, disabled = partition_scraper_registry({}, run_all=True)
        enabled_sources = {src for _n, src, _m, _f in enabled}
        for source in ("cautimasina", "mobile_de", "publi24", "tiriac_auto"):
            assert source not in enabled_sources
            rec = next(r for r in disabled if r["source"] == source)
            assert rec["status"] == "disabled"
            assert rec["error"] == BLOCKED_SCRAPERS[source]
        # Lajumate (reparat) rămâne activ.
        assert "lajumate" in enabled_sources

    def test_cerere_explicita_retesteaza_platforma_blocata(self):
        from run_daily_pipeline import partition_scraper_registry

        enabled, _disabled = partition_scraper_registry(
            {"run_publi24": True}, run_all=False
        )
        assert "publi24" in {src for _n, src, _m, _f in enabled}


class TestLiquiditySingleDayArtefact:
    def test_observatiile_de_o_zi_nu_domina_mediana(self, tmp_path):
        from liquidity_tracker import (
            INSUFFICIENT_TIER,
            compute_and_update_liquidity,
            get_top_liquid_models,
        )

        db = str(tmp_path / "cars.db")
        # 200 de anunțuri văzute o singură zi (artefact de paginare)…
        for i in range(200):
            _insert(db, f"oneday_{i}", "Skoda Superb 2.0 TDI", 15000, year=2020,
                    first_seen="2026-12-01 12:00:00",
                    last_seen="2026-12-01 12:00:00")
        # …și doar 5 văzute pe durata reală de 40 de zile.
        for i in range(5):
            _insert(db, f"real_{i}", "Skoda Superb 2.0 TDI", 15000, year=2020)
        # Model cu suficiente observații multi-zi: mediană credibilă.
        for i in range(15):
            _insert(db, f"golf_{i}", "Volkswagen Golf 1.6 TDI", 12000)

        compute_and_update_liquidity(db)
        top = get_top_liquid_models(limit=10, db_path=db)
        # Superb nu mai iese „1 zi, 99/100": sub pragul de observații utile.
        assert top[top["model"] == "Superb"].empty
        golf = top[top["model"] == "Golf"]
        assert not golf.empty
        assert golf.iloc[0]["median_days_to_sell"] == 40

        with get_connection(db) as conn:
            row = conn.execute(
                "SELECT liquidity_tier, liquidity_score, sold_or_inactive_count "
                "FROM model_liquidity WHERE model='Superb'"
            ).fetchone()
        assert row["liquidity_tier"] == INSUFFICIENT_TIER
        assert row["liquidity_score"] is None
        assert row["sold_or_inactive_count"] == 5


class TestImportPriceBasis:
    def test_eticheta_sursa_pret_ro(self):
        from market_reporter import import_price_basis_label

        assert import_price_basis_label({"comparable_count": 7}) == "7 comparabile"
        assert import_price_basis_label({"comparable_count": 0}) == "model ML"
        assert import_price_basis_label({}) == "model ML"
