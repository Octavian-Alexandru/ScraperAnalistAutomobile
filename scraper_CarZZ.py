# FILE: scraper_CarZZ.py
"""
Scraper optimizat pentru CarZZ.ro
- Mod ZILNIC (Daily Incremental): extrage rapid primele pagini sortate dupa cele mai noi anunturi.
- Mod COMPLET (Full Backfill): extrage pe ani/categorii.
- Salveaza direct in SQLite prin `db_helper.save_scraped_data`.
"""

import time
import random
import re
import argparse
from datetime import datetime, timezone
from typing import Dict, Any, Optional, List
import pandas as pd
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from car_features import enrich_listing_dict
from db_helper import save_scraped_data, get_known_car_ids_and_prices

# --- Configurare ---
YEARS_TO_SCRAPE = range(2014, 2027)
MAX_PAGES_DEFAULT_DAILY = 20
MAX_PAGES_DEFAULT_FULL = 30
MAX_WORKERS = 3

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
]


def random_sleep(min_delay=1.0, max_delay=3.0):
    time.sleep(random.uniform(min_delay, max_delay))


def normalize_number(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    text = text.replace('.', '').replace(',', '').replace(' ', '')
    digits = ''.join(filter(str.isdigit, text))
    return int(digits) if digits else None


def parse_carzz_listing(element) -> Dict[str, Any]:
    try:
        html = element.evaluate("el => el.outerHTML")
    except Exception:
        return {}

    soup = BeautifulSoup(html, 'html.parser')
    data = {}

    try:
        title_el = soup.select_one('span.title')
        data['car_id'] = None
        if title_el and title_el.get('id'):
            match = re.search(r'title_ad_(\d+)', title_el.get('id'))
            if match:
                data['car_id'] = match.group(1)

        data['title'] = title_el.get_text(strip=True) if title_el else None

        a_tag = soup.find('a') if soup.name != 'a' else soup
        url = a_tag.get('href') if a_tag else None
        if url and not url.startswith('http'):
            url = "https://carzz.ro" + url
        data['url'] = url

        price_el = soup.select_one('span.price')
        price_text = price_el.get_text(strip=True) if price_el else None
        data['price'] = normalize_number(price_text)
        data['currency'] = 'EUR' if price_text and 'EUR' in price_text.upper() else 'RON' if price_text else 'EUR'

        info_el = soup.select_one('div.info_details')
        data['year'] = None
        data['mileage_km'] = None
        data['fuel_type'] = None

        if info_el:
            info_text = info_el.get_text(separator='|', strip=True)
            parts = [p.strip().lower() for p in info_text.split('|')]
            for part in parts:
                if 'km' in part:
                    data['mileage_km'] = normalize_number(part)
                elif len(part) == 4 and part.isdigit():
                    data['year'] = int(part)
                elif part in ['hibrid', 'benzina', 'diesel', 'electric', 'benzină']:
                    data['fuel_type'] = 'Benzina' if 'benzin' in part else ('Hibrid' if 'hib' in part else part.capitalize())

        loc_el = soup.select_one('span.location')
        data['location'] = loc_el.get_text(strip=True) if loc_el else None

        data['seller'] = None
        data['seller_type'] = None
        data['description'] = None
        data['scrape_date'] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # P1: specificații din titlu + info_details.
        enrich_listing_dict(
            data,
            extra_text=info_el.get_text(separator=' ', strip=True) if info_el else "")

    except Exception:
        return {}

    return data


def scrape_carzz_daily(max_pages: int = MAX_PAGES_DEFAULT_DAILY, early_stopping: bool = True) -> List[Dict[str, Any]]:
    results = []
    visited_ids = set()
    known_cars = get_known_car_ids_and_prices(source="carzz") if early_stopping else {}
    consecutive_unchanged = 0
    EARLY_STOP_THRESHOLD = 30

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=random.choice(USER_AGENTS),
            viewport={'width': 1920, 'height': 1080}
        )
        page = context.new_page()
        page.route("**/*", lambda route: route.abort()
                   if route.request.resource_type in ["image", "font", "media"]
                   else route.continue_())

        card_selector = 'a.main_items, li.item_list'

        for page_num in range(1, max_pages + 1):
            url = f"https://carzz.ro/autoturisme.html?order=data:descrescator&page={page_num}"
            print(f"    [CarZZ Daily] Pagina {page_num}/{max_pages} (Cele mai noi)...")

            page_success = False
            for attempt in range(3):
                try:
                    page.goto(url, timeout=30000)
                    page.wait_for_selector(card_selector, timeout=12000)
                    page_success = True
                    break
                except Exception:
                    random_sleep(2.0, 4.0)

            if not page_success:
                print(f"    [CarZZ Daily] Pagina {page_num} indisponibila.")
                break

            try:
                cards = page.query_selector_all(card_selector)
                if not cards:
                    break
                for card in cards:
                    listing = parse_carzz_listing(card)
                    cid = listing.get('car_id')
                    if not cid and listing.get('url'):
                        m = re.search(r'-(\d+)\.html', listing['url'])
                        cid = m.group(1) if m else None
                        listing['car_id'] = cid

                    price = listing.get('price')
                    if cid and cid not in visited_ids and price:
                        results.append(listing)
                        visited_ids.add(cid)

                        if early_stopping and known_cars:
                            if cid in known_cars:
                                old_p = known_cars[cid]
                                if old_p and abs(price - old_p) < 10:
                                    consecutive_unchanged += 1
                                else:
                                    consecutive_unchanged = 0
                            else:
                                consecutive_unchanged = 0

                if early_stopping and consecutive_unchanged >= EARLY_STOP_THRESHOLD:
                    print(f"    [*] [CarZZ] Early Stopping la pagina {page_num}: s-a atins granita anunturilor deja existente ({consecutive_unchanged} neschimbate).")
                    break

                random_sleep(1.0, 2.0)
            except Exception as e:
                print(f"    [!] Eroare parsare pagina {page_num}: {e}")
                break

        browser.close()

    return results



def scrape_carzz(daily_mode: bool = True, max_pages: int = MAX_PAGES_DEFAULT_DAILY) -> pd.DataFrame:
    print(f"[*] [CarZZ] Pornire scraping (Mod {'ZILNIC' if daily_mode else 'FULL'}, max {max_pages} pagini)...")
    start_time = time.time()

    if daily_mode:
        results = scrape_carzz_daily(max_pages=max_pages, early_stopping=True)
    else:
        results = scrape_carzz_daily(max_pages=max_pages, early_stopping=False)

    df = pd.DataFrame(results)
    if not df.empty:
        df.drop_duplicates(subset=['car_id'], inplace=True)
        save_scraped_data(df, source_name="carzz")

    elapsed = time.time() - start_time
    print(f"[+] [CarZZ] Finalizat in {elapsed:.1f}s. Anunturi extrase: {len(df)}")
    return df


def main():
    parser = argparse.ArgumentParser(description="CarZZ Scraper")
    parser.add_argument("--full", action="store_true", help="Ruleaza modul complet")
    parser.add_argument("--pages", type=int, default=3, help="Numar pagini de scanat")
    args = parser.parse_args()

    scrape_carzz(daily_mode=not args.full, max_pages=args.pages)


if __name__ == "__main__":
    main()