# FILE: market_reporter.py
"""
Generator Automat de Rapoarte Zilnice de Piață (Market Intelligence Report).
Compilează zilnic o sinteză completă a pieței auto din România:
1. Statistici agregate (volum, anunțuri noi, scăderi de preț, lichiditate)
2. Top Oportunități de Arbitraj (cu Deal Score compozit și marjă netă după recondiționare)
3. Top Scăderi Recente de Preț
4. Cele mai lichide modele din piață (viteză maximă de rotație a capitalului)
5. Discrepanțe Cross-Platform (aceeași mașină la preț mai mic pe alt site)

Salvează raportul în format Markdown & HTML în `results/` și îl poate expedia automat
pe Discord, Telegram sau prin API.
"""

import os
import sys
import datetime
import requests

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from db_helper import (
    get_db_stats, get_price_drops, get_latest_scraper_health,
    get_market_daily_history, DB_PATH,
)
from liquidity_tracker import get_top_liquid_models
from cross_platform_matcher import find_cross_platform_duplicates
from deal_scorer import MIN_COMPARABLES_CONFIDENCE, compute_deal_score


def previous_report_gap_days(output_dir: str, today: datetime.date = None):
    """Zile de la raportul zilnic precedent (None dacă nu există altul).

    Heartbeat: dacă pipeline-ul a tăcut >48h, raportul o spune vizibil în
    loc să pară că totul e normal (pauza oct.–dec. 2026 a trecut neobservată).
    """
    import re
    today = today or datetime.date.today()
    dates = []
    if os.path.isdir(output_dir):
        for name in os.listdir(output_dir):
            m = re.match(r"daily_market_report_(\d{4}-\d{2}-\d{2})\.md$", name)
            if m:
                try:
                    d = datetime.date.fromisoformat(m.group(1))
                except ValueError:
                    continue
                if d < today:
                    dates.append(d)
    if not dates:
        return None
    return (today - max(dates)).days


# Faza 10: același plafon de sanity ca la import
# (cross_border_arbitrage.SANITY_MAX_ROI_PCT). Peste el, „profitul" e
# aproape sigur o eroare de evaluare (raport 31.12.2026: Fabia 2025
# ROI 62% din cilindree implicită 2.0), nu arbitraj — merge la
# verificare manuală, nu în Top 5.
ARBITRAGE_SANITY_MAX_ROI_PCT = 25.0
# Eșantionul de evaluare: mai mare decât vechiul head(50) și stratificat
# pe sursă, ca o platformă revenită din blocaj (AutoUncle, 31.12.2026)
# să nu monopolizeze topul doar pentru că anunțurile ei sunt cele mai noi.
ARBITRAGE_EVAL_SAMPLE = 300
ARBITRAGE_EVAL_MIN_PER_SOURCE = 20


def stratified_eval_sample(new_cars, total=ARBITRAGE_EVAL_SAMPLE,
                           min_per_source=ARBITRAGE_EVAL_MIN_PER_SOURCE):
    """Eșantion de evaluare stratificat pe sursă, păstrând ordinea
    first_seen DESC din intrare: fiecare sursă primește întâi până la
    min_per_source locuri, restul se completează în ordinea globală."""
    if new_cars is None or len(new_cars) <= total:
        return new_cars.copy() if new_cars is not None else new_cars
    if 'source' not in new_cars.columns:
        return new_cars.head(total).copy()
    picked_idx = []
    picked = set()
    for _, group in new_cars.groupby('source', sort=False):
        for idx in group.index[:min_per_source]:
            if len(picked_idx) >= total:
                break
            picked_idx.append(idx)
            picked.add(idx)
    for idx in new_cars.index:
        if len(picked_idx) >= total:
            break
        if idx not in picked:
            picked_idx.append(idx)
            picked.add(idx)
    # Înapoi în ordinea inițială (cele mai noi întâi).
    order = {idx: pos for pos, idx in enumerate(new_cars.index)}
    picked_idx.sort(key=lambda idx: order[idx])
    return new_cars.loc[picked_idx].copy()


def split_arbitrage_deals(deals, limit=5):
    """Împarte oportunitățile în (top credibil, de verificat manual):
    profit net pozitiv, ROI peste plafonul de sanity -> manual review.

    Deduplicare pe (titlu, preț): dealerii republică aceeași mașină sub
    URL-uri diferite (raport 31.12.2026 seara: același Opel Corsa F
    11.190 € de 4 ori în Top 5, Opel Crossland de 2 ori la manual) —
    un singur loc per mașină, cel cu scorul cel mai mare."""
    profitable = sorted(
        [d for d in deals if d['net_profit'] > 0],
        key=lambda x: x['deal_score'], reverse=True,
    )
    seen = set()
    deduped = []
    for d in profitable:
        key = (str(d.get('title', '')).strip().lower(),
               round(float(d.get('price') or 0)))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(d)
    profitable = deduped
    # P0: pe lângă ROI peste plafon, motivele de verificare manuală din
    # arbitrage_guards (km inconsistent, preț-anomalie) scot candidatul
    # din Top 5 credibil, indiferent de scor/profit.
    # P2: la fel și încrederea scăzută (< MIN_COMPARABLES_CONFIDENCE
    # comparabile în DB) — evaluarea ML fără piață reală în spate nu
    # intră în Top 5 credibil, e marcată la verificare manuală.
    credible = [d for d in profitable
                if d['roi_pct'] <= ARBITRAGE_SANITY_MAX_ROI_PCT
                and not d.get('manual_reasons')
                and not d.get('low_confidence')][:limit]
    manual = [d for d in profitable
              if d['roi_pct'] > ARBITRAGE_SANITY_MAX_ROI_PCT
              or d.get('manual_reasons')
              or d.get('low_confidence')][:limit]
    return credible, manual


