# FILE: car_features.py
"""
Normalizare specificații auto pentru feature-urile ML (P1).

Modul ușor (doar `re`/`unicodedata`, fără pandas/sklearn) folosit atât de
scrapere — la parsarea cardului, unde câmpurile structurate există — cât și
de `main.py`, la antrenare și predicție, unde aceleași câmpuri se derivă din
titlu/descriere pentru anunțurile vechi din DB (fără coloanele noi).

Convenții (aceeași onestitate ca Faza 10 pentru combustibil):
- necunoscutul rămâne „Necunoscut” / None, nu se inventează o valoare
  implicită (vechea umplere „Manual”/„Sedan” din ml_engine_upgrade evalua
  orice mașină fără cutie extrasă ca manuală sedan);
- câmpul structurat de la platformă bate textul liber; titlul bate
  descrierea; conflict titlu vs descriere = necunoscut, nu ghicit;
- specificația imposibilă pentru model (cilindree/putere care nu există pe
  modelul respectiv) e respinsă și marcată `spec_flags`, nu evaluată ca
  versiunea premium cu care seamănă (cazuri raport: Mercedes A „1.8
  benzină”, Clio 2024 benzină 90 CP evaluat ca E-Tech hybrid 145 CP,
  „110 CP” declarat pe un Clio V benzină care nu are varianta asta).
"""

import re
import unicodedata

UNKNOWN = "Necunoscut"

# Mărci premium pentru penalizarea explicită de cutie manuală (vezi mai jos).
PREMIUM_BRANDS = {
    "bmw", "mercedes-benz", "audi", "porsche", "land rover", "jaguar",
    "lexus", "volvo", "alfa romeo", "maserati", "tesla", "mini",
}

# Penalitate explicită pentru cutie manuală, aplicată DOAR cât timp modelul
# salvat nu are `transmission` între feature-uri (până la reantrenare).
# Fără feature, modelul evaluează manualele la prețul median al modelului,
# dominat de automate pe premium — Volvo V40 D3 / Mercedes A / Hyundai i40
# manuale apăreau supraevaluate în raport. După reantrenare, efectul e
# învățat din date și penalitatea manuală se oprește singură (nu se dublează).
MANUAL_PENALTY_PREMIUM = 0.07
MANUAL_PENALTY_STANDARD = 0.05


def strip_accents(s) -> str:
    if s is None:
        return ""
    return "".join(
        c for c in unicodedata.normalize("NFD", str(s))
        if unicodedata.category(c) != "Mn"
    )


def _norm_text(text) -> str:
    # Underscore-urile din valorile structurate (front_wheel_drive) devin
    # spații, ca pattern-urile cu \b să le prindă.
    return strip_accents(text).lower().replace("_", " ")


# ---------------------------------------------------------------------------
# Normalizare valori structurate (platformele dau valori în RO/EN/DE/PL)
# ---------------------------------------------------------------------------

_MANUAL_RE = re.compile(
    r"\b(manual[a-z]*|schaltgetriebe|schaltung|manualna|skrzynia manualna|"
    r"cutie manuala|5\s*trepte manual|6\s*trepte manual)\b"
)
_AUTO_RE = re.compile(
    r"\b(automat[a-z]*|automatik|automatyczna|dsg|edc|s-?tronic|tiptronic|"
    r"steptronic|powershift|multitronic|cvt|7g-?tronic|9g-?tronic|"
    r"dual clutch|dublu ambreiaj)\b"
)


def normalize_transmission(value):
    """Valoare structurată/text -> 'Manuala' | 'Automata' | None."""
    if value is None:
        return None
    t = _norm_text(value).strip()
    if not t or t in ("nan", "none", UNKNOWN.lower()):
        return None
    manual = bool(_MANUAL_RE.search(t))
    auto = bool(_AUTO_RE.search(t))
    if manual and not auto:
        return "Manuala"
    if auto and not manual:
        return "Automata"
    return None


