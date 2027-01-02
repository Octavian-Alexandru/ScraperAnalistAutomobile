# FILE: run_daily_pipeline.py
"""
Orchestrator central pentru pipeline-ul zilnic al pietei auto.
Ruleaza automat:
1. Scraperele in mod incremental (ziua cu Early Stopping) sau complet (noaptea deep scrape)
2. Salvarea si detectarea modificarilor de pret in SQLite (cars.db)
3. Marcarea masinilor inactive / vandute (care nu au mai aparut la scraping)
4. Curatarea datelor si exportul in format Parquet ultra-rapid
5. Antrenarea si actualizarea modelului ML (models/price_model.joblib)
6. Alerte Instantanee de Arbitraj (anunturi noi subevaluate de modelul ML)
7. Raportul de caderi de pret de astazi.
"""

import os
import sys
import time
import argparse
import datetime
import importlib
import inspect
import joblib
import pandas as pd

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from db_helper import (
    get_db_stats,
    mark_inactive_listings,
    get_price_drops,
    get_new_listings_today,
    record_scraper_health,
    count_new_listings_by_source,
    record_pipeline_run,
    DB_PATH
)

# Registrul platformelor: (flag CLI sau None=mereu activ, nume afișat,
# cheia `source` din DB, modul, funcție). Folosit pentru sănătate per
# scraper în raport și pentru inactivarea doar pe sursele scanate complet.
SCRAPER_REGISTRY = [
    (None, "AutoUncle", "autouncle", "scraper_autoUncle", "scrape_autouncle"),
    ("run_autovit", "Autovit", "autovit", "scraper_autovit", "scrape_autovit"),
    ("run_olx", "OLX", "olx", "scraper_olx", "scrape_olx"),
    ("run_cautimasina", "CautiMasina", "cautimasina", "scraper_cautiMasina", "scrape_cautimasina"),
    ("run_bestauto", "BestAuto", "bestauto", "scraper_bestAuto", "scrape_bestauto"),
    ("run_plusauto", "Plus-Auto", "plusauto", "scraper_plusAuto", "scrape_plusauto"),
    ("run_carzz", "CarZZ", "carzz", "scraper_CarZZ", "scrape_carzz"),
    ("run_mobile_de", "Mobile.de (Germania)", "mobile_de", "scraper_mobile_de", "scrape_mobile_de"),
    ("run_lajumate", "Lajumate", "lajumate", "scraper_lajumate", "scrape_lajumate"),
    ("run_publi24", "Publi24", "publi24", "scraper_publi24", "scrape_publi24"),
    ("run_tiriac", "Tiriac Auto", "tiriac_auto", "scraper_tiriac_auto", "scrape_tiriac_auto"),
    ("run_autoscout24", "AutoScout24", "autoscout24", "scraper_autoscout24", "scrape_autoscout24"),
    ("run_willhaben", "Willhaben (Austria)", "willhaben", "scraper_willhaben", "scrape_willhaben"),
    ("run_otomoto", "Otomoto (Polonia)", "otomoto", "scraper_otomoto", "scrape_otomoto"),
]
# Scraperele se importă leneș, izolat per platformă (vezi load_scraper_tasks),
# ca un modul stricat să nu omoare tot pipeline-ul la pornire.

# Platforme blocate anti-bot, verificate live la 27.12.2026 (câte o pagină,
# headere normale de browser). Nu ocolim blocarea (fără evaziune/captcha/
# proxy): platforma e dezactivată explicit, cu motiv în raportul de
# sănătate, în loc de „0 rezultate” misterios la fiecare rulare. Pentru
# reactivare e nevoie de acces/API oficial sau de o cerere explicită
# per platformă (flag CLI dedicat, fără --all-scrapers), care forțează
# o retestare.
BLOCKED_SCRAPERS = {
    "cautimasina": "Anti-bot: HTTP 429 Vercel Security Checkpoint (27.12.2026)",
    "mobile_de": "Anti-bot: HTTP 403 Access denied (27.12.2026); necesar API oficial",
    "publi24": "Anti-bot: HTTP 403 Cloudflare captcha (27.12.2026)",
    "tiriac_auto": "Anti-bot: challenge JS pe tiriacauto.ro (27.12.2026)",
}


def partition_scraper_registry(flag_values, run_all=True):
    """Împarte registrul în (activate, înregistrări sănătate dezactivate).

    Platformele din BLOCKED_SCRAPERS sunt dezactivate cu motiv, inclusiv la
    run_all; excepție: cererea explicită per platformă (flag dedicat fără
    run_all) le retestează.
    """
    enabled = []
    disabled_records = []
    for flag, name, source, module, func in SCRAPER_REGISTRY:
        explicitly_requested = bool(flag) and not run_all and flag_values.get(flag)
        if source in BLOCKED_SCRAPERS and not explicitly_requested:
            disabled_records.append({
                "platform": name, "source": source, "status": "disabled",
                "listings_processed": 0, "listings_new": 0,
                "duration_sec": None, "error": BLOCKED_SCRAPERS[source],
            })
        elif flag is None or run_all or flag_values.get(flag):
            enabled.append((name, source, module, func))
        else:
            disabled_records.append({
                "platform": name, "source": source, "status": "disabled",
                "listings_processed": 0, "listings_new": 0,
                "duration_sec": None, "error": None,
            })
    return enabled, disabled_records


def attribute_new_listings(health_records, new_by_source):
    """Atribuie „Noi" per platformă fără să dubleze totalul unei surse.

    Trecerile surori (AutoScout24 DE/AT) împart același ``source`` în DB,
    deci totalul per sursă apărea identic pe ambele rânduri (4.243 + 4.243
    în raportul run-ului #235). Regulă: înregistrările cu atribuire proprie
    (``listings_new_attributed``, din recensământ) își păstrează cifra;
    totalul per sursă se atribuie doar când sursa are un singur rând.
    """
    from collections import Counter

    counts = Counter(r.get("source") for r in health_records)
    for rec in health_records:
        if rec.get("listings_new_attributed") or rec.get("status") == "disabled":
            continue
        if counts[rec.get("source")] == 1:
            rec["listings_new"] = new_by_source.get(rec.get("source"), 0)
    return health_records


def send_price_drop_alerts(drops_df: pd.DataFrame, min_drop_alert_eur: float = 500.0):
    """
    Trimite alerte automate pentru scaderi majore de pret folosind dispecerul
    rezilient de alertare (Telegram -> Discord -> Email -> Coada disc).
    """
    if drops_df.empty:
        return

    significant = drops_df[drops_df['drop_eur'] >= min_drop_alert_eur]
    if significant.empty:
        return

    lines = [f"📉 **[ALERTA BURSA AUTO]** S-au detectat {len(significant)} scăderi majore de preț (>= {min_drop_alert_eur:,.0f} EUR):\n"]
    for idx, r in significant.head(8).iterrows():
        title = str(r['title'])[:38]
        old_p = r['old_price']
        new_p = r['new_price']
        drop_eur = r['drop_eur']
        drop_pct = r['drop_pct']
        url = r.get('url', '')
        link_str = f" - [🔗 Link Anunt]({url})" if url else ""
        lines.append(f"* **{title}**: {old_p:,.0f} -> {new_p:,.0f} EUR (-{drop_eur:,.0f} EUR / -{drop_pct}%){link_str}")

    msg = "\n".join(lines)
    try:
        from alert_dispatcher import dispatch_alert_with_fallback
        res = dispatch_alert_with_fallback(subject="📉 ALERTA BURSA AUTO: Scăderi Majore de Preț", message=msg)
        print(f"    [Alert] Rezultat expediere alerte scăderi preț: {res['results']}")
    except Exception as e:
        print(f"    [!] Eroare expediere alerte prin dispecer: {e}")


