"""
Teste de regresie faza 5 (moneda Autovit):

1. Sufixul live de pe cardurile Autovit e '€', nu 'EUR' — parserul trebuie
   să-l mapeze la EUR (la fel 'lei' -> RON), altfel prețul era convertit ca
   monedă necunoscută cu cursul EUR/RON și ieșea de ~5x mai mic.
2. currency_helper: aliasuri €/EURO/LEI/$ normalizate înainte de conversie;
   monedă necunoscută fără rată cunoscută -> rate None / 'unknown', nu 5.09
   inventat, iar convert_to_eur returnează prețul neschimbat.
3. repair_symbol_currency_prices: repară datele istorice cu currency='€'
   în listings + price_history și recalculează initial_price_eur din primul
   price_history; idempotentă.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import currency_helper
from db_helper import get_connection, init_db, repair_symbol_currency_prices
from scraper_autovit import parse_autovit_card


def _autovit_card(price_text, currency_text):
    """Structură reală de card Autovit: h3 = preț brut, p frate = sufix
    monedă, iar prețul net e un element separat, mai jos."""
    return f"""
    <article data-id="12345">
        <h2><a href="https://www.autovit.ro/anunt/bmw-seria-3-ID12345.html">BMW Seria 3 320d</a></h2>
        <div>
            <h3>{price_text}</h3>
            <p>{currency_text}</p>
        </div>
        <p>20.653 € fără TVA</p>
        <ul class="ooa-1o0axny"><li><p>Bucuresti</p></li><li><p>Dealer • Persoana juridica</p></li></ul>
        <dd data-parameter="year">2019</dd>
        <dd data-parameter="mileage">145 000 km</dd>
        <dd data-parameter="fuel_type">Diesel</dd>
    </article>
    """


class TestAutovitCurrencySuffix:
    def test_euro_symbol_maps_to_eur(self):
        data = parse_autovit_card(_autovit_card("24.990", "€"))
        assert data["price"] == 24990  # prețul brut, nu netul de 20.653
        assert data["currency"] == "EUR"

    def test_lei_maps_to_ron(self):
        data = parse_autovit_card(_autovit_card("124.950", "lei"))
        assert data["price"] == 124950
        assert data["currency"] == "RON"

    def test_currency_mapping_case_insensitive_and_unknown_upper(self):
        assert parse_autovit_card(_autovit_card("24.990", "eur"))["currency"] == "EUR"
        assert parse_autovit_card(_autovit_card("124.950", "Lei"))["currency"] == "RON"
        assert parse_autovit_card(_autovit_card("24.990", "usd"))["currency"] == "USD"


class TestConvertToEurAliases:
    def test_euro_symbol_no_network(self, monkeypatch):
        def _boom(*args, **kwargs):
            raise AssertionError("convert_to_eur(..., '€') nu trebuie să atingă rețeaua/cursul")

        monkeypatch.setattr(currency_helper, "get_exchange_rate", _boom)
        monkeypatch.setattr(currency_helper.requests, "get", _boom)
        assert currency_helper.convert_to_eur(24990, "€") == 24990
        assert currency_helper.convert_to_eur(24990, "EURO") == 24990
        assert currency_helper.convert_to_eur(24990, "eur") == 24990

    def test_lei_and_dollar_aliases(self, monkeypatch):
        rates = {"EUR": 5.09, "USD": 4.75}
        monkeypatch.setattr(
            currency_helper,
            "get_exchange_rate",
            lambda curr="EUR": {"rate": rates[curr], "source": "test", "currency": curr},
        )
        assert currency_helper.convert_to_eur(50900, "LEI") == 10000.0
        assert currency_helper.convert_to_eur(50900, "lei") == 10000.0
        # $ -> USD -> RON -> EUR: 5090 * 4.75 / 5.09
        assert currency_helper.convert_to_eur(5090, "$") == round(5090 * 4.75 / 5.09, 2)

    def test_unknown_currency_rate_none_and_price_unchanged(self, monkeypatch):
        # Fără rețea și fără cache: moneda necunoscută nu primește 5.09 inventat.
        monkeypatch.setattr(currency_helper, "fetch_live_bnr_rate", lambda curr="EUR": None)
        monkeypatch.setattr(currency_helper, "get_cached_rate", lambda curr: None)

        info = currency_helper.get_exchange_rate("XYZ")
        assert info["rate"] is None
        assert info["source"] == "unknown"
        assert currency_helper.convert_to_eur(1234, "XYZ") == 1234


class TestRepairSymbolCurrencyPrices:
    def _seed(self, db_path):
        init_db(db_path)
        with get_connection(db_path) as conn:
            # 1. Anunț afectat clasic: 24.990 € salvat ca ~4.910 EUR.
            conn.execute(
                """INSERT INTO listings
                   (car_id, source, price_eur, original_price, currency, initial_price_eur)
                   VALUES ('autovit_1', 'autovit', 4909.63, 24990, '€', 4909.63)"""
            )
            conn.executemany(
                """INSERT INTO price_history
                   (car_id, price_eur, original_price, currency, recorded_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    ("autovit_1", 4909.63, 24990, "€", "2026-12-01 12:00:00"),
                    ("autovit_1", 23990, 23990, "EUR", "2026-12-10 12:00:00"),
                ],
            )
            # 2. Listing deja EUR, dar primul istoric e '€' -> initial de reparat.
            conn.execute(
                """INSERT INTO listings
                   (car_id, source, price_eur, original_price, currency, initial_price_eur)
                   VALUES ('autovit_2', 'autovit', 9000, 9000, 'EUR', 1964.64)"""
            )
            conn.execute(
                """INSERT INTO price_history
                   (car_id, price_eur, original_price, currency, recorded_at)
                   VALUES ('autovit_2', 1964.64, 10000, '€', '2026-12-01 12:00:00')"""
            )
            # 3. '€' fără original_price: nu poate fi reparat, rămâne neatins.
            conn.execute(
                """INSERT INTO listings
                   (car_id, source, price_eur, original_price, currency, initial_price_eur)
                   VALUES ('autovit_3', 'autovit', 1000, NULL, '€', 1000)"""
            )
            conn.execute(
                """INSERT INTO price_history
                   (car_id, price_eur, original_price, currency, recorded_at)
                   VALUES ('autovit_3', 1000, NULL, '€', '2026-12-01 12:00:00')"""
            )
            # 4. Anunț corect EUR: neatins.
            conn.execute(
                """INSERT INTO listings
                   (car_id, source, price_eur, original_price, currency, initial_price_eur)
                   VALUES ('autovit_4', 'autovit', 15000, 15000, 'EUR', 15000)"""
            )
            conn.execute(
                """INSERT INTO price_history
                   (car_id, price_eur, original_price, currency, recorded_at)
                   VALUES ('autovit_4', 15000, 15000, 'EUR', '2026-12-01 12:00:00')"""
            )
            conn.commit()

    def _rows(self, db_path):
        with get_connection(db_path) as conn:
            listings = {
                r["car_id"]: dict(r)
                for r in conn.execute(
                    "SELECT car_id, price_eur, original_price, currency, initial_price_eur "
                    "FROM listings"
                )
            }
            history = [
                dict(r)
                for r in conn.execute(
                    "SELECT car_id, price_eur, original_price, currency "
                    "FROM price_history ORDER BY car_id, recorded_at, id"
                )
            ]
        return listings, history

    def test_repair_and_idempotent(self, tmp_path):
        db_path = str(tmp_path / "cars.db")
        self._seed(db_path)

        counts = repair_symbol_currency_prices(db_path=db_path)
        assert counts == {"listings": 1, "price_history": 2, "initial_price_eur": 2}

        listings, history = self._rows(db_path)
        assert listings["autovit_1"]["price_eur"] == 24990
        assert listings["autovit_1"]["currency"] == "EUR"
        assert listings["autovit_1"]["initial_price_eur"] == 24990
        # Listingul EUR neatins la preț, dar initial recalculat din primul istoric reparat.
        assert listings["autovit_2"]["price_eur"] == 9000
        assert listings["autovit_2"]["initial_price_eur"] == 10000
        # Fără original_price: neatins.
        assert listings["autovit_3"]["price_eur"] == 1000
        assert listings["autovit_3"]["currency"] == "€"
        assert listings["autovit_3"]["initial_price_eur"] == 1000
        # Corect de la început: neatins.
        assert listings["autovit_4"]["price_eur"] == 15000
        assert listings["autovit_4"]["initial_price_eur"] == 15000

        by_car = {}
        for row in history:
            by_car.setdefault(row["car_id"], []).append(row)
        assert by_car["autovit_1"][0]["price_eur"] == 24990
        assert by_car["autovit_1"][0]["currency"] == "EUR"
        assert by_car["autovit_1"][1]["price_eur"] == 23990
        assert by_car["autovit_2"][0]["price_eur"] == 10000
        assert by_car["autovit_2"][0]["currency"] == "EUR"
        assert by_car["autovit_3"][0]["currency"] == "€"

        # Idempotentă: a doua rulare nu mai schimbă nimic.
        counts2 = repair_symbol_currency_prices(db_path=db_path)
        assert counts2 == {"listings": 0, "price_history": 0, "initial_price_eur": 0}
        assert self._rows(db_path) == (listings, history)
