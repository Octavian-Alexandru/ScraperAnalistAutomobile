# FILE: db_optimizer.py
"""
Sistem de optimizare, mentenanță și backup automat pentru baza de date SQLite.
- Backup automat zilnic cu timestamp în `data/backups/`
- Rotație automată a backup-urilor (păstrează ultimele 7 copii pentru a conserva spațiul pe disc)
- Optimizare indecși cu `PRAGMA optimize` și checkpoint WAL complet
- Reducere fragmentare cu `VACUUM` periodic
"""

import os
import sys
import shutil
import sqlite3
import datetime
from typing import Dict, Any

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

from db_helper import get_connection, DB_PATH
from logger_config import logger

BACKUP_DIR = os.path.join("data", "backups")
MAX_BACKUPS_RETAINED = 7


def backup_database(db_path: str = DB_PATH, backup_dir: str = BACKUP_DIR) -> str:
    """Creează o copie atomică de siguranță a bazei de date."""
    if not os.path.exists(db_path):
        logger.warning(f"Baza de date {db_path} nu există pentru backup.")
        return ""

    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_file = os.path.join(backup_dir, f"cars_backup_{ts}.db")

    # Folosim API-ul oficial de backup SQLite pentru o copie complet sigură chiar dacă baza e deschisă
    try:
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(backup_file)
        with dst:
            src.backup(dst, pages=1000)
        dst.close()
        src.close()
        size_mb = os.path.getsize(backup_file) / (1024 * 1024)
        logger.info(f"Backup SQLite realizat cu succes: {backup_file} ({size_mb:.1f} MB)")
    except Exception as e:
        logger.error(f"Eroare la backup atomic: {e}. Folosim fallback prin copiere...")
        shutil.copy2(db_path, backup_file)

    # Rotație backup-uri vechi
    clean_old_backups(backup_dir, max_keep=MAX_BACKUPS_RETAINED)
    return backup_file


def clean_old_backups(backup_dir: str = BACKUP_DIR, max_keep: int = MAX_BACKUPS_RETAINED):
    """Șterge backup-urile mai vechi de max_keep copii."""
    if not os.path.exists(backup_dir):
        return
    files = [
        os.path.join(backup_dir, f) for f in os.listdir(backup_dir)
        if f.startswith("cars_backup_") and f.endswith(".db")
    ]
    files.sort(key=os.path.getmtime, reverse=True)
    if len(files) > max_keep:
        for old_file in files[max_keep:]:
            try:
                os.remove(old_file)
                logger.info(f"Backup vechi eliminat conform politicii de rotație: {os.path.basename(old_file)}")
            except Exception:
                pass


DB_WARN_MB = float(os.environ.get("DB_WARN_MB") or 80)
ARCHIVE_DIR = os.path.join("results", "archive")
# Descrierile anunțurilor inactive de mai mult de atâtea zile se arhivează
# în Parquet și se golesc din DB: nu mai sunt folosite activ (ML-ul și
# extragerea VIN lucrează pe anunțuri curente), dar rămân recuperabile.
DESCRIPTION_ARCHIVE_DAYS = int(os.environ.get("DB_DESCRIPTION_ARCHIVE_DAYS") or 180)


def db_size_report(db_path: str = DB_PATH, warn_mb: float = DB_WARN_MB) -> Dict[str, Any]:
    """Dimensiunea DB-ului și cele mai mari tabele/indecși (via dbstat).

    GitHub respinge fișiere de 100 MB+; data/cars.db era la 89,6 MB pe
    master și 94,4 MB după recensământul pierdut în run-ul #230, deci
    trecerea de pragul de avertizare trebuie să fie vizibilă, cu cauza.
    """
    if not os.path.exists(db_path):
        return {"status": "skipped", "message": "Baza de date nu există."}
    size_mb = os.path.getsize(db_path) / (1024 * 1024)
    tables = []
    try:
        with get_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT name, SUM(pgsize) AS bytes FROM dbstat "
                "GROUP BY name ORDER BY bytes DESC LIMIT 8"
            ).fetchall()
            tables = [{"name": r["name"],
                       "size_mb": round(r["bytes"] / (1024 * 1024), 2)}
                      for r in rows]
    except sqlite3.Error:
        tables = []
    report = {
        "db_path": db_path,
        "size_mb": round(size_mb, 2),
        "warn_mb": warn_mb,
        "over_warn_threshold": size_mb > warn_mb,
        "largest_tables": tables,
    }
    if report["over_warn_threshold"]:
        logger.warning(
            f"DB peste pragul de {warn_mb:.0f} MB: {size_mb:.1f} MB; "
            f"cele mai mari: "
            + ", ".join(f"{t['name']} {t['size_mb']:.1f} MB" for t in tables[:4]))
    return report