_HEALTH_STATUS_LABELS = {
    "ok": "✅ OK",
    "zero_results": "⚠️ 0 rezultate",
    "partial": "⚠️ Parțial (blocat după progres)",
    "failed": "❌ Eșuat",
    "import_failed": "❌ Import eșuat",
    "disabled": "⏸️ Dezactivat",
}


def safe_url(url) -> str:
    """URL afișabil sau "" — NaN/None/'nan' nu ajung link în raport."""
    if url is None:
        return ""
    text = str(url).strip()
    if text.lower() in ("", "nan", "none", "null") or not text.startswith("http"):
        return ""
    return text


def band_label() -> str:
    """Eticheta benzii de colectare, derivată din config (nu hardcodată)."""
    from collection_config import band_bounds

    lo, hi = band_bounds()
    return f"{lo:,.0f}–{hi:,.0f} €".replace(",", ".")


def truncate(text, limit: int) -> str:
    """Trunchiere vizibilă: „Mercedes-Benz Klasa B 200 (CDI" -> cu „…"."""
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def md_link(title, url) -> str:
    url = safe_url(url)
    title = str(title).replace("|", "/")
    return f"[{title}]({url})" if url else title


def price_drop_is_suspect(row, band_min_eur: float = 1000.0) -> bool:
    """Scădere neverosimilă: >50% dintr-o dată sau preț nou sub banda urmărită.

    De obicei e eroare de extracție / anunț schimbat, nu chilipir — merge
    în subsecțiunea „de verificat", nu în topul scăderilor credibile.
    """
    try:
        drop_pct = float(row.get("drop_pct") or 0)
        new_price = float(row.get("new_price") or 0)
    except (TypeError, ValueError):
        return True
    return drop_pct > 50 or new_price < band_min_eur


def import_price_basis_label(row) -> str:
    """Baza prețului RO estimat: comparabile stricte sau model ML.

    comparable_count=0 nu înseamnă „0 comparabile" ca dovadă, ci că
    prețul vine din modelul ML (fallback) — raportul trebuie s-o spună.
    """
    try:
        n_comp = int(row.get('comparable_count') or 0)
    except (TypeError, ValueError):
        n_comp = 0
    return f"{n_comp} comparabile" if n_comp > 0 else "model ML"


def days_since_first_seen(first_seen, today: datetime.date = None):
    """Zile cunoscute pe piață din first_seen (None dacă nu se poate).

    Limitare onestă: e vârsta în DB-ul nostru, nu vârsta anunțului pe
    platformă (nu o scrapăm) — un anunț vechi descoperit azi pare nou.
    Semnalul „stă mult" prinde deci doar ce am văzut noi stând.
    """
    if not first_seen:
        return None
    try:
        seen_day = datetime.date.fromisoformat(str(first_seen)[:10])
    except ValueError:
        return None
    today = today or datetime.date.today()
    return max(0, (today - seen_day).days)


def comparable_median_km(db_path, brand, model, year, fuel_type=None,
                         exclude_car_id=None, cache=None):
    """Mediana km a comparabilelor largi RO (P2, penalizare rulaj mare).

    Aceeași marcă/model (tokeni în titlu), an ±1, aceeași familie de
    combustibil când e cunoscută, FĂRĂ filtru de km — mediana trebuie
    să arate rulajul tipic al modelului, nu al benzii candidatului
    (altfel Clio 237k km s-ar compara doar cu mașini de ~200k+ km).
    Republicările aceluiași anunț (titlu+preț+km identice) contează o
    dată. Sub 3 comparabile mediana e zgomot -> None.
    """
    if not brand or not model or not year:
        return None
    # Cache-ul ține lista largă (car_id, km) per marcă/model/an/
    # combustibil; excluderea candidatului se face la calculul
    # medianei, altfel cheia ar fi unică per candidat și cache-ul
    # n-ar lovi niciodată între cei ~300 de candidați evaluați.
    key = (str(brand).lower(), str(model).lower(), int(year),
           str(fuel_type or "").lower())
    if cache is not None and key in cache:
        entries = cache[key]
    else:
        entries = _comparable_km_entries(db_path, brand, model, year,
                                         fuel_type)
        if cache is not None:
            cache[key] = entries
    kms = sorted(km for car_id, km in entries if car_id != exclude_car_id)
    if len(kms) < 3:
        return None
    mid = len(kms) // 2
    return float(kms[mid]) if len(kms) % 2 else (kms[mid - 1] + kms[mid]) / 2.0


