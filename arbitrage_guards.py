# FILE: arbitrage_guards.py
"""
Gărzi P0 de calitate a arbitrajului (după faza 10 / sanity ROI 25%).

Problemele prinse în rapoarte, pe care ROI-ul singur nu le vede:
1. Costul de import lipsea din profitul surselor externe (Otomoto PL,
   Willhaben AT, AutoScout24 DE/AT): profit supraestimat cu ~1.100 €.
2. Km din descriere/titlu contrazice câmpul structurat (Passat Variant
   2023: câmp 25.800 km, descriere 258.000 km — zero lipsă; Volvo V40
   D3: titlu 169k, descriere 156k) -> evaluarea ML e pe rulaj greșit.
3. Preț-anomalie față de comparabilele aceleiași surse/model/an
   (Qashqai Tekna+ 2022 și Sorento PHEV 2021 din PL, ambele 11.236 €):
   probabil avarie/scam, nu chilipir.
4. Valoarea ML peste percentila 75 a comparabilelor reale din DB:
   modelul supraevaluează, profitul e fictiv.

Funcțiile de decizie sunt pure (primesc prețurile comparabilelor);
interogarea DB e separată (`get_comparable_prices`), ca testele să nu
depindă de baza reală.
"""

import re
import sqlite3
import statistics
from typing import Any, Dict, List, Optional

# Surse externe cunoscute -> țară de origine implicită (când coloana
# country lipsește din anunț). AutoUncle/OLX/Autovit etc. sunt RO.
EXTERNAL_SOURCE_COUNTRIES = {
    "otomoto": "PL",
    "willhaben": "AT",
    "autoscout24": "DE",
    "mobile_de": "DE",
    "mobilede": "DE",
}

# Praguri P0.
KM_STRUCTURED_MAX_DIFF_PCT = 10.0   # mențiune vs câmp structurat
KM_TITLE_DESC_MAX_DIFF_PCT = 5.0    # titlu vs descriere (169k vs 156k = 7,7%)
KM_MIN_DIFF_ABS = 2000              # sub atât e rotunjire/actualizare
PRICE_ANOMALY_MAX_RATIO = 0.60      # preț < 60% din mediana comparabilelor
MIN_COMPARABLES = 5                 # sub atât mediana/p75 nu sunt dovadă
ML_CAP_PERCENTILE = 75
SHORT_DESCRIPTION_CHARS = 80
# Penalizare Deal Score la preț-anomalie cu anunț sărac în informații.
PENALTY_SHORT_DESCRIPTION = 10
PENALTY_NO_VIN = 5


def resolve_origin_country(source: Optional[str] = None,
                           country: Optional[str] = None) -> Optional[str]:
    """Țara de origine dacă anunțul e extern, altfel None (domestic RO).

    Țara explicită din anunț bate sursa: un AutoScout24 din AT rămâne AT,
    un anunț RO pe orice platformă nu plătește import.
    """
    cc = str(country or "").strip().upper()
    if cc and cc not in ("RO", "ROMANIA", "ROMÂNIA", "NAN", "NONE"):
        return cc
    if cc in ("RO", "ROMANIA", "ROMÂNIA"):
        return None
    return EXTERNAL_SOURCE_COUNTRIES.get(str(source or "").strip().lower())


def import_cost_eur(source: Optional[str] = None,
                    country: Optional[str] = None,
                    location: Optional[str] = None,
                    asked_price: float = 10000.0) -> float:
    """Costul de import (transport + RAR/acte) pentru surse externe, 0 intern.

    Refolosește import_cost_calculator și ia scenariul prudent (cel mai
    scump dintre „pe roți" și platformă): profitul din raport nu trebuie
    să depindă de ipoteza optimistă de transport. Pentru PL iese
    ~1.160 €, pentru DE ~1.200-1.300 €, AT ~1.050 €.
    """
    origin = resolve_origin_country(source, country)
    if not origin:
        return 0.0
    from import_cost_calculator import calculate_import_costs

    costs = calculate_import_costs(
        country_code=origin,
        city_or_zip=location,
        car_purchase_price_eur=float(asked_price or 10000.0),
    )
    scenarios = costs["scenarios"]
    return round(max(
        scenarios["personal_trip"]["total_cost_eur"],
        scenarios["platform_transport"]["total_cost_eur"],
    ), 2)


# ---------------------------------------------------------------------------
# Parsare km din text liber (titlu/descriere, RO/DE/PL/EN)
# ---------------------------------------------------------------------------

# Număr cu separatori de mii (258.000 / 258 000 / 258,000 / 258000)
# urmat de unitate km; sau formă scurtă 169k / 169,5k (cu sau fără km).
_KM_PATTERNS = [
    re.compile(
        r"(?<!\d)(\d{1,3}(?:[.\s\u00a0,]\d{3})+|\d{4,6})\s*(?:km|kilometri|kilometrów|kilometrow)\b(?!\s*/\s*h)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!\d)(\d{2,3}(?:[.,]\d)?)\s*k\s*(?:km|kilometri)?\b(?!\s*/\s*h)",
        re.IGNORECASE,
    ),
]
# Etichete de rulaj urmate de număr fără unitate („przebieg: 258000").
_KM_LABEL_RE = re.compile(
    r"(?:przebieg|rulaj|mileage|laufleistung|kilometraj|km\s*parcur[șs]i)"
    r"\D{0,15}?(\d{1,3}(?:[.\s\u00a0,]\d{3})+|\d{4,6})(?!\d)",
    re.IGNORECASE,
)


