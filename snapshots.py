# FILE: snapshots.py
"""
Snapshot-uri zilnice Parquet ale pieței + exportul agregatelor zilnice.

- write_daily_snapshot: anunțurile active (coloane esențiale) în
  `results/snapshots/YYYY-MM-DD.parquet`, comprimat (pyarrow/snappy —
  pyarrow e în requirements.txt). Aceeași zi se suprascrie, nu se dublează.
- prune_snapshots: zilnic pentru ultimele `keep_daily_days` zile; mai vechi
  de atât rămâne doar snapshot-ul de luni (unul pe săptămână).
- export_market_daily: tabela `market_daily` (db_helper) ca Parquet unic.
- load_snapshot / compare_snapshots: citire și comparație intrări/ieșiri
  + mediană între două snapshot-uri (cheie: source + car_id).

Scrierile sunt atomice (fișier temporar + os.replace), ca un snapshot
întrerupt la jumătate să nu lase un Parquet corupt în locul celui bun.
"""

import datetime
import os
import re
import statistics

import pandas as pd

from db_helper import DB_PATH, get_connection, init_db

SNAPSHOT_COLUMNS = [
    "source", "car_id", "title", "year", "mileage_km", "fuel_type",
    "price_eur", "location", "country", "first_seen", "last_seen",
]

MARKET_DAILY_COLUMNS = [
    "snapshot_date", "source", "recorded_at", "mode", "active_listings",
    "total_listings", "new_listings_today", "median_price_eur",
    "avg_price_eur", "price_drops_today",
]

_SNAPSHOT_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.parquet$")


def _date_str(value=None) -> str:
    if value is None:
        return datetime.date.today().isoformat()
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    return str(value).strip()[:10]


def _write_parquet_atomic(df: pd.DataFrame, path: str) -> str:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    try:
        df.to_parquet(tmp_path, index=False, engine="pyarrow", compression="snappy")
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    return path


def write_daily_snapshot(db_path: str = DB_PATH, out_dir: str = "results/snapshots",
                         snapshot_date=None):
    """
    Scrie snapshot-ul zilei (doar anunțuri active, coloane esențiale) în
    `out_dir/YYYY-MM-DD.parquet`, suprascriind snapshot-ul aceleiași zile.
    Returnează calea fișierului, sau None dacă DB-ul nu există / scrierea
    eșuează (nu inventăm un snapshot gol dintr-o bază lipsă).
    """
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        init_db(db_path)
        with get_connection(db_path) as conn:
            df = pd.read_sql_query(
                f"""SELECT {', '.join(SNAPSHOT_COLUMNS)}
                    FROM listings
                    WHERE is_active = 1
                    ORDER BY source, car_id""",
                conn,
            )
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{_date_str(snapshot_date)}.parquet")
        return _write_parquet_atomic(df, path)
    except Exception as e:
        print(f"[!] [snapshots] Nu am putut scrie snapshot-ul zilnic: {e}")
        return None


def prune_snapshots(out_dir: str = "results/snapshots", keep_daily_days: int = 90,
                    today=None) -> list:
    """
    Rărește snapshot-urile vechi: cele din ultimele `keep_daily_days` zile
    rămân toate; cele mai vechi rămân doar dacă sunt de luni (unul pe
    săptămână), restul se șterg. Dacă lunea unei săptămâni lipsește, nu se
    păstrează un înlocuitor — regula rămâne simplă și previzibilă.

    Siguranță: atinge doar fișiere regulate (nu symlink-uri) numite exact
    YYYY-MM-DD.parquet, direct în `out_dir` (fără recursie). Returnează
    căile șterse, sortate.
    """
    deleted = []
    if not out_dir or not os.path.isdir(out_dir):
        return deleted
    today_date = datetime.date.fromisoformat(_date_str(today))
    cutoff = today_date - datetime.timedelta(days=int(keep_daily_days))

    for name in sorted(os.listdir(out_dir)):
        m = _SNAPSHOT_FILE_RE.match(name)
        if not m:
            continue
        try:
            snap_date = datetime.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if snap_date >= cutoff or snap_date.weekday() == 0:  # recent sau luni
            continue
        path = os.path.join(out_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            os.remove(path)
            deleted.append(path)
        except OSError:
            continue
    return sorted(deleted)


def export_market_daily(db_path: str = DB_PATH, path: str = "results/market_daily.parquet"):
    """
    Exportă tabela `market_daily` (toate zilele, ordonat cronologic) ca
    Parquet comprimat la `path`. Returnează calea, sau None dacă DB-ul nu
    există / exportul eșuează.
    """
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        init_db(db_path)
        with get_connection(db_path) as conn:
            df = pd.read_sql_query(
                f"""SELECT {', '.join(MARKET_DAILY_COLUMNS)}
                    FROM market_daily
                    ORDER BY snapshot_date ASC, source ASC""",
                conn,
            )
        return _write_parquet_atomic(df, path)
    except Exception as e:
        print(f"[!] [snapshots] Nu am putut exporta market_daily: {e}")
        return None


def load_snapshot(path: str) -> pd.DataFrame:
    """Citește un snapshot Parquet scris de write_daily_snapshot."""
    return pd.read_parquet(path, engine="pyarrow")


def _keys(df) -> set:
    if df is None or len(df) == 0:
        return set()
    if "car_id" not in df.columns:
        return set()
    sources = df["source"] if "source" in df.columns else [None] * len(df)
    return {(str(s), str(c)) for s, c in zip(sources, df["car_id"])}


def _median_price(df):
    if df is None or len(df) == 0 or "price_eur" not in df.columns:
        return None
    prices = pd.to_numeric(df["price_eur"], errors="coerce").dropna()
    prices = [float(p) for p in prices if float(p) > 0]
    if not prices:
        return None
    return round(float(statistics.median(prices)), 2)


def compare_snapshots(current_df, previous_df) -> dict:
    """
    Compară două snapshot-uri (doar anunțuri active, cum le scrie
    write_daily_snapshot): număr activ acum/atunci, mediană de preț și
    variația ei %, plus intrări/ieșiri pe cheia (source, car_id).
    Mediana e pe prețurile pozitive din snapshot; None fără prețuri valide,
    iar variația e None dacă una dintre mediane lipsește sau e zero.
    """
    active_now = 0 if current_df is None else len(current_df)
    active_then = 0 if previous_df is None else len(previous_df)
    median_now = _median_price(current_df)
    median_then = _median_price(previous_df)
    if median_now is None or not median_then:
        median_change_pct = None
    else:
        median_change_pct = round((median_now - median_then) / median_then * 100, 2)

    keys_now = _keys(current_df)
    keys_then = _keys(previous_df)
    return {
        "active_now": int(active_now),
        "active_then": int(active_then),
        "median_now": median_now,
        "median_then": median_then,
        "median_change_pct": median_change_pct,
        "entries": len(keys_now - keys_then),
        "exits": len(keys_then - keys_now),
    }
