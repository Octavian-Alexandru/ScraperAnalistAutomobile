# FILE: collection_config.py
"""
Configurația colectării „recensământ" (census): banda de preț urmărită și
parametrii de politețe / reluare ai motorului din `census.py`.

Toate valorile se pot suprascrie din variabile de mediu, fără modificări de
cod (util în GitHub Actions / cron):

- ``PRICE_MIN_EUR`` / ``PRICE_MAX_EUR`` — banda de preț (EUR), implicit
  1000–15000. Doar anunțurile din bandă ajung în baza de date la recensământ.
- ``CENSUS_MAX_PAGES_PER_RUN`` — plafon de pagini per platformă, per rulare
  (implicit 120). Recensământul se reia din checkpoint la rularea următoare.
- ``CENSUS_PAGE_CONCURRENCY`` — pagini descărcate simultan, implicit 3,
  limitat forțat la intervalul 1–3 (politețe față de site-uri).
- ``CENSUS_PAGE_DELAY_MIN`` / ``CENSUS_PAGE_DELAY_MAX`` — pauza aleatoare
  (secunde) între loturile de pagini, implicit 1.0–2.5.
- ``CENSUS_CHECKPOINT_PATH`` — fișierul JSON de checkpoint, implicit
  ``results/census_checkpoint.json``.
- ``CENSUS_SNAPSHOT_DIR`` (sau ``SNAPSHOT_DIR``) — directorul de snapshot-uri,
  implicit ``results/snapshots``.

Valorile invalide din mediu cad înapoi pe implicit, nu crapă importul.
"""

import os
from typing import Any, Dict, Iterable, List, Optional, Tuple


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        return float(default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        return int(float(str(raw).replace(",", ".")))
    except (TypeError, ValueError):
        return int(default)


# --- Banda de preț (EUR) -----------------------------------------------------
PRICE_MIN_EUR: float = _env_float("PRICE_MIN_EUR", 1000.0)
PRICE_MAX_EUR: float = _env_float("PRICE_MAX_EUR", 15000.0)
# O bandă inversată din mediu ar goli recensământul în tăcere; o corectăm.
if PRICE_MAX_EUR < PRICE_MIN_EUR:
    PRICE_MIN_EUR, PRICE_MAX_EUR = PRICE_MAX_EUR, PRICE_MIN_EUR

# --- Politețe / plafon per rulare --------------------------------------------
CENSUS_MAX_PAGES_PER_RUN: int = max(1, _env_int("CENSUS_MAX_PAGES_PER_RUN", 120))
CENSUS_PAGE_CONCURRENCY: int = min(3, max(1, _env_int("CENSUS_PAGE_CONCURRENCY", 3)))
CENSUS_PAGE_DELAY_MIN: float = max(0.0, _env_float("CENSUS_PAGE_DELAY_MIN", 1.0))
CENSUS_PAGE_DELAY_MAX: float = max(
    CENSUS_PAGE_DELAY_MIN, _env_float("CENSUS_PAGE_DELAY_MAX", 2.5)
)

# --- Căi de stare --------------------------------------------------------------
CHECKPOINT_PATH: str = (
    os.environ.get("CENSUS_CHECKPOINT_PATH") or "results/census_checkpoint.json"
)
SNAPSHOT_DIR: str = (
    os.environ.get("CENSUS_SNAPSHOT_DIR")
    or os.environ.get("SNAPSHOT_DIR")
    or "results/snapshots"
)


def band_bounds() -> Tuple[float, float]:
    """Banda configurată (lo, hi), citită la apel — sursa unică de adevăr.

    Raportul zilnic, interogările de scăderi/cross-platform/lichiditate/
    import și agregatele de evoluție filtrează toate prin aceste limite,
    nu prin constante duplicate (1000/15000/500/80000) împrăștiate în cod.
    """
    return float(PRICE_MIN_EUR), float(PRICE_MAX_EUR)


def in_price_band(
    price_eur: Optional[float],
    lo: Optional[float] = None,
    hi: Optional[float] = None,
) -> bool:
    """True dacă prețul (deja convertit în EUR) e în banda [lo, hi] inclusiv.

    ``lo``/``hi`` lipsă înseamnă banda configurată (PRICE_MIN_EUR /
    PRICE_MAX_EUR, citite la apel, ca monkeypatch-ul / reload-ul să conteze).
    Preț lipsă, ne-numeric sau <= 0 nu e niciodată în bandă.
    """
    if price_eur is None:
        return False
    try:
        price = float(price_eur)
    except (TypeError, ValueError):
        return False
    if price <= 0:
        return False
    low = PRICE_MIN_EUR if lo is None else float(lo)
    high = PRICE_MAX_EUR if hi is None else float(hi)
    return low <= price <= high


def filter_records_band(
    records: Iterable[Dict[str, Any]],
    lo: Optional[float] = None,
    hi: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Împarte înregistrările în (păstrate în bandă, număr în afara benzii).

    Conversia în EUR se face cu `db_helper.normalize_price_eur(price,
    currency)` (import leneș, ca importul acestui modul să rămână ușor).
    Înregistrările fără preț valid (lipsă / 0 / ne-numeric) contează ca
    în afara benzii — nu le salvăm „pe încredere".
    """
    from db_helper import normalize_price_eur

    kept: List[Dict[str, Any]] = []
    out_of_band = 0
    for record in records or []:
        if not isinstance(record, dict):
            out_of_band += 1
            continue
        price_eur = normalize_price_eur(
            record.get("price"), record.get("currency") or "EUR"
        )
        if in_price_band(price_eur, lo, hi):
            kept.append(record)
        else:
            out_of_band += 1
    return kept, out_of_band
