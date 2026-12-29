# FILE: cross_platform_matcher.py
"""
Sistem de Comparare Cross-Platform (Same Car, Different Price).
Detectează dacă aceeași mașină este listată simultan pe două platforme
la prețuri diferite.

Potrivirea e strictă (faza 6): aceeași marcă + cheie de model normalizată
(XC60 != XC90, Seria 2 != Seria 4 — primele două cuvinte ale titlului nu
ajung), an ±1, kilometraj ±20%, același combustibil, cilindree din titlu
egală când ambele o declară. Diferența raportată e plafonată la 40% din
prețul mare: peste, aproape sigur sunt mașini diferite sau o eroare de
preț, nu o oportunitate. Fiecare potrivire poartă un marcaj de încredere.

Faza 8: candidatul se alege după apropierea de identitate (km, an, titlu),
NU după diferența maximă de preț — alegerea pe diferență maximă împingea
sistematic perechile la plafonul de -40% (toate cele 5 din raportul
run-ului #235 erau exact la -40,0%, mașini generice diferite). Cu cât
economia pretinsă e mai mare, cu atât dovada de identitate cerută e mai
puternică: peste 25% cerem același an, km ±2%, cilindree declarată egală
și titluri distinctive suprapuse.
"""

import re
import sys
import unicodedata

import pandas as pd

from db_helper import get_connection, DB_PATH

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

# Mărci din două cuvinte (după normalizare, fără cratimă).
_MULTIWORD_BRANDS = {
    ("mercedes", "benz"): "mercedes-benz",
    ("land", "rover"): "land-rover",
    ("alfa", "romeo"): "alfa-romeo",
    ("aston", "martin"): "aston-martin",
}
_BRAND_ALIASES = {"vw": "volkswagen", "mercedes": "mercedes-benz"}
# Tokeni de model care cer cifra următoare ca să identifice modelul.
_MODEL_PREFIXES = {"xc", "seria", "series", "clasa", "class", "s", "v", "x"}
_FUEL_ALIASES = {
    "benzina": "benzina", "gasoline": "benzina", "petrol": "benzina",
    "diesel": "diesel", "electric": "electric", "electrica": "electric",
    "hybrid": "hybrid", "hibrid": "hybrid", "gpl": "gpl", "lpg": "gpl",
}
MAX_CREDIBLE_SAVINGS_PCT = 40.0
# Tokeni care schimbă identitatea mașinii: caroserie + propulsie/performance.
# Raportul din 29.12.2026 încă potrivea „Audi A5 Limousine" cu „Audi A5
# Cabrio" și „Porsche Cayenne" cu „Cayenne Turbo E-Hybrid" — același model
# pe hârtie, mașini diferite în realitate. Dacă mulțimile diferă (inclusiv
# când o parte declară tokenul și cealaltă nu), perechea e respinsă:
# preferăm un fals negativ decât o „oportunitate" inventată.
_DISTINGUISHING_TOKENS = {
    "cabrio", "cabriolet", "coupe", "limousine", "sedan", "berlina",
    "hatchback", "estate", "combi", "kombi", "touring", "avant",
    "variant", "roadster", "spider", "pickup", "hybrid", "hibrid",
    "turbo", "amg",
}


def distinguishing_tokens(title) -> set:
    """Tokenii de caroserie/propulsie declarați în titlu."""
    return {t for t in _tokens(title) if t in _DISTINGUISHING_TOKENS}


