"""Teste de regresie: suita nu trebuie să atingă baza de date reală."""

import os

import db_helper


def test_db_path_este_redirectionat_in_test():
    # conftest.py setează DB_PATH spre un fișier temporar înainte de importuri.
    assert os.environ.get("DB_PATH")
    assert db_helper.DB_PATH == os.environ["DB_PATH"]
    assert os.path.abspath(db_helper.DB_PATH) != os.path.abspath(
        os.path.join("data", "cars.db")
    )


def test_init_db_functioneaza_pe_baza_temporara():
    db_helper.init_db()
    with db_helper.get_connection() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert "listings" in tables
    assert "price_history" in tables