def send_arbitrage_alerts(
    since_timestamp: str = None,
    min_profit_safety_margin: float = 500.0,
    min_discount_pct: float = 20.0,
    max_discount_pct: float = 50.0,
    model_path: str = "models/price_model_xgboost.joblib",
    db_path: str = DB_PATH
):
    """
    Extrage masinile noi inserate astazi in SQLite, le trece prin modelul ML (XGBoost / RF),
    calculeaza costul de reconditionare si Deal Score-ul (0-100),
    iar daca oportunitatea este rentabila trimite alerte imbogatite pe Discord si Telegram.
    """
    # Prioritizam XGBoost, fallback la RF, fallback la ValuationEngine
    chosen_path = model_path if os.path.exists(model_path) else "models/price_model.joblib"
    model = None
    mae = 1500.0
    features = []

    if os.path.exists(chosen_path):
        try:
            payload = joblib.load(chosen_path)
            model = payload.get('model')
            mae = float(payload.get('mae', 1500.0))
            features = payload.get('features', ['Brand', 'Model', 'Trim', 'year', 'mileage_km', 'fuel_type', 'engine_size'])
        except Exception as e:
            print(f"    [!] Eroare incarcare model ML ({chosen_path}): {e}. Folosim motorul de evaluare fallback...")
    else:
        print(f"    [*] Modelul ML ({chosen_path}) nu exista. Folosim motorul de evaluare fallback...")

    new_cars = get_new_listings_today(since_timestamp=since_timestamp, db_path=db_path)
    if new_cars.empty:
        new_cars = get_new_listings_today(since_timestamp=None, db_path=db_path)

    if new_cars.empty:
        print("    Nu s-au gasit anunturi noi inserate astazi pentru analiza de arbitraj.")
        return

    print(f"    [*] Evaluam {len(new_cars)} masini noi inserate astazi pentru oportunitati de arbitraj...")

    try:
        from main import (
            parse_car_title, infer_fuel_type, infer_engine_size,
            fill_engine_size, fill_power_hp, enrich_ml_features,
            ensure_feature_columns, apply_manual_penalty,
        )
        from ml_engine_upgrade import apply_advanced_features
        from deal_scorer import compute_deal_score
    except ImportError as e:
        print(f"    [!] Nu s-au putut importa modulele avansate: {e}")
        return

    # Extragere trasaturi pentru model
    new_cars[['Brand', 'Model', 'Trim']] = new_cars['title'].apply(parse_car_title)
    new_cars['Trim'] = new_cars['Trim'].fillna('Standard')
    new_cars['fuel_type'] = new_cars.apply(infer_fuel_type, axis=1)
    # Faza 10: fără implicitul 2.0 litri (supraevaluare AutoUncle);
    # mediana pe model/marcă, ca la antrenare.
    new_cars['engine_size'] = pd.to_numeric(new_cars.apply(infer_engine_size, axis=1), errors='coerce')
    # P1: specificații + generație + validare imposibilitate, ca la
    # antrenare; umplerile cu mediană vin după respingerea suspectelor.
    new_cars = enrich_ml_features(new_cars)
    new_cars = fill_engine_size(new_cars)
    new_cars = fill_power_hp(new_cars)
    new_cars['year'] = pd.to_numeric(new_cars['year'], errors='coerce')
    new_cars['mileage_km'] = pd.to_numeric(new_cars['mileage_km'], errors='coerce')
    new_cars['price_eur'] = pd.to_numeric(new_cars['price_eur'], errors='coerce')

    # Corectie rulaj concatenat
    def correct_km(row):
        km = row.get('mileage_km')
        yr = row.get('year')
        if pd.notna(km) and pd.notna(yr) and km > 500000:
            s_km = str(int(km))
            s_yr = str(int(yr))
            if s_km.startswith(s_yr) and len(s_km) > len(s_yr):
                try:
                    val = int(s_km[len(s_yr):])
                    if 100 <= val <= 500000:
                        return val
                except Exception:
                    pass
        return km

    new_cars['mileage_km'] = new_cars.apply(correct_km, axis=1)

    # Daca modelul are feature-uri extinse, le aplicam
    if 'car_age' in features:
        new_cars = apply_advanced_features(new_cars)

    from collection_config import band_bounds

    price_min, price_max = band_bounds()
    mask_valid = (
        new_cars['Brand'].notna() &
        new_cars['Model'].notna() &
        new_cars['engine_size'].notna() &
        new_cars['year'].notna() &
        (new_cars['year'] >= 2010) &
        (new_cars['year'] <= 2026) &
        new_cars['mileage_km'].notna() &
        (new_cars['mileage_km'] >= 100) &
        (new_cars['mileage_km'] <= 500000) &
        new_cars['price_eur'].notna() &
        (new_cars['price_eur'] >= price_min) &
        (new_cars['price_eur'] <= price_max)
    )
    # Specificația suspectă necorectată (cilindree/putere imposibilă)
    # nu intră în alerte: eroarea de evaluare e exact ce produce
    # „chilipiruri” false. Rămâne vizibilă în log pentru verificare.
    mask_suspect = new_cars['spec_flags'].fillna('') != ''
    if mask_suspect.any():
        print(f"    [!] {int(mask_suspect.sum())} candidati exclusi din "
              f"arbitraj: specificatie suspecta "
              f"({new_cars.loc[mask_suspect, 'spec_flags'].value_counts().to_dict()}).")
    candidates = new_cars[mask_valid & ~mask_suspect].copy()

    if candidates.empty:
        print("    Nicio masina noua nu indeplineste criteriile complete de compatibilitate ML.")
        return

    # Asiguram dtypes numerice si categorice stricte pentru modelul sklearn/xgboost
    candidates['year'] = candidates['year'].astype(int)
    candidates['mileage_km'] = candidates['mileage_km'].astype(float)
    candidates['engine_size'] = candidates['engine_size'].astype(float)
    candidates['price_eur'] = candidates['price_eur'].astype(float)
    candidates['Brand'] = candidates['Brand'].astype(str)
    candidates['Model'] = candidates['Model'].astype(str)
    candidates['Trim'] = candidates['Trim'].fillna('Standard').astype(str)
    candidates['fuel_type'] = candidates['fuel_type'].fillna('Necunoscut').astype(str)
    # Compatibilitate cu generația modelului salvat: feature-urile din
    # payload decid; coloanele cerute dar lipsă se umplu onest, nu crapă.
    if features:
        candidates = ensure_feature_columns(candidates, features)

    pred_success = False
    if model is not None:
        try:
            candidates['predicted_price'] = model.predict(candidates[features])
            # Până la reantrenarea cu `transmission` în feature-uri,
            # manualele primesc penalizarea explicită (-7% premium,
            # -5% standard); după, funcția e no-op.
            candidates = apply_manual_penalty(
                candidates, 'predicted_price', features)
            pred_success = True
        except Exception as e:
            print(f"    [!] Predictia ML a esuat ({e}). Trecem pe fallback valuation_engine...")

    if not pred_success:
        from valuation_engine import valuation_engine
        pred_list = []
        for _, row in candidates.iterrows():
            ve = valuation_engine.estimate_price(
                brand=row['Brand'],
                model=row['Model'],
                year=int(row['year']),
                mileage_km=int(row['mileage_km']),
                fuel_type=row.get('fuel_type')
            )
            pred_list.append(ve["predicted_price_eur"])
        candidates['predicted_price'] = pred_list

    candidates['profit_margin'] = candidates['predicted_price'] - candidates['price_eur']
    candidates['discount_pct'] = (candidates['profit_margin'] / candidates['predicted_price']) * 100

    threshold_margin = mae + min_profit_safety_margin
    opportunities = candidates[
        (candidates['profit_margin'] >= threshold_margin) &
        (candidates['discount_pct'] >= min_discount_pct) &
        (candidates['discount_pct'] <= max_discount_pct)
    ].sort_values(by='profit_margin', ascending=False)

    if opportunities.empty:
        print(f"    Nu s-au detectat chilipiruri noi subevaluate peste pragul de arbitraj (MAE + {min_profit_safety_margin:.0f} EUR si reducere >= {min_discount_pct}%).")
        return

    # Calculam Deal Score compozit pentru fiecare chilipir, cu gărzile P0:
    # plafon ML pe comparabile reale, km inconsistent, preț-anomalie pe
    # aceeași sursă; costul de import intră în profit prin deal_scorer.
    from arbitrage_guards import (
        comparable_prices_cached, evaluate_guards, has_vin,
    )
    comp_cache = {}
    enhanced_deals = []
    for _, r in opportunities.iterrows():
        same_source = comparable_prices_cached(
            comp_cache, db_path, r['Brand'], r['Model'], int(r['year']),
            source=r.get('source'), year_window=0,
            exclude_car_id=r.get('car_id'))
        comparables = comparable_prices_cached(
            comp_cache, db_path, r['Brand'], r['Model'], int(r['year']),
            mileage_km=float(r['mileage_km']), km_band_pct=0.30,
            year_window=1, exclude_car_id=r.get('car_id'))
        guards = evaluate_guards(
            title=r.get('title'),
            description=r.get('description'),
            structured_km=float(r['mileage_km']),
            price=float(r['price_eur']),
            predicted_price=float(r['predicted_price']),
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
            has_vin=has_vin(r.get('vin'), r.get('title'), r.get('description')),
            source=r.get('source'),
            country=r.get('country'),
            location=r.get('location'),
        )
        r_dict = dict(r)
        r_dict['predicted_price'] = pred_price
        if pred_price:
            r_dict['discount_pct'] = (
                (pred_price - float(r['price_eur'])) / pred_price * 100)
        r_dict['deal_score'] = max(5, ds['deal_score'] - guards['score_penalty'])
        r_dict['badge'] = ds['badge']
        r_dict['net_profit'] = ds['financials']['net_profit_margin']
        r_dict['maint_cost'] = ds['financials']['maintenance_cost']
        r_dict['import_cost'] = ds['financials'].get('import_cost_eur', 0)
        r_dict['roi_pct'] = ds['financials']['net_roi_pct']
        r_dict['target_buy_offer'] = ds['target_buy_offer_eur']
        r_dict['manual_reasons'] = guards['manual_reasons']
        r_dict['guard_flags'] = guards['flags']
        enhanced_deals.append(r_dict)

    df_enhanced = pd.DataFrame(enhanced_deals).sort_values(by='deal_score', ascending=False)

    # Faza 10: plafon de sanity ROI ca la import/raport — peste 25%
    # „chilipirul" e aproape sigur eroare de evaluare, nu se alertează.
    from market_reporter import ARBITRAGE_SANITY_MAX_ROI_PCT
    # P0: fără alertă nici pentru km inconsistent / preț-anomalie, nici
    # pentru profit devenit negativ după plafonul ML + costul de import.
    manual_mask = (
        (df_enhanced['roi_pct'] > ARBITRAGE_SANITY_MAX_ROI_PCT)
        | df_enhanced['manual_reasons'].apply(bool)
        | (df_enhanced['net_profit'] <= 0)
    )
    manual_review = df_enhanced[manual_mask]
    if not manual_review.empty:
        print(f"    [⚠️] {len(manual_review)} oportunități de verificat manual "
              f"(ROI peste plafonul de sanity {ARBITRAGE_SANITY_MAX_ROI_PCT:.0f}%, "
              "km inconsistent, preț-anomalie sau profit negativ după "
              "plafon ML/cost import) — fără alertă.")
        for _, r in manual_review.head(8).iterrows():
            for reason in r.get('manual_reasons') or []:
                print(f"        ↳ {str(r['title'])[:40]}: {reason}")
    df_enhanced = df_enhanced[~manual_mask]
    if df_enhanced.empty:
        print("    Nicio oportunitate credibilă după gărzile de sanity/P0.")
        return

    print(f"\n[🔥] S-AU DETECTAT {len(df_enhanced)} OPORTUNITATI NOI DE ARBITRAJ (Clasate dupa Deal Score):")
    print("-" * 95)
    for _, r in df_enhanced.head(8).iterrows():
        title = str(r['title'])[:34]
        p = r['price_eur']
        pred = r['predicted_price']
        score = r['deal_score']
        net_p = r['net_profit']
        badge = r['badge']
        print(f"  * {title:<34} | Pret: {p:,.0f} € | Estimat: {pred:,.0f} € | Scor: {score}/100 | Profit NET: {net_p:+,.0f} €")
    print("-" * 95)

    try:
        from alert_dispatcher import dispatch_alert_with_fallback
        for _, r in df_enhanced.head(6).iterrows():
            title = str(r['title']).strip()
            p = r['price_eur']
            pred = r['predicted_price']
            net_p = r['net_profit']
            maint = r['maint_cost']
            score = r['deal_score']
            badge = r['badge']
            disc = r['discount_pct']
            target_offer = r['target_buy_offer']
            year = int(r['year']) if pd.notna(r['year']) else 'N/A'
            km = int(r['mileage_km']) if pd.notna(r['mileage_km']) else 0
            fuel = r.get('fuel_type', 'N/A')
            engine = r.get('engine_size', 2.0)
            source = str(r.get('source', 'Web')).upper()
            url = r.get('url', '')
            link_str = f"\n🔗 **Link Anunt:** [Deschide Oferta]({url})" if url else ""
            import_cost = float(r.get('import_cost') or 0)
            import_str = (
                f"\n🚢 **Cost Import (transport + RAR/acte):** {import_cost:,.0f} €"
                if import_cost else "")

            discord_content = (
                f"🚨 **CHILIPIR DETECTAT: {title}**\n"
                f"🎯 **Deal Score:** `{score}/100` | {badge}\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"💰 **Preț Vânzător:** {p:,.0f} €\n"
                f"📈 **Valoare Reală ML:** {pred:,.0f} € *(-{disc:.1f}% discount)*\n"
                f"🔧 **Cost Estimat Recondiționare:** {maint:,.0f} €{import_str}\n"
                f"🟢 **Profit NET Real (după piese{'+ import' if import_cost else ''}):** +{net_p:,.0f} €\n"
                f"💡 **Ofertă Recomandată Vânzător:** **{target_offer:,.0f} €**\n"
                f"🚗 **Specificații:** An {year} | {km:,.0f} km | {engine:.1f}L {fuel}\n"
                f"🌐 **Sursă:** {source}{link_str}"
            )

            res = dispatch_alert_with_fallback(
                subject=f"🚨 CHILIPIR: {title}",
                message=discord_content,
                metadata=r.to_dict() if hasattr(r, 'to_dict') else dict(r)
            )
            print(f"    [Alert] Expediere alerta pentru {title[:30]}: {res['results']}")
            time.sleep(0.3)
    except Exception as e:
        print(f"    [!] Eroare expediere alerte arbitraj: {e}")


