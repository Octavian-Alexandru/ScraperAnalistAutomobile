# FILE: deal_scorer.py
"""
Sistem de Scoring Compozit al Oportunității (Deal Score 0-100).
Transformă o listă brută de anunțuri într-un clasament inteligent de oportunități
financiare pe piața auto din România.

Ponderi Deal Score:
- 30% Marjă Profit Net (după recondiționare și cheltuieli)
- 20% Lichiditate Model (Days-to-Sell & Rotație Capital)
- 15% Zile pe Piață (pârghie de negociere cu vânzătorul)
- 15% Discount Procentual față de Piață
- 10% Profil Vânzător (Privat vs Dealer)
- 10% Calitate Anunț & Risc Vizual (VIN prezent, poze clare, descriere detaliată)

Badge-uri:
- 🟢 80 - 100: "CUMPĂRĂ ACUM (Super Chilipir)"
- 🟡 60 - 79:  "Merită investigat"
- 🔴 sub 60:   "Risc ridicat / Marjă slabă"

Scoring onest (P2, 02.01.2027):
- Revânzarea nu e prețul ML brut (preț CERUT estimat), ci prețul de
  tranzacție estimat: cerut −5…−8% negociere, afișat ca interval.
  Profit/ROI/scor folosesc mijlocul intervalului (−6,5%).
- Bonusul ROI mare (+5 pct la ROI ≥20%) se acordă doar cu comparabile
  suficiente în DB (≥5, același prag ca MIN_RO_COMPARABLES la import);
  sub prag = încredere scăzută, marcat explicit, fără badge super_deal.
- „Stă mult la vânzare" nu mai e sweet spot de negociere, ci semnal că
  prețul a atins plafonul pieței: punctele DOM scad după ~2 săptămâni
  și de la 60 de zile scorul e plafonat sub super_deal.
- Rulajul mult peste mediana comparabilelor e penalizat separat:
  ML-ul subponderează km (ex. Clio IV GrandTour 237k km evaluat
  8.794 €, când unul cu 141k km era 5.990 € la dealer).
"""

import sys

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from typing import Dict, Any, List, Optional
from maintenance_estimator import calculate_net_profit
from liquidity_tracker import get_model_liquidity

# --- Praguri scoring onest (P2) ---
# Același minim ca la import (cross_border_arbitrage.MIN_RO_COMPARABLES):
# sub 5 comparabile stricte, prețul ML nu e susținut de piața reală.
MIN_COMPARABLES_CONFIDENCE = 5
ROI_BONUS_MIN_PCT = 20.0
ROI_BONUS_POINTS = 5.0
# Negocierea tipică la revânzare: tranzacția închide 5–8% sub prețul
# cerut estimat de ML. Intervalul se afișează; scorul folosește mijlocul.
RESALE_NEGOTIATION_PCT_MIN = 5.0
RESALE_NEGOTIATION_PCT_MAX = 8.0
# De la ~6 săptămâni anunțul e „stale": piața a respins prețul cerut.
STALE_DAYS_THRESHOLD = 45
# De la 2 luni (ex. Duster Extreme ~2 luni la ~11.000 €) plafon de
# piață atins aproape sigur: fără badge super_deal, oricât ar spune ML.
VERY_STALE_DAYS_THRESHOLD = 60
SUPER_DEAL_SCORE_CAP = 79
# Rulaj față de mediana comparabilelor (aceeași marcă/model/an±1/
# combustibil, FĂRĂ filtru de km — altfel comparația e circulară).
HIGH_KM_RATIO_FLAG = 1.5
# Fără comparabile, doar rulajul absolut extrem e semnal în sine:
# bazinul de cumpărători se subțiază puternic peste ~250k km.
VERY_HIGH_KM_ABSOLUTE = 250_000


def resale_price_interval(ml_asking_price: float) -> Dict[str, float]:
    """Intervalul prețului de tranzacție estimat din prețul cerut ML.

    low = cerut −8% (negociere dură), high = cerut −5%, central =
    mijlocul (−6,5%), folosit pentru profit/ROI/scor.
    """
    low = ml_asking_price * (1 - RESALE_NEGOTIATION_PCT_MAX / 100.0)
    high = ml_asking_price * (1 - RESALE_NEGOTIATION_PCT_MIN / 100.0)
    return {
        "low_eur": round(low, 2),
        "central_eur": round((low + high) / 2.0, 2),
        "high_eur": round(high, 2),
    }


