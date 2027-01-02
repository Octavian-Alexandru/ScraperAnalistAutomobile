"""P1 — feature-uri de specificație + normalizare generație/versiune.

Regresie pe cazurile din raport: Volvo V40 D3 / Mercedes A / Hyundai i40
manuale supraevaluate (modelul nu știa cutia), Duster Extreme 2WD evaluat
ca 4x4, Mercedes A „1.8 benzină” inexistent, Clio 2024 benzină 90 CP
evaluat ca E-Tech hybrid 145 CP, „110 CP” suspect pe Clio V, trim premium
fals (Extreme/Tekna+ înainte să existe).
"""

import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from car_features import (
    enrich_listing_dict,
    extract_spec_fields,
    generation_model,
    manual_penalty_factor,
    validate_specs,
)
from main import (
    FEATURES,
    apply_manual_penalty,
    enrich_ml_features,
    ensure_feature_columns,
    infer_engine_size,
    infer_fuel_type,
    parse_car_title,
)

OLD_FEATURES = ['Brand', 'Model', 'Trim', 'year', 'mileage_km',
                'fuel_type', 'engine_size']


def enrich_rows(rows):
    df = pd.DataFrame(rows)
    df[['Brand', 'Model', 'Trim']] = df['title'].apply(parse_car_title)
    df['fuel_type'] = df.apply(infer_fuel_type, axis=1)
    df['engine_size'] = df.apply(infer_engine_size, axis=1)
    return enrich_ml_features(df)


def one(**kwargs):
    row = {"title": "", "description": "", "url": "", "year": 2020,
           "fuel_type": "", "mileage_km": 100000, "price_eur": 10000}
    row.update(kwargs)
    return enrich_rows([row]).iloc[0]


class TestFeaturesAndPenalty:
    def test_new_features_in_model(self):
        for col in ('transmission', 'drivetrain', 'power_hp', 'body_type'):
            assert col in FEATURES

    def test_manual_penalty_premium_vs_standard(self):
        # Volvo/Mercedes = premium -7%, Hyundai = standard -5%.
        assert manual_penalty_factor("Volvo", "Manuala", OLD_FEATURES) == pytest.approx(0.93)
        assert manual_penalty_factor("Mercedes-Benz", "Manuala", OLD_FEATURES) == pytest.approx(0.93)
        assert manual_penalty_factor("Hyundai", "Manuala", OLD_FEATURES) == pytest.approx(0.95)

    def test_no_penalty_for_auto_unknown_or_retrained_model(self):
        assert manual_penalty_factor("Volvo", "Automata", OLD_FEATURES) == 1.0
        assert manual_penalty_factor("Volvo", "Necunoscut", OLD_FEATURES) == 1.0
        # După reantrenare modelul știe cutia: penalitatea se oprește
        # singură, nu se dublează cu efectul învățat.
        assert manual_penalty_factor("Volvo", "Manuala", FEATURES) == 1.0

    def test_apply_manual_penalty_on_predictions(self):
        df = pd.DataFrame({
            "Brand": ["Volvo", "Hyundai", "Volvo"],
            "transmission": ["Manuala", "Manuala", "Automata"],
            "pred": [10000.0, 10000.0, 10000.0],
        })
        out = apply_manual_penalty(df, "pred", OLD_FEATURES)
        assert out["pred"].tolist() == [9300.0, 9500.0, 10000.0]
        out_new = apply_manual_penalty(df, "pred", FEATURES)
        assert out_new["pred"].tolist() == [10000.0, 10000.0, 10000.0]