def load_scraper_tasks(specs):
    """
    Importă scraperele izolat, câte unul.

    specs: listă de tupluri (nume_afisat, modul, functie).
    Returnează (tasks, failures): tasks = [(nume, functie), ...] importate cu
    succes; failures = [(nume, eroare), ...] pentru modulele care au picat la
    import. Un scraper stricat nu mai blochează restul pipeline-ului.
    """
    tasks = []
    failures = []
    for name, module_name, func_name in specs:
        try:
            module = importlib.import_module(module_name)
            tasks.append((name, getattr(module, func_name)))
        except Exception as e:
            print(f"    [!] {name}: import eșuat ({module_name}.{func_name}): {e}")
            failures.append((name, e))
    return tasks, failures


def run_scraper_task_detailed(name, scraper_func, daily_mode=True, max_pages=5):
    """Rulează un scraper izolat și returnează înregistrarea de sănătate."""
    t0 = time.time()
    try:
        print(f" -> [{name}] Pornire scraping...")
        sig = inspect.signature(scraper_func)
        kwargs = {}
        if 'daily_mode' in sig.parameters:
            kwargs['daily_mode'] = daily_mode
        if 'max_pages' in sig.parameters:
            kwargs['max_pages'] = max_pages
        if 'early_stopping' in sig.parameters and 'daily_mode' not in sig.parameters:
            kwargs['early_stopping'] = daily_mode
        df_res = scraper_func(**kwargs)
        count = len(df_res) if df_res is not None else 0
        dur = time.time() - t0
        print(f"    [OK] {name}: {count} anunturi procesate in {dur:.1f}s.")
        return {
            "platform": name,
            "status": "ok" if count > 0 else "zero_results",
            "listings_processed": count,
            "duration_sec": round(dur, 1),
            "error": None,
        }
    except Exception as e:
        dur = time.time() - t0
        print(f"    [!] Eroare {name} dupa {dur:.1f}s: {e}")
        return {
            "platform": name,
            "status": "failed",
            "listings_processed": 0,
            "duration_sec": round(dur, 1),
            "error": e,
        }


