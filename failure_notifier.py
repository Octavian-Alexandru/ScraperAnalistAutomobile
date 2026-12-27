# FILE: failure_notifier.py
"""
Notificare de eșec pentru pipeline / GitHub Actions.

Context: între 31 octombrie și 27 decembrie 2026 workflow-ul a picat la
fiecare rulare (test stricat) și nimeni nu a aflat — aproape două luni fără
raport. Modulul ăsta trimite o alertă Telegram/Discord/email (prin
alert_dispatcher, cu fallback în outbox) când o rulare eșuează.

Două căi de folosire:
1. Din cod: run_daily_pipeline.main() prinde excepțiile, înregistrează
   heartbeat-ul ca „failed" și apelează notify_pipeline_failure().
2. Din GitHub Actions: un pas `if: failure()` care rulează
   `python failure_notifier.py` — prinde și eșecurile din afara codului
   Python (instalare dependențe, teste, checkout). Snippet-ul exact de
   adăugat manual în workflow e în docs/ci-failure-alerts.md (aplicația
   GitHub nu are permisiunea Workflows, deci nu poate fi împins automat).

Secretele vin exclusiv din variabile de mediu (TELEGRAM_BOT_TOKEN,
TELEGRAM_CHAT_ID, DISCORD_WEBHOOK_URL) — nimic hardcodat.
"""

import argparse
import datetime
import os
from typing import Any, Dict, Optional


def format_failure_message(context: Optional[Dict[str, Any]] = None) -> str:
    """Construiește mesajul de alertă din contextul rulării eșuate."""
    ctx = dict(context or {})
    workflow = ctx.get("workflow") or os.getenv("GITHUB_WORKFLOW") or "Daily Car Market Pipeline"
    job = ctx.get("job") or os.getenv("GITHUB_JOB") or "necunoscut"
    branch = ctx.get("branch") or os.getenv("GITHUB_REF_NAME") or "master"
    commit = ctx.get("commit") or os.getenv("GITHUB_SHA") or ""
    run_url = ctx.get("run_url") or _github_run_url()
    error = ctx.get("error")
    when = ctx.get("when") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines = [
        "🚨 **PIPELINE EȘUAT**",
        f"Workflow: {workflow}",
        f"Job: {job} | Branch: {branch}" + (f" | Commit: {commit[:7]}" if commit else ""),
        f"Moment: {when}",
    ]
    if error:
        lines.append(f"Eroare: {str(error)[:300]}")
    if run_url:
        lines.append(f"Log: {run_url}")
    lines.append(
        "Verifică run-ul — fără intervenție, rapoartele zilnice se opresc "
        "silențios (ca în oct.–dec. 2026)."
    )
    return "\n".join(lines)


def _github_run_url() -> Optional[str]:
    server = os.getenv("GITHUB_SERVER_URL")
    repo = os.getenv("GITHUB_REPOSITORY")
    run_id = os.getenv("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def notify_pipeline_failure(context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Trimite alerta de eșec prin lanțul de fallback existent."""
    message = format_failure_message(context)
    from alert_dispatcher import dispatch_alert_with_fallback

    return dispatch_alert_with_fallback(
        subject="🚨 PIPELINE EȘUAT: Daily Car Market Pipeline",
        message=message,
        metadata={"type": "pipeline_failure"},
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Notificare eșec pipeline (GitHub Actions if: failure())")
    parser.add_argument("--workflow", default=None)
    parser.add_argument("--job", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--commit", default=None)
    parser.add_argument("--run-url", default=None)
    parser.add_argument("--error", default=None)
    args = parser.parse_args()

    result = notify_pipeline_failure(
        context={
            "workflow": args.workflow,
            "job": args.job,
            "branch": args.branch,
            "commit": args.commit,
            "run_url": args.run_url,
            "error": args.error,
        }
    )
    print(f"[failure_notifier] Rezultat: {result['results']}")
    # Ieșim cu 0: pasul de notificare nu trebuie să mascheze eșecul original.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
