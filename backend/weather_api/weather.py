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

Rate limits: the free Open-Meteo API limits per IP address (600/min,
5,000/h, 10,000/day, non-commercial). On shared hosts (Render, Heroku, ...)
many apps share one outbound IP, so HTTP 429 can happen even when this app
makes very few calls. Three mitigations live here:
  * ONE request per refresh (current + hourly together) instead of two,
  * a short in-memory cache so /predict reuses the scheduler's response,
  * retries with backoff on 429/5xx, honouring Retry-After.
Set the OPEN_METEO_API_KEY environment variable to use a paid key (commercial
use requires one); calls then go to the dedicated customer-api host.

There is no synthetic fallback: if Open-Meteo is unreachable or returns
incomplete data, WeatherUnavailable is raised and the caller decides what
to do (the scheduler keeps the last good state, the API answers 503 and the
frontend falls back to its own live-weather mode). Serving made-up weather
as if it were live is worse than serving nothing.
"""

import math
import os
import threading
import time
from datetime import datetime, timezone

import requests

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_KEYED_URL = "https://customer-api.open-meteo.com/v1/forecast"
REQUEST_TIMEOUT_SECONDS = 8

MAX_ATTEMPTS = 3
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_RETRY_WAIT_SECONDS = 10

CACHE_TTL_SECONDS = 300  # shorter than the 15-min poll, so every tick is fresh
_cache = {}  # (lat, lon, hours) -> (monotonic time, {"current":..., "hourly":[...]})
_cache_lock = threading.Lock()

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


def _retry_wait(attempt, retry_after):
    try:
        return min(float(retry_after), MAX_RETRY_WAIT_SECONDS)
    except (TypeError, ValueError):
        return min(2.0 ** attempt, MAX_RETRY_WAIT_SECONDS)  # 2 s, 4 s, ...


def _request(params):
    """GET with retries. Error messages never include the URL, so an API key
    in the query string can't leak into logs or API responses."""
    api_key = os.environ.get("OPEN_METEO_API_KEY")
    url = OPEN_METEO_KEYED_URL if api_key else OPEN_METEO_URL
    params = {**params, "wind_speed_unit": "ms", "timezone": "UTC"}
    if api_key:
        params["apikey"] = api_key

    for attempt in range(1, MAX_ATTEMPTS + 1):
        retry_after = None
        try:
            resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
        except requests.RequestException as exc:  # network error / timeout
            problem = type(exc).__name__
        else:
            if resp.status_code not in RETRYABLE_STATUS:
                try:
                    resp.raise_for_status()
                    return resp.json()
                except (requests.RequestException, ValueError) as exc:
                    raise WeatherUnavailable(
                        f"Open-Meteo request failed: HTTP {resp.status_code}"
                    ) from exc
            problem = f"HTTP {resp.status_code}"
            retry_after = resp.headers.get("Retry-After")

        if attempt == MAX_ATTEMPTS:
            raise WeatherUnavailable(
                f"Open-Meteo request failed after {attempt} attempts: {problem}"
                + (" (rate limited: shared host IP, or set OPEN_METEO_API_KEY)" if problem == "HTTP 429" else "")
            )
        time.sleep(_retry_wait(attempt, retry_after))


def fetch_weather(lat, lon, hours=12):
    """Current conditions plus `hours` hourly readings (starting at the
    current hour), in ONE Open-Meteo request, cached for CACHE_TTL_SECONDS.

    Returns {"current": reading, "hourly": [reading, ...]} where every
    reading is the flat dict built by _reading()."""
    key = (round(lat, 3), round(lon, 3), hours)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECONDS:
            return hit[1]

    data = _request({
        "latitude": lat,
        "longitude": lon,
        "current": _VARIABLES,
        "hourly": _VARIABLES,
        "forecast_hours": hours,
    })
    current, block = data.get("current"), data.get("hourly")
    if not current:
        raise WeatherUnavailable("Open-Meteo response has no 'current' block")
    if not block or len(block.get("time", [])) < hours:
        raise WeatherUnavailable(f"Open-Meteo returned fewer than {hours} hourly points")

    result = {
        "current": _reading(current),
        "hourly": [_reading({k: values[i] for k, values in block.items()}) for i in range(hours)],
    }
    with _cache_lock:
        for stale in [k for k, (t, _) in _cache.items() if now - t >= CACHE_TTL_SECONDS]:
            del _cache[stale]
        _cache[key] = (now, result)
    return result