def archive_old_descriptions(
    db_path: str = DB_PATH,
    archive_dir: str = ARCHIVE_DIR,
    older_than_days: int = DESCRIPTION_ARCHIVE_DAYS,
) -> Dict[str, Any]:
    """Arhivează în Parquet descrierile anunțurilor inactive vechi, apoi
    le golește din DB. Nimic nu se pierde: arhiva e comisă în results/ și
    poate fi reîncărcată oricând după car_id."""
    if not os.path.exists(db_path):
        return {"status": "skipped", "archived": 0}
    cutoff = (datetime.datetime.now()
              - datetime.timedelta(days=older_than_days)).strftime("%Y-%m-%d")
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT car_id, description FROM listings "
            "WHERE is_active = 0 AND description IS NOT NULL "
            "AND LENGTH(description) > 0 AND last_seen < ?",
            (cutoff,),
        ).fetchall()
        if not rows:
            return {"status": "success", "archived": 0, "cutoff": cutoff}
        import pandas as pd

        os.makedirs(archive_dir, exist_ok=True)
        archive_path = os.path.join(archive_dir, "descriptions_inactive.parquet")
        new_df = pd.DataFrame(
            [{"car_id": r["car_id"], "description": r["description"]} for r in rows])
        if os.path.exists(archive_path):
            old_df = pd.read_parquet(archive_path)
            merged = pd.concat([old_df, new_df]).drop_duplicates(
                subset=["car_id"], keep="last")
        else:
            merged = new_df
        merged.to_parquet(archive_path, index=False, compression="zstd")
        conn.executemany(
            "UPDATE listings SET description = NULL WHERE car_id = ?",
            [(r["car_id"],) for r in rows],
        )
        conn.commit()
    logger.info(f"Arhivate {len(rows)} descrieri inactive (înainte de {cutoff}) "
                f"în {archive_path} și golite din DB.")
    return {"status": "success", "archived": len(rows), "cutoff": cutoff,
            "archive_path": archive_path}


# Indecși grei eliminați definitiv (faza 9): costau ~33 MB din DB-ul comis
# și au împins push-ul night_full #238 peste limita GitHub de 100 MB.
HEAVY_INDEXES = (
    "idx_listings_url", "idx_listings_country", "idx_listings_source",
    "idx_listings_vin", "idx_listings_active", "idx_listings_last_seen",
    "idx_listings_year_price", "idx_price_history_date",
)
# Limita dură pentru DB-ul comis: peste ea compactarea escaladează
# (arhivare descrieri inactive) înainte de push, nu doar avertizează.
DB_HARD_LIMIT_MB = float(os.environ.get("DB_HARD_LIMIT_MB") or 90)


def drop_heavy_indexes(db_path: str = DB_PATH) -> Dict[str, Any]:
    """Șterge indecșii grei; spațiul se recuperează la VACUUM-ul următor."""
    if not os.path.exists(db_path):
        return {"status": "skipped", "dropped": []}
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        existing = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        dropped = [i for i in HEAVY_INDEXES if i in existing]
        for index in dropped:
            conn.execute(f"DROP INDEX IF EXISTS {index};")
    finally:
        conn.close()
    if dropped:
        logger.info(f"Indecși grei eliminați: {', '.join(dropped)}")
    return {"status": "success", "dropped": dropped}


