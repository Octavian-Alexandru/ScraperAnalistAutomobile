# FILE: tests/test_pipeline_robustness.py
"""
Teste de regresie pentru robustețea pipeline-ului zilnic:
un scraper care pică (la import sau la rulare) nu trebuie să omoare tot run-ul.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from run_daily_pipeline import load_scraper_tasks, run_scraper_task


class TestLoadScraperTasks:
    def test_broken_module_is_isolated(self):
        specs = [
            ("Bun", "json", "dumps"),
            ("Stricat", "modul_inexistent_xyz", "scrape"),
            ("FunctieLipsa", "json", "functie_inexistenta_xyz"),
        ]
        tasks, failures = load_scraper_tasks(specs)
        assert [name for name, _ in tasks] == ["Bun"]
        assert [name for name, _ in failures] == ["Stricat", "FunctieLipsa"]


class TestRunScraperTask:
    def test_crashing_scraper_does_not_propagate(self):
        def scraper_care_pica(daily_mode=True, max_pages=5):
            raise RuntimeError("site picat")

        name, count, error = run_scraper_task("Picat", scraper_care_pica)
        assert name == "Picat"
        assert count == 0
        assert isinstance(error, RuntimeError)

    def test_successful_scraper_reports_count(self):
        def scraper_ok(daily_mode=True, max_pages=5):
            return [1, 2, 3]

        name, count, error = run_scraper_task("OK", scraper_ok, max_pages=2)
        assert (name, count, error) == ("OK", 3, None)

    def test_none_result_counts_as_zero(self):
        def scraper_none(early_stopping=True):
            return None

        name, count, error = run_scraper_task("Gol", scraper_none)
        assert (name, count, error) == ("Gol", 0, None)

    def test_only_supported_kwargs_are_passed(self):
        primit = {}

        def scraper_partial(max_pages=5):
            primit["max_pages"] = max_pages
            return []

        _, _, error = run_scraper_task("Partial", scraper_partial, max_pages=7)
        assert error is None
        assert primit == {"max_pages": 7}
