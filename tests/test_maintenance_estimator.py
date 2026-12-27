"""Regresie: transmisia automată trebuie să influențeze estimarea.

Înainte, `is_auto` era calculat în estimate_maintenance_cost dar nefolosit,
deci o cutie automată (schimb ulei mecatronică la ~60.000 km) primea
aceeași estimare ca una manuală la rulaj mic.
"""

from maintenance_estimator import estimate_maintenance_cost


def test_cutie_automata_costa_mai_mult_decat_manuala_la_rulaj_mic():
    comun = dict(brand="Volkswagen", model="Golf", year=2022,
                 mileage_km=80000, fuel_type="Benzina")
    manuala = estimate_maintenance_cost(**comun, transmission="Manuala")
    automata = estimate_maintenance_cost(**comun, transmission="DSG automata")
    assert automata["total_maintenance_cost"] > manuala["total_maintenance_cost"]