_DRIVE_4X4_RE = re.compile(
    r"\b(4x4|4wd|awd|quattro|x-?drive|4matic|4motion|allgrip|allrad|"
    r"tractiune integrala|trazione integrale|naped 4x4|4x4i|sh-?awd|"
    r"all wheel drive|four wheel drive)\b"
)
_DRIVE_2WD_RE = re.compile(
    r"\b(4x2|2wd|2x4|fwd|tractiune fata|tractiune spate|front wheel drive|"
    r"rear wheel drive|przedni naped|naped na przod)\b"
)


def normalize_drivetrain(value):
    """Valoare structurată/text -> '4x4' | '2WD' | None.

    Explicitul 2WD contează: Duster Extreme 2WD era evaluat ca 4x4 pentru
    că nimic nu spunea că NU e integrală. Necunoscutul rămâne separat.
    """
    if value is None:
        return None
    t = _norm_text(value).strip()
    if not t or t in ("nan", "none", UNKNOWN.lower()):
        return None
    is_4x4 = bool(_DRIVE_4X4_RE.search(t))
    is_2wd = bool(_DRIVE_2WD_RE.search(t))
    if is_4x4 and not is_2wd:
        return "4x4"
    if is_2wd and not is_4x4:
        return "2WD"
    return None


_BODY_PATTERNS = [
    ("SUV", r"\b(suv|crossover)\b"),
    ("Break", r"\b(break|combi|kombi|variant|avant|touring|wagon|estate|"
              r"sw|tourer|grandtour|sportswagon)\b"),
    ("Sedan", r"\b(sedan|berlina|limuzina|limousine)\b"),
    ("Hatchback", r"\b(hatchback|hatch|sportback|liftback)\b"),
    ("Coupe", r"\b(coupe|cupe|coupé)\b"),
    ("Cabrio", r"\b(cabrio|cabriolet|roadster|convertible|kabriolet)\b"),
    ("Monovolum", r"\b(monovolum|minivan|mpv|van)\b"),
    ("Pickup", r"\b(pickup|pick-up)\b"),
]
_BODY_RES = [(name, re.compile(pat)) for name, pat in _BODY_PATTERNS]


def normalize_body_type(value):
    """Valoare structurată/text -> caroserie canonică | None.

    Nu mai deducem SUV din „4x4” (vechea regulă din ml_engine_upgrade):
    un sedan integral nu e SUV, iar un Duster 2WD tot SUV e.
    """
    if value is None:
        return None
    t = _norm_text(value).strip()
    if not t or t in ("nan", "none", UNKNOWN.lower(), "altele"):
        return None
    for name, rx in _BODY_RES:
        if rx.search(t):
            return name
    return None


_POWER_RE = re.compile(r"\b(\d{2,3})\s*(cp|hp|ps|cai|kw)\b")


def extract_power_hp(text):
    """Puterea declarată (CP) din text; kW convertit. None dacă lipsește."""
    m = _POWER_RE.search(_norm_text(text))
    if not m:
        return None
    value = int(m.group(1))
    if m.group(2) == "kw":
        value = round(value * 1.36)
    if 40 <= value <= 800:
        return float(value)
    return None


def _extract_with_priority(title, description, normalizer):
    """Titlul bate descrierea; conflictul între ele = necunoscut."""
    from_title = normalizer(title)
    from_desc = normalizer(description)
    if from_title and from_desc and from_title != from_desc:
        return None
    return from_title or from_desc


def extract_spec_fields(title="", description="", extra_text=""):
    """Cele 4 specificații din text liber; None unde nu se știe sigur.

    `extra_text` = textul cardului (specificații afișate de platformă dar
    neparsate structurat); e tratat ca descriere (titlul rămâne prioritar).
    """
    desc = " ".join(p for p in [str(description or ""), str(extra_text or "")] if p)
    power = extract_power_hp(title)
    if power is None:
        power = extract_power_hp(desc)
    return {
        "transmission": _extract_with_priority(title, desc, normalize_transmission),
        "drivetrain": _extract_with_priority(title, desc, normalize_drivetrain),
        "power_hp": power,
        "body_type": _extract_with_priority(title, desc, normalize_body_type),
    }


