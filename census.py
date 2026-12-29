# FILE: census.py
"""
Motor generic de recensământ (census) politicos pentru platformele active.

Spre deosebire de scraperele zilnice (early stopping pe anunțuri cunoscute),
recensământul parcurge paginile de listare în ordine, în banda de preț din
`collection_config` (implicit 1000–15000 EUR), până la capătul listei sau
până la plafonul de pagini per rulare. Progresul se salvează într-un
checkpoint JSON, deci rularea următoare reia de unde a rămas; când lista e
epuizată (pagină goală sau pagină doar cu duplicate din aceeași rulare),
checkpoint-ul se resetează și următoarea rulare pornește un recensământ nou.

Principii de politețe / siguranță:
- cereri HTTP simple cu `requests`, User-Agent normal de browser; fără
  cloudscraper, proxy-uri sau alte tehnici de evaziune;
- cel mult 3 pagini simultan (concurență limitată forțat la 1–3) și pauză
  aleatoare între loturi;
- 403/429 înseamnă oprire curată a platformei (nu insistăm), checkpoint-ul
  rămâne la pagina curentă pentru reluare ulterioară;
- o singură reîncercare, cu backoff, la erori 5xx / timeout de rețea;
- filtrare de preț server-side acolo unde parametrul e confirmat, plus
  post-filtrare client-side exactă în bandă, mereu (inclusiv pentru
  platformele fără parametru de preț confirmat);
- salvarea în SQLite se face per lot, prin `db_helper.save_scraped_data`,
  doar cu înregistrările din bandă.

Parserele existente din `scraper_*.py` sunt refolosite prin import leneș în
funcțiile `extract`, ca importul acestui modul să nu tragă Playwright etc.
"""

import datetime
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlencode

import requests
from bs4 import BeautifulSoup

import collection_config as cfg

