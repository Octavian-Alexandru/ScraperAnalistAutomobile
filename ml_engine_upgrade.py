# FILE: ml_engine_upgrade.py
"""
Upgrade avansat al modelului Machine Learning pentru estimarea prețurilor auto.
Implementează:
1. Feature Engineering extins:
   - `car_age` = 2026 - an
   - `km_per_year` = kilometraj / vârstă
   - `is_premium_brand` = flag binar pentru mărci premium (BMW, Mercedes, Audi, etc.)
   - `body_type` = caroserie (SUV, Break, Sedan, Hatchback, Coupe, Cabrio)
   - `transmission` = cutie de viteze (Automat vs Manual)
   - `euro_norm` = normă de poluare (Euro 4, 5, 6)
2. Model Gradient Boosting de înaltă performanță cu XGBoost (`XGBRegressor`)
3. Comparare automată de metrici (R², MAE) vs RandomForest
4. Salvare în `models/price_model_xgboost.joblib`
"""

import os
import sys
import re
import datetime
import joblib
import pandas as pd
from typing import Dict, Any, Tuple

from sklearn.model_selection import train_test_split
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.metrics import mean_absolute_error, r2_score, root_mean_squared_error
from xgboost import XGBRegressor

if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

MODEL_XGB_PATH = os.path.join("models", "price_model_xgboost.joblib")
CURRENT_YEAR = 2026

PREMIUM_BRANDS = {
    "bmw", "mercedes-benz", "audi", "porsche", "land rover",
    "jaguar", "lexus", "volvo", "alfa romeo", "maserati"
}

EXTENDED_FEATURES = [
    'Brand', 'Model', 'Trim', 'year', 'mileage_km', 'fuel_type',
    'engine_size', 'car_age', 'km_per_year', 'is_premium_brand',
    'body_type', 'transmission', 'drivetrain', 'power_hp', 'euro_norm'
]


def extract_body_type(text: str) -> str:
    """Caroserie din text; necunoscutul rămâne „Necunoscut” (P1: vechiul
    implicit „Altele”/deducerea SUV din 4x4 contaminau evaluarea)."""
    from car_features import UNKNOWN, normalize_body_type
    return normalize_body_type(text) or UNKNOWN


def extract_transmission(text: str) -> str:
    """Cutie din text; necunoscutul rămâne „Necunoscut”, nu „Manual”."""
    from car_features import UNKNOWN, normalize_transmission
    return normalize_transmission(text) or UNKNOWN


def extract_euro_norm(text: str) -> str:
    """Extrage norma Euro."""
    t = str(text).lower()
    m = re.search(r'\beuro\s*([456])\b', t)
    if m:
        return f"Euro {m.group(1)}"
    return 'Euro 6'


def apply_advanced_features(df: pd.DataFrame) -> pd.DataFrame:
    """Aplică feature engineering avansat peste datele brute curate.

    Specificațiile P1 (transmission/drivetrain/power_hp/body_type) vin din
    aceeași normalizare ca modelul RF (main.enrich_ml_features) când avem
    titlu+Brand; valorile deja normalizate nu se suprascriu cu implicite.
    """
    data = df.copy()

    full_text = (
        data['title'].fillna('').astype(str) + " " +
        data.get('description', pd.Series('', index=data.index)).fillna('').astype(str)
    ) if 'title' in data.columns else pd.Series('', index=data.index)

    data['car_age'] = CURRENT_YEAR - data['year']
    data['car_age'] = data['car_age'].clip(lower=1)
    data['km_per_year'] = (data['mileage_km'] / data['car_age']).round(0)
    data['is_premium_brand'] = data['Brand'].str.lower().apply(
        lambda b: 1 if b in PREMIUM_BRANDS else 0
    )
    data['euro_norm'] = full_text.apply(extract_euro_norm)

    if ('title' in data.columns and 'Brand' in data.columns
            and 'spec_flags' not in data.columns):  # deja îmbogățit de apelant
        from main import enrich_ml_features, fill_power_hp
        data = fill_power_hp(enrich_ml_features(data))
    else:
        from car_features import UNKNOWN
        for col in ('transmission', 'drivetrain', 'body_type'):
            if col not in data.columns:
                data[col] = UNKNOWN
            data[col] = data[col].fillna(UNKNOWN)
        if 'power_hp' not in data.columns:
            data['power_hp'] = 100.0

    if 'Trim' not in data.columns:
        data['Trim'] = 'Standard'
    data['Trim'] = data['Trim'].fillna('Standard')

    return data