class TestOldModelCompatibility:
    def _train_tiny(self, features):
        from sklearn.compose import ColumnTransformer
        from sklearn.ensemble import RandomForestRegressor
        from sklearn.pipeline import Pipeline
        from sklearn.preprocessing import OneHotEncoder, StandardScaler

        rng = np.random.default_rng(42)
        n = 120
        df = pd.DataFrame({
            "Brand": rng.choice(["Dacia", "Renault", "Volvo"], n),
            "Model": rng.choice(["Duster II", "Clio V", "V40"], n),
            "Trim": rng.choice(["Standard", "Extreme"], n),
            "year": rng.integers(2015, 2025, n),
            "mileage_km": rng.integers(20000, 200000, n),
            "fuel_type": rng.choice(["Benzina", "Diesel"], n),
            "engine_size": rng.choice([1.0, 1.3, 1.5, 2.0], n),
            "transmission": rng.choice(["Manuala", "Automata"], n),
            "drivetrain": rng.choice(["2WD", "4x4", "Necunoscut"], n),
            "power_hp": rng.choice([90.0, 115.0, 150.0], n),
            "body_type": rng.choice(["SUV", "Hatchback"], n),
        })
        y = 5000 + (df["year"] - 2015) * 800 - df["mileage_km"] / 50
        num = [c for c in features if c in
               ("year", "mileage_km", "engine_size", "power_hp")]
        cat = [c for c in features if c not in num]
        model = Pipeline([
            ("pre", ColumnTransformer([
                ("num", StandardScaler(), num),
                ("cat", OneHotEncoder(handle_unknown="ignore"), cat),
            ])),
            ("rf", RandomForestRegressor(n_estimators=10, random_state=42)),
        ])
        model.fit(df[features], y)
        return model, df

    def test_old_model_predicts_on_enriched_df(self):
        # Modelul salvat pre-P1 își declară feature-urile vechi; df-ul
        # îmbogățit are coloane în plus, predicția nu crapă.
        model, df = self._train_tiny(OLD_FEATURES)
        pred = model.predict(ensure_feature_columns(df, OLD_FEATURES)[OLD_FEATURES])
        assert len(pred) == len(df)

    def test_new_model_predicts_on_old_df_without_spec_columns(self):
        # Model reantrenat pe date vechi (fără coloanele P1): umplere
        # onestă cu Necunoscut/mediană, nu KeyError.
        model, df = self._train_tiny(FEATURES)
        old_df = df[OLD_FEATURES].copy()
        ready = ensure_feature_columns(old_df, FEATURES)
        assert set(ready["transmission"]) == {"Necunoscut"}
        pred = model.predict(ready[FEATURES])
        assert len(pred) == len(df)


class TestSpecExtraction:
    def test_transmission_drivetrain_body_power_ro(self):
        specs = extract_spec_fields(
            "Dacia Duster Extreme 1.3 TCe 150 CP 2WD manuala SUV")
        assert specs == {"transmission": "Manuala", "drivetrain": "2WD",
                         "power_hp": 150.0, "body_type": "SUV"}

    def test_german_and_polish_values(self):
        assert extract_spec_fields("VW Golf Schaltgetriebe")["transmission"] == "Manuala"
        assert extract_spec_fields("VW Golf Automatik")["transmission"] == "Automata"
        assert extract_spec_fields("Skoda Octavia kombi")["body_type"] == "Break"

    def test_kw_converted_to_cp(self):
        assert extract_spec_fields("Skoda Octavia 110 kW")["power_hp"] == 150.0

    def test_title_description_conflict_is_unknown(self):
        specs = extract_spec_fields("Duster 4x4 manuala",
                                    "tractiune fata, cutie automata")
        assert specs["drivetrain"] is None
        assert specs["transmission"] is None

    def test_unknown_stays_unknown_not_manual_sedan(self):
        row = one(title="Skoda Fabia Selection 95 CP", year=2021)
        assert row["transmission"] == "Necunoscut"
        assert row["drivetrain"] == "Necunoscut"
        assert row["body_type"] == "Necunoscut"
        assert row["power_hp"] == 95.0

    def test_structured_value_wins_over_title(self):
        data = enrich_listing_dict(
            {"title": "Dacia Duster Extreme 4x4", "drivetrain": "2WD"})
        assert data["drivetrain"] == "2WD"


class TestGenerationNormalization:
    def test_mercedes_a_w176_vs_w177_by_year(self):
        assert generation_model("Mercedes-Benz", "Clasa A", 2016) == "Clasa A W176"
        assert generation_model("Mercedes-Benz", "Clasa A", 2020) == "Clasa A W177"
        # An de tranziție: fără sufix ghicit.
        assert generation_model("Mercedes-Benz", "Clasa A", 2018) == "Clasa A"
        # Tokenul explicit bate anul.
        assert generation_model("Mercedes-Benz", "Clasa A", 2018,
                                "Mercedes A W177") == "Clasa A W177"

    def test_clio_iv_vs_v(self):
        assert generation_model("Renault", "Clio", 2017) == "Clio IV"
        assert generation_model("Renault", "Clio", 2024) == "Clio V"
        assert generation_model("Renault", "Clio", 2019, "Renault Clio V") == "Clio V"

    def test_generation_in_enriched_model(self):
        assert one(title="Mercedes-Benz A 180 benzina", year=2016)["Model"] == "Clasa A W176"
        assert one(title="Renault Clio 1.0 TCe benzina", year=2024)["Model"] == "Clio V"