def enrich_listing_dict(data, extra_text=""):
    """Completează în dict-ul unui scraper câmpurile lipsă din text.

    Nu suprascrie niciodată o valoare structurată deja extrasă de scraper.
    """
    if not data:
        return data
    specs = extract_spec_fields(
        data.get("title") or "", data.get("description") or "", extra_text)
    for key, value in specs.items():
        current = data.get(key)
        if value is not None and (current is None or str(current).strip() in ("", "nan")):
            data[key] = value
    return data


# ---------------------------------------------------------------------------
# Generație din an + titlu
# ---------------------------------------------------------------------------
# Modelul canonic singur amestecă generații cu prețuri foarte diferite
# (Mercedes A W176 vs W177, Clio IV vs V). Sufixul de generație intră în
# Model, deci în feature-ul ML existent, fără coloană nouă. Anul de
# tranziție (ambele generații vândute) rămâne fără sufix dacă titlul nu
# spune explicit generația — mai bine categorie comună decât ghicită.
# Tabel extensibil: (brand, model_bază) -> (token explicit, [(an_min, an_max, sufix)])
_GENERATIONS = {
    ("mercedes-benz", "clasa a"): (
        re.compile(r"\b(w176|w177)\b"),
        [(2012, 2017, "W176"), (2019, None, "W177")],
    ),
    ("renault", "clio"): (
        re.compile(r"\bclio\s*(iv|v|4|5)\b"),
        [(2012, 2018, "IV"), (2020, None, "V")],
    ),
    ("dacia", "duster"): (
        re.compile(r"\bduster\s*(iii|ii|i|3|2|1)\b"),
        [(2010, 2016, "I"), (2018, 2023, "II"), (2024, None, "III")],
    ),
}
_GENERATION_ALIASES = {"4": "IV", "5": "V", "1": "I", "2": "II", "3": "III"}


def base_model(model):
    """Modelul fără sufixul de generație adăugat de noi (pentru tabele)."""
    if not model:
        return model
    return re.sub(r"\s+(W176|W177|IV|V|III|II|I)$", "", str(model)).strip()


def generation_model(brand, model, year, title=""):
    """'Clasa A' + 2016 -> 'Clasa A W176'; necunoscut/ambiguu -> neschimbat."""
    if not brand or not model:
        return model
    key = (_norm_text(brand).strip(), _norm_text(base_model(model)).strip())
    entry = _GENERATIONS.get(key)
    if not entry:
        return model
    explicit_re, ranges = entry
    m = explicit_re.search(_norm_text(title))
    if m:
        suffix = _GENERATION_ALIASES.get(m.group(1), m.group(1).upper())
        return f"{base_model(model)} {suffix}"
    try:
        year = int(year)
    except (TypeError, ValueError):
        return model
    for year_min, year_max, suffix in ranges:
        if year >= year_min and (year_max is None or year <= year_max):
            return f"{base_model(model)} {suffix}"
    return model


# Caroserie implicită doar unde modelul o impune constructiv; tokenul
# explicit din titlu (ex. Clio break, A Sedan) bate implicitul.
_MODEL_BODY_DEFAULTS = {
    ("dacia", "duster"): "SUV",
    ("renault", "clio"): "Hatchback",
    ("volvo", "v40"): "Hatchback",
    ("mercedes-benz", "clasa a"): "Hatchback",
}


def default_body_type(brand, model):
    key = (_norm_text(brand).strip(), _norm_text(base_model(model)).strip())
    return _MODEL_BODY_DEFAULTS.get(key)


