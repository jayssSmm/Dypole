"""
weather.py

Open-Meteo extraction layer. Everything downstream (models, safety checks,
dispatch) consumes the flat reading dicts built here, so all unit handling
lives in this one file:

    wind speed  -> m/s   (Open-Meteo defaults to km/h; we request "ms")
    temperature -> degC
    pressure    -> hPa
    humidity    -> %
    irradiance  -> W/m2
    time        -> UTC

There is no synthetic fallback: if Open-Meteo is unreachable or returns
incomplete data, WeatherUnavailable is raised and the caller decides what
to do (the scheduler keeps the last good state, the API answers 503 and the
frontend falls back to its own live-weather mode). Serving made-up weather
as if it were live is worse than serving nothing.
"""

import math
from datetime import datetime, timezone

import requests

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
REQUEST_TIMEOUT_SECONDS = 8

_VARIABLES = ",".join([
    "temperature_2m",
    "relative_humidity_2m",
    "surface_pressure",
    "wind_speed_10m",
    "wind_direction_10m",
    "shortwave_radiation",
    "direct_radiation",
    "diffuse_radiation",
])

_REQUIRED = ("temperature_2m", "relative_humidity_2m", "surface_pressure", "wind_speed_10m")

_COMPASS_POINTS = [
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
]


# Unit of every key in a reading (served by /predict next to the values).
WEATHER_UNITS = {
    "time": "ISO 8601, UTC",
    "wind_speed": "m/s (10 m above ground)",
    "temp": "°C",
    "prs": "hPa",
    "hum%": "%",
    "Total solar irradiance (W/m2)": "W/m2",
    "Direct normal irradiance (W/m2)": "W/m2",
    "Global horizontal irradiance (W/m2)": "W/m2",
    "Air temperature (°C)": "°C",
    "Atmosphere (hpa)": "hPa",
    "Relative humidity (%)": "%",
    "wind_direction_compass": "16-point compass",
}


class WeatherUnavailable(RuntimeError):
    """Open-Meteo could not be reached or returned unusable data."""


def _compass(deg):
    if deg is None:
        return None
    return _COMPASS_POINTS[round(deg / 22.5) % 16]


def solar_elevation_deg(lat, lon, when=None):
    """Sun elevation angle in degrees above the horizon (negative = night).
    `when` defaults to now (UTC). No equation-of-time term; good enough for
    a display value."""
    when = when or datetime.now(timezone.utc)

    day_of_year = when.timetuple().tm_yday
    decl = math.radians(23.45) * math.sin(math.radians(360 / 365 * (day_of_year - 81)))

    hour_decimal = when.hour + when.minute / 60 + when.second / 3600
    solar_time = hour_decimal + lon / 15.0
    hour_angle = math.radians(15 * (solar_time - 12))

    lat_rad = math.radians(lat)
    elevation = math.asin(
        math.sin(lat_rad) * math.sin(decl)
        + math.cos(lat_rad) * math.cos(decl) * math.cos(hour_angle)
    )
    return math.degrees(elevation)


def _request(params):
    try:
        resp = requests.get(
            OPEN_METEO_URL,
            params={**params, "wind_speed_unit": "ms", "timezone": "UTC"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise WeatherUnavailable(f"Open-Meteo request failed: {exc}") from exc


def _reading(point):
    """One Open-Meteo data point (scalars) -> the flat dict the models use.
    Key names match the training-time feature names of each model."""
    missing = [k for k in _REQUIRED if point.get(k) is None]
    if missing:
        raise WeatherUnavailable(f"Open-Meteo response is missing {missing}")

    ghi = point.get("shortwave_radiation") or 0.0
    dni = point.get("direct_radiation") or 0.0
    diffuse = point.get("diffuse_radiation") or 0.0
    temp = point["temperature_2m"]
    prs = point["surface_pressure"]
    hum = point["relative_humidity_2m"]

    return {
        "time": point["time"],  # ISO, UTC
        # wind model inputs
        "wind_speed": point["wind_speed_10m"],
        "temp": temp,
        "prs": prs,
        "hum%": hum,
        # solar model inputs
        "Total solar irradiance (W/m2)": ghi + diffuse,  # rough proxy
        "Direct normal irradiance (W/m2)": dni,
        "Global horizontal irradiance (W/m2)": ghi,
        "Air temperature (°C)": temp,
        "Atmosphere (hpa)": prs,
        "Relative humidity (%)": hum,
        # display only
        "wind_direction_compass": _compass(point.get("wind_direction_10m")),
    }


def fetch_current(lat, lon):
    """Current conditions as a flat reading dict."""
    block = _request({"latitude": lat, "longitude": lon, "current": _VARIABLES}).get("current")
    if not block:
        raise WeatherUnavailable("Open-Meteo response has no 'current' block")
    return _reading(block)


def fetch_hourly(lat, lon, hours=12):
    """`hours` hourly readings starting at the current hour, same schema as
    fetch_current()."""
    block = _request({
        "latitude": lat,
        "longitude": lon,
        "hourly": _VARIABLES,
        "forecast_hours": hours,
    }).get("hourly")
    if not block or len(block.get("time", [])) < hours:
        raise WeatherUnavailable(f"Open-Meteo returned fewer than {hours} hourly points")
    return [_reading({key: values[i] for key, values in block.items()}) for i in range(hours)]