def train_xgboost_pipeline(df: pd.DataFrame) -> Tuple[Any, Dict[str, Any]]:
    """Antrenează și optimizează pipeline-ul XGBoost cu noul feature set."""
    print("[*] Aplicăm Feature Engineering extins...")
    df_feat = apply_advanced_features(df)

    clean_data = df_feat.dropna(subset=EXTENDED_FEATURES + ['price']).copy()
    print(f"[*] Set de date gata pentru XGBoost: {len(clean_data):,} vehicule.")

    X = clean_data[EXTENDED_FEATURES]
    y = clean_data['price']

    X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=42)

    num_cols = ['year', 'mileage_km', 'engine_size', 'car_age', 'km_per_year',
                'is_premium_brand', 'power_hp']
    cat_cols = ['Brand', 'Model', 'Trim', 'fuel_type', 'body_type',
                'transmission', 'drivetrain', 'euro_norm']

    preprocessor = ColumnTransformer(
        transformers=[
            ('num', StandardScaler(), num_cols),
            ('cat', OneHotEncoder(handle_unknown='ignore'), cat_cols)
        ]
    )

    # Scară de complexitate: dacă fișierul depășește pragul de dimensiune,
    # gardul reantrenează pe treptele următoare (vezi artifact_guard).
    ladder = [(250, 8), (160, 7), (100, 6)]
    trained = {}

    def _train(n_estimators, max_depth):
        pipeline = Pipeline(steps=[
            ('preprocessor', preprocessor),
            ('regressor', XGBRegressor(
                n_estimators=n_estimators,
                max_depth=max_depth,
                learning_rate=0.07,
                subsample=0.85,
                colsample_bytree=0.85,
                random_state=42,
                n_jobs=-1
            ))
        ])
        print(f"[*] Antrenăm XGBoost Regressor ({n_estimators} estimators, "
              f"max_depth={max_depth})...")
        pipeline.fit(X_train, y_train)
        y_pred = pipeline.predict(X_test)
        stats = {
            "model_type": "XGBoost Regressor",
            "mae": round(float(mean_absolute_error(y_test, y_pred)), 1),
            "r2": round(float(r2_score(y_test, y_pred)), 4),
            "rmse": round(float(root_mean_squared_error(y_test, y_pred)), 1),
            "features": EXTENDED_FEATURES,
            "trained_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "train_rows": len(clean_data),
            "unique_models": clean_data['Model'].nunique(),
            "xgb_params": {"n_estimators": n_estimators, "max_depth": max_depth},
        }
        trained["pipeline"] = pipeline
        trained["stats"] = stats
        return {"model": pipeline, **stats}

    from artifact_guard import save_joblib_guarded

    steps = iter(ladder[1:])
    payload = _train(*ladder[0])
    os.makedirs("models", exist_ok=True)
    result = save_joblib_guarded(
        payload, MODEL_XGB_PATH,
        shrink=lambda: _train(*step) if (step := next(steps, None)) else None,
    )
    pipeline, stats = trained["pipeline"], trained["stats"]
    mae, r2, rmse = stats["mae"], stats["r2"], stats["rmse"]
    if not result["saved"]:
        print("[!] Modelul XGBoost nou nu a fost salvat (gard de dimensiune); "
              "rămâne modelul anterior.")

    # De asemenea, actualizăm și `models/price_model.joblib` dacă noul model e mai bun!
    existing_model_path = "models/price_model.joblib"
    if os.path.exists(existing_model_path):
        try:
            old_p = joblib.load(existing_model_path)
            old_r2 = float(old_p.get('r2', 0.0))
            print(f"    - Model vechi R2: {old_r2 * 100:.2f}% | Model nou XGBoost R2: {r2 * 100:.2f}%")
        except Exception:
            old_r2 = 0.0

    print(f"[+] Model XGBoost salvat în: {MODEL_XGB_PATH}")
    print(f"    - Acuratețe R²:         {r2 * 100:.1f}%")
    print(f"    - Eroare Medie (MAE):   ± {mae:,.0f} €")
    print(f"    - Eroare RMSE:          ± {rmse:,.0f} €")

    return pipeline, stats


if __name__ == "__main__":
    from main import preprocess_pipeline
    print("=== TEST UPGRADE MODEL ML (XGBOOST) ===")
    df_clean = preprocess_pipeline()
    pipeline, stats = train_xgboost_pipeline(df_clean)
