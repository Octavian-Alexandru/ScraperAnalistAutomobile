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
| `PRICE_MIN_EUR`, `PRICE_MAX_EUR` | banda de preț colectată (implicit 1000–15000) |
| `CENSUS_MAX_PAGES_PER_RUN`, `CENSUS_PAGE_CONCURRENCY` | plafon pagini/platformă/run și pagini simultane la recensământ (implicit 120, 3) |

Fără tokenuri setate, pipeline-ul rulează normal, doar că nu trimite alerte.

## Automatizare (GitHub Actions)

Workflow-ul `.github/workflows/scraper.yml` („Daily Car Market Pipeline”) rulează:

- **Zi** (08:00, 12:00, 16:00, 20:00 UTC): arbitraj rapid, 5 pagini/scraper.
- **Noapte** (02:00 UTC): recensământ complet în banda de preț + retrain ML +
  curățare anunțuri inactive (doar pe platformele scanate complet).

## Recensământ și evoluția pieței

Colectarea e focalizată pe banda **1.000–15.000 €** (`PRICE_MIN_EUR` /
`PRICE_MAX_EUR`, suprascribile din mediu sau `--price-min/--price-max`).
Modul de zi rămâne incremental rapid; modul de noapte (`--full`) rulează
recensământul din `census.py`: fiecare platformă activă e paginată până la
finalul rezultatelor filtrate, câte 2–3 pagini simultan, cu delay politicos
și oprire curată la 403/429 (fără evaziune anti-bot; platformele blocate
rămân dezactivate explicit, cu motiv). Plafonul per run
(`CENSUS_MAX_PAGES_PER_RUN`, implicit 120 pagini/platformă) nu pierde
progresul: checkpoint-ul din `results/census_checkpoint.json` reia data
viitoare de unde a rămas, iar raportul zilnic arată acoperirea per
platformă (complet / continuă de la pagina N / blocat).

Filtrul de preț e server-side unde platforma îl suportă (Autovit, OLX,
BestAuto, AutoUncle, AutoScout24, Willhaben, Otomoto — ultimul în PLN, cu
post-filtru exact în EUR) și client-side unde parametrul nu e confirmat
(PlusAuto, CarZZ, LaJumate); în toate cazurile există post-filtru client-side
pe prețul convertit în EUR.

Pentru evoluția pieței, fiecare rulare scrie un snapshot datat al
anunțurilor active (`results/snapshots/YYYY-MM-DD.parquet`, coloane
esențiale, retenție: zilnic 90 de zile, apoi săptămânal) și agregate
zilnice (`market_daily` în DB + `results/market_daily.parquet`: active,
preț median, intrări, scăderi). Raportul compară piața curentă cu acum
7/30 de zile. Limita onestă: anunțurile din afara benzii nu mai primesc
actualizări de preț, iar durata de vânzare rămâne o limită inferioară
observată, nu timpul real de vânzare.

Fiecare run rulează întâi testele, apoi pipeline-ul, apoi comite înapoi pe
`master` baza de date, parquet-ul ML, modelele și raportul zilnic.

## Gard de dimensiune (push-ul nu trebuie respins)

GitHub respinge fișierele de 100 MB sau mai mari; un model RandomForest
necomprimat a ajuns la 101,71 MB după primul recensământ și a blocat
push-ul, pierzând rezultatele run-ului. De aceea (`artifact_guard.py`):

- modelele (`price_model.joblib`, `price_model_xgboost.joblib`) se salvează
  comprimat și atomic; peste pragul sigur de 80 MB (`ARTIFACT_MAX_MB`) se
  reantrenează automat mai mic, pe o scară de complexitate descrescătoare;
- niciodată nu se scrie un model nou peste limita dură de 90 MB
  (`ARTIFACT_HARD_LIMIT_MB`) — în cel mai rău caz rămâne modelul anterior;
- antrenarea e plafonată la 80.000 de rânduri (`ML_MAX_TRAIN_ROWS`,
  eșantionare cu seed fix), ca mărimea arborilor să rămână mărginită;
- DB-ul e compactat (checkpoint WAL + `VACUUM`) când trece de 60 MB, iar
  descrierile anunțurilor inactive de peste 180 de zile se arhivează în
  `results/archive/descriptions_inactive.parquet` înainte de a fi golite
  din DB — nimic nu se pierde, totul rămâne recuperabil după `car_id`;
- la finalul pipeline-ului, toate fișierele din `data/`, `models/` și
  `results/` sunt verificate și cele peste prag sunt raportate în log cu
  dimensiunea, înainte ca push-ul să poată eșua.

## Structură pe scurt

- `run_daily_pipeline.py` — orchestratorul (scraping → DB → ML → raport/alerte)
- `scraper_*.py`, `base_scraper.py`, `crawler_engine.py` — colectarea anunțurilor
- `db_helper.py` — SQLite: anunțuri, istoric preț, interogări
- `collection_config.py`, `census.py`, `snapshots.py` — banda de preț, recensământ cu checkpoint, snapshot-uri pentru evoluția pieței
- `valuation_engine.py`, `deal_scorer.py`, `maintenance_estimator.py` — valuare și scoruri
- `cross_border_arbitrage.py`, `import_cost_calculator.py` — arbitraj de import
- `alert_dispatcher.py`, `fallback_engine.py`, `telegram_bot.py`, `email_digest.py` — alerte
- `api.py`, `api_auth.py` — API FastAPI cu autentificare prin chei
- `tests/` — suita pytest; `ROADMAP_IMPLEMENTARI.md` — planul de dezvoltare