def run_scraper_task(name, scraper_func, daily_mode=True, max_pages=5):
    """
    Compatibilitate: (nume, numar_anunturi, eroare_sau_None).
    """
    rec = run_scraper_task_detailed(name, scraper_func, daily_mode, max_pages)
    return rec["platform"], rec["listings_processed"], rec["error"]


def run_pipeline(
    daily_mode: bool = True,
    max_pages: int = 5,
    parallel: bool = True,
    run_all: bool = True,
    run_autovit: bool = False,
    run_olx: bool = False,
    run_cautimasina: bool = False,
    run_bestauto: bool = False,
    run_plusauto: bool = False,
    run_carzz: bool = False,
    run_mobile_de: bool = False,
    run_lajumate: bool = False,
    run_publi24: bool = False,
    run_tiriac: bool = False,
    run_autoscout24: bool = False,
    run_willhaben: bool = False,
    run_otomoto: bool = False,
    use_multi_agent: bool = False,
    use_census: bool = None,
    census_max_pages: int = None,
    backup_db: bool = True,
    skip_scraping: bool = False,
    skip_ml: bool = False
):
    start_time = time.time()
    pipeline_start_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    print("\n" + "=" * 65)
    print(f"[*] PORNIRE PIPELINE AUTO - {pipeline_start_ts}")
    print(f"    Mod: {'ZILNIC (Arbitraj Rapid cu Early Stopping)' if daily_mode else 'COMPLET (Deep Scrape, Mentenanta & Retrain ML)'}")
    print(f"    Pagini scanate: {max_pages} per scraper activ | Multi-Agent: {'ACTIV (3 agenți/site)' if use_multi_agent else 'Standard'}")
    print("=" * 65)

    # Backup automat DB înainte de rulare
    if backup_db:
        try:
            from db_optimizer import backup_database
            backup_database(DB_PATH)
        except Exception as e:
            print(f"[!] Eroare la backup DB: {e}")

    # Reziliență: Golire buffer de urgență DB și reîncercare alerte restante
    try:
        from alert_dispatcher import retry_outbox_alerts
        retry_outbox_alerts()
    except Exception as e:
        print(f"[!] Eroare verificare outbox alerte: {e}")

    try:
        from fallback_engine import recovery_buffer
        from db_helper import save_scraped_data
        recovery_buffer.drain_buffer_to_sqlite(lambda df, src: save_scraped_data(df, src, DB_PATH))
    except Exception as e:
        print(f"[!] Eroare drenare buffer recuperare: {e}")

    # -------------------------------------------------------------
    # ETAPA 1: RULARE SCRAPERE (13 PLATFORME - 10 RO + 3 VEST)
    # -------------------------------------------------------------
    # Reparare idempotentă a prețurilor istorice cu moneda simbol '€'
    # (bug Autovit: price_eur era ~5% sub prețul afișat).
    try:
        from db_helper import repair_symbol_currency_prices
        repaired = repair_symbol_currency_prices(DB_PATH)
        if any(repaired.values()):
            print(f"[*] Prețuri istorice reparate (moneda '€'): {repaired}")
    except Exception as e:
        print(f"[!] Repararea prețurilor istorice a eșuat: {e}")

    census_records = []
    census_mode = (not daily_mode) if use_census is None else use_census
    health_records = []
    if not skip_scraping:
        print("\n[ETAPA 1/4] Rulare Scrapere Active...")

        if use_multi_agent:
            print("[*] Rulare prin CRAWLER ENGINE MULTI-AGENT (2-3 pagini per agent, protectie Cloudflare activa)...")
            from crawler_engine import MultiAgentCrawlerEngine
            engine = MultiAgentCrawlerEngine(num_agents=3, batch_size_per_agent=2, db_path=DB_PATH)

            # AutoUncle Multi-Agent
            try:
                from scraper_autoUncle import parse_autouncle_article
                engine.crawl_site(
                    source_name="autouncle",
                    url_builder_fn=lambda p: f"https://www.autouncle.ro/ro/masini-second-hand?page={p}&s%5Border%5D=creation_date_desc",
                    card_parser_fn=parse_autouncle_article,
                    card_selector="article",
                    max_pages=max_pages,
                    early_stopping=daily_mode
                )
                health_records.append({
                    "platform": "AutoUncle", "source": "autouncle", "status": "ok",
                    "listings_processed": 0, "listings_new": 0,
                    "duration_sec": None, "error": None,
                })
            except Exception as e:
                print(f"[!] Eroare AutoUncle Multi-Agent: {e}")
                health_records.append({
                    "platform": "AutoUncle", "source": "autouncle", "status": "failed",
                    "listings_processed": 0, "listings_new": 0,
                    "duration_sec": None, "error": e,
                })

        else:
            # Platformele activate din registru; restul sunt „dezactivate"
            # explicit în raportul de sănătate, nu absente silențios.
            flag_values = {
                "run_autovit": run_autovit, "run_olx": run_olx,
                "run_cautimasina": run_cautimasina, "run_bestauto": run_bestauto,
                "run_plusauto": run_plusauto, "run_carzz": run_carzz,
                "run_mobile_de": run_mobile_de, "run_lajumate": run_lajumate,
                "run_publi24": run_publi24, "run_tiriac": run_tiriac,
                "run_autoscout24": run_autoscout24,
                "run_willhaben": run_willhaben, "run_otomoto": run_otomoto,
            }
            enabled_entries, disabled_records = partition_scraper_registry(
                flag_values, run_all=run_all
            )
            health_records.extend(disabled_records)

            if census_mode:
                # Recensământ complet în banda de preț (implicit
                # 1.000-15.000 EUR): paginare până la finalul
                # rezultatelor filtrate, 2-3 pagini simultan per
                # platformă, ritm politicos, checkpoint persistent —
                # plafonul per run continuă data viitoare, nu de la zero.
                from census import run_census
                enabled_sources = [src for _n, src, _m, _f in enabled_entries]
                print(f"[*] RECENSĂMÂNT complet în banda de preț pentru: {', '.join(enabled_sources)}")
                census_records = run_census(
                    sources=enabled_sources,
                    max_pages_per_platform=census_max_pages,
                    db_path=DB_PATH,
                )
                name_by_source = {src: name for name, src, _m, _f in enabled_entries}
                for rec in census_records:
                    # Trecările cu nume propriu (AutoScout24 DE/AT) îl păstrează;
                    # altfel numele din registru (Autovit, OLX...).
                    if rec.get("spec_name") and rec["platform"] == rec["spec_name"]:
                        rec["platform"] = name_by_source.get(rec["source"], rec["platform"])
                    health_records.append({
                        "platform": rec["platform"], "source": rec["source"],
                        # Progres parțial + blocare (BestAuto: 24 anunțuri,
                        # apoi 403) nu e eșec total: status onest „partial".
                        "status": (
                            "partial" if rec.get("error") and rec["listings_in_band"] > 0
                            else "failed" if rec.get("error")
                            else "ok" if rec["listings_in_band"] > 0
                            else "zero_results"),
                        "listings_processed": rec["listings_in_band"],
                        "listings_new": rec.get("listings_new", 0),
                        "listings_new_attributed": True,
                        "duration_sec": None,
                        "error": rec.get("error"),
                    })
                    stare = "complet" if rec["exhausted"] else f"continuă de la pagina {rec['next_page']}"
                    print(f"    [{rec['platform']}] {rec['pages_done']} pagini, "
                          f"{rec['listings_in_band']} în bandă, {rec['out_of_band']} în afara benzii, {stare}"
                          + (f", eroare: {rec['error']}" if rec.get("error") else ""))
                try:
                    new_by_source = count_new_listings_by_source(pipeline_start_ts, DB_PATH)
                    attribute_new_listings(health_records, new_by_source)
                    record_scraper_health(health_records, pipeline_start_ts, DB_PATH)
                except Exception as e:
                    print(f"[!] Nu am putut persista sănătatea scraperelor: {e}")
                enabled_entries = []  # recensământul înlocuiește scraperele clasice

            specs = [(name, module, func) for name, _src, module, func in enabled_entries]
            source_by_name = {name: src for name, src, _m, _f in enabled_entries}
            tasks, import_failures = load_scraper_tasks(specs)
            for name, err in import_failures:
                health_records.append({
                    "platform": name, "source": source_by_name.get(name),
                    "status": "import_failed", "listings_processed": 0,
                    "listings_new": 0, "duration_sec": None, "error": err,
                })

            if parallel and len(tasks) > 1:
                from concurrent.futures import ThreadPoolExecutor
                workers = min(len(tasks), 4)
                print(f"[*] Rulare CONCURENTA activa ({workers} thread-uri paralele)...")
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    futures = [
                        executor.submit(run_scraper_task_detailed, name, fn, daily_mode, max_pages)
                        for name, fn in tasks
                    ]
                    for fut in futures:
                        health_records.append(fut.result())
            else:
                for name, fn in tasks:
                    health_records.append(
                        run_scraper_task_detailed(name, fn, daily_mode, max_pages)
                    )
            for rec in health_records:
                if rec.get("source") is None:
                    rec["source"] = source_by_name.get(rec["platform"])

            ok_scrapers = [r for r in health_records if r["status"] in ("ok", "zero_results")]
            failed_scrapers = [r for r in health_records if r["status"] in ("failed", "import_failed")]
            print(
                f"[*] Sumar scrapere: {len(ok_scrapers)} OK, "
                f"{len(failed_scrapers)} eșuate"
                + (f" ({', '.join(r['platform'] for r in failed_scrapers)})" if failed_scrapers else "")
                + f" | total anunțuri procesate: {sum(r['listings_processed'] for r in ok_scrapers)}"
            )

            # Anunțuri noi per sursă + persistarea sănătății pentru raport.
            try:
                new_by_source = count_new_listings_by_source(pipeline_start_ts, DB_PATH)
                attribute_new_listings(health_records, new_by_source)
                record_scraper_health(health_records, pipeline_start_ts, DB_PATH)
            except Exception as e:
                print(f"[!] Nu am putut persista sănătatea scraperelor: {e}")

    else:
        print("\n[ETAPA 1/4] Scraping ignorat conform parametrului --skip-scraping.")

    # -------------------------------------------------------------
    # ETAPA 2: ACTUALIZARE STATISTICI, CURATARE & OPTIMIZARE DB
    # -------------------------------------------------------------
    print("\n[ETAPA 2/4] Sincronizare DB & Verificare Anunturi Active...")
    try:
        if skip_scraping:
            print("    Inactivare sărită: scrapingul a fost ignorat în această rulare.")
        elif daily_mode:
            # Run-ul de zi e parțial (5 pagini, early stopping): anunțurile
            # nevăzute nu sunt vândute, sunt doar dincolo de paginarea scanată.
            # Inactivarea se face doar la deep-scrape-ul de noapte.
            print("    Inactivare sărită în modul zi (scanare parțială); se face la deep-scrape.")
        else:
            if census_records:
                # Doar platformele al căror recensământ s-a încheiat:
                # la acoperire parțială, nevăzutele pot fi dincolo de
                # checkpoint, nu vândute.
                # O sursă cu mai multe treceri (AutoScout24 DE+AT) e completă
                # doar dacă TOATE trecerile ei s-au epuizat.
                by_source = {}
                for r in census_records:
                    by_source.setdefault(r["source"], []).append(bool(r["exhausted"]))
                ok_sources = sorted(src for src, flags in by_source.items() if all(flags))
            else:
                ok_sources = [
                    r["source"] for r in health_records
                    if r["status"] in ("ok", "zero_results") and r.get("source")
                ]
            if ok_sources:
                inactive_marked = mark_inactive_listings(
                    days_threshold=14, sources=ok_sources
                )
                print(f"    Anunturi marcate inactive:  {inactive_marked} (surse scanate complet: {len(ok_sources)})")
            else:
                print("    Inactivare sărită: nicio sursă scanată complet în această rulare.")
        # Optimizare indexuri si WAL checkpoint
        from db_optimizer import optimize_database
        optimize_database(DB_PATH)
    except Exception as e:
        print(f"[!] Eroare la mentenanta DB: {e}")

    # Snapshot zilnic + agregate pentru evoluția pieței (results/ e
    # comis de CI, deci istoricul supraviețuiește între run-uri).
    try:
        from db_helper import record_market_snapshot
        from snapshots import write_daily_snapshot, prune_snapshots, export_market_daily
        from collection_config import SNAPSHOT_DIR
        record_market_snapshot(db_path=DB_PATH,
                               mode="night_full" if not daily_mode else "day_fast")
        snap_path = write_daily_snapshot(DB_PATH, out_dir=SNAPSHOT_DIR)
        export_market_daily(DB_PATH)
        pruned = prune_snapshots(SNAPSHOT_DIR)
        print(f"    Snapshot piață: {snap_path} (pruned: {len(pruned)})")
    except Exception as e:
        print(f"[!] Snapshot-ul zilnic a eșuat: {e}")

    stats = get_db_stats(DB_PATH)
    print(f"    Total anunturi in SQLite:   {stats['total_listings']:,}")
    print(f"    Anunturi active (in piata): {stats['active_listings']:,}")
    print(f"    Istoric puncte de pret:     {stats['total_price_records']:,}")

    # -------------------------------------------------------------
    # ETAPA 3: PREPROCESARE & RE-ANTRENARE MODEL ML
    # -------------------------------------------------------------
    # In modul noapte (--full), re-antrenam intotdeauna modelul.
    # In modul zi, re-antrenam doar daca nu s-a cerut explicit --skip-ml.
    if not skip_ml:
        print("\n[ETAPA 3/4] Preprocesare Inteligenta & Actualizare Model ML...")
        try:
            from main import run_preprocessing_and_training
            df_clean, model_stats = run_preprocessing_and_training()
            print(f"    [OK] Parquet generat cu succes: {len(df_clean):,} anunturi validate.")
            print(f"    [OK] Model ML actualizat: R2 = {model_stats['r2']*100:.1f}%, MAE = +- {model_stats['mae']:.0f} EUR")
        except Exception as e:
            print(f"[!] Eroare la preprocesare/ML: {e}")
    else:
        print("\n[ETAPA 3/4] Preprocesare ML ignorata conform parametrului --skip-ml.")

    # -------------------------------------------------------------
    # ETAPA 4: ALERTE DE ARBITRAJ SI SCADERI DE PRET
    # -------------------------------------------------------------
    print("\n[ETAPA 4/4] Scanare Oportunitati de Arbitraj & Scaderi de Pret...")

    # 4.1 Alerte Oportunitati Noi de Arbitraj (Instant Push)
    try:
        print("\n[*] Verificare oportunitati noi de arbitraj (masini noi vs ML)...")
        send_arbitrage_alerts(
            since_timestamp=pipeline_start_ts,
            min_profit_safety_margin=500.0,
            min_discount_pct=20.0
        )
    except Exception as e:
        print(f"[!] Eroare la detectia alertelor de arbitraj: {e}")

    # 4.2 Alerte Scaderi de Pret Recente
    try:
        print("\n[*] Verificare scaderi recente de pret...")
        drops = get_price_drops(days=1, min_drop_eur=100)
        if not drops.empty:
            print(f"    S-au detectat {len(drops)} SCADERI DE PRET in ultimele 24 de ore:")
            for idx, r in drops.head(6).iterrows():
                title = str(r['title']).encode('ascii', 'ignore').decode()[:35]
                old_p = r['old_price']
                new_p = r['new_price']
                drop_eur = r['drop_eur']
                drop_pct = r['drop_pct']
                print(f"    * {title:<35} | {old_p:,.0f} -> {new_p:,.0f} EUR | Reducere: -{drop_eur:,.0f} EUR (-{drop_pct}%)")

            # Notificare webhook discord/telegram
            send_price_drop_alerts(drops, min_drop_alert_eur=500.0)
        else:
            print("    Nu s-au inregistrat modificari de pret noi in aceasta sesiune.")
    except Exception as e:
        print(f"[!] Eroare la raportul de preturi: {e}")

    # 4.3 Actualizare Indicatori de Lichiditate (Days-to-Sell)
    try:
        print("\n[*] Actualizare automata tracker de lichiditate (Days-to-Sell)...")
        from liquidity_tracker import compute_and_update_liquidity
        num_seg = compute_and_update_liquidity(DB_PATH)
        print(f"    [OK] Actualizate {num_seg} segmente de piata in tabela model_liquidity.")
    except Exception as e:
        print(f"[!] Eroare la actualizarea lichiditatii: {e}")

    # 4.3b Oportunități de Arbitraj Cross-Border (Import Vest -> România)
    try:
        print("\n[*] Scanare Oportunități Cross-Border Arbitrage (Import Germania/Austria/Vest -> RO)...")
        from cross_border_arbitrage import find_top_import_arbitrage_deals
        df_import = find_top_import_arbitrage_deals(db_path=DB_PATH, min_profit_eur=1500.0, min_roi_pct=12.0, limit=8)
        if not df_import.empty:
            print(f"\n[🚢] S-AU DETECTAT {len(df_import)} OPORTUNITĂȚI RENTABILE DE IMPORT DIN VEST (după scăderea tuturor cheltuielilor):")
            print("-" * 105)
            for _, r in df_import.iterrows():
                print(f"  * [{r['origin_country']}] {r['title'][:32]:<32} | Preț Vest: {r['foreign_price_eur']:,.0f} € | Piață RO: {r['estimated_ro_price_eur']:,.0f} € | Cheltuieli: {r['import_expenses_eur']:,.0f} € | PROFIT NET: +{r['net_profit_eur']:,.0f} € (ROI: {r['roi_pct']}%)")
            print("-" * 105)

            # Expediere alerte doar pentru ofertele credibile; cele marcate
            # „de verificat manual" (ROI peste plafonul de sanity) nu se
            # prezintă ca profit.
            from alert_dispatcher import dispatch_alert_with_fallback
            credible = df_import[~df_import.get("needs_manual_review", False).fillna(False)] \
                if "needs_manual_review" in df_import.columns else df_import
            flagged = len(df_import) - len(credible)
            if flagged:
                print(f"    [!] {flagged} oferte de import marcate 'de verificat manual' (ROI suspect) — fără alertă.")
            for _, r in credible.head(4).iterrows():
                msg = (
                    f"🚢 **OPORTUNITATE IMPORT ({r['origin_country']}): {r['title']}**\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"💶 **Preț Achiziție Extern:** {r['foreign_price_eur']:,.0f} €\n"
                    f"📈 **Valoare Revanzare RO:** {r['estimated_ro_price_eur']:,.0f} € *({r.get('valuation_source', 'ML')})*\n"
                    f"🚚 **Cheltuieli Import (Platformă + RAR + Acte):** {r['import_expenses_eur']:,.0f} €\n"
                    f"🟢 **PROFIT NET REAL:** **+{r['net_profit_eur']:,.0f} €**\n"
                    f"📊 **Randament Investiție (ROI):** **{r['roi_pct']}%**\n"
                    f"🚗 **Specificații:** An {r['year']} | {r['mileage_km']:,} km | {r.get('fuel_type', 'N/A')}\n"
                    f"🔗 **Link Anunț:** {r.get('url', 'N/A')}"
                )
                dispatch_alert_with_fallback(
                    subject=f"🚢 OPORTUNITATE IMPORT: {r['title']}",
                    message=msg,
                    metadata=dict(r)
                )
        else:
            print("    Nu s-au detectat mașini externe care să depășească pragul de profit de 1.500 € după deducerea transportului.")
    except Exception as e:
        print(f"    [!] Eroare scanare arbitraj cross-border: {e}")

    # 4.4 Verificare Alerte Personalizate (Watchlists)
    try:
        print("\n[*] Verificare reguli de Watchlist personalizate...")
        from watchlist_manager import check_listings_against_watchlists
        new_cars_df = get_new_listings_today(since_timestamp=pipeline_start_ts, db_path=DB_PATH)
        if not new_cars_df.empty:
            matches = check_listings_against_watchlists(new_cars_df, db_path=DB_PATH)
            if matches:
                print(f"    [🎯] S-au gasit {len(matches)} potriviri cu alertele utilizatorilor din Watchlist!")
                for m in matches[:5]:
                    print(f"    * Notificare pentru [{m['user_name']}]: {m['car_title']} ({m['price_eur']:,.0f} €)")
            else:
                print("    Nicio potrivire noua cu regulile active de Watchlist.")
    except Exception as e:
        print(f"[!] Eroare la verificarea watchlist-urilor: {e}")

    # 4.4b Verificare Automată VIN & Cazier Tehnic (RAR / CEPiK / NHTSA)
    try:
        print("\n[*] Verificare Automată Serii de Șasiu (VIN & Cazier Tehnic)...")
        from vin_checker import batch_verify_database_vins
        vin_stats = batch_verify_database_vins(db_path=DB_PATH, limit=100)
        if vin_stats.get("vins_extracted", 0) > 0:
            print(f"    [🔍] Scanate: {vin_stats['scanned']} | VIN-uri detectate: {vin_stats['vins_extracted']} ({vin_stats['valid_vins']} valide ISO, {vin_stats['suspicious_vins']} suspiciuni an)")
        else:
            print("    [OK] Verificare VIN completată: nicio serie nouă de șasiu de decodat în acest lot.")
    except Exception as e:
        print(f"[!] Eroare la verificarea seriilor VIN: {e}")

    # 4.5 Generare Raport Zilnic de Piata (Market Intelligence)
    try:
        print("\n[*] Compilare Raport Zilnic Automat de Piata...")
        from market_reporter import generate_daily_market_report
        coverage = census_records or None
        if coverage is None:
            try:
                from census import load_checkpoint, PLATFORMS
                from collection_config import CHECKPOINT_PATH
                ckpt = load_checkpoint(CHECKPOINT_PATH)
                coverage = [{
                    "platform": (PLATFORMS[k].display_name or PLATFORMS[k].name) if k in PLATFORMS else k,
                    "pages_done": v.get("last_run_pages", 0),
                    "listings_in_band": v.get("last_run_listings", 0),
                    "out_of_band": 0, "exhausted": v.get("exhausted", False),
                    "next_page": v.get("next_page", 1), "error": None,
                } for k, v in ckpt.items()] or None
            except Exception:
                coverage = None
        rep_path = generate_daily_market_report(db_path=DB_PATH, send_discord=True, send_telegram=True, scraper_health=health_records or None, census_records=coverage)
        print(f"    [OK] Raport generat si salvat la: {rep_path}")
    except Exception as e:
        print(f"[!] Eroare la generarea raportului de piata: {e}")

    # -------------------------------------------------------------
    # ETAPA 5: GARD DE DIMENSIUNE (push-ul nu trebuie respins vreodată)
    # Run-ul #230 a pierdut tot recensământul pentru că modelul a trecut
    # de 100 MB. Modelele sunt deja gardate la salvare; aici compactăm
    # DB-ul după ultimele scrieri și verificăm toate artefactele comise.
    # -------------------------------------------------------------
    try:
        from db_optimizer import compact_database, db_size_report, ensure_db_under_limit
        from artifact_guard import scan_oversized_artifacts
        report = db_size_report(DB_PATH)
        if report.get("over_warn_threshold"):
            print(f"    [!] DB la {report['size_mb']:.1f} MB, peste pragul de "
                  f"{report['warn_mb']:.0f} MB — compactăm cu arhivare...")
            compact_database(DB_PATH, archive=True)
            report = db_size_report(DB_PATH)
        # Gard dur (faza 9): #238 a rulat 1h30, dar push-ul a fost respins
        # cu DB-ul peste 100 MB și recensământul s-a pierdut. Avertismentul
        # nu ajunge — escaladăm până sub limita sigură înainte de push.
        guard = ensure_db_under_limit(DB_PATH)
        if guard.get("steps"):
            print(f"    Gard DB: {guard['size_mb']:.1f} MB "
                  f"(limită dură {guard['hard_limit_mb']:.0f} MB, "
                  f"sub limită: {guard['under_limit']})")
            report = db_size_report(DB_PATH)
        print(f"    DB final: {report['size_mb']:.1f} MB "
              f"(cele mai mari: "
              + ", ".join(f"{t['name']} {t['size_mb']:.1f} MB"
                          for t in report.get("largest_tables", [])[:3])
              + ")")
        scan = scan_oversized_artifacts()
        if scan["oversized"]:
            for item in scan["oversized"]:
                level = "PERICOL push respins" if item["over_hard_limit"] else "avertisment"
                print(f"    [!] Artefact mare ({level}): {item['path']} "
                      f"= {item['size_mb']:.1f} MB")
        else:
            print(f"    Artefacte verificate: {scan['checked']} fișiere, "
                  f"niciunul peste {scan['warn_mb']:.0f} MB. Push sigur.")
    except Exception as e:
        print(f"[!] Gardul de dimensiune a eșuat: {e}")

    record_pipeline_run(
        started_at=pipeline_start_ts,
        finished_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        mode="day_fast" if daily_mode else "night_full",
        status="success",
        db_path=DB_PATH,
    )
    total_elapsed = time.time() - start_time
    print("\n" + "=" * 65)
    print(f"[SUCCESS] PIPELINE FINALIZAT IN {total_elapsed:.1f} SECUNDE ({total_elapsed/60:.2f} MINUTE)")
    print("=" * 65 + "\n")


