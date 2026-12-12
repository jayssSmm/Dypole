"""
safety.py

Out-of-distribution warnings and hard physics constraints applied to every
model prediction, live or forecast. The models are plain regressors: they
will happily return a number for inputs they never saw, so physics gets the
last word.
"""

WEATHER_VALID_RANGES = {
    # wind-model raw feature names
    "wind_speed": (0, 60),
    "temp": (-60, 55),
    "prs": (800, 1100),
    "hum%": (0, 100),
    # solar-model raw feature names
    "Total solar irradiance (W/m2)": (0, 1500),
    "Direct normal irradiance (W/m2)": (0, 1500),
    "Global horizontal irradiance (W/m2)": (0, 1500),
    "Air temperature (°C)": (-40, 60),
    "Atmosphere (hpa)": (800, 1100),
    "Relative humidity (%)": (0, 100),
}

SOLAR_IRRADIANCE_COLS = [
    "Total solar irradiance (W/m2)",
    "Direct normal irradiance (W/m2)",
    "Global horizontal irradiance (W/m2)",
]

# Turbine operating window in m/s (same unit and height as the wind_speed
# the model is fed). Typical utility-scale values -- tune to the real
# turbine's datasheet. The regressor outputs ~8 kW even at 0 m/s, so the
# cut-in floor is what keeps calm weather at 0.
WIND_CUT_IN_SPEED = 3.0
WIND_CUT_OUT_SPEED = 25.0


def check_in_distribution(raw, ranges=WEATHER_VALID_RANGES):
    """Human-readable warnings for any raw weather value outside the ranges
    used to clean the training data."""
    warnings = []
    for col, (lo, hi) in ranges.items():
        v = raw.get(col)
        if v is None:
            continue
        if v < lo or v > hi:
            warnings.append(f"{col}={v} is outside training range [{lo}, {hi}]")
    return warnings


def apply_solar_physics_floor(pred, raw):
    """No sunlight in -> no power out; never negative."""
    if all((raw.get(c) or 0.0) <= 0 for c in SOLAR_IRRADIANCE_COLS):
        return 0.0
    return max(pred, 0.0)


def apply_wind_operating_range(pred, raw):
    """Zero output below cut-in and at/above cut-out; never negative."""
    ws = raw.get("wind_speed")
    if ws is not None and (ws < WIND_CUT_IN_SPEED or ws >= WIND_CUT_OUT_SPEED):
        return 0.0
    return max(pred, 0.0)