class TestImpossibleSpecs:
    def test_mercedes_a_18_petrol_rejected_corrected_from_url(self):
        row = one(
            title="Mercedes-Benz A 180 1.8 benzina manuala", year=2016,
            fuel_type="Benzina",
            url="https://www.autovit.ro/anunt/mercedes-benz-a-180-1-6-benzina-ID1.html")
        assert row["engine_size"] == 1.6
        assert row["spec_flags"] == ""

    def test_mercedes_a_18_petrol_without_correction_is_suspect(self):
        row = one(title="Mercedes-Benz A 180 1.8 benzina", year=2016,
                  fuel_type="Benzina")
        assert pd.isna(row["engine_size"])
        assert row["spec_flags"] == "engine_impossible"

    def test_mercedes_a_18_diesel_exists_and_is_kept(self):
        row = one(title="Mercedes-Benz A 200 CDI 1.8 diesel automata",
                  year=2015, fuel_type="Diesel")
        assert row["engine_size"] == 1.8
        assert row["fuel_type"] == "Diesel"
        assert row["spec_flags"] == ""

    def test_clio_2024_petrol_90cp_is_not_etech_hybrid(self):
        row = one(title="Renault Clio 1.0 TCe 90 CP benzina manuala",
                  description="varianta E-Tech hybrid disponibila in gama",
                  year=2024, fuel_type="Benzina")
        assert row["fuel_type"] == "Benzina"
        assert row["engine_size"] == 1.0
        assert row["power_hp"] == 90.0
        assert row["spec_flags"] == ""

    def test_clio_hybrid_contamination_via_empty_fuel_corrected(self):
        # Fără combustibil structurat, „E-Tech” din descriere făcea
        # mașina hibridă; puterea de 90 CP o demască drept benzină.
        row = one(title="Renault Clio 1.0 TCe 90 CP",
                  description="nu este E-Tech hybrid", year=2024)
        assert row["fuel_type"] == "Benzina"
        assert row["power_hp"] == 90.0

    def test_clio_110cp_declared_is_suspect(self):
        row = one(title="Renault Clio 1.0 TCe 110 CP benzina", year=2024,
                  fuel_type="Benzina")
        assert pd.isna(row["power_hp"])
        assert row["spec_flags"] == "power_suspect"

    def test_real_etech_hybrid_kept(self):
        row = one(title="Renault Clio E-Tech Hybrid 1.6 145 CP automata",
                  year=2023, fuel_type="Hibrid")
        assert row["fuel_type"] == "Hibrid"
        assert row["engine_size"] == 1.6
        assert row["power_hp"] == 145.0
        assert row["spec_flags"] == ""

    def test_clio_v_petrol_16_rejected(self):
        # 1.6 pe Clio V există doar ca hybrid.
        result = validate_specs("Renault", "Clio V", 2024,
                                fuel_type="Benzina", engine_size=1.6,
                                power_hp=90)
        assert result["engine_size"] is None
        assert "engine_impossible" in result["spec_flags"]


class TestFalsePremiumTrim:
    def test_duster_extreme_2wd_kept_with_2wd_drivetrain(self):
        row = one(title="Dacia Duster Extreme 1.3 TCe 150 CP 2WD manuala",
                  year=2023, fuel_type="Benzina")
        assert row["Trim"] == "Extreme"
        assert row["drivetrain"] == "2WD"
        assert row["body_type"] == "SUV"

    def test_extreme_before_it_existed_is_dropped(self):
        row = one(title="Dacia Duster Extreme 1.5 dCi 4x4", year=2019,
                  fuel_type="Diesel")
        assert row["Trim"] == "Standard"
        assert row["drivetrain"] == "4x4"

    def test_tekna_plus_before_facelift_is_dropped(self):
        result = validate_specs("Nissan", "Qashqai", 2015, trim="Tekna+")
        assert result["trim"] == "Standard"
        result = validate_specs("Nissan", "Qashqai", 2019, trim="Tekna+")
        assert result["trim"] == "Tekna+"

    def test_keyword_stuffing_trim_is_standard(self):
        result = validate_specs("Volvo", "V40", 2017,
                                trim="Inscription Momentum R-Design")
        assert result["trim"] == "Standard"
        # Echipările legitime cu 3 tokeni nu sunt stuffing.
        result = validate_specs("Skoda", "Octavia", 2019,
                                trim="Laurin & Klement")
        assert result["trim"] == "Laurin & Klement"

    def test_drivetrain_token_not_in_trim(self):
        row = one(title="Dacia Duster Prestige 1.5 dCi 4x4", year=2021,
                  fuel_type="Diesel")
        assert "4x4" not in row["Trim"]
        assert row["drivetrain"] == "4x4"