def compact_database(db_path: str = DB_PATH, archive: bool = False) -> Dict[str, Any]:
    """Checkpoint WAL + VACUUM: recuperează spațiul paginilor eliberate.

    Fără VACUUM, fișierul nu se micșorează niciodată, oricâte rânduri s-ar
    goli — exact cum a ajuns DB-ul la limita GitHub. Setăm și
    auto_vacuum=INCREMENTAL ca spațiul eliberat ulterior să poată fi
    recuperat ieftin între VACUUM-uri complete.
    """
    if not os.path.exists(db_path):
        return {"status": "skipped", "message": "Baza de date nu există."}
    initial_mb = os.path.getsize(db_path) / (1024 * 1024)
    dropped = drop_heavy_indexes(db_path)
    archived = archive_old_descriptions(db_path) if archive else {"archived": 0}
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL;")
        conn.execute("VACUUM;")
        conn.execute("ANALYZE;")
        conn.execute("PRAGMA optimize;")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        conn.close()
    # Jurnalul WAL gol nu trebuie comis alături de DB.
    for suffix in ("-wal", "-shm"):
        sidecar = db_path + suffix
        if os.path.exists(sidecar) and os.path.getsize(sidecar) == 0:
            os.remove(sidecar)
    final_mb = os.path.getsize(db_path) / (1024 * 1024)
    logger.info(f"Compactare DB: {initial_mb:.1f} MB -> {final_mb:.1f} MB "
                f"(descrieri arhivate: {archived.get('archived', 0)}).")
    return {"status": "success", "initial_size_mb": round(initial_mb, 2),
            "final_size_mb": round(final_mb, 2),
            "archived_descriptions": archived.get("archived", 0),
            "dropped_indexes": dropped.get("dropped", []),
            "db_path": db_path}


def ensure_db_under_limit(db_path: str = DB_PATH,
                          hard_limit_mb: float = DB_HARD_LIMIT_MB) -> Dict[str, Any]:
    """Gard dur: DB-ul comis nu pleacă spre push peste limita sigură.

    Escaladare: compactare (indecși grei + VACUUM) → arhivarea tuturor
    descrierilor inactive → compactare din nou. Întoarce under_limit
    explicit; scanarea care doar avertiza a lăsat #238 să piardă tot
    recensământul la push respins.
    """
    if not os.path.exists(db_path):
        return {"status": "skipped", "under_limit": True}
    size_mb = os.path.getsize(db_path) / (1024 * 1024)
    steps = []
    if size_mb > hard_limit_mb:
        result = compact_database(db_path, archive=True)
        steps.append({"step": "compact", "final_size_mb": result["final_size_mb"]})
        size_mb = result["final_size_mb"]
    if size_mb > hard_limit_mb:
        archived = archive_old_descriptions(db_path, older_than_days=0)
        result = compact_database(db_path, archive=False)
        steps.append({"step": "archive_all_inactive_descriptions",
                      "archived": archived.get("archived", 0),
                      "final_size_mb": result["final_size_mb"]})
        size_mb = result["final_size_mb"]
    under = size_mb <= hard_limit_mb
    if not under:
        logger.error(
            f"DB la {size_mb:.1f} MB peste limita dură de {hard_limit_mb:.0f} MB "
            "după escaladare — push-ul riscă respingere peste 100 MB.")
    return {"status": "success", "size_mb": round(size_mb, 2),
            "hard_limit_mb": hard_limit_mb, "under_limit": under,
            "steps": steps, "db_path": db_path}


def optimize_database(db_path: str = DB_PATH) -> Dict[str, Any]:
    """Checkpoint WAL, statistici și, când DB-ul e mare, compactare completă
    cu arhivarea descrierilor vechi — ca fișierul să rămână sub limita
    GitHub de 100 MB."""
    if not os.path.exists(db_path):
        return {"status": "skipped", "message": "Baza de date nu există."}

    initial_size_mb = os.path.getsize(db_path) / (1024 * 1024)
    logger.info(f"Pornire optimizare DB ({initial_size_mb:.1f} MB)...")

    with get_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        cursor.execute("PRAGMA incremental_vacuum;")
        cursor.execute("ANALYZE;")
        cursor.execute("PRAGMA optimize;")
        conn.commit()

    # Peste 60 MB compactăm complet la fiecare rulare: VACUUM pe un DB de
    # această mărime durează secunde, iar alternativa e un push respins.
    compacted = None
    if os.path.getsize(db_path) / (1024 * 1024) > 60:
        compacted = compact_database(db_path, archive=True)

    report = db_size_report(db_path)
    final_size_mb = report["size_mb"]
    logger.info(f"Optimizare SQLite finalizată: {final_size_mb:.1f} MB.")
    return {
        "status": "success",
        "initial_size_mb": round(initial_size_mb, 2),
        "final_size_mb": final_size_mb,
        "compacted": compacted,
        "size_report": report,
        "db_path": db_path
    }


if __name__ == "__main__":
    print("=== TEST DB OPTIMIZER & BACKUP ===")
    bk_path = backup_database()
    opt_res = optimize_database()
    print("Rezultat optimizare:", opt_res)
