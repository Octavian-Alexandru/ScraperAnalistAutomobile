"""
Izolarea testelor față de baza de date reală.

Acest fișier este importat de pytest înaintea modulelor de test, deci setarea
variabilei de mediu DB_PATH aici face ca db_helper (și toate modulele care
importă DB_PATH din el) să folosească o bază SQLite temporară pe durata
suitei. Astfel testele nu mai ating data/cars.db — nici local, nici în CI,
unde mutațiile ar fi putut ajunge comise pe master.

Dacă DB_PATH e deja setat explicit în mediu, îl respectăm.
"""

import os
import sys
import tempfile

# Rădăcina repo-ului în sys.path, ca importurile din teste să meargă
# indiferent de directorul din care e lansat pytest.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

_test_data_dir = tempfile.mkdtemp(prefix="scraper-auto-tests-")

# Baza de date + celelalte fișiere de stare pe care testele le pot scrie
# (cache valutar, config import) merg toate în directorul temporar.
os.environ.setdefault("DB_PATH", os.path.join(_test_data_dir, "cars_test.db"))
os.environ.setdefault("FX_CACHE_PATH", os.path.join(_test_data_dir, "fx_cache.json"))
os.environ.setdefault(
    "IMPORT_CONFIG_PATH", os.path.join(_test_data_dir, "import_config.json")
)