class TestScraperSpecFields:
    def test_autovit_card_structured_params(self):
        from scraper_autovit import parse_autovit_card

        html = """
        <article>
          <h2><a href="https://www.autovit.ro/anunt/dacia-duster-ID123.html">
            Dacia Duster Extreme</a></h2>
          <h3>14.500</h3><p>EUR</p>
          <dl>
            <dd data-parameter="year">2023</dd>
            <dd data-parameter="mileage">40 000 km</dd>
            <dd data-parameter="fuel_type">Benzina</dd>
            <dd data-parameter="gearbox">Manuala</dd>
            <dd data-parameter="body_type">SUV</dd>
            <dd data-parameter="engine_power">150 CP</dd>
            <dd data-parameter="engine_capacity">1 332 cm3</dd>
          </dl>
        </article>"""
        data = parse_autovit_card(html)
        assert data["transmission"] == "Manuala"
        assert data["body_type"] == "SUV"
        assert data["power_hp"] == 150.0
        assert data["engine_size"] == 1.3

    def test_otomoto_params_power_body_drivetrain(self):
        from scraper_otomoto import parse_otomoto_item

        node = {
            "id": "123", "title": "Dacia Duster",
            "price": {"amount": {"units": 60000, "currencyCode": "PLN"}},
            "parameters": [
                {"key": "mileage", "value": "40000"},
                {"key": "year", "value": "2023"},
                {"key": "fuel_type", "value": "petrol"},
                {"key": "engine_capacity", "value": "1332"},
                {"key": "engine_power", "value": "150"},
                {"key": "gearbox", "value": "manual"},
                {"key": "body_type", "value": "suv"},
                {"key": "transmission", "value": "front_wheel_drive"},
            ],
            "url": "/oferta/123",
        }
        car = parse_otomoto_item(node)
        assert car["transmission"] == "Manuala"
        assert car["power_hp"] == 150.0
        assert car["body_type"] == "SUV"
        assert car["drivetrain"] == "2WD"

    def test_autouncle_power_from_title(self):
        from bs4 import BeautifulSoup
        from scraper_autoUncle import parse_autouncle_article

        html = """
        <article>
          <a href="/d/123456-skoda-fabia">x</a>
          <h3>Skoda Fabia Selection 95 CP</h3>
          <p>9.500 EUR 2021 60.000 km Benzina Dealer</p>
        </article>"""
        data = parse_autouncle_article(BeautifulSoup(html, "html.parser"))
        assert data["power_hp"] == 95.0


class TestDbRoundtrip:
    def test_spec_columns_persist(self, tmp_path):
        from db_helper import get_all_listings_df, save_scraped_data

        db_path = str(tmp_path / "cars.db")
        df = pd.DataFrame([{
            "car_id": "x1", "title": "Dacia Duster Extreme 2WD",
            "price": 14500, "currency": "EUR", "year": 2023,
            "mileage_km": 40000, "fuel_type": "Benzina",
            "transmission": "Manuala", "drivetrain": "2WD",
            "power_hp": 150.0, "body_type": "SUV",
            "url": "https://example.ro/x1",
        }])
        save_scraped_data(df, "autovit", db_path=db_path)
        out = get_all_listings_df(db_path=db_path)
        assert out.iloc[0]["transmission"] == "Manuala"
        assert out.iloc[0]["drivetrain"] == "2WD"
        assert out.iloc[0]["power_hp"] == 150.0
        assert out.iloc[0]["body_type"] == "SUV"
