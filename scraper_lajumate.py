# FILE: scraper_lajumate.py
"""
Scraper optimizat pentru Lajumate.ro (Auto & Autoturisme România).
- Culege rapid anunțuri auto din România sortate după cele mai recente
- Extrage: titlu, preț, valută, an, km, combustibil, locație, vânzător
- Suportă Early Stopping și salvare automată în SQLite prin `save_scraped_data` cu source='lajumate'
"""

import sys
import re
import time
import random
import hashlib
import datetime
from typing import Dict, Any, Optional
import pandas as pd
from bs4 import BeautifulSoup
import requests

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from car_features import enrich_listing_dict
from db_helper import save_scraped_data, get_known_car_ids_and_prices
from logger_config import logger

MAX_PAGES_DEFAULT_DAILY = 5
MAX_PAGES_DEFAULT_FULL = 25


def normalize_number(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    text_clean = str(text).split(',')[0].replace('.', '').replace(' ', '')
    digits = ''.join(filter(str.isdigit, text_clean))
    return int(digits) if digits else None


def parse_lajumate_card(soup_item) -> Dict[str, Any]:
    """Parsează un card de anunț auto de pe Lajumate.ro.

    Structura nouă (Next.js, verificată 27.12.2026): cardul ESTE elementul
    <a href="/ad/<slug>-<id>">, cu segmente de text: titlu, „5.000 eur",
    locație, opțional „Promovat". Vechea rută *_auto-*.html redirecționa
    spre homepage — de aici „0 rezultate".
    """
    try:
        if getattr(soup_item, "name", None) == "a" and "/ad/" in str(soup_item.get("href", "")):
            link_el = soup_item
        else:
            link_el = soup_item.find('a', href=lambda h: h and '/ad/' in str(h))
        if not link_el:
            return {}

        url = link_el.get('href', '')
        if not url.startswith('http'):
            url = f"https://lajumate.ro{url}"

        # Car ID din URL: /ad/<slug>-<id numeric>
        id_match = re.search(r'-(\d+)(?:[/?#]|$)', url)
        car_id = id_match.group(1) if id_match else hashlib.md5(url.encode()).hexdigest()[:10]

        segments = [s.strip() for s in link_el.stripped_strings if s.strip()]
        img_el = link_el.find('img')
        alt_title = img_el.get('alt') if img_el else None
        # Alt-ul e uneori generic („Body ad”); segmentul de text e titlul real.
        title = segments[0] if segments else alt_title
        if title and title.lower() in ("body ad", "promovat", "premium") and alt_title:
            title = alt_title

        # Preț și valută: segment de forma „5.000 eur” / „25.000 lei”
        price = None
        currency = "EUR"
        price_idx = None
        for idx, seg in enumerate(segments):
            m = re.search(r'([\d][\d\.\s]*)\s*(eur|euro|€|lei|ron)\b', seg, re.IGNORECASE)
            if m:
                price = normalize_number(m.group(1))
                currency = "RON" if m.group(2).lower() in ("lei", "ron") else "EUR"
                price_idx = idx
                break

        text_block = " ".join(segments)

        # An fabricație
        year_match = re.search(r'\b(20[0-2]\d)\b', text_block)
        year = int(year_match.group(1)) if year_match else None

        # Kilometraj
        km_match = re.search(r'(?<!\d)(\d{1,3}(?:\.\d{3})+|\d{4,6})\s*km\b', text_block, re.IGNORECASE)
        mileage_km = normalize_number(km_match.group(1)) if km_match else None

        # Combustibil
        fuel_type = None
        if re.search(r'\b(diesel|motorina)\b', text_block, re.IGNORECASE):
            fuel_type = "Diesel"
        elif re.search(r'\b(benzina|benzină)\b', text_block, re.IGNORECASE):
            fuel_type = "Benzina"
        elif re.search(r'\b(hibrid|hybrid)\b', text_block, re.IGNORECASE):
            fuel_type = "Hibrid"
        elif re.search(r'\b(electric[a]?)\b', text_block, re.IGNORECASE):
            fuel_type = "Electric"

        # Locație: segmentul de după preț (excluzând eticheta „Promovat”)
        location = "România"
        if price_idx is not None:
            for seg in segments[price_idx + 1:]:
                if seg.lower() not in ("promovat", "premium"):
                    location = seg
                    break

        # P1: specificații din titlu + segmentele cardului.
        specs = enrich_listing_dict({"title": title}, extra_text=text_block)
        return {
            "transmission": specs.get("transmission"),
            "drivetrain": specs.get("drivetrain"),
            "power_hp": specs.get("power_hp"),
            "body_type": specs.get("body_type"),
            "car_id": car_id,
            "url": url,
            "title": title,
            "price": price,
            "currency": currency,
            "year": year,
            "mileage_km": mileage_km,
            "fuel_type": fuel_type,
            "seller": "Lajumate Vânzător",
            "seller_type": "Particular",
            "location": location,
            "scrape_date": datetime.datetime.now().strftime("%Y-%m-%d")
        }
    except Exception:
        return {}


def extract_lajumate_cards(html: str):
    """Extrage cardurile /ad/ dintr-o pagină de listare (deduplicate)."""
    soup = BeautifulSoup(html, 'html.parser')
    seen_hrefs = set()
    items = []
    for a in soup.find_all('a', href=lambda h: h and '/ad/' in str(h)):
        if a['href'] not in seen_hrefs:
            seen_hrefs.add(a['href'])
            items.append(a)
    return items


def scrape_lajumate(daily_mode: bool = True, max_pages: int = MAX_PAGES_DEFAULT_DAILY, early_stopping: Optional[bool] = None) -> pd.DataFrame:
    """
    Scrapează cele mai recente anunțuri auto de pe Lajumate.ro.
    """
    if early_stopping is None:
        early_stopping = daily_mode
    if not daily_mode and max_pages == MAX_PAGES_DEFAULT_DAILY:
        max_pages = MAX_PAGES_DEFAULT_FULL
    logger.info(f"[lajumate] Pornim culegerea datelor pentru primele {max_pages} pagini...")
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "ro-RO,ro;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    })

    known_cars = get_known_car_ids_and_prices(source="lajumate") if early_stopping else {}
    results = []
    consecutive_known = 0

    # Ruta nouă (verificată live 27.12.2026): vechea *_auto-*.html
    # redirecționează spre homepage.
    base_url = "https://lajumate.ro/anunturi/auto-moto-si-ambarcatiuni/autoturisme?page={}"

    for page_num in range(1, max_pages + 1):
        url = base_url.format(page_num)
        try:
            time.sleep(random.uniform(1.2, 2.5))
            resp = session.get(url, timeout=15)
            if resp.status_code != 200:
                logger.warning(f"[lajumate] Status {resp.status_code} la pagina {page_num}.")
                break

            items = extract_lajumate_cards(resp.text)

            logger.info(f"[lajumate] Pagina {page_num}: detectate {len(items)} elemente brute.")

            for it in items:
                car = parse_lajumate_card(it)
                if car and car.get('title') and car.get('price'):
                    cid = f"lajumate_{car['car_id']}"
                    if early_stopping and cid in known_cars:
                        consecutive_known += 1
                        if consecutive_known >= 10:
                            logger.info(f"[lajumate] Early stopping activat la pagina {page_num}.")
                            break
                    else:
                        consecutive_known = 0

                    results.append(car)

            if consecutive_known >= 10:
                break

        except Exception as e:
            logger.error(f"[lajumate] Eroare la pagina {page_num}: {e}")
            break

    df = pd.DataFrame(results)
    if not df.empty:
        df = df.drop_duplicates(subset=['car_id'])
        stats = save_scraped_data(df, source_name="lajumate")
        logger.info(f"[lajumate] Salvare finalizată: {len(df)} mașini ({stats.get('new', 0)} noi).")
    else:
        logger.warning("[lajumate] Nu s-au extras date în această sesiune.")

    return df


if __name__ == "__main__":
    print("=== TEST SCRAPER LAJUMATE ===")
    df_laj = scrape_lajumate(max_pages=1, early_stopping=False)
    print(f"Extrase: {len(df_laj)} anunțuri.")