def _tokens(title) -> list:
    text = unicodedata.normalize("NFKD", str(title or "").lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", text)


def brand_model_key(title):
    """(marcă, cheie model) normalizate strict, sau (None, None)."""
    tokens = _tokens(title)
    if len(tokens) < 2:
        return None, None
    if tuple(tokens[:2]) in _MULTIWORD_BRANDS:
        brand = _MULTIWORD_BRANDS[tuple(tokens[:2])]
        rest = tokens[2:]
    else:
        brand = _BRAND_ALIASES.get(tokens[0], tokens[0])
        rest = tokens[1:]
    if not rest:
        return brand, None
    first = rest[0]
    # „XC 60", „Seria 2", „Clasa C": modelul e prefixul + tokenul următor.
    if first in _MODEL_PREFIXES and len(rest) > 1:
        return brand, f"{first}{rest[1]}"
    # „A6", „XC60", „Golf 7": token scurt cu cifră sau al doilea token
    # scurt numeric/alfa-numeric face parte din identitatea modelului.
    # „Octavia 1.6" -> tokenii 1,6 sunt cilindree, nu generație de model.
    is_displacement = (
        len(rest) > 2 and len(rest[1]) == 1 and rest[1].isdigit()
        and len(rest[2]) == 1 and rest[2].isdigit()
    )
    if len(rest) > 1 and len(rest[1]) <= 3 and any(c.isdigit() for c in rest[1]) and not is_displacement:
        return brand, f"{first}{rest[1]}"
    return brand, first


def _fuel_key(raw) -> str:
    tokens = _tokens(raw)
    return _FUEL_ALIASES.get(tokens[0], tokens[0]) if tokens else ""


def _displacement(title):
    """Cilindreea declarată în titlu (1.6, 2.0...), sau None."""
    m = re.search(r"\b([0-9])[.,]([0-9])\b", str(title or ""))
    return float(f"{m.group(1)}.{m.group(2)}") if m else None


def _pair_confidence(a, b) -> str:
    km_diff_pct = abs(a["mileage_km"] - b["mileage_km"]) / max(a["mileage_km"], b["mileage_km"]) * 100
    if a["year"] == b["year"] and km_diff_pct <= 2:
        return "ridicată"
    if abs(a["year"] - b["year"]) <= 1 and km_diff_pct <= 10:
        return "medie"
    return "scăzută"


# Tokeni generici care nu identifică o mașină anume în titlu.
_GENERIC_TITLE_TOKENS = {
    "tdi", "cdti", "dci", "hdi", "diesel", "benzina", "gasoline", "petrol",
    "hybrid", "hibrid", "electric", "automat", "manual", "automatik",
    "second", "hand", "euro", "cp", "ps", "kw", "km", "an", "pret",
}


def _distinctive_title_tokens(title) -> set:
    return {
        t for t in _tokens(title)
        if len(t) >= 3 and not t.isdigit() and t not in _GENERIC_TITLE_TOKENS
    }


def _title_overlap(a, b) -> float:
    """Suprapunerea Jaccard a tokenilor distinctivi din titluri (0..1)."""
    ta, tb = _distinctive_title_tokens(a["title"]), _distinctive_title_tokens(b["title"])
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _identity_distance(a, b) -> float:
    """Distanță de identitate: mai mică = mai probabil aceeași mașină."""
    km_max = max(a["mileage_km"], b["mileage_km"])
    km_diff_pct = abs(a["mileage_km"] - b["mileage_km"]) / km_max * 100
    return (
        km_diff_pct
        + abs(int(a["year"]) - int(b["year"])) * 10
        - _title_overlap(a, b) * 20
    )


def _evidence_ok(cheap, expensive, savings_pct: float) -> bool:
    """Dovadă de identitate proporțională cu economia pretinsă.

    O diferență de 40% între „aceeași mașină" e extraordinară și cere
    dovadă extraordinară; perechile generice din raportul #235 (an ±1,
    km ±20%, titluri diferite) nu trec poarta de peste 25%.
    """
    km_max = max(cheap["mileage_km"], expensive["mileage_km"])
    km_diff_pct = abs(cheap["mileage_km"] - expensive["mileage_km"]) / km_max * 100
    if savings_pct > 25:
        d1, d2 = cheap["displacement"], expensive["displacement"]
        return (
            int(cheap["year"]) == int(expensive["year"])
            and km_diff_pct <= 2
            and bool(d1 and d2 and abs(d1 - d2) <= 0.05)
            and _title_overlap(cheap, expensive) >= 0.5
        )
    if savings_pct > 15:
        return km_diff_pct <= 10
    return True


def find_cross_platform_duplicates(
    min_price_diff_eur: float = 300.0,
    db_path: str = DB_PATH,
    max_savings_pct: float = MAX_CREDIBLE_SAVINGS_PCT,
) -> pd.DataFrame:
    """Mașini identice pe platforme diferite, cu diferență credibilă de preț.

    Ambele prețuri trebuie să fie în banda de colectare (collection_config):
    perechile istorice peste bandă (Porsche Cayenne 117.532 vs 165.990 €
    în raportul din 29.12.2026) nu mai apar.
    """
    from collection_config import band_bounds

    price_min, price_max = band_bounds()
    query = """
        SELECT
            car_id, source, url, title, price_eur, year, mileage_km,
            location, fuel_type, seller, first_seen, last_seen
        FROM listings
        WHERE is_active = 1
          AND price_eur BETWEEN ? AND ?
          AND year >= 2010
          AND mileage_km IS NOT NULL
          AND mileage_km > 1000
    """
    with get_connection(db_path) as conn:
        df = pd.read_sql_query(query, conn, params=(price_min, price_max))
    if df.empty or len(df) < 2:
        return pd.DataFrame()

    df["brand"], df["model_key"] = zip(*df["title"].apply(brand_model_key))
    df["fuel_key"] = df["fuel_type"].apply(_fuel_key)
    df["displacement"] = df["title"].apply(_displacement)
    df["distinguishing"] = df["title"].apply(distinguishing_tokens)
    df = df[df["brand"].notna() & df["model_key"].notna() & (df["fuel_key"] != "")]

    matches = []
    used_ids = set()
    for (_brand, _model), group in df.groupby(["brand", "model_key"]):
        if len(group) < 2 or group["source"].nunique() < 2:
            continue
        rows = group.sort_values("price_eur").to_dict("records")
        for i, cheap in enumerate(rows):
            if cheap["car_id"] in used_ids:
                continue
            best = None
            for expensive in rows[i + 1:]:
                if expensive["source"] == cheap["source"] or expensive["car_id"] in used_ids:
                    continue
                if abs(int(cheap["year"]) - int(expensive["year"])) > 1:
                    continue
                km_max = max(cheap["mileage_km"], expensive["mileage_km"])
                if abs(cheap["mileage_km"] - expensive["mileage_km"]) > 0.20 * km_max:
                    continue
                if cheap["fuel_key"] != expensive["fuel_key"]:
                    continue
                d1, d2 = cheap["displacement"], expensive["displacement"]
                if d1 and d2 and abs(d1 - d2) > 0.05:
                    continue
                if cheap["distinguishing"] != expensive["distinguishing"]:
                    continue
                diff = expensive["price_eur"] - cheap["price_eur"]
                savings_pct = diff / expensive["price_eur"] * 100 if expensive["price_eur"] else 0
                if diff < min_price_diff_eur or savings_pct > max_savings_pct:
                    continue
                if not _evidence_ok(cheap, expensive, savings_pct):
                    continue
                # Alegem candidatul cel mai apropiat ca identitate, nu
                # diferența maximă (aceea selecta perechi generice la
                # plafonul de -40%, vezi docstring-ul modulului).
                distance = _identity_distance(cheap, expensive)
                if best is None or distance < best[3]:
                    best = (diff, savings_pct, expensive, distance)
            if best is None:
                continue
            diff, savings_pct, expensive, _distance = best
            used_ids.add(cheap["car_id"])
            used_ids.add(expensive["car_id"])
            matches.append({
                "title": cheap["title"],
                "year": int(cheap["year"]),
                "mileage_km": int(cheap["mileage_km"]),
                "location": cheap.get("location") or "N/A",
                "cheapest_source": str(cheap["source"]).upper(),
                "cheapest_price_eur": cheap["price_eur"],
                "cheapest_url": cheap["url"],
                "expensive_source": str(expensive["source"]).upper(),
                "expensive_price_eur": expensive["price_eur"],
                "expensive_url": expensive["url"],
                "price_diff_eur": diff,
                "savings_pct": round(savings_pct, 1),
                "confidence": _pair_confidence(cheap, expensive),
                "model_key": f"{_brand} {_model}",
            })

    df_matches = pd.DataFrame(matches)
    if not df_matches.empty:
        df_matches = df_matches.sort_values(
            by="price_diff_eur", ascending=False
        ).reset_index(drop=True)
    return df_matches


if __name__ == "__main__":
    print("=== TEST CROSS-PLATFORM MATCHER ===")
    duplicates = find_cross_platform_duplicates(min_price_diff_eur=250.0)
    print(f"S-au găsit {len(duplicates)} mașini identice cu diferențe de preț între platforme.")
    if not duplicates.empty:
        print(duplicates.head(5).to_string(index=False))