# ---------------------------------------------------------------------------
# Validare specificații imposibile / contaminare de versiuni
# ---------------------------------------------------------------------------
# Cilindree existente per (brand, model, combustibil), rotunjite la 0.1 L.
# Doar modelele cu cazuri reale în raport + vecinii lor direcți; pentru
# restul nu inventăm tabele — rămâne garda generică CP/litru.
_ALLOWED_ENGINES = {
    ("mercedes-benz", "clasa a"): {
        "Benzina": {1.3, 1.6, 2.0},
        "Diesel": {1.5, 1.8, 2.0},
        "Hibrid": {1.3, 2.0},
    },
    ("renault", "clio"): {
        "Benzina": {0.9, 1.0, 1.2, 1.3, 1.6},
        "Diesel": {1.5},
        "Hibrid": {1.6},
        "GPL": {1.0},
    },
    ("renault", "clio v"): {
        # Clio V: 1.6 există DOAR ca E-Tech hybrid; benzina e 1.0/1.3.
        "Benzina": {1.0, 1.3},
        "Diesel": {1.5},
        "Hibrid": {1.6},
        "GPL": {1.0},
    },
    ("renault", "clio iv"): {
        "Benzina": {0.9, 1.2, 1.6},
        "Diesel": {1.5},
    },
    ("dacia", "duster"): {
        "Benzina": {1.0, 1.2, 1.3, 1.6},
        "Diesel": {1.5},
        "Hibrid": {1.2, 1.6},
        "GPL": {1.0},
    },
    ("volvo", "v40"): {
        "Benzina": {1.5, 1.6, 2.0},
        "Diesel": {1.6, 2.0},
    },
    ("hyundai", "i40"): {
        "Benzina": {1.6, 2.0},
        "Diesel": {1.7},
    },
}

# Puteri existente (CP) unde setul e mic și contaminarea e dovedită (Clio),
# respectiv benzi [min, max] pentru celelalte modele din tabel.
_ALLOWED_POWER_SETS = {
    ("renault", "clio v"): {
        "Benzina": {65, 72, 75, 90, 100, 130},
        "Diesel": {85, 100},
        "Hibrid": {140, 143, 145},
        "GPL": {100},
    },
    ("renault", "clio iv"): {
        "Benzina": {75, 90, 120, 200, 220},
        "Diesel": {75, 90, 110},
    },
}
_POWER_BANDS = {
    ("mercedes-benz", "clasa a"): (90, 421),
    ("dacia", "duster"): (85, 160),
    ("volvo", "v40"): (114, 254),
    ("hyundai", "i40"): (115, 177),
}

# Trim premium care nu a existat înainte de anul X: declarat pe o mașină
# mai veche = keyword stuffing, umflă evaluarea ML (Extreme pe Duster
# 2019, Tekna+ pe Qashqai pre-facelift). (brand, trim) -> an minim.
_TRIM_YEAR_GATES = {
    ("dacia", "extreme"): 2022,
    ("nissan", "tekna+"): 2017,
    ("nissan", "tekna +"): 2017,
}

# Tokeni de tracțiune care azi intră în Trim (KNOWN_TRIMS din main): au
# feature propriu acum; lăsați în Trim dublează semnalul și un „4x4” din
# titlu ar contrazice drivetrain-ul structurat 2WD.
_DRIVETRAIN_TRIM_TOKENS = {"4x4", "awd", "quattro", "xdrive", "x-drive",
                           "4matic", "4motion", "allgrip"}