def _parse_km_number(raw: str, short_k: bool = False) -> Optional[int]:
    text = raw.strip().replace("\u00a0", " ")
    try:
        if short_k:
            return int(round(float(text.replace(",", ".")) * 1000))
        return int(re.sub(r"[.\s,]", "", text))
    except ValueError:
        return None


def parse_km_mentions(text: Optional[str]) -> List[int]:
    """Toate mențiunile plauzibile de rulaj (km) dintr-un text.

    Ignoră vitezele (km/h) și valorile în afara 1.000–600.000 km.
    """
    if not text:
        return []
    text = str(text)
    mentions: List[int] = []
    for idx, pattern in enumerate(_KM_PATTERNS):
        for m in pattern.finditer(text):
            value = _parse_km_number(m.group(1), short_k=(idx == 1))
            if value and 1000 <= value <= 600000 and value not in mentions:
                mentions.append(value)
    for m in _KM_LABEL_RE.finditer(text):
        value = _parse_km_number(m.group(1))
        if value and 1000 <= value <= 600000 and value not in mentions:
            mentions.append(value)
    return mentions


def _diff_pct(a: float, b: float) -> float:
    return abs(a - b) / max(a, b) * 100.0 if max(a, b) > 0 else 0.0


def km_discrepancy(structured_km: Optional[float] = None,
                   title: Optional[str] = None,
                   description: Optional[str] = None) -> Optional[str]:
    """Motiv de verificare manuală dacă rulajele se contrazic, altfel None.

    - mențiune (titlu/descriere) vs câmp structurat: >10% (prinde și
      cazul ~10×, zero lipsă la extracție);
    - titlu vs descriere: >5% (Volvo V40: 169k vs 156k = 7,7% — sub
      pragul de 10%, dar tot semn că unul din ele e greșit).
    """
    title_km = parse_km_mentions(title)
    desc_km = parse_km_mentions(description)

    if structured_km:
        structured = float(structured_km)
        for mention in title_km + desc_km:
            if (abs(mention - structured) >= KM_MIN_DIFF_ABS
                    and _diff_pct(mention, structured) > KM_STRUCTURED_MAX_DIFF_PCT):
                ratio = max(mention, structured) / min(mention, structured)
                extra = " (~10×, probabil zero lipsă)" if ratio >= 5 else ""
                return (
                    f"km inconsistent: câmp {structured:,.0f} vs text "
                    f"{mention:,.0f} km{extra} — verificare manuală"
                )
    for t_km in title_km:
        for d_km in desc_km:
            if (abs(t_km - d_km) >= KM_MIN_DIFF_ABS
                    and _diff_pct(t_km, d_km) > KM_TITLE_DESC_MAX_DIFF_PCT):
                return (
                    f"km inconsistent: titlu {t_km:,.0f} vs descriere "
                    f"{d_km:,.0f} km — verificare manuală"
                )
    return None


# ---------------------------------------------------------------------------
# Comparabile reale din DB + statistici
# ---------------------------------------------------------------------------

def _title_matches(title: str, brand: str, model: str) -> bool:
    tokens = set(re.findall(r"[a-z0-9]+", str(title).lower()))
    needed = re.findall(r"[a-z0-9]+", f"{brand} {model}".lower())
    return bool(needed) and all(t in tokens for t in needed)


def get_comparable_prices(db_path: str, brand: str, model: str, year: int,
                          mileage_km: Optional[float] = None,
                          km_band_pct: Optional[float] = None,
                          source: Optional[str] = None,
                          year_window: int = 1,
                          exclude_car_id: Optional[str] = None) -> List[float]:
    """Prețurile comparabilelor active reale (același model, an ±window).

    Fără plafonul benzii de colectare: comparabilele peste 15.000 € sunt
    tocmai dovada că un Qashqai 2022 la 11.236 € e anomalie. Cu
    `source`, doar aceeași sursă; cu `km_band_pct`, rulaj în ±bandă.
    """
    if not brand or not model or not year:
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            query = """
                SELECT car_id, title, price_eur, mileage_km
                FROM listings
                WHERE is_active = 1
                  AND title LIKE ? AND title LIKE ?
                  AND year BETWEEN ? AND ?
                  AND price_eur BETWEEN 1000 AND 180000
            """
            params: List[Any] = [
                f"%{str(brand).strip()}%", f"%{str(model).strip()}%",
                int(year) - year_window, int(year) + year_window,
            ]
            if source:
                query += " AND source = ?"
                params.append(source)
            rows = [dict(r) for r in conn.execute(query, params).fetchall()]
        finally:
            conn.close()
    except Exception:
        return []

    prices = []
    for r in rows:
        if exclude_car_id and r.get("car_id") == exclude_car_id:
            continue
        if not _title_matches(r["title"], brand, model):
            continue
        if mileage_km and km_band_pct:
            km = r.get("mileage_km")
            if not km or abs(float(km) - float(mileage_km)) > float(mileage_km) * km_band_pct:
                continue
        if r.get("price_eur"):
            prices.append(float(r["price_eur"]))
    return sorted(prices)


