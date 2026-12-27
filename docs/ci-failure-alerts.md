# Alertă la eșecul workflow-ului + modernizare CI (de aplicat manual, o singură dată)

Între 31 octombrie și 27 decembrie 2026, workflow-ul „Daily Car Market
Pipeline" a eșuat la fiecare rulare și nimeni nu a fost anunțat — aproape
două luni fără rapoarte. Codul de notificare există deja în repo
(`failure_notifier.py`, folosit și de `run_daily_pipeline.py` la excepții),
dar pasul din GitHub Actions care prinde eșecurile din afara codului Python
(instalare dependențe, teste) trebuie adăugat manual în
`.github/workflows/scraper.yml`, pentru că aplicația GitHub folosită de
agent nu are permisiunea **Workflows** (push-ul acolo dă 403).

## 1. Pasul de alertă la eșec (obligatoriu)

Adaugă ca **ultim pas** în ambele joburi (`day-arbitrage` și
`night-maintenance`), după pasul „Commit and Push":

```yaml
      # Alertă imediată dacă orice pas anterior a eșuat (Telegram/Discord).
      - name: Notify on failure
        if: failure()
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
        run: |
          python failure_notifier.py \
            --workflow "${{ github.workflow }}" \
            --job "${{ github.job }}" \
            --branch "${{ github.ref_name }}" \
            --commit "${{ github.sha }}" \
            --run-url "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
```

Dacă eșecul e chiar la instalarea dependențelor, `failure_notifier.py`
tot funcționează: depinde doar de `requests` (prin `alert_dispatcher`),
care e în `requirements.txt`. Dacă nici Python nu pornește, activează în
plus notificările native GitHub: Settings → Notifications → Actions →
„Send notifications for failed workflows only".

## 2. Modernizarea CI pregătită din faza 1 (recomandat, același edit)

În același fișier, pentru ambele joburi:

1. `actions/checkout@v4` → `actions/checkout@v7`
2. `actions/setup-python@v4` → `actions/setup-python@v7`
   (elimină warning-ul „Node.js 20 is deprecated")
3. Instalare simplificată (dependențele sunt toate în `requirements.txt`;
   `httpx2` a fost eliminat din proiect):

   ```yaml
           pip install -r requirements.txt
   ```

   în loc de `pip install -r requirements.txt cloudscraper lxml optuna httpx httpx2`.
4. Timeout și protecție la concurență — la nivel de workflow, după `on:`:

   ```yaml
   concurrency:
     group: daily-car-market-pipeline-${{ github.ref }}
     cancel-in-progress: false
   ```

   și în fiecare job: `timeout-minutes: 120` (zi) / `timeout-minutes: 300`
   (noapte), lângă `runs-on: ubuntu-latest`.
5. După pasul „Run Tests", restaurarea datelor atinse de teste:

   ```yaml
       - name: Restore data files mutated by tests
         run: git checkout -- data/ models/ results/ 2>/dev/null || true
   ```

   (Testele sunt acum izolate pe o bază temporară, deci pasul e doar o
   plasă de siguranță suplimentară.)

## 3. Heartbeat în raport (deja activ, fără editare)

Pipeline-ul înregistrează fiecare rulare în tabela `pipeline_runs`, iar
raportul zilnic afișează un banner vizibil dacă au trecut mai mult de 48 de
ore de la raportul precedent — ca o pauză lungă să nu mai treacă
neobservată nici dacă alerta de mai sus lipsește.