# User-Agent normal, de browser obișnuit (fără rotație / evaziune).
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Curs aproximativ EUR->PLN pentru filtrul server-side Otomoto (prețurile de
# acolo sunt în PLN). Derivat din cursurile de rezervă din currency_helper
# (EUR=5.09 RON, PLN=1.19 RON => ~4.28 PLN/EUR). Filtrul server-side primește
# o marjă de ±10%, iar post-filtrarea client-side e exactă, deci o abatere
# mică a cursului nu pierde anunțuri din bandă.
EUR_TO_PLN_APPROX = 4.28
_PLN_MARGIN = 0.10

# Backoff (secunde) înainte de singura reîncercare la 5xx / timeout.
_RETRY_BACKOFF_SECONDS = 2.0


@dataclass(frozen=True)
class PlatformSpec:
    """Descrierea unei platforme pentru motorul de recensământ.

    ``source`` e numele folosit la salvare în DB (ca în scraperele zilnice);
    ``name`` e cheia unică de checkpoint (diferă de ``source`` doar la
    AutoScout24, unde DE și AT sunt treceri separate cu același source).
    ``url_builder(page, price_min, price_max)`` primește banda în EUR.
    ``extract(html)`` întoarce înregistrările brute (dict-uri ca ale
    scraperelor), nefiltrate pe preț.
    """

    source: str
    name: str
    url_builder: Callable[[int, float, float], str]
    extract: Callable[[str], List[Dict[str, Any]]]
    server_price_filter: bool
    note: str = ""
    # "http" = requests simplu; "playwright" = browser real, ca scraperele
    # zilnice ale platformei (listarea e randată JS / HTTP simplu primește
    # pagină fără carduri ori 403). Fără stealth/evaziune în ambele cazuri.
    fetch_mode: str = "http"
    # Nume afișat în raport (diferențiază trecerile DE/AT ale aceleiași surse).
    display_name: str = ""
    # Ritmul propriu platformei, dacă cel implicit e prea rapid pentru ea
    # (BestAuto a dat Cloudflare 403 după prima pagină la ritmul generic).
    delay_override: Optional[Tuple[float, float]] = None
    # Plafon de pagini per rulare propriu platformei (checkpoint-ul continuă).
    max_pages_cap: Optional[int] = None
    # Selector așteptat la fetch-ul Playwright (ca în scraperul zilnic).
    wait_selector: str = ""
    # O singură reîncercare după o pauză lungă la 403/429 (rate-limit de
    # ritm, nu evaziune): dacă tot e blocat, platforma se oprește curat.
    block_retry_delay: Optional[float] = None


# ---------------------------------------------------------------------------
# Adaptor pentru parserele scrise pentru elemente Playwright
# ---------------------------------------------------------------------------
class _OuterHtmlElement:
    """Îmbracă HTML-ul brut al unui card în interfața minimă Playwright.

    `parse_bestauto_listing` / `parse_plusauto_listing` /
    `parse_carzz_listing` așteaptă un element cu ``evaluate("el =>
    el.outerHTML")``. Le dăm exact asta, peste HTML-ul descărcat cu
    `requests`, fără să le modificăm.
    """

    def __init__(self, html: str):
        self._html = html

    def evaluate(self, _script: str) -> str:
        return self._html


def _records(parsed_items) -> List[Dict[str, Any]]:
    """Păstrează doar dict-urile ne-goale întoarse de parsere."""
    return [item for item in parsed_items if isinstance(item, dict) and item]


# ---------------------------------------------------------------------------
# URL builders (banda primită e în EUR)
# ---------------------------------------------------------------------------
def _int_price(value: float) -> int:
    return int(round(float(value)))


def _url_autouncle(page: int, price_min: float, price_max: float) -> str:
    query = urlencode(
        {
            "s[max_km]": 250000,
            "s[min_price]": _int_price(price_min),
            "s[max_price]": _int_price(price_max),
            "s[sort]": "created_at_desc",
            "page": page,
        }
    )
    return f"https://www.autouncle.ro/ro/masini-second-hand?{query}"


def _url_autovit(page: int, price_min: float, price_max: float) -> str:
    query = urlencode(
        {
            "search[filter_float_mileage:to]": 250000,
            "search[filter_float_price:from]": _int_price(price_min),
            "search[filter_float_price:to]": _int_price(price_max),
            "search[order]": "created_at:desc",
            "page": page,
        }
    )
    return f"https://www.autovit.ro/autoturisme?{query}"


def _url_olx(page: int, price_min: float, price_max: float) -> str:
    query = urlencode(
        {
            "currency": "EUR",
            "search[order]": "created_at:desc",
            "search[filter_float_price:from]": _int_price(price_min),
            "search[filter_float_price:to]": _int_price(price_max),
            "page": page,
        }
    )
    return f"https://www.olx.ro/auto-masini-moto-ambarcatiuni/autoturisme/?{query}"


def _url_bestauto(page: int, price_min: float, price_max: float) -> str:
    query = urlencode(
        {
            "currency": "eur",
            "minprice": _int_price(price_min),
            "maxprice": _int_price(price_max),
            "damagedcar": "neavariata",
            "order": "date",
            "page": page,
        }
    )
    return f"https://www.bestauto.ro/auto/?{query}"


def _url_plusauto(page: int, price_min: float, price_max: float) -> str:
    # Fără parametru de preț confirmat: filtrare client-side.
    return f"https://plus-auto.ro/autoturisme/?order_id=1&page={page}"


def _url_carzz(page: int, price_min: float, price_max: float) -> str:
    # Fără parametru de preț confirmat: filtrare client-side.
    query = urlencode({"order": "data:descrescator", "page": page})
    return f"https://carzz.ro/autoturisme.html?{query}"


def _url_lajumate(page: int, price_min: float, price_max: float) -> str:
    # Fără parametru de preț confirmat: filtrare client-side.
    return (
        "https://lajumate.ro/anunturi/auto-moto-si-ambarcatiuni/"
        f"autoturisme?page={page}"
    )


def _make_url_autoscout24(country: str) -> Callable[[int, float, float], str]:
    def build(page: int, price_min: float, price_max: float) -> str:
        query = urlencode(
            {
                "atype": "C",
                "cy": country,
                "damaged_listing": "exclude",
                "pricefrom": _int_price(price_min),
                "priceto": _int_price(price_max),
                "desc": 1,
                "page": page,
                "search_id": 1,
                "sort": "age",
                "source": "listpage_pagination",
                "ustate": "N,U",
            }
        )
        return f"https://www.autoscout24.com/lst?{query}"

    return build


def _url_willhaben(page: int, price_min: float, price_max: float) -> str:
    query = urlencode(
        {
            "page": page,
            "rows": 30,
            "PRICE_FROM": _int_price(price_min),
            "PRICE_TO": _int_price(price_max),
        }
    )
    return f"https://www.willhaben.at/iad/gebrauchtwagen/auto/gebrauchtwagenboerse?{query}"


def _url_otomoto(page: int, price_min: float, price_max: float) -> str:
    # Prețurile Otomoto sunt în PLN: convertim banda aproximativ, cu marjă
    # ±10%, iar post-filtrarea client-side taie exact la banda EUR.
    pln_min = int(price_min * EUR_TO_PLN_APPROX * (1 - _PLN_MARGIN))
    pln_max = int(price_max * EUR_TO_PLN_APPROX * (1 + _PLN_MARGIN)) + 1
    query = urlencode(
        {
            "search[filter_float_price:from]": pln_min,
            "search[filter_float_price:to]": pln_max,
            "search[order]": "created_at:desc",
            "page": page,
        }
    )
    return f"https://www.otomoto.pl/osobowe?{query}"


# ---------------------------------------------------------------------------
# Extractoare (refolosesc parserele existente, importate leneș)
# ---------------------------------------------------------------------------
def _extract_autouncle(html: str) -> List[Dict[str, Any]]:
    from scraper_autoUncle import parse_autouncle_article

    soup = BeautifulSoup(html, "html.parser")
    return _records(parse_autouncle_article(art) for art in soup.find_all("article"))


def _extract_autovit(html: str) -> List[Dict[str, Any]]:
    from scraper_autovit import parse_autovit_card

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("article[data-id]") or soup.select("article")
    return _records(parse_autovit_card(str(card)) for card in cards)


def _extract_olx(html: str) -> List[Dict[str, Any]]:
    from scraper_olx import parse_olx_card

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select('div[data-cy="l-card"]') or soup.select("div.css-1sw7q4x")
    return _records(parse_olx_card(str(card)) for card in cards)


def _extract_bestauto(html: str) -> List[Dict[str, Any]]:
    from scraper_bestAuto import parse_bestauto_listing

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("div.article-item")
    return _records(
        parse_bestauto_listing(_OuterHtmlElement(str(card))) for card in cards
    )


def _extract_plusauto(html: str) -> List[Dict[str, Any]]:
    from scraper_plusAuto import parse_plusauto_listing

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("div.card-car-content")
    return _records(
        parse_plusauto_listing(_OuterHtmlElement(str(card))) for card in cards
    )


def _extract_carzz(html: str) -> List[Dict[str, Any]]:
    from scraper_CarZZ import parse_carzz_listing

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("a.main_items, li.item_list")
    records = _records(
        parse_carzz_listing(_OuterHtmlElement(str(card))) for card in cards
    )
    # Același fallback de car_id din URL ca în scraperul zilnic.
    for record in records:
        if not record.get("car_id") and record.get("url"):
            match = re.search(r"-(\d+)\.html", record["url"])
            if match:
                record["car_id"] = match.group(1)
    return records


def _extract_lajumate(html: str) -> List[Dict[str, Any]]:
    from scraper_lajumate import extract_lajumate_cards, parse_lajumate_card

    return _records(parse_lajumate_card(card) for card in extract_lajumate_cards(html))


def _make_extract_autoscout24(country_code: str, default_country: str):
    def extract(html: str) -> List[Dict[str, Any]]:
        from scraper_autoscout24 import parse_autoscout_card, parse_autoscout_listing

        # Sursa primară: JSON-ul __NEXT_DATA__ (id, preț brut, URL de ofertă).
        # Cardurile HTML sunt fallback — markup-ul lor s-a schimbat în
        # 2026 (fără href de ofertă, preț „€ 14,410") și a golit recensământul.
        data = _next_data(html)
        listings = (
            data.get("props", {}).get("pageProps", {}).get("listings")
            if data else None
        )
        if listings:
            records = []
            for item in listings:
                parsed = parse_autoscout_listing(item, default_country=default_country)
                if parsed:
                    parsed["source"] = "autoscout24"
                    records.append(parsed)
            if records:
                return records

        soup = BeautifulSoup(html, "html.parser")
        cards = (
            soup.select("article")
            or soup.select('[data-testid="listing"]')
            or soup.select(".ListItem_wrapper__TxHWu")
        )
        if not cards:
            cards = [
                a.parent
                for a in soup.find_all("a", href=re.compile(r"/offers/|/cls/"))
                if a.parent is not None
            ]
        records = []
        for card in cards:
            parsed = parse_autoscout_card(card, default_country=default_country)
            if parsed:
                parsed["source"] = "autoscout24"
                parsed["country"] = country_code
                parsed["location"] = parsed.get("location") or default_country
                records.append(parsed)
        return records

    return extract


def _next_data(html: str) -> Optional[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    script_tag = soup.find("script", id="__NEXT_DATA__")
    if not script_tag or not script_tag.string:
        return None
    try:
        data = json.loads(script_tag.string)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _extract_willhaben(html: str) -> List[Dict[str, Any]]:
    from scraper_willhaben import parse_willhaben_item

    data = _next_data(html)
    if not data:
        return []
    search_res = data.get("props", {}).get("pageProps", {}).get("searchResult", {})
    adv_list = search_res.get("advertSummaryList", {}) if isinstance(search_res, dict) else {}
    items = adv_list.get("advertSummary", []) if isinstance(adv_list, dict) else []
    return _records(parse_willhaben_item(item) for item in items or [])


def _extract_otomoto(html: str) -> List[Dict[str, Any]]:
    from scraper_otomoto import parse_otomoto_item

    data = _next_data(html)
    if not data:
        return []
    urql_state = data.get("props", {}).get("pageProps", {}).get("urqlState", {})
    items: List[Dict[str, Any]] = []
    if isinstance(urql_state, dict):
        for value in urql_state.values():
            if not isinstance(value, dict):
                continue
            data_str = value.get("data")
            if data_str and "advertSearch" in data_str:
                try:
                    inner = json.loads(data_str)
                except (TypeError, ValueError):
                    continue
                edges = inner.get("advertSearch", {}).get("edges", [])
                items = [e.get("node", {}) for e in edges if isinstance(e, dict) and e.get("node")]
                if items:
                    break
    return _records(parse_otomoto_item(item) for item in items)


# ---------------------------------------------------------------------------
# Platformele active (10 surse; AutoScout24 = două treceri, DE și AT)
# ---------------------------------------------------------------------------
# Notă AutoScout24: în codul existent `cy` e folosit doar cu o singură țară
# per trecere (D, A, NL, BE) și nu avem confirmare că formatul combinat
# `cy=D,A` e acceptat, deci recensământul face două spec-uri separate
# (autoscout24_de / autoscout24_at) cu același source="autoscout24".
PLATFORMS: Dict[str, PlatformSpec] = {
    spec.name: spec
    for spec in [
        PlatformSpec(
            source="autouncle",
            name="autouncle",
            url_builder=_url_autouncle,
            extract=_extract_autouncle,
            server_price_filter=True,
            note="s[min_price]/s[max_price], sortare created_at_desc",
        ),
        PlatformSpec(
            source="autovit",
            name="autovit",
            url_builder=_url_autovit,
            extract=_extract_autovit,
            server_price_filter=True,
            note="search[filter_float_price:from/to], order created_at:desc",
            fetch_mode="playwright",
        ),
        PlatformSpec(
            source="olx",
            name="olx",
            url_builder=_url_olx,
            extract=_extract_olx,
            server_price_filter=True,
            note="search[filter_float_price:from/to], currency=EUR, order created_at:desc",
            fetch_mode="playwright",
        ),
        PlatformSpec(
            source="bestauto",
            name="bestauto",
            url_builder=_url_bestauto,
            extract=_extract_bestauto,
            server_price_filter=True,
            note="minprice/maxprice, currency=eur, order=date; ritm foarte lent + plafon mic (Cloudflare 403 după 1 pagină la 8-15s, run #235 29.12.2026; HTTP simplu = 403 direct)",
            fetch_mode="playwright",
            delay_override=(30.0, 60.0),
            max_pages_cap=10,
            wait_selector="div.article-item",
            block_retry_delay=60.0,
        ),
        PlatformSpec(
            source="plusauto",
            name="plusauto",
            url_builder=_url_plusauto,
            extract=_extract_plusauto,
            server_price_filter=False,
            note="fără parametru de preț confirmat; filtrare client-side",
        ),
        PlatformSpec(
            source="carzz",
            name="carzz",
            url_builder=_url_carzz,
            extract=_extract_carzz,
            server_price_filter=False,
            note="fără parametru de preț confirmat; filtrare client-side",
        ),
        PlatformSpec(
            source="lajumate",
            name="lajumate",
            url_builder=_url_lajumate,
            extract=_extract_lajumate,
            server_price_filter=False,
            note="fără parametru de preț confirmat; filtrare client-side",
        ),
        PlatformSpec(
            source="autoscout24",
            name="autoscout24_de",
            url_builder=_make_url_autoscout24("D"),
            display_name="AutoScout24 (Germania)",
            extract=_make_extract_autoscout24("D", "DE"),
            server_price_filter=True,
            note="cy=D, pricefrom/priceto, sort=age&desc=1; HTTP simplu + __NEXT_DATA__ (verificat live 28.12.2026)",
        ),
        PlatformSpec(
            source="autoscout24",
            name="autoscout24_at",
            url_builder=_make_url_autoscout24("A"),
            display_name="AutoScout24 (Austria)",
            extract=_make_extract_autoscout24("A", "AT"),
            server_price_filter=True,
            note="cy=A, pricefrom/priceto, sort=age&desc=1; HTTP simplu + __NEXT_DATA__ (verificat live 28.12.2026)",
        ),
        PlatformSpec(
            source="willhaben",
            name="willhaben",
            url_builder=_url_willhaben,
            extract=_extract_willhaben,
            server_price_filter=True,
            note="PRICE_FROM/PRICE_TO, date din __NEXT_DATA__",
        ),
        PlatformSpec(
            source="otomoto",
            name="otomoto",
            url_builder=_url_otomoto,
            extract=_extract_otomoto,
            server_price_filter=True,
            note=(
                "search[filter_float_price:from/to] în PLN (bandă EUR "
                "convertită aproximativ, marjă ±10%), order created_at:desc, "
                "date din __NEXT_DATA__; post-filtru client exact"
            ),
        ),
    ]
}


# ---------------------------------------------------------------------------
# Fetch politicos
# ---------------------------------------------------------------------------
def fetch_page(url: str, timeout: float = 20) -> Tuple[Optional[int], Optional[str]]:
    """Descarcă o pagină cu `requests` simplu. Întoarce (status, html).

    Fără cloudscraper/proxy/evaziune. La eroare de rețea întoarce
    (None, None) în loc să ridice, ca motorul să decidă reîncercarea.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ro-RO,ro;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
    except requests.RequestException:
        return None, None
    return resp.status_code, resp.text


class PlaywrightFetcher:
    """Fetch cu browser real (Chromium headless), reutilizat per platformă.

    Același mecanism ca scraperele zilnice Playwright ale platformelor
    respective; fără stealth, fără rezolvare captcha — dacă site-ul
    blochează, statusul/error-ul se raportează și platforma se oprește.
    """

    def __init__(self, timeout_ms: int = 30000, wait_selector: str = ""):
        self.timeout_ms = timeout_ms
        self.wait_selector = wait_selector
        self._pw = None
        self._browser = None
        self._page = None

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        context = self._browser.new_context(user_agent=USER_AGENT)
        self._page = context.new_page()
        return self

    def __exit__(self, *exc):
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()
        return False

    def __call__(self, url: str) -> Tuple[Optional[int], Optional[str]]:
        try:
            response = self._page.goto(
                url, timeout=self.timeout_ms, wait_until="domcontentloaded"
            )
            if self.wait_selector:
                try:
                    self._page.wait_for_selector(self.wait_selector, timeout=12000)
                except Exception:
                    pass  # pagina de challenge/blocare se raportează prin status/conținut
            else:
                self._page.wait_for_timeout(2000)
            status = response.status if response else None
            return status, self._page.content()
        except Exception:
            return None, None


def _fetch_with_retry(fetcher, url: str, sleep_fn, block_retry_delay=None) -> Tuple[Optional[int], Optional[str]]:
    """Un fetch + o singură reîncercare cu backoff la 5xx / timeout (None).

    Pentru platformele cu ``block_retry_delay`` (BestAuto), un 403/429
    primește o singură reîncercare după o pauză lungă — dacă blocarea e de
    ritm, trece; dacă e anti-bot dur, al doilea 403 oprește platforma.
    """
    status, html = fetcher(url)
    if status is None or status >= 500:
        sleep_fn(_RETRY_BACKOFF_SECONDS)
        status, html = fetcher(url)
    if status in (403, 429) and block_retry_delay:
        sleep_fn(float(block_retry_delay))
        status, html = fetcher(url)
    return status, html


# ---------------------------------------------------------------------------
# Checkpoint JSON (atomic: tmp + replace)
# ---------------------------------------------------------------------------
def load_checkpoint(path: str) -> Dict[str, Any]:
    """Citește checkpoint-ul; lipsă/corupt/non-dict înseamnă {} (start nou)."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_checkpoint(path: str, data: Dict[str, Any]) -> None:
    """Scrie checkpoint-ul atomic (fișier temporar în același director)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp_path, path)


# ---------------------------------------------------------------------------
# Motorul de recensământ
# ---------------------------------------------------------------------------
def _record_identity(record: Dict[str, Any]) -> Optional[str]:
    car_id = record.get("car_id")
    if car_id is not None and str(car_id).strip() != "":
        return f"id:{car_id}"
    url = record.get("url")
    if url:
        return f"url:{url}"
    return None


def _save_batch(spec: PlatformSpec, records: List[Dict[str, Any]], db_path) -> Dict[str, Any]:
    import pandas as pd

    import db_helper

    df = pd.DataFrame(records)
    return db_helper.save_scraped_data(
        df, source_name=spec.source, db_path=db_path or db_helper.DB_PATH
    ) or {}


def run_census_platform(
    spec: PlatformSpec,
    max_pages: Optional[int] = None,
    checkpoint: Optional[Dict[str, Any]] = None,
    fetcher: Callable[[str], Tuple[Optional[int], Optional[str]]] = fetch_page,
    concurrency: Optional[int] = None,
    delay: Optional[Tuple[float, float]] = None,
    save: bool = True,
    db_path: Optional[str] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    price_min: Optional[float] = None,
    price_max: Optional[float] = None,
) -> Dict[str, Any]:
    """Rulează recensământul pentru o platformă și întoarce statisticile.

    Pornește de la ``checkpoint[spec.name]["next_page"]`` (sau pagina 1 dacă
    checkpoint-ul lipsește ori recensământul anterior s-a epuizat). Paginile
    se descarcă în loturi de ``concurrency`` (limitat la 1–3) și se
    procesează în ordine, cu pauză politică între loturi. Actualizează
    dict-ul ``checkpoint`` în memorie; salvarea pe disc e treaba apelantului
    (vezi `run_census`).

    Oprire naturală (``exhausted=True``, ``next_page=1``): pagină fără niciun
    card sau pagină fără niciun car_id nou față de această rulare (lista s-a
    învârtit / s-a terminat). Atenție: la reluare din checkpoint, mulțimea
    „văzute" pornește goală, deci o pagină plină de anunțuri cunoscute din
    DB nu oprește recensământul — doar duplicatele din cadrul rulării o fac.

    Plafon ``max_pages`` atins: ``exhausted=False``, ``next_page`` = prima
    pagină neprocesată. 403/429 sau eroare persistentă: oprire curată cu
    ``error`` setat, checkpoint păstrat la pagina curentă.
    """
    if checkpoint is None:
        checkpoint = {}
    if max_pages is None:
        max_pages = cfg.CENSUS_MAX_PAGES_PER_RUN
    max_pages = max(0, int(max_pages))
    if concurrency is None:
        concurrency = cfg.CENSUS_PAGE_CONCURRENCY
    concurrency = min(3, max(1, int(concurrency)))
    if delay is None:
        delay = spec.delay_override or (cfg.CENSUS_PAGE_DELAY_MIN, cfg.CENSUS_PAGE_DELAY_MAX)
    if spec.max_pages_cap is not None:
        max_pages = min(max_pages, spec.max_pages_cap)
    delay_min, delay_max = float(delay[0]), float(delay[1])
    if delay_max < delay_min:
        delay_min, delay_max = delay_max, delay_min
    lo = cfg.PRICE_MIN_EUR if price_min is None else float(price_min)
    hi = cfg.PRICE_MAX_EUR if price_max is None else float(price_max)

    entry = checkpoint.get(spec.name)
    start_page = 1
    if isinstance(entry, dict) and not entry.get("exhausted"):
        try:
            start_page = max(1, int(entry.get("next_page") or 1))
        except (TypeError, ValueError):
            start_page = 1

    stats: Dict[str, Any] = {
        "source": spec.source,
        "platform": spec.display_name or spec.name,
        "spec_name": spec.name,
        "start_page": start_page,
        "pages_done": 0,
        "next_page": start_page,
        "exhausted": False,
        "listings_in_band": 0,
        # Anunțuri cu adevărat noi inserate de ACEASTĂ trecere (din
        # save_scraped_data). Trecerile surori (AutoScout24 DE/AT) împart
        # același source, deci numărarea per sursă le dubla totalul comun
        # (4.243 la ambele în raportul run-ului #235).
        "listings_new": 0,
        "out_of_band": 0,
        "new_ids": 0,
        "error": None,
        "server_price_filter": spec.server_price_filter,
    }

    seen_ids = set()
    page = start_page
    stopped = False

    # Platformele randate JS folosesc browserul real (ca scraperele lor
    # zilnice), secvențial; fetcher-ul injectat (teste) are prioritate.
    pw_fetcher = None
    if spec.fetch_mode == "playwright" and fetcher is fetch_page:
        try:
            pw_fetcher = PlaywrightFetcher(wait_selector=spec.wait_selector).__enter__()
            fetcher = pw_fetcher
            concurrency = 1
        except Exception as exc:
            stats["error"] = f"playwright_unavailable: {exc}"
            checkpoint[spec.name] = {
                "next_page": start_page,
                "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "exhausted": False, "last_run_pages": 0, "last_run_listings": 0,
            }
            return stats

    while not stopped and stats["pages_done"] < max_pages:
        batch_size = min(concurrency, max_pages - stats["pages_done"])
        batch_pages = list(range(page, page + batch_size))
        batch_start = page
        urls = {p: spec.url_builder(p, lo, hi) for p in batch_pages}

        if len(batch_pages) == 1:
            results = {batch_pages[0]: _fetch_with_retry(fetcher, urls[batch_pages[0]], sleep_fn, spec.block_retry_delay)}
        else:
            with ThreadPoolExecutor(max_workers=len(batch_pages)) as pool:
                futures = {
                    p: pool.submit(_fetch_with_retry, fetcher, urls[p], sleep_fn, spec.block_retry_delay)
                    for p in batch_pages
                }
                results = {p: futures[p].result() for p in batch_pages}

        batch_kept: List[Dict[str, Any]] = []
        next_page = page
        exhausted = False

        for current in batch_pages:
            status, html = results[current]
            if status != 200 or html is None:
                if status == 404 and (stats["pages_done"] > 0 or start_page > 1):
                    # 404 după pagini reușite = capătul listei, nu blocare
                    # (AutoUncle: pagina 100 OK, 101 = 404, verificat live).
                    exhausted = True
                    next_page = 1
                    stopped = True
                    break
                # 403/429: nu insistăm. 5xx/timeout deja reîncercat o dată.
                # Orice alt non-200: oprire curată, pagina rămâne de reluat.
                stats["error"] = (
                    f"http_{status}" if status is not None else "fetch_failed"
                )
                next_page = current
                if (
                    status in (403, 429)
                    and stats["pages_done"] == 0
                    and current == start_page > 1
                ):
                    # Blocat chiar pe prima pagină reluată din checkpoint:
                    # pagina poate fi dincolo de capătul listei (AutoUncle
                    # checkpoint 101: live 404, dar CI a primit 403 de la
                    # Cloudflare, run #235) — reluarea aceleiași pagini
                    # adânci în fiecare noapte ar bloca recensământul
                    # definitiv. Raportăm blocarea onest, dar următoarea
                    # rulare pornește un recensământ proaspăt de la cele
                    # mai noi anunțuri; dacă blocarea e reală, pagina 1
                    # o va arăta la fel de clar.
                    next_page = 1
                    stats["checkpoint_reset"] = True
                stopped = True
                break
            try:
                records = spec.extract(html) or []
            except Exception as exc:  # site schimbat / parser căzut
                stats["error"] = f"extract_error: {exc}"
                next_page = current
                stopped = True
                break

            stats["pages_done"] += 1
            next_page = current + 1

            if not records:
                if stats["pages_done"] == 1 and stats["new_ids"] == 0 and current == start_page:
                    # Prima pagină goală cu HTTP 200 nu e „inventar epuizat",
                    # e de obicei pagină JS/blocare soft: nu marcăm complet.
                    stats["error"] = "empty_first_page"
                    next_page = current
                else:
                    exhausted = True
                    next_page = 1
                stopped = True
                break

            fresh = []
            page_has_new = False
            for record in records:
                identity = _record_identity(record)
                if identity is None:
                    # Fără id/url nu putem judeca duplicarea; îl procesăm și
                    # nu lăsăm pagina să pară „doar duplicate".
                    page_has_new = True
                    fresh.append(record)
                elif identity not in seen_ids:
                    seen_ids.add(identity)
                    stats["new_ids"] += 1
                    page_has_new = True
                    fresh.append(record)

            if not page_has_new:
                # Pagină întreagă de duplicate din această rulare: lista s-a
                # terminat / s-a învârtit la început.
                exhausted = True
                next_page = 1
                stopped = True
                break

            kept, out_count = cfg.filter_records_band(fresh, lo, hi)
            batch_kept.extend(kept)
            stats["listings_in_band"] += len(kept)
            stats["out_of_band"] += out_count

        # Salvare per lot (inclusiv lotul parțial dinaintea unei opriri).
        if save and batch_kept:
            try:
                save_stats = _save_batch(spec, batch_kept, db_path)
                stats["listings_new"] += int(save_stats.get("new") or 0)
            except Exception as exc:
                # Datele lotului nu s-au salvat: reluăm de la începutul
                # lotului, ca să nu pierdem pagini în tăcere.
                stats["error"] = f"save_error: {exc}"
                next_page = batch_start
                exhausted = False
                stopped = True

        stats["next_page"] = next_page
        stats["exhausted"] = exhausted
        page = next_page

        if not stopped and stats["pages_done"] < max_pages and delay_max > 0:
            sleep_fn(random.uniform(delay_min, delay_max))

    if pw_fetcher is not None:
        pw_fetcher.__exit__(None, None, None)

    if max_pages == 0:
        stats["next_page"] = start_page
        stats["exhausted"] = False

    checkpoint[spec.name] = {
        "next_page": stats["next_page"],
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "exhausted": stats["exhausted"],
        "last_run_pages": stats["pages_done"],
        "last_run_listings": stats["listings_in_band"],
    }
    return stats


def _resolve_specs(sources: Optional[Sequence[str]]) -> List[PlatformSpec]:
    if sources is None:
        return list(PLATFORMS.values())
    specs: List[PlatformSpec] = []
    for name in sources:
        if name in PLATFORMS:
            candidates = [PLATFORMS[name]]
        else:
            # Nume de sursă (ex. "autoscout24") => toate trecerile ei.
            candidates = [s for s in PLATFORMS.values() if s.source == name]
        if not candidates:
            raise ValueError(
                f"Platformă necunoscută: {name!r}. "
                f"Disponibile: {sorted(PLATFORMS)}"
            )
        for spec in candidates:
            if spec not in specs:
                specs.append(spec)
    return specs


def run_census(
    sources: Optional[Sequence[str]] = None,
    max_pages_per_platform: Optional[int] = None,
    checkpoint_path: Optional[str] = None,
    fetcher: Callable[[str], Tuple[Optional[int], Optional[str]]] = fetch_page,
    concurrency: Optional[int] = None,
    delay: Optional[Tuple[float, float]] = None,
    save: bool = True,
    db_path: Optional[str] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    price_min: Optional[float] = None,
    price_max: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Rulează recensământul pentru platformele cerute, secvențial.

    Concurența e pe pagini, în interiorul fiecărei platforme; platformele
    rulează una după alta. Checkpoint-ul se încarcă o dată și se salvează
    după fiecare platformă, ca o întrerupere să nu piardă progresul.
    ``sources`` acceptă nume de spec (``autoscout24_de``) sau de sursă
    (``autoscout24`` = ambele treceri); None înseamnă toate.
    """
    specs = _resolve_specs(sources)
    path = checkpoint_path or cfg.CHECKPOINT_PATH
    checkpoint = load_checkpoint(path)

    all_stats = []
    for spec in specs:
        stats = run_census_platform(
            spec,
            max_pages=max_pages_per_platform,
            checkpoint=checkpoint,
            fetcher=fetcher,
            concurrency=concurrency,
            delay=delay,
            save=save,
            db_path=db_path,
            sleep_fn=sleep_fn,
            price_min=price_min,
            price_max=price_max,
        )
        save_checkpoint(path, checkpoint)
        all_stats.append(stats)
    return all_stats