def _clean_trim(brand, trim, year):
    """Scoate tokenii de tracțiune și trim-urile premium imposibile ca an.

    Keyword stuffing (3+ echipări distincte în titlu, ex. „Inscription
    R-Design Momentum”) = niciun semnal credibil -> Standard.
    """
    if not trim or str(trim).strip() in ("", "Standard"):
        return "Standard"
    tokens = [t for t in str(trim).split()
              if _norm_text(t) not in _DRIVETRAIN_TRIM_TOKENS]
    if not tokens:
        return "Standard"
    # Doar echipările premium/conflictuale numărate: „Laurin & Klement” sau
    # „John Cooper Works” au 3 tokeni legitimi, nu sunt stuffing.
    premium_tokens = {
        "inscription", "momentum", "r-design", "tekna", "extreme",
        "prestige", "exclusive", "luxury", "avantgarde", "elegance",
        "titanium", "vignale", "allure", "intens", "zen", "summum",
    }
    if len({_norm_text(t) for t in tokens} & premium_tokens) >= 3:
        return "Standard"
    brand_key = _norm_text(brand).strip()
    try:
        year = int(year)
    except (TypeError, ValueError):
        year = None
    kept = []
    for token in tokens:
        gate = _TRIM_YEAR_GATES.get((brand_key, _norm_text(token)))
        if gate and year is not None and year < gate:
            continue
        kept.append(token)
    return " ".join(kept) if kept else "Standard"


def _engine_candidates_from_text(title, url):
    """Cilindree din URL (slug: ...-a-180-1-6-benzina-...) și titlu."""
    found = []
    for text in (url or "", title or ""):
        for m in re.finditer(r"\b([0-6])[-.]([0-9])\b", _norm_text(text)):
            value = round(float(f"{m.group(1)}.{m.group(2)}"), 1)
            if 0.8 <= value <= 6.5 and value not in found:
                found.append(value)
    return found


_DIESEL_TOKEN_RE = re.compile(
    r"\b(diesel|cdi|dci|tdi|hdi|bluehdi|cdti|crdi|tdci|mjet|bluetec|"
    r"a\s*1[68]0\s*d|a\s*2[02]0\s*d|d3|d4|d2)\b")
_PETROL_TOKEN_RE = re.compile(r"\b(benzina|tsi|tfsi|tce|mpi|gdi|tgdi|vti)\b")
_HYBRID_TOKEN_RE = re.compile(r"\b(e-?tech|hybrid|hibrid|phev|mhev)\b")