def main():
    parser = argparse.ArgumentParser(description="Daily Car Market Pipeline Orchestrator (14 Platforme)")
    parser.add_argument("--full", action="store_true", help="Ruleaza modul nocturn complet (fara early stopping, sincronizare DB, retrain ML)")
    parser.add_argument("--pages", type=int, default=5, help="Numar pagini scanate per scraper (implicit 5 pentru zi, 25 pentru full)")
    parser.add_argument("--sequential", action="store_true", help="Ruleaza scraperele secvential (default este in paralel)")
    parser.add_argument("--all-scrapers", action="store_true", default=True, help="Include toate cele 14 scrapere disponibile (default: True)")
    parser.add_argument("--single-scraper", action="store_true", help="Ruleaza doar AutoUncle")
    parser.add_argument("--multi-agent", action="store_true", help="Ruleaza motorul de crawling multi-agent (2-3 pagini per agent, protectie Cloudflare)")
    parser.add_argument("--autovit", action="store_true", help="Include scraperul Autovit")
    parser.add_argument("--olx", action="store_true", help="Include scraperul OLX")
    parser.add_argument("--cautimasina", action="store_true", help="Include scraperul CautiMasina")
    parser.add_argument("--bestauto", action="store_true", help="Include scraperul BestAuto")
    parser.add_argument("--plusauto", action="store_true", help="Include scraperul PlusAuto")
    parser.add_argument("--carzz", action="store_true", help="Include scraperul CarZZ")
    parser.add_argument("--mobile-de", action="store_true", help="Include scraperul Mobile.de (Germania)")
    parser.add_argument("--lajumate", action="store_true", help="Include scraperul Lajumate")
    parser.add_argument("--publi24", action="store_true", help="Include scraperul Publi24")
    parser.add_argument("--tiriac", action="store_true", help="Include scraperul Tiriac Auto Rulate")
    parser.add_argument("--autoscout24", action="store_true", help="Include scraperul AutoScout24 (Europa)")
    parser.add_argument("--willhaben", action="store_true", help="Include scraperul Willhaben (Austria)")
    parser.add_argument("--otomoto", action="store_true", help="Include scraperul Otomoto (Polonia)")
    parser.add_argument("--no-backup", action="store_true", help="Dezactiveaza backup-ul automat al bazei de date")
    parser.add_argument("--skip-scraping", action="store_true", help="Sari peste etapa de scraping")
    parser.add_argument("--skip-ml", action="store_true", help="Sari peste etapa de antrenare ML")
    parser.add_argument("--census", action="store_true", help="Forțează recensământul complet în banda de preț (implicit la --full)")
    parser.add_argument("--no-census", action="store_true", help="Dezactivează recensământul la --full (scrapere clasice)")
    parser.add_argument("--census-max-pages", type=int, default=None, help="Plafon pagini/platformă/run la recensământ (implicit CENSUS_MAX_PAGES_PER_RUN=120)")
    parser.add_argument("--price-min", type=float, default=None, help="Preț minim EUR colectare (implicit 1000)")
    parser.add_argument("--price-max", type=float, default=None, help="Preț maxim EUR colectare (implicit 15000)")
    args = parser.parse_args()

    # Daca se alege --full si utilizatorul nu a setat manual alt numar de pagini, scanam 25 pagini
    if args.full and args.pages == 5:
        max_pages = 25
    else:
        max_pages = args.pages

    run_all = not (
        args.single_scraper or args.autovit or args.olx or args.cautimasina or
        args.bestauto or args.plusauto or args.carzz or args.mobile_de or
        args.lajumate or args.publi24 or args.tiriac or args.autoscout24 or
        args.willhaben or args.otomoto
    )

    if args.price_min is not None:
        os.environ["PRICE_MIN_EUR"] = str(args.price_min)
    if args.price_max is not None:
        os.environ["PRICE_MAX_EUR"] = str(args.price_max)
    _started = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        _run_pipeline_cli(args, run_all, max_pages)
    except Exception as e:
        record_pipeline_run(
            started_at=_started,
            finished_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            mode="night_full" if args.full else "day_fast",
            status="failed",
            details=str(e),
            db_path=DB_PATH,
        )
        try:
            from failure_notifier import notify_pipeline_failure
            notify_pipeline_failure(
                context={"job": "night_full" if args.full else "day_fast", "error": str(e)}
            )
        except Exception as notify_err:
            print(f"[!] Notificarea de eșec a picat și ea: {notify_err}")
        raise


def _run_pipeline_cli(args, run_all, max_pages):
    run_pipeline(
        daily_mode=not args.full,
        max_pages=max_pages,
        parallel=not args.sequential,
        run_all=run_all,
        run_autovit=args.autovit,
        run_olx=args.olx,
        run_cautimasina=args.cautimasina,
        run_bestauto=args.bestauto,
        run_plusauto=args.plusauto,
        run_carzz=args.carzz,
        run_mobile_de=args.mobile_de,
        run_lajumate=args.lajumate,
        run_publi24=args.publi24,
        run_tiriac=args.tiriac,
        run_autoscout24=args.autoscout24,
        run_willhaben=args.willhaben,
        run_otomoto=args.otomoto,
        use_multi_agent=args.multi_agent,
        use_census=(True if args.census else False if args.no_census else None),
        census_max_pages=args.census_max_pages or (args.pages if args.full and args.pages != 5 else None),
        backup_db=not args.no_backup,
        skip_scraping=args.skip_scraping,
        skip_ml=args.skip_ml
    )


if __name__ == "__main__":
    main()
