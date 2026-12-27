# ScraperAnalistAutomobile

Analizator al pieței auto second-hand: colectează anunțuri de pe platforme din
România și Europa, le stochează cu istoric de preț în SQLite, estimează prețul
de piață cu modele ML și semnalează oportunitățile de arbitraj (inclusiv import
din Vest) prin alerte Telegram/Discord/email.

## Ce face

- **Scrapere** pentru 14+ platforme: OLX, Autovit, Publi24, LaJumate, CarZZ,
  BestAuto, PlusAuto, CautiMasina, Tiriac Auto, AutoUncle, mobile.de,
  AutoScout24, willhaben (Austria), Otomoto (Polonia). Fiecare platformă rulează
  izolat — una picată nu oprește tot pipeline-ul.
- **Stocare** în `data/cars.db` (SQLite, WAL): anunțuri, istoric de preț,
  scăderi detectate automat, deduplicare cross-platform.
- **Valuare ML** (XGBoost/LightGBM/scikit-learn, tuning Optuna): preț estimat,
  deal score 0–100, cost de recondiționare estimat, profit net de flipping.
- **Arbitraj cross-border**: comparație RO vs DE/AT/NL/BE/IT/FR cu costuri
  complete de import (transport, plăcuțe, viniete, cazare, curs valutar BNR).
- **Interfețe**: dashboard Streamlit (`App_Principala.py` + `pages/`), API
  FastAPI (`api.py`, cu chei API și rate limiting), bot Telegram
  (`telegram_bot.py`), rapoarte zilnice în `results/`.

## Rulare locală

Cerințe: Python 3.11+ (CI folosește 3.11).

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium   # pentru scraperele cu browser
```

Pipeline-ul zilnic:

```bash
.venv/bin/python run_daily_pipeline.py --pages 5          # mod zi (arbitraj rapid)
.venv/bin/python run_daily_pipeline.py --full             # mod noapte (deep scrape + retrain ML)
.venv/bin/python run_daily_pipeline.py --skip-scraping --skip-ml --no-backup  # smoke-run fără scraping
```

API și dashboard:

```bash
.venv/bin/python api.py                        # FastAPI pe http://127.0.0.1:8000
.venv/bin/streamlit run App_Principala.py      # dashboard
```

Teste (izolate automat de baza reală, prin `tests/conftest.py`):

```bash
.venv/bin/python -m pytest tests/ -v
.venv/bin/ruff check .    # analiză statică (config în pyproject.toml)
```

## Variabile de mediu

Toate secretele vin din mediu / GitHub Secrets — nimic hardcodat în cod.

| Variabilă | Rol |
|---|---|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | alerte Telegram |
| `DISCORD_WEBHOOK_URL` | alerte Discord |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`, `ALERT_EMAIL_TARGET` | digest email |
| `SCRAPER_API_KEY`, `BRIGHT_DATA_PROXY`, `PROXY_LIST` | proxy-uri opționale pentru scrapere |
| `DB_PATH` | calea bazei SQLite (implicit `data/cars.db`; testele o redirecționează spre un fișier temporar) |
| `FX_CACHE_PATH`, `IMPORT_CONFIG_PATH` | suprascrieri opționale pentru cache-ul valutar și configul de import |

Fără tokenuri setate, pipeline-ul rulează normal, doar că nu trimite alerte.

## Automatizare (GitHub Actions)

Workflow-ul `.github/workflows/scraper.yml` („Daily Car Market Pipeline”) rulează:

- **Zi** (08:00, 12:00, 16:00, 20:00 UTC): arbitraj rapid, 5 pagini/scraper.
- **Noapte** (02:00 UTC): deep scrape + retrain ML + curățare anunțuri inactive.

Fiecare run rulează întâi testele, apoi pipeline-ul, apoi comite înapoi pe
`master` baza de date, parquet-ul ML, modelele și raportul zilnic.

## Structură pe scurt

- `run_daily_pipeline.py` — orchestratorul (scraping → DB → ML → raport/alerte)
- `scraper_*.py`, `base_scraper.py`, `crawler_engine.py` — colectarea anunțurilor
- `db_helper.py` — SQLite: anunțuri, istoric preț, interogări
- `valuation_engine.py`, `deal_scorer.py`, `maintenance_estimator.py` — valuare și scoruri
- `cross_border_arbitrage.py`, `import_cost_calculator.py` — arbitraj de import
- `alert_dispatcher.py`, `fallback_engine.py`, `telegram_bot.py`, `email_digest.py` — alerte
- `api.py`, `api_auth.py` — API FastAPI cu autentificare prin chei
- `tests/` — suita pytest; `ROADMAP_IMPLEMENTARI.md` — planul de dezvoltare