def validate_specs(brand, model, year, title="", url="", fuel_type=None,
                   engine_size=None, power_hp=None, trim=None):
    """Corectează/respinge specificația imposibilă pentru model.

    Întoarce dict cu fuel_type/engine_size/power_hp/trim corectate și
    `spec_flags`: listă de motive de suspiciune rămase necorectate
    (cilindree/putere respinse fără înlocuitor credibil). Apelantul decide
    ce face cu suspectele (la predicție: nu intră în alerte de arbitraj).
    """
    flags = []
    brand_key = _norm_text(brand).strip()
    model_full_key = _norm_text(model).strip()
    model_base_key = _norm_text(base_model(model)).strip()
    title_norm = _norm_text(title)
    fuel = fuel_type or UNKNOWN
    engine = None
    if engine_size is not None:
        try:
            engine = round(float(engine_size), 1)
        except (TypeError, ValueError):
            engine = None
        if engine is not None and not (0.8 <= engine <= 6.5):
            engine = None
    power = None
    if power_hp is not None:
        try:
            power = float(power_hp)
        except (TypeError, ValueError):
            power = None

    trim = _clean_trim(brand, trim, year)

    if fuel == "Electric":
        # Cilindree 0 prin definiție; nu e „imposibilă”, nu se umple cu
        # mediana pe model la pasul următor.
        return {"fuel_type": fuel, "engine_size": 0.0, "power_hp": power,
                "trim": trim, "spec_flags": flags}

    allowed = (_ALLOWED_ENGINES.get((brand_key, model_full_key))
               or _ALLOWED_ENGINES.get((brand_key, model_base_key)))

    # 1. Token explicit de propulsie în titlu bate combustibilul declarat
    #    greșit (cazul Mercedes A: câmpuri „diesel 1.6”, titlu/URL benzină;
    #    invers: „A200 CDI” declarat benzină).
    if allowed and engine is not None:
        if (_DIESEL_TOKEN_RE.search(title_norm)
                and engine in allowed.get("Diesel", set())
                and fuel not in ("Diesel",)):
            fuel = "Diesel"
        elif (_PETROL_TOKEN_RE.search(title_norm)
                and engine in allowed.get("Benzina", set())
                and fuel == "Diesel"):
            fuel = "Benzina"

    # 2. Contaminare hybrid: E-Tech adevărat = 1.6 + ~145 CP. Un Clio
    #    benzină 90 CP nu devine hybrid pentru că descrierea pomenește
    #    E-Tech; invers, 1.6 + 145 CP + token E-Tech nu e benzină simplă.
    if (brand_key, model_base_key) == ("renault", "clio"):
        if fuel == "Hibrid" and power is not None and power <= 110:
            fuel = "Benzina"
        elif (fuel in ("Benzina", UNKNOWN) and engine == 1.6
              and power is not None and power >= 140
              and _HYBRID_TOKEN_RE.search(title_norm)):
            fuel = "Hibrid"

    # 3. Cilindree imposibilă pentru (model, combustibil): respinsă.
    #    Înlocuitor doar din URL/titlu dacă e o cilindree existentă
    #    (Mercedes A „1.8 benzină” -> URL-ul spune 1.6). Fără înlocuitor,
    #    rămâne None (mediana pe model la umplere) + flag de suspiciune.
    if allowed and engine is not None:
        if fuel in allowed:
            valid = engine in allowed[fuel]
        else:
            valid = any(engine in sizes for sizes in allowed.values())
            if valid and fuel == UNKNOWN:
                owners = [f for f, sizes in allowed.items() if engine in sizes]
                if len(owners) == 1:
                    fuel = owners[0]
        if not valid:
            replacement = None
            for candidate in _engine_candidates_from_text(title, url):
                if candidate == engine:
                    continue
                if fuel in allowed and candidate in allowed[fuel]:
                    replacement = candidate
                    break
                if fuel not in allowed and any(
                        candidate in s for s in allowed.values()):
                    replacement = candidate
                    break
            if replacement is not None:
                engine = replacement
            else:
                engine = None
                flags.append("engine_impossible")

    # 4. Putere imposibilă: set exact unde contaminarea e dovedită
    #    (Clio „110 CP” benzină), bandă pentru restul tabelului, plus
    #    garda generică CP/litru. Suspecta se respinge (None), nu se
    #    „corectează” spre versiunea premium.
    if power is not None:
        power_set = (_ALLOWED_POWER_SETS.get((brand_key, model_full_key))
                     or {}).get(fuel)
        if power_set is not None:
            if not any(abs(power - allowed_cp) <= 2 for allowed_cp in power_set):
                power = None
                flags.append("power_suspect")
        else:
            band = _POWER_BANDS.get((brand_key, model_base_key))
            if band and not (band[0] - 2 <= power <= band[1] + 2):
                power = None
                flags.append("power_suspect")
    if power is not None and engine:
        cp_per_liter = power / engine
        if not (35 <= cp_per_liter <= 220):
            power = None
            flags.append("power_suspect")

    return {
        "fuel_type": fuel,
        "engine_size": engine,
        "power_hp": power,
        "trim": trim,
        "spec_flags": flags,
    }


def manual_penalty_factor(brand, transmission, model_features):
    """Factorul de corecție pentru manuală cât timp modelul nu știe cutia.

    1.0 dacă modelul salvat are deja `transmission` între feature-uri
    (după reantrenare efectul e învățat), dacă cutia nu e manuală sigură
    sau dacă nu știm marca. Altfel 0.93 premium / 0.95 standard.
    """
    if model_features and "transmission" in model_features:
        return 1.0
    if normalize_transmission(transmission) != "Manuala":
        return 1.0
    if _norm_text(brand).strip() in PREMIUM_BRANDS:
        return 1.0 - MANUAL_PENALTY_PREMIUM
    return 1.0 - MANUAL_PENALTY_STANDARD