def high_mileage_penalty(
    mileage_km: Optional[int],
    comparable_median_km: Optional[float],
) -> float:
    """Penalizare (puncte Deal Score) pentru rulaj mult peste comparabile.

    Trepte pe raportul km/mediana comparabilelor: >1,25 → 4 pct,
    ≥1,5 → 8 pct (cazul Clio 237k vs ~141k = 1,68), ≥1,75 → 12 pct.
    Fără mediană de comparabile: 5 pct doar la rulaj absolut ≥250k.
    Nu corectăm prețul ML cu un factor inventat — penalizăm scorul și
    semnalăm, prețul rămâne de verificat manual.
    """
    if not mileage_km or mileage_km <= 0:
        return 0.0
    if comparable_median_km and comparable_median_km > 0:
        ratio = mileage_km / float(comparable_median_km)
        if ratio >= 1.75:
            return 12.0
        if ratio >= HIGH_KM_RATIO_FLAG:
            return 8.0
        if ratio > 1.25:
            return 4.0
        return 0.0
    return 5.0 if mileage_km >= VERY_HIGH_KM_ABSOLUTE else 0.0


def compute_deal_score(
    predicted_market_price: Optional[float],
    asked_price: float,
    brand: str,
    model: str,
    year: int,
    mileage_km: int,
    fuel_type: Optional[str] = None,
    seller_type: Optional[str] = None,
    days_on_market: Optional[int] = None,
    visual_risk_score: Optional[float] = None,
    has_vin: bool = False,
    safety_margin_eur: float = 300.0,
    source: Optional[str] = None,
    country: Optional[str] = None,
    location: Optional[str] = None,
    comparable_count: Optional[int] = None,
    comparable_median_km: Optional[float] = None
) -> Dict[str, Any]:
    """
    Calculează Deal Score-ul complet (0-100) și planul optim de negociere.
    Dacă predicted_market_price nu este furnizat sau este nul,
    folosește automat motorul multi-tier de evaluare (valuation_engine).

    comparable_count = comparabile în DB (aceeași marcă/model, an ±1,
    km apropiat, fără anunțul însuși; criteriul exact îl definește
    apelantul). None = neevaluat:
    fără bonus ROI, încredere „neevaluată" (nu „scăzută" — nu știm).
    comparable_median_km = mediana km a comparabilelor largi
    (fără filtru de km), pentru penalizarea de rulaj mare.
    """
    valuation_tier = "precomputed"
    if not predicted_market_price or predicted_market_price <= 0:
        try:
            from valuation_engine import valuation_engine
            v_res = valuation_engine.estimate_price(brand, model, year, mileage_km, fuel_type)
            predicted_market_price = v_res["predicted_price_eur"]
            valuation_tier = v_res["valuation_tier"]
        except Exception:
            predicted_market_price = max(1000.0, asked_price)
            valuation_tier = "fallback_asked"

    # 1. Calcul financiar net pe prețul de TRANZACȚIE estimat, nu pe
    # ML brut: ML estimează prețul cerut al comparabilelor, iar
    # revânzarea închide 5–8% sub cerut (negociere). Profit/ROI/scor
    # folosesc mijlocul intervalului; intervalul rămâne în financials
    # pentru afișare onestă (nu cifră punctuală).
    ml_asking_price = float(predicted_market_price)
    resale = resale_price_interval(ml_asking_price)
    fin_eval = calculate_net_profit(
        predicted_market_price=resale["central_eur"],
        asked_price=asked_price,
        brand=brand,
        model=model,
        year=year,
        mileage_km=mileage_km,
        fuel_type=fuel_type,
        safety_margin_eur=safety_margin_eur,
        source=source,
        country=country,
        location=location
    )

    net_profit = fin_eval["net_profit_margin"]
    gross_profit = fin_eval["gross_profit_margin"]
    discount_pct = fin_eval["discount_pct"]
    roi_pct = fin_eval["net_roi_pct"]
    maint_cost = fin_eval["maintenance_cost"]

    # Intervalul de profit corespunzător intervalului de revânzare
    # (aceleași costuri: recondiționare + marjă siguranță + import P0).
    fixed_costs = (
        asked_price + maint_cost + safety_margin_eur
        + float(fin_eval.get("import_cost_eur") or 0.0)
    )
    fin_eval["ml_asking_price_eur"] = round(ml_asking_price, 2)
    fin_eval["resale_price_low_eur"] = resale["low_eur"]
    fin_eval["resale_price_central_eur"] = resale["central_eur"]
    fin_eval["resale_price_high_eur"] = resale["high_eur"]
    fin_eval["net_profit_low_eur"] = round(resale["low_eur"] - fixed_costs, 2)
    fin_eval["net_profit_high_eur"] = round(resale["high_eur"] - fixed_costs, 2)

    # Încrederea în evaluare, din comparabilele reale din DB.
    if comparable_count is None:
        confidence_level = "neevaluată"
        low_confidence = False
    elif comparable_count >= MIN_COMPARABLES_CONFIDENCE:
        confidence_level = "ridicată"
        low_confidence = False
    else:
        confidence_level = "scăzută"
        low_confidence = True
    flags: List[str] = []
    if low_confidence:
        flags.append(
            f"încredere scăzută: doar {comparable_count} comparabile "
            f"în DB (minim {MIN_COMPARABLES_CONFIDENCE})"
        )

    # --- PONDERE 1: MARJĂ PROFIT NET (30 puncte max) ---
    # 0 puncte dacă net_profit <= 0
    # 30 puncte dacă net_profit >= 2.500 EUR sau ROI >= 25%
    if net_profit <= 0:
        score_net_profit = 0.0
    else:
        score_net_profit = min(30.0, (net_profit / 2500.0) * 30.0)
        # Bonus ROI mare doar cu comparabile suficiente: un ROI ≥20%
        # fără piață reală în spate e mai probabil eroare ML decât
        # chilipir (aceeași logică ca plafonul sanity ROI 25%).
        if roi_pct >= ROI_BONUS_MIN_PCT and confidence_level == "ridicată":
            score_net_profit = min(30.0, score_net_profit + ROI_BONUS_POINTS)

    # --- PONDERE 2: LICHIDITATE MODEL (20 puncte max) ---
    liq_data = get_model_liquidity(brand, model, year)
    raw_liq_score = liq_data.get("liquidity_score") or 50  # 0-100; None = date insuficiente -> neutru
    score_liquidity = (raw_liq_score / 100.0) * 20.0

    # --- PONDERE 3: ZILE PE PIAȚĂ (15 puncte max) ---
    # P2: „stă mult" nu e sweet spot, e semnal de plafon de piață:
    # dacă prețul era chilipir, piața îl lua deja. Pârghia de negociere
    # există, dar e depășită de semnalul că prețul cerut a fost respins
    # (ex. Duster Extreme ~2 luni la ~11.000 €). Vârful e la 4–14 zile:
    # destul cât să negociezi, nu atât cât piața să fi spus „nu".
    dom_known = days_on_market is not None and days_on_market >= 0
    dom = int(days_on_market) if dom_known else None
    if dom is None:
        score_dom = 10.0  # vârstă necunoscută = neutru, nu presupus proaspăt
    elif dom <= 3:
        score_dom = 11.0  # nou listat: oportunitate, dar competiție mare
    elif dom <= 14:
        score_dom = 14.0
    elif dom <= 30:
        score_dom = 12.0
    elif dom < STALE_DAYS_THRESHOLD:
        score_dom = 9.0
    elif dom < VERY_STALE_DAYS_THRESHOLD:
        score_dom = 6.0
    elif dom <= 90:
        score_dom = 3.0
    else:
        score_dom = 0.0
    if dom is not None and dom >= STALE_DAYS_THRESHOLD:
        flags.append(
            f"stă mult la vânzare ({dom} zile cunoscute) — "
            "plafon de piață probabil atins"
        )

    # --- PONDERE 4: DISCOUNT PROCENTUAL (15 puncte max) ---
    # Discount optim: 15% - 35% sub piață
    # Dacă e > 50% discount, este adesea țeapă sau daună totală deghizată
    if discount_pct < 5.0:
        score_discount = 0.0
    elif discount_pct <= 35.0:
        score_discount = (discount_pct / 35.0) * 15.0
    elif discount_pct <= 50.0:
        score_discount = 12.0  # Risc ușor crescut de scam
    else:
        score_discount = 3.0   # Discount ireal (>50%), probabil daună gravă

    # --- PONDERE 5: PROFIL VÂNZĂTOR (10 puncte max) ---
    st_clean = str(seller_type).lower() if seller_type else ""
    if any(w in st_clean for w in ['particular', 'privat', 'proprietar', 'persoana fizica']):
        score_seller = 10.0  # Cel mai ușor de negociat
    elif any(w in st_clean for w in ['dealer', 'parc', 'autohaus', 'profesionist', 'firma']):
        score_seller = 6.0   # Prețuri mai rigide, TVA inclus/deductibil
    else:
        score_seller = 7.5

    # --- PONDERE 6: CALITATE ANUNȚ & FACTORI DE RISC (10 puncte max) ---
    score_quality = 5.0
    if has_vin:
        score_quality += 3.0
    if visual_risk_score is not None:
        # visual_risk_score 0 = excelent, 100 = risc maxim
        v_points = max(0.0, 2.0 * (1.0 - (visual_risk_score / 100.0)))
        score_quality += v_points
    else:
        score_quality += 1.5

    # --- PENALIZARE RULAJ MARE (P2) ---
    # ML-ul subponderează km: la rulaj mult peste comparabile, valoarea
    # estimată e optimistă și bazinul de cumpărători e mai mic.
    km_penalty = high_mileage_penalty(mileage_km, comparable_median_km)
    if km_penalty > 0:
        if comparable_median_km and comparable_median_km > 0:
            flags.append(
                f"km mult peste comparabile ({mileage_km:,} vs "
                f"mediană {comparable_median_km:,.0f} km) — "
                "evaluarea ML poate fi optimistă"
            )
        else:
            flags.append(
                f"rulaj foarte mare ({mileage_km:,} km) — "
                "bazin mic de cumpărători la revânzare"
            )

    # SCOR TOTAL FINAL
    total_deal_score = int(round(
        score_net_profit + score_liquidity + score_dom + score_discount
        + score_seller + score_quality - km_penalty
    ))
    # Plafon super_deal: încredere scăzută sau anunț foarte stale nu
    # pot fi „CUMPĂRĂ ACUM" doar pe spatele unei evaluări ML.
    if low_confidence or (dom is not None and dom >= VERY_STALE_DAYS_THRESHOLD):
        total_deal_score = min(total_deal_score, SUPER_DEAL_SCORE_CAP)
    total_deal_score = max(5, min(99, total_deal_score))

    # ATRIBUIRE BADGE ȘI RECOMANDARE
    if total_deal_score >= 80:
        badge = "🟢 CUMPĂRĂ ACUM (Super Chilipir)"
        tier_class = "super_deal"
        recommendation = (
            f"Oportunitate excelentă! Profit net estimat: +{net_profit:,.0f} € (ROI: {roi_pct}%). "
            f"Modelul {model} are lichiditate ridicată. Contactează vânzătorul imediat!"
        )
    elif total_deal_score >= 60:
        badge = "🟡 Merită investigat"
        tier_class = "good_deal"
        recommendation = (
            f"Ofertă interesantă cu marjă brută +{gross_profit:,.0f} €, dar verifică recondiționările. "
            f"Poți obține profit net bun dacă negociezi cu cel puțin 300-600 €."
        )
    else:
        badge = "🔴 Risc ridicat / Marjă slabă"
        tier_class = "poor_deal"
        recommendation = (
            f"Marjă insuficientă după scăderea costurilor de recondiționare ({maint_cost:,.0f} €). "
            f"Capital blocat fără garanția unui profit rentabil."
        )

    if flags:
        recommendation += " Atenție: " + "; ".join(flags) + "."

    # Preț recomandat de ofertă agresivă / negociere
    target_buy_offer = round(asked_price * 0.90, -1)  # 10% sub prețul cerut

    return {
        "deal_score": total_deal_score,
        "badge": badge,
        "tier_class": tier_class,
        "valuation_tier": valuation_tier,
        "recommendation": recommendation,
        "target_buy_offer_eur": target_buy_offer,
        "financials": fin_eval,
        "liquidity": liq_data,
        # Scoring onest (P2): încredere din comparabile + semnale.
        "comparable_count": comparable_count,
        "confidence_level": confidence_level,
        "low_confidence": low_confidence,
        "flags": flags,
        "days_on_market": dom,
        "resale_price_interval_eur": [resale["low_eur"], resale["high_eur"]],
        "score_breakdown": {
            "net_profit_points": round(score_net_profit, 1),
            "liquidity_points": round(score_liquidity, 1),
            "days_on_market_points": round(score_dom, 1),
            "discount_points": round(score_discount, 1),
            "seller_type_points": round(score_seller, 1),
            "quality_risk_points": round(score_quality, 1),
            "high_mileage_penalty_points": round(-km_penalty, 1)
        }
    }


if __name__ == "__main__":
    print("=== TEST COMPOSITE DEAL SCORER ===")
    test_deal = compute_deal_score(
        predicted_market_price=16500,
        asked_price=13200,
        brand="BMW",
        model="Seria 3",
        year=2019,
        mileage_km=140000,
        fuel_type="Diesel",
        seller_type="Particular",
        days_on_market=18,
        has_vin=True
    )
    print(f"Deal Score:            {test_deal['deal_score']} / 100")
    print(f"Badge:                 {test_deal['badge']}")
    print(f"Recomandare:           {test_deal['recommendation']}")
    print(f"Preț țintă negociere:  {test_deal['target_buy_offer_eur']:,.0f} €")
    print(f"Profit Net:            +{test_deal['financials']['net_profit_margin']:,.0f} € (ROI: {test_deal['financials']['net_roi_pct']}%)")
    print("\nPunctaj detaliat:")
    for k, v in test_deal['score_breakdown'].items():
        print(f"  * {k:<25}: {v} pct")