def comparable_prices_cached(cache: Dict, db_path: str, brand: str,
                             model: str, year: int, **kwargs) -> List[float]:
    """get_comparable_prices cu cache per rulare (raportul evaluează
    sute de candidați; aceeași interogare LIKE nu se repetă)."""
    km = kwargs.get("mileage_km")
    key = (
        str(brand).lower(), str(model).lower(), int(year),
        kwargs.get("source"), kwargs.get("year_window", 1),
        kwargs.get("km_band_pct"),
        int(km // 10000) if km else None,
        kwargs.get("exclude_car_id"),
    )
    if key not in cache:
        cache[key] = get_comparable_prices(db_path, brand, model, year, **kwargs)
    return cache[key]


def percentile(prices: List[float], pct: float) -> Optional[float]:
    """Percentila cu interpolare liniară (ca numpy.percentile implicit)."""
    if not prices:
        return None
    ordered = sorted(prices)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def has_vin(vin: Optional[str] = None, *texts: Optional[str]) -> bool:
    if vin and str(vin).strip().lower() not in ("", "nan", "none"):
        return True
    joined = " ".join(str(t or "") for t in texts)
    try:
        from vin_checker import extract_vin_from_text

        return bool(extract_vin_from_text(joined))
    except Exception:
        return bool(re.search(r"\b[A-HJ-NPR-Z0-9]{17}\b", joined))


# ---------------------------------------------------------------------------
# Evaluarea completă a gărzilor pentru un candidat
# ---------------------------------------------------------------------------

def evaluate_guards(title: Optional[str] = None,
                    description: Optional[str] = None,
                    structured_km: Optional[float] = None,
                    price: Optional[float] = None,
                    predicted_price: Optional[float] = None,
                    vin: Optional[str] = None,
                    same_source_prices: Optional[List[float]] = None,
                    comparable_prices: Optional[List[float]] = None,
                    ) -> Dict[str, Any]:
    """Aplică gărzile P0 unui candidat de arbitraj.

    Returnează:
    - manual_reasons: motive de verificare manuală (km inconsistent,
      preț-anomalie) — candidatul iese din Top 5 și din alerte;
    - flags: semnalări vizibile fără retrogradare (plafon ML aplicat);
    - capped_predicted_price: valoarea ML plafonată la p75 comparabile;
    - score_penalty: puncte scăzute din Deal Score (descriere foarte
      scurtă / fără VIN, doar la preț-anomalie).
    """
    manual_reasons: List[str] = []
    flags: List[str] = []
    penalty = 0

    km_reason = km_discrepancy(structured_km, title, description)
    if km_reason:
        manual_reasons.append(km_reason)

    # Preț-anomalie față de comparabilele aceleiași surse/model/an.
    anomaly = None
    if price and same_source_prices and len(same_source_prices) >= MIN_COMPARABLES:
        median = statistics.median(same_source_prices)
        if median > 0 and float(price) < PRICE_ANOMALY_MAX_RATIO * median:
            anomaly = {"median": median, "samples": len(same_source_prices)}
            manual_reasons.append(
                f"preț-anomalie: {float(price):,.0f} € < 60% din mediana "
                f"comparabilelor aceleiași surse ({median:,.0f} €, "
                f"{len(same_source_prices)} anunțuri) — risc avarie/scam, "
                "verificare VIN"
            )
            desc_len = len(str(description or "").strip())
            if desc_len < SHORT_DESCRIPTION_CHARS:
                penalty += PENALTY_SHORT_DESCRIPTION
                manual_reasons.append(
                    f"descriere foarte scurtă ({desc_len} caractere) la preț-anomalie"
                )
            if not has_vin(vin, title, description):
                penalty += PENALTY_NO_VIN
                manual_reasons.append("fără VIN la preț-anomalie")

    # Plafon ML: valoarea estimată nu depășește p75 al comparabilelor
    # reale (același model, an ±1, km ±30% — selecția e a apelantului).
    capped = predicted_price
    ml_cap = None
    if predicted_price and comparable_prices and len(comparable_prices) >= MIN_COMPARABLES:
        p75 = percentile(comparable_prices, ML_CAP_PERCENTILE)
        if p75 and float(predicted_price) > p75:
            ml_cap = p75
            capped = round(p75, 2)
            flags.append(
                f"valoare ML plafonată la p75 comparabile: "
                f"{float(predicted_price):,.0f} € → {p75:,.0f} € "
                f"({len(comparable_prices)} comparabile reale)"
            )

    return {
        "manual_reasons": manual_reasons,
        "flags": flags,
        "capped_predicted_price": capped,
        "ml_cap_eur": ml_cap,
        "price_anomaly": anomaly,
        "score_penalty": penalty,
    }