def _comparable_km_entries(db_path, brand, model, year, fuel_type):
    """Lista (car_id, km) a comparabilelor largi RO, deduplicată."""
    try:
        import sqlite3

        from cross_border_arbitrage import _fuel_family, _title_matches

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in conn.execute(
                """
                SELECT car_id, title, price_eur, mileage_km, fuel_type
                FROM listings
                WHERE is_active = 1
                  AND title LIKE ? AND title LIKE ?
                  AND year BETWEEN ? AND ?
                  AND price_eur BETWEEN 1000 AND 180000
                  AND mileage_km > 0
                  AND (country = 'RO' OR country IS NULL)
                """,
                (f"%{str(brand).strip()}%", f"%{str(model).strip()}%",
                 int(year) - 1, int(year) + 1),
            ).fetchall()]
        finally:
            conn.close()

        wanted_fuel = _fuel_family(fuel_type)
        seen = set()
        entries = []
        for r in rows:
            if not _title_matches(r["title"], brand, model):
                continue
            if wanted_fuel and _fuel_family(r.get("fuel_type")) != wanted_fuel:
                continue
            dedupe_key = (str(r["title"]).strip().lower(),
                          round(float(r["price_eur"] or 0)),
                          int(r["mileage_km"]))
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            entries.append((r.get("car_id"), int(r["mileage_km"])))
        return entries
    except Exception:
        return []


def format_arbitrage_row(d) -> str:
    """Rând Top 5/manual cu intervale oneste (P2), nu cifre punctuale.

    Revânzare = preț de tranzacție estimat (ML cerut −5…−8%); profitul
    e intervalul corespunzător. Dict-urile vechi fără interval cad pe
    valorile punctuale, ca afișarea să nu se rupă.
    """
    link = md_link(d['title'], d.get('url'))
    resale_low = d.get('resale_low_eur')
    resale_high = d.get('resale_high_eur')
    if resale_low is not None and resale_high is not None:
        resale = f"{resale_low:,.0f}–{resale_high:,.0f} €"
    else:
        resale = f"{d['pred_price']:,.0f} €"
    profit_low = d.get('net_profit_low_eur')
    profit_high = d.get('net_profit_high_eur')
    if profit_low is not None and profit_high is not None:
        profit = f"{profit_low:+,.0f}…{profit_high:+,.0f} €"
    else:
        profit = f"+{d['net_profit']:,.0f} €"
    n_comp = d.get('comparable_count')
    comparables = str(n_comp) if n_comp is not None else "—"
    return (
        f"| {link} | {d['price']:,.0f} € | {resale} | "
        f"**{d['deal_score']}/100** | {profit} | {d['roi_pct']}% | "
        f"{comparables} |"
    )


ARBITRAGE_TABLE_HEADER = (
    "| Mașină | Preț Vânzător | Revânzare est. (tranzacție) | "
    "Deal Score | Profit Net Estimat | ROI % | Comparabile |"
)
ARBITRAGE_TABLE_SEP = "|---|---|---|---|---|---|---|"


def format_scraper_health_section(health_records) -> list:
    """Secțiunea Markdown cu sănătatea per platformă (ultima rulare)."""
    lines = ["\n---\n", "## 7. 🩺 Sănătate Scrapere (ultima rulare)"]
    if not health_records:
        lines.append("*Nicio rulare înregistrată încă în tabela de sănătate.*")
        return lines
    lines.append("| Platformă | Status | Anunțuri procesate | Noi | Durată | Eroare |")
    lines.append("|---|---|---|---|---|---|")
    for r in health_records:
        status = _HEALTH_STATUS_LABELS.get(r.get("status"), str(r.get("status")))
        dur = f"{r['duration_sec']:.0f}s" if r.get("duration_sec") is not None else "—"
        err = truncate(r["error"], 60).replace("|", "/") if r.get("error") else "—"
        lines.append(
            f"| {r.get('platform')} | {status} | {r.get('listings_processed') or 0:,} "
            f"| {r.get('listings_new') or 0:,} | {dur} | {err} |"
        )
    return lines


