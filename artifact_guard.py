# FILE: artifact_guard.py
"""
Gard de dimensiune pentru artefactele comise în repo (modele, DB, rezultate).

GitHub respinge push-ul la fișiere de 100 MB sau mai mari. Run-ul night_full
#230 a colectat recensământul 1h18m, dar push-ul a fost respins pentru că
models/price_model.joblib ajunsese la 101,71 MB — și toate rezultatele
run-ului (checkpoint, snapshot, agregate) s-au pierdut odată cu runner-ul.

Regulile de aici, aplicate la fiecare salvare de model și la finalul
pipeline-ului:
- modelele se salvează comprimat (joblib compress=3), atomic, via fișier
  temporar;
- dacă fișierul depășește pragul sigur (implicit 80 MB), se reantrenează
  mai mic prin callback-ul `shrink` (scară de complexitate descrescătoare);
- niciodată nu rămâne pe disc un model nou peste limita dură (90 MB):
  în cel mai rău caz se păstrează modelul anterior;
- la finalul pipeline-ului, toate fișierele din data/, models/, results/
  sunt verificate și cele peste prag sunt raportate zgomotos în log.
"""

import os
from typing import Any, Callable, Dict, Iterable, Optional

import joblib

MB = 1024 * 1024
# Prag sigur: peste el reantrenăm mai mic. Limita dură: peste ea nu salvăm
# niciodată un fișier nou (GitHub respinge la 100 MB; păstrăm marjă).
MAX_ARTIFACT_MB = float(os.environ.get("ARTIFACT_MAX_MB") or 80)
HARD_LIMIT_MB = float(os.environ.get("ARTIFACT_HARD_LIMIT_MB") or 90)
JOBLIB_COMPRESS = 3


def file_size_mb(path: str) -> float:
    try:
        return os.path.getsize(path) / MB
    except OSError:
        return 0.0


def save_joblib_guarded(
    payload: Any,
    path: str,
    shrink: Optional[Callable[[], Any]] = None,
    max_mb: float = MAX_ARTIFACT_MB,
    hard_limit_mb: float = HARD_LIMIT_MB,
    compress: int = JOBLIB_COMPRESS,
) -> Dict[str, Any]:
    """Salvează `payload` comprimat și atomic, fără a depăși limita dură.

    Dacă rezultatul depășește `max_mb` și există callback `shrink`, acesta e
    apelat repetat (fiecare apel întoarce un payload mai mic, ex. model
    reantrenat cu mai puțini arbori) până când fișierul încape sau callback-ul
    întoarce None. Dacă nici atunci nu încape sub `hard_limit_mb`, fișierul
    existent la `path` rămâne neatins (modelul anterior) și rezultatul are
    saved=False — pipeline-ul continuă, push-ul nu mai poate fi respins
    din cauza acestui fișier.
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = path + ".tmp"
    attempts = 0
    current = payload
    while True:
        attempts += 1
        joblib.dump(current, tmp_path, compress=compress)
        size_mb = file_size_mb(tmp_path)
        if size_mb <= max_mb:
            os.replace(tmp_path, path)
            return {"path": path, "size_mb": round(size_mb, 2), "saved": True,
                    "kept_previous": False, "attempts": attempts}
        smaller = shrink() if shrink is not None else None
        if smaller is None:
            break
        current = smaller
        print(f"    [!] {path}: {size_mb:.1f} MB > pragul de {max_mb:.0f} MB; "
              f"reantrenăm mai mic (încercarea {attempts + 1})...")

    # Nu a încăput sub pragul sigur nici după reantrenări.
    if size_mb <= hard_limit_mb and not os.path.exists(path):
        # Fără model anterior, un fișier între prag și limita dură e mai
        # bun decât niciun model — dar rămâne sub limita GitHub.
        os.replace(tmp_path, path)
        print(f"    [!] {path}: salvat la {size_mb:.1f} MB (peste pragul de "
              f"{max_mb:.0f} MB, sub limita dură de {hard_limit_mb:.0f} MB).")
        return {"path": path, "size_mb": round(size_mb, 2), "saved": True,
                "kept_previous": False, "attempts": attempts}
    os.remove(tmp_path)
    previous_mb = file_size_mb(path)
    print(f"    [!] {path}: modelul nou ar fi {size_mb:.1f} MB "
          f"(> {max_mb:.0f} MB); păstrăm modelul anterior "
          f"({previous_mb:.1f} MB) ca push-ul să nu fie respins.")
    return {"path": path, "size_mb": round(previous_mb, 2), "saved": False,
            "kept_previous": os.path.exists(path), "attempts": attempts,
            "rejected_size_mb": round(size_mb, 2)}


def scan_oversized_artifacts(
    roots: Iterable[str] = ("data", "models", "results"),
    warn_mb: float = MAX_ARTIFACT_MB,
    hard_limit_mb: float = HARD_LIMIT_MB,
) -> Dict[str, Any]:
    """Raportează fișierele comise care se apropie de limita GitHub (100 MB).

    Întoarce {"oversized": [{path, size_mb, over_hard_limit}], "checked": n}.
    Nu șterge nimic: decizia de curățare aparține codului care produce
    fișierul (gardurile de salvare), aici doar facem problema vizibilă în
    log înainte ca push-ul să eșueze.
    """
    oversized = []
    checked = 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                fpath = os.path.join(dirpath, name)
                checked += 1
                size_mb = file_size_mb(fpath)
                if size_mb > warn_mb:
                    oversized.append({
                        "path": fpath,
                        "size_mb": round(size_mb, 2),
                        "over_hard_limit": size_mb > hard_limit_mb,
                    })
    oversized.sort(key=lambda item: -item["size_mb"])
    return {"oversized": oversized, "checked": checked,
            "warn_mb": warn_mb, "hard_limit_mb": hard_limit_mb}
