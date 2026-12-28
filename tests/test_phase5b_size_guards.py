"""Faza 5b: garduri de dimensiune — push-ul nu mai poate fi respins.

Run-ul night_full #230 a pierdut recensământul pentru că
models/price_model.joblib ajunsese la 101,71 MB (limita GitHub: 100 MB).
Testele de aici fixează comportamentul: salvare comprimată, reantrenare
mai mică peste prag, păstrarea modelului anterior peste limita dură,
compactare DB cu arhivarea descrierilor vechi.
"""

import os
import sqlite3

import numpy as np
import pandas as pd
import pytest

from artifact_guard import save_joblib_guarded, scan_oversized_artifacts


def _payload(mb):
    # Date incompresibile, ca dimensiunea să fie previzibilă.
    rng = np.random.default_rng(42)
    return {"blob": rng.bytes(int(mb * 1024 * 1024))}


def test_save_compressed_under_threshold(tmp_path):
    path = str(tmp_path / "model.joblib")
    result = save_joblib_guarded({"blob": b"x" * (5 * 1024 * 1024)}, path,
                                 max_mb=1.0)
    assert result["saved"] is True
    assert result["size_mb"] < 1.0  # comprimat, nu 5 MB


def test_shrink_ladder_until_fits(tmp_path):
    path = str(tmp_path / "model.joblib")
    sizes = iter([_payload(3), _payload(0.5)])
    result = save_joblib_guarded(
        _payload(6), path, shrink=lambda: next(sizes, None), max_mb=1.0)
    assert result["saved"] is True
    assert result["attempts"] == 3
    assert os.path.getsize(path) < 1024 * 1024


def test_keeps_previous_over_hard_limit(tmp_path):
    path = str(tmp_path / "model.joblib")
    save_joblib_guarded({"ok": True}, path, max_mb=1.0)
    before = open(path, "rb").read()
    result = save_joblib_guarded(_payload(3), path, max_mb=1.0,
                                 hard_limit_mb=2.0)
    assert result["saved"] is False
    assert result["kept_previous"] is True
    assert result["rejected_size_mb"] > 2.0
    assert open(path, "rb").read() == before
    assert not os.path.exists(path + ".tmp")


def test_no_previous_over_hard_limit_saves_nothing(tmp_path):
    path = str(tmp_path / "model.joblib")
    result = save_joblib_guarded(_payload(3), path, max_mb=1.0,
                                 hard_limit_mb=2.0)
    assert result["saved"] is False
    assert not os.path.exists(path)


def test_scan_oversized(tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "big.joblib").write_bytes(b"x" * (2 * 1024 * 1024))
    (tmp_path / "models" / "small.json").write_text("{}")
    scan = scan_oversized_artifacts(roots=[str(tmp_path / "models")],
                                    warn_mb=1.0, hard_limit_mb=1.5)
    assert scan["checked"] == 2
    assert len(scan["oversized"]) == 1
    assert scan["oversized"][0]["over_hard_limit"] is True


def _make_db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE listings (car_id TEXT PRIMARY KEY, description TEXT, "
        "is_active INTEGER, last_seen TEXT)")
    conn.executemany(
        "INSERT INTO listings VALUES (?, ?, ?, ?)",
        [
            ("old-inactive", "descriere veche " * 200, 0, "2020-01-01"),
            ("recent-inactive", "descriere recenta", 0, "2999-01-01"),
            ("active", "descriere activa", 1, "2020-01-01"),
        ],
    )
    conn.commit()
    conn.close()


def test_archive_old_descriptions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db_path = str(tmp_path / "cars.db")
    _make_db(db_path)
    from db_optimizer import archive_old_descriptions

    result = archive_old_descriptions(db_path, archive_dir=str(tmp_path / "archive"))
    assert result["archived"] == 1
    archived = pd.read_parquet(tmp_path / "archive" / "descriptions_inactive.parquet")
    assert list(archived["car_id"]) == ["old-inactive"]
    conn = sqlite3.connect(db_path)
    rows = dict(conn.execute("SELECT car_id, description FROM listings"))
    conn.close()
    assert rows["old-inactive"] is None
    assert rows["recent-inactive"] == "descriere recenta"
    assert rows["active"] == "descriere activa"
    # Idempotent: a doua rulare nu mai are ce arhiva.
    assert archive_old_descriptions(
        db_path, archive_dir=str(tmp_path / "archive"))["archived"] == 0


def test_compact_database_shrinks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db_path = str(tmp_path / "cars.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)",
                     [("y" * 5000,) for _ in range(2000)])
    conn.commit()
    conn.execute("DELETE FROM t")
    conn.commit()
    conn.close()
    from db_optimizer import compact_database, db_size_report

    result = compact_database(db_path)
    assert result["final_size_mb"] < result["initial_size_mb"] / 2
    report = db_size_report(db_path, warn_mb=0.001)
    assert report["over_warn_threshold"] is True
    assert report["largest_tables"]


def test_rf_ladder_is_bounded():
    from main import RF_COMPLEXITY_LADDER

    assert RF_COMPLEXITY_LADDER[0][0] <= 150
    sizes = [n * d for n, d, _leaf in RF_COMPLEXITY_LADDER]
    assert sizes == sorted(sizes, reverse=True)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