def _fmt_int(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"


def _fmt_eur(value) -> str:
    try:
        return f"{float(value):,.0f} €"
    except (TypeError, ValueError):
        return "—"


def _variation(now, then):
    """(diferență, variație %) sau (None, None) dacă nu se poate calcula."""
    try:
        now_f, then_f = float(now), float(then)
    except (TypeError, ValueError):
        return None, None
    if then_f == 0:
        return now_f - then_f, None
    return now_f - then_f, (now_f - then_f) / then_f * 100


def format_market_evolution_section(history) -> list:
    """Secțiunea 8: evoluția pieței din agregatele zilnice (linia 'ALL').

    Funcție pură: primește istoricul (dict-uri ca din get_market_daily_history)
    și compară ultima zi cu ~7 și ~30 de zile în urmă — sau cu cea mai veche
    zi disponibilă, dacă istoricul e mai scurt. Sub 2 zile de date spune
    onest că nu există încă o evoluție de arătat.
    """
    lines = ["\n---\n", f"## 8. 📈 Evoluția Pieței (bandă {band_label()})"]

    all_rows = []
    for r in history or []:
        if not isinstance(r, dict) or r.get("source") != "ALL":
            continue
        try:
            day = datetime.date.fromisoformat(str(r.get("snapshot_date"))[:10])
        except (TypeError, ValueError):
            continue
        all_rows.append((day, r))
    # O singură linie per zi (ultima câștigă), ordonat cronologic.
    by_day = dict(sorted(all_rows, key=lambda x: x[0]))
    days = sorted(by_day)

    if len(days) < 2:
        lines.append(
            f"*Date insuficiente pentru evoluție: {len(days)} "
            f"{'zi' if len(days) == 1 else 'zile'} de agregate zilnice "
            "(minim 2). Secțiunea se populează după următoarele rulări zilnice.*"
        )
        return lines

    latest_day = days[-1]
    latest = by_day[latest_day]

    def _reference(target_days):
        """Ziua de referință pentru ~target_days în urmă (cea mai veche, la nevoie)."""
        target = latest_day - datetime.timedelta(days=target_days)
        candidates = [d for d in days if d < latest_day and d <= target]
        if candidates:
            return max(candidates)
        return days[0]  # istoric mai scurt decât ținta: cea mai veche zi

    lines.append(
        "| Moment | Data | Anunțuri active | Variație active | Preț median | Variație mediană |"
    )
    lines.append("|---|---|---|---|---|---|")
    lines.append(
        f"| Acum | {latest_day.isoformat()} | {_fmt_int(latest.get('active_listings'))} "
        f"| — | {_fmt_eur(latest.get('median_price_eur'))} | — |"
    )

    seen_refs = set()
    for target_days in (7, 30):
        ref_day = _reference(target_days)
        if ref_day in seen_refs:
            continue  # același reper pentru ambele ținte: o singură linie
        seen_refs.add(ref_day)
        ref = by_day[ref_day]
        actual_days = (latest_day - ref_day).days
        label = f"Acum {actual_days} {'zi' if actual_days == 1 else 'zile'}"
        if ref_day == days[0] and actual_days < target_days:
            label += " (cea mai veche disponibilă)"

        active_diff, active_pct = _variation(
            latest.get("active_listings"), ref.get("active_listings")
        )
        if active_diff is None:
            active_var = "—"
        elif active_pct is None:
            active_var = f"{active_diff:+,.0f}"
        else:
            active_var = f"{active_diff:+,.0f} ({active_pct:+.1f}%)"

        _, median_pct = _variation(
            latest.get("median_price_eur"), ref.get("median_price_eur")
        )
        median_var = f"{median_pct:+.1f}%" if median_pct is not None else "—"

        lines.append(
            f"| {label} | {ref_day.isoformat()} | {_fmt_int(ref.get('active_listings'))} "
            f"| {active_var} | {_fmt_eur(ref.get('median_price_eur'))} | {median_var} |"
        )

    if latest.get("new_listings_today") is not None or latest.get("price_drops_today") is not None:
        lines.append(
            f"\nUltima zi ({latest_day.isoformat()}): "
            f"{_fmt_int(latest.get('new_listings_today'))} anunțuri noi, "
            f"{_fmt_int(latest.get('price_drops_today'))} cu scăderi de preț."
        )
    lines.append(
        "\n*Agregatele noi sunt calculate doar pe banda de colectare; "
        "zilele înregistrate înainte de faza 7 includ și anunțuri peste "
        "bandă, deci prima comparație poate arăta un salt de definiție, "
        "nu de piață.*"
    )
    return lines


def format_census_coverage_section(records) -> list:
    """Secțiunea 9: acoperirea recensământului per platformă (filtru preț).

    Funcție pură: records = dict-uri cu cheile platform, pages_done,
    listings_in_band, out_of_band, exhausted, next_page, error.
    """
    lines = [
        "\n---\n",
        f"## 9. 🗂️ Acoperire Recensământ (filtru {band_label()})",
    ]
    if not records:
        lines.append("*Niciun recensământ înregistrat încă.*")
        return lines

    lines.append(
        "| Platformă | Pagini parcurse | Anunțuri în filtru | În afara filtrului | Stare |"
    )
    lines.append("|---|---|---|---|---|")
    for r in records:
        if not isinstance(r, dict):
            continue
        if r.get("error"):
            state = f"⛔ blocat: {str(r['error'])[:80].replace('|', '/')}"
        elif r.get("exhausted"):
            state = "✅ complet"
        elif r.get("next_page"):
            state = f"▶️ continuă de la pagina {r['next_page']}"
        else:
            state = "▶️ în curs"
        platform = str(r.get("platform") or "—").replace("|", "/")
        lines.append(
            f"| {platform} | {_fmt_int(r.get('pages_done'))} "
            f"| {_fmt_int(r.get('listings_in_band'))} "
            f"| {_fmt_int(r.get('out_of_band'))} | {state} |"
        )
    return lines


def generate_daily_market_report(
    db_path: str = DB_PATH,
    output_dir: str = "results",
    send_discord: bool = True,
    send_telegram: bool = True,
    scraper_health=None,
    market_history=None,
    census_records=None
) -> str:
    """
    Generează raportul complet de piață și îl salvează pe disc.
    """
    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
    today_display = datetime.datetime.now().strftime("%d %B %Y, %H:%M")
    os.makedirs(output_dir, exist_ok=True)

    stats = get_db_stats(db_path)
    drops_df = get_price_drops(days=3, min_drop_eur=200, db_path=db_path)
    top_liquid = get_top_liquid_models(limit=5, db_path=db_path)
    cross_matches = find_cross_platform_duplicates(min_price_diff_eur=300, db_path=db_path)

    # Colectăm cele mai bune oportunități de arbitraj
    from db_helper import get_new_listings_today
    new_cars = get_new_listings_today(db_path=db_path)

    arbitrage_deals = []
    if not new_cars.empty:
        # Evaluăm primele mașini compatibile
        model_path = "models/price_model.joblib"
        if os.path.exists(model_path):
            import joblib
            try:
                payload = joblib.load(model_path)
                ml_model = payload['model']
                features = payload.get('features', ['Brand', 'Model', 'Trim', 'year', 'mileage_km', 'fuel_type', 'engine_size'])

                from main import (
                    parse_car_title, infer_fuel_type, infer_engine_size,
                    fill_engine_size, fill_power_hp, enrich_ml_features,
                    ensure_feature_columns, apply_manual_penalty,
                )
                df_eval = stratified_eval_sample(new_cars)
                df_eval[['Brand', 'Model', 'Trim']] = df_eval['title'].apply(parse_car_title)
                df_eval['Trim'] = df_eval['Trim'].fillna('Standard')
                df_eval['fuel_type'] = df_eval.apply(infer_fuel_type, axis=1)
                # Faza 10: fără implicitul 2.0 litri (supraevaluare
                # AutoUncle); mediana pe model/marcă, ca la antrenare.
                df_eval['engine_size'] = df_eval.apply(infer_engine_size, axis=1)
                # P1: specificații + generație + validare, ca la antrenare.
                df_eval = enrich_ml_features(df_eval)
                df_eval = fill_engine_size(df_eval)
                df_eval = fill_power_hp(df_eval)

                from collection_config import band_bounds

                price_min, price_max = band_bounds()
                valid_mask = (
                    df_eval['Brand'].notna() & df_eval['Model'].notna() &
                    df_eval['engine_size'].notna() &
                    df_eval['year'].notna() & (df_eval['year'] >= 2010) &
                    df_eval['mileage_km'].notna() & (df_eval['mileage_km'] >= 100) &
                    df_eval['price_eur'].notna() &
                    (df_eval['price_eur'] >= price_min) &
                    (df_eval['price_eur'] <= price_max)
                )
                candidates = df_eval[valid_mask].copy()
                if not candidates.empty:
                    # Compatibilitate generații de model + penalizarea
                    # manuală explicită până la reantrenare (P1).
                    candidates = ensure_feature_columns(candidates, features)
                    candidates['pred_price'] = ml_model.predict(candidates[features])
                    candidates = apply_manual_penalty(
                        candidates, 'pred_price', features)
                    # Gărzi P0: plafon ML pe comparabile reale, km
                    # inconsistent, preț-anomalie pe aceeași sursă;
                    # costul de import intră în profit prin deal_scorer.
                    from arbitrage_guards import (
                        comparable_prices_cached, evaluate_guards, has_vin,
                    )
                    comp_cache = {}
                    median_km_cache = {}
                    for _, r in candidates.iterrows():
                        same_source = comparable_prices_cached(
                            comp_cache, db_path, r['Brand'], r['Model'],
                            int(r['year']), source=r.get('source'),
                            year_window=0, exclude_car_id=r.get('car_id'))
                        comparables = comparable_prices_cached(
                            comp_cache, db_path, r['Brand'], r['Model'],
                            int(r['year']), mileage_km=float(r['mileage_km']),
                            km_band_pct=0.30, year_window=1,
                            exclude_car_id=r.get('car_id'))
                        guards = evaluate_guards(
                            title=r.get('title'),
                            description=r.get('description'),
                            structured_km=float(r['mileage_km']),
                            price=float(r['price_eur']),
                            predicted_price=float(r['pred_price']),
                            vin=r.get('vin'),
                            same_source_prices=same_source,
                            comparable_prices=comparables,
                        )
                        pred_price = guards['capped_predicted_price']
                        ds = compute_deal_score(
                            predicted_market_price=pred_price,
                            asked_price=r['price_eur'],
                            brand=r['Brand'],
                            model=r['Model'],
                            year=int(r['year']),
                            mileage_km=int(r['mileage_km']),
                            fuel_type=r.get('fuel_type'),
                            seller_type=r.get('seller_type'),
                            has_vin=has_vin(r.get('vin'), r.get('title'),
                                            r.get('description')),
                            source=r.get('source'),
                            country=r.get('country'),
                            location=r.get('location'),
                            # P2 scoring onest: comparabilele P0
                            # (an ±1, km ±30%, fără anunțul însuși) dau
                            # încrederea; mediana km largă penalizează
                            # rulajul mare; zilele cunoscute penalizează
                            # anunțul stale (plafon de piață).
                            comparable_count=len(comparables),
                            comparable_median_km=comparable_median_km(
                                db_path, r['Brand'], r['Model'],
                                int(r['year']),
                                fuel_type=r.get('fuel_type'),
                                exclude_car_id=r.get('car_id'),
                                cache=median_km_cache),
                            days_on_market=days_since_first_seen(
                                r.get('first_seen')),
                        )
                        arbitrage_deals.append({
                            "title": truncate(r['title'], 45),
                            "price": r['price_eur'],
                            "pred_price": pred_price,
                            "deal_score": max(
                                5, ds['deal_score'] - guards['score_penalty']),
                            "badge": ds['badge'],
                            "net_profit": ds['financials']['net_profit_margin'],
                            "roi_pct": ds['financials']['net_roi_pct'],
                            "import_cost_eur": ds['financials'].get(
                                'import_cost_eur', 0),
                            # P1: specificația suspectă necorectată merge
                            # la verificare manuală, nu în Top credibil.
                            "manual_reasons": list(guards['manual_reasons']) + (
                                [f"spec suspect: {r['spec_flags']}"]
                                if str(r.get('spec_flags') or '') else []),
                            "flags": list(guards['flags']) + list(ds['flags']),
                            # P2: intervale + încredere pentru afișare.
                            "comparable_count": ds['comparable_count'],
                            "confidence_level": ds['confidence_level'],
                            "low_confidence": ds['low_confidence'],
                            "resale_low_eur": ds['financials']['resale_price_low_eur'],
                            "resale_high_eur": ds['financials']['resale_price_high_eur'],
                            "net_profit_low_eur": ds['financials']['net_profit_low_eur'],
                            "net_profit_high_eur": ds['financials']['net_profit_high_eur'],
                            "url": r.get('url', '')
                        })
            except Exception as e:
                print(f"[!] Eroare la evaluarea arbitrajului pentru raport: {e}")

    arbitrage_deals, arbitrage_manual = split_arbitrage_deals(arbitrage_deals)

    # CONSTRUIRE RAPORT MARKDOWN
    md_lines = [
        "# 📊 RAPORT ZILNIC DE PIAȚĂ AUTO (Market Intelligence)",
        f"> **Data Generării:** {today_display}  ",
        f"> **Univers Analizat:** {stats['total_listings']:,} anunțuri istoric "
        f"({stats.get('active_in_band_listings', stats['active_listings']):,} active "
        f"în banda {band_label()}, dintre care "
        f"{stats.get('active_seen_7d_in_band', 0):,} văzute în ultimele 7 zile; "
        f"{stats['active_listings']:,} active în total, inclusiv istoricul "
        f"peste bandă)  ",
        f"> **Platforme cu anunțuri în DB:** {', '.join(stats['sources'].keys())}",
    ]
    gap_days = previous_report_gap_days(output_dir)
    if gap_days is not None and gap_days > 2:
        md_lines.append(
            f"> ⚠️ **ATENȚIE:** au trecut {gap_days} zile de la raportul precedent "
            "(>48h) — pipeline-ul a fost oprit sau a eșuat între timp."
        )
    md_lines += [
        "\n---\n",
        "## 1. 📈 Tablou de Bord Global (Sinteză)",
        f"- **Anunțuri Active în Bandă ({band_label()}):** "
        f"`{stats.get('active_in_band_listings', stats['active_listings']):,}` "
        f"(total active incl. peste bandă: {stats['active_listings']:,})",
        f"- **Total Înregistrări Istorice de Preț:** `{stats['total_price_records']:,}`",
        f"- **Mașini cu Ieftiniri Înregistrate (în bandă):** "
        f"`{stats.get('cars_with_price_drops_in_band', stats['cars_with_price_drops']):,}`",
        f"- **Ieftiniri Majore în Bandă (Ultimele 3 zile >= 200€):** `{len(drops_df):,}`",
        "\n---\n",
        "## 2. 💎 Top 5 Oportunități de Arbitraj ale Zilei (Deal Score 0-100)",
        f"*Revânzare est. = preț de tranzacție estimat (preț cerut ML "
        f"−5…−8% negociere), afișat ca interval; profitul e intervalul "
        f"corespunzător, ROI/scorul folosesc mijlocul. În Top 5 credibil "
        f"intră doar candidați cu ≥{MIN_COMPARABLES_CONFIDENCE} "
        f"comparabile în DB.*",
    ]

    if arbitrage_deals:
        md_lines.append(ARBITRAGE_TABLE_HEADER)
        md_lines.append(ARBITRAGE_TABLE_SEP)
        for d in arbitrage_deals:
            md_lines.append(format_arbitrage_row(d))
            for flag in d.get('flags') or []:
                md_lines.append(f"| | ↳ ⚠️ {flag} | | | | | |")
            if d.get('import_cost_eur'):
                md_lines.append(
                    f"| | ↳ profit după cost import "
                    f"{d['import_cost_eur']:,.0f} € (transport + RAR/acte) | | | | | |")
    else:
        md_lines.append(
            "*Nicio oportunitate de arbitraj cu profit net estimat pozitiv "
            "printre anunțurile noi din bandă evaluate azi (sau modelul ML "
            "nu e disponibil).*"
        )

    if arbitrage_manual:
        md_lines.append(
            f"\n⚠️ **De verificat manual** (ROI peste plafonul de sanity "
            f"{ARBITRAGE_SANITY_MAX_ROI_PCT:.0f}%, km inconsistent, "
            "preț-anomalie sau încredere scăzută — comparabile "
            f"insuficiente în DB, sub {MIN_COMPARABLES_CONFIDENCE} — "
            "probabil eroare de evaluare/avarie/scam, nu chilipir):"
        )
        md_lines.append(ARBITRAGE_TABLE_HEADER)
        md_lines.append(ARBITRAGE_TABLE_SEP)
        for d in arbitrage_manual:
            md_lines.append(format_arbitrage_row(d))
            reasons = list(d.get('manual_reasons') or [])
            if d['roi_pct'] > ARBITRAGE_SANITY_MAX_ROI_PCT:
                reasons.append(
                    f"ROI {d['roi_pct']}% peste plafonul de sanity "
                    f"{ARBITRAGE_SANITY_MAX_ROI_PCT:.0f}%")
            for reason in reasons + list(d.get('flags') or []):
                md_lines.append(f"| | ↳ {reason} | | | | | |")

    md_lines.append("\n---\n")
    md_lines.append(f"## 3. 🔻 Top Scăderi Majore de Preț (Recente, preț nou în banda {band_label()})")
    if not drops_df.empty:
        from collection_config import PRICE_MIN_EUR
        suspect_mask = drops_df.apply(
            lambda r: price_drop_is_suspect(r, PRICE_MIN_EUR), axis=1
        )
        credible_drops = drops_df[~suspect_mask]
        suspect_drops = drops_df[suspect_mask]

        def _drop_row(r):
            link = md_link(truncate(r['title'], 38), r.get('url'))
            return (
                f"| {link} | {str(r['source']).upper()} | {r['old_price']:,.0f} € | {r['new_price']:,.0f} € | **-{r['drop_eur']:,.0f} €** | -{r['drop_pct']}% |"
            )

        if not credible_drops.empty:
            md_lines.append("| Anunț | Platformă | Preț Vechi | Preț Nou | Ieftinire | Reducere % |")
            md_lines.append("|---|---|---|---|---|---|")
            for _, r in credible_drops.head(5).iterrows():
                md_lines.append(_drop_row(r))
        else:
            md_lines.append("*Nicio scădere credibilă peste 200 € în acest interval.*")
        if not suspect_drops.empty:
            md_lines.append(
                "\n⚠️ **De verificat manual** (scădere >50% dintr-o dată — "
                "probabil eroare de extracție, nu chilipir):"
            )
            md_lines.append("| Anunț | Platformă | Preț Vechi | Preț Nou | Ieftinire | Reducere % |")
            md_lines.append("|---|---|---|---|---|---|")
            for _, r in suspect_drops.head(5).iterrows():
                md_lines.append(_drop_row(r))
    else:
        md_lines.append("*Nu s-au înregistrat scăderi recente peste 200 €.*")

    md_lines.append("\n---\n")
    md_lines.append(f"## 4. 🚀 Top Modele cu Cea Mai Mare Lichiditate (Viteză Vânzare, bandă {band_label()})")
    if not top_liquid.empty:
        md_lines.append("| Marcă | Model | Segment An | Zile Mediane Vânzare | Observații (vândute) | Cerere / Status | Scor Lichiditate |")
        md_lines.append("|---|---|---|---|---|---|---|")
        for _, r in top_liquid.iterrows():
            md_lines.append(
                f"| {r['brand']} | {r['model']} | {r['year_range']} | **{r['median_days_to_sell']:.0f} zile** "
                f"| {int(r.get('sold_or_inactive_count') or 0)} | {r['liquidity_tier']} | {r['liquidity_score']}/100 |"
            )
    else:
        md_lines.append(
            "*Date insuficiente pentru un top de lichiditate credibil "
            "(minim 10 anunțuri inactive/vândute per segment).*"
        )

    if not cross_matches.empty:
        md_lines.append("\n---\n")
        md_lines.append(f"## 5. 🎯 Oportunități Cross-Platform (Aceeași Mașină la Prețuri Diferite, bandă {band_label()})")
        md_lines.append("| Mașină | Sursă Ieftină | Preț Minim | Sursă Scumpă | Preț Maxim | Diferență | Încredere |")
        md_lines.append("|---|---|---|---|---|---|---|")
        for _, r in cross_matches.head(5).iterrows():
            t = truncate(r['title'], 35).replace("|", "/")
            cheap_link = md_link(r['cheapest_source'], r.get('cheapest_url'))
            exp_link = md_link(r['expensive_source'], r.get('expensive_url'))
            confidence = r.get('confidence') or "—"
            md_lines.append(
                f"| {t} | {cheap_link} | **{r['cheapest_price_eur']:,.0f} €** | {exp_link} | {r['expensive_price_eur']:,.0f} € | **+{r['price_diff_eur']:,.0f} € (-{r['savings_pct']}%)** | {confidence} |"
            )

    # 6. Oportunități de Import -> România (țările reale din rezultate)
    try:
        from cross_border_arbitrage import find_top_import_arbitrage_deals
        df_import = find_top_import_arbitrage_deals(db_path=db_path, min_profit_eur=1200.0, min_roi_pct=10.0, limit=10)
        if not df_import.empty:
            countries = ", ".join(sorted(df_import['origin_country'].astype(str).unique()))
            md_lines.append("\n---\n")
            md_lines.append(f"## 6. 🚢 Top Oportunități de Import ({countries}) -> România")
            md_lines.append(
                f"*Preț extern în banda {band_label()}; prețul RO estimat "
                "poate depăși banda — e rezultatul arbitrajului.*"
            )
            header = "| Țară | Model | Preț Extern | Piață România | Cost Import | Profit NET | ROI % | Bază preț RO | Link |"
            sep = "|---|---|---|---|---|---|---|---|---|"

            def _import_row(r):
                t = truncate(r['title'], 30)
                url_str = md_link("Vezi Oferta", r.get('url')) if safe_url(r.get('url')) else "N/A"
                basis = import_price_basis_label(r)
                return (
                    f"| **{r['origin_country']}** | {t} | {r['foreign_price_eur']:,.0f} € "
                    f"| {r['estimated_ro_price_eur']:,.0f} € | {r['import_expenses_eur']:,.0f} € "
                    f"| **+{r['net_profit_eur']:,.0f} €** | **+{r['roi_pct']:.1f}%** "
                    f"| {basis} | {url_str} |"
                )

            if "needs_manual_review" in df_import.columns:
                credible = df_import[~df_import["needs_manual_review"].fillna(False)]
                flagged = df_import[df_import["needs_manual_review"].fillna(False)]
            else:
                credible, flagged = df_import, df_import.iloc[0:0]

            if not credible.empty:
                md_lines.append(header)
                md_lines.append(sep)
                for _, r in credible.head(5).iterrows():
                    md_lines.append(_import_row(r))
            else:
                md_lines.append("*Nicio oportunitate de import credibilă peste prag în acest interval.*")

            if not flagged.empty:
                md_lines.append(
                    "\n⚠️ **De verificat manual** (ROI peste plafonul de sanity de 25% sau "
                    "comparabile insuficiente — probabil preț RO estimat greșit, nu profit real):"
                )
                md_lines.append(header)
                md_lines.append(sep)
                for _, r in flagged.head(5).iterrows():
                    md_lines.append(_import_row(r))
                    if r.get('review_reason'):
                        md_lines.append(f"| | ↳ {r['review_reason']} | | | | | | | |")
    except Exception:
        pass

    # 7. Sănătatea scraperelor (ultima rulare înregistrată)
    try:
        health = scraper_health if scraper_health is not None else get_latest_scraper_health(db_path)
        md_lines.extend(format_scraper_health_section(health))
    except Exception:
        pass

    # 8. Evoluția pieței din agregatele zilnice (market_daily, linia ALL)
    try:
        history = market_history if market_history is not None else get_market_daily_history(db_path=db_path)
        md_lines.extend(format_market_evolution_section(history))
    except Exception:
        pass

    # 9. Acoperirea recensământului (records injectate de pipeline)
    try:
        md_lines.extend(format_census_coverage_section(census_records))
    except Exception:
        pass

    md_lines.append("\n---\n")
    md_lines.append("*Raport generat de motorul ScraperAnalistAutomobile. Utilizați pentru decizii informate de flipping și arbitraj auto.*")

    report_content = "\n".join(md_lines)
    report_filename = os.path.join(output_dir, f"daily_market_report_{today_str}.md")
    with open(report_filename, "w", encoding="utf-8") as f:
        f.write(report_content)

    print(f"[+] Raport zilnic salvat cu succes: {report_filename}")

    # Transmitere alerte sumare Discord / Telegram dacă sunt configurate
    discord_url = os.getenv("DISCORD_WEBHOOK_URL")
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID")

    summary_text = (
        f"📊 **RAPORT ZILNIC BURSA AUTO ({today_str})**\n"
        f"🚗 **Anunțuri Active în Bandă:** {stats.get('active_in_band_listings', stats['active_listings']):,} | 🔻 **Ieftiniri Recente:** {len(drops_df)}\n"
        f"💎 **Top Chilipiruri:** {len(arbitrage_deals)} oportunități cu Deal Score ridicat\n"
        f"🎯 **Discrepanțe Cross-Platform:** {len(cross_matches)} mașini cu diferențe de preț"
    )

    if send_discord and discord_url:
        try:
            requests.post(discord_url, json={"content": summary_text}, timeout=10)
            print("    [OK Discord] Sumar raport zilnic expediat.")
        except Exception:
            pass

    if send_telegram and tg_token and tg_chat_id:
        try:
            requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={"chat_id": tg_chat_id, "text": summary_text, "parse_mode": "Markdown"},
                timeout=10
            )
            print("    [OK Telegram] Sumar raport zilnic expediat.")
        except Exception:
            pass

    return report_filename


if __name__ == "__main__":
    print("=== TEST DAILY MARKET REPORTER ===")
    path = generate_daily_market_report(send_discord=False, send_telegram=False)
    print(f"Raport salvat la: {path}")
