"""
scheduler.py

The whole data pipeline, in one place:

    Open-Meteo --> weather_api.weather (units normalised, errors explicit)
               --> solar / wind models (models.py)
               --> physics guards (safety.py)
               --> dispatch (dispatch.py)
               --> AppState (state.py)
               --> HTTP routes (routes.py)

tick() runs every POLL_INTERVAL_SECONDS: it makes the only Open-Meteo
call (current + 12 h hourly in one request), runs one live dispatch cycle and commits the
result, including the cached forecast. The frontend polls /status and
/schedule every 30 s; those only read AppState, so they never hit
Open-Meteo and never change anything.

build_schedule() is a pure forecast: it chains the same
model -> guard -> dispatch step over the cached hourly forecast, starting
from a *copy* of the current battery and solar-lag state.
"""

import asyncio
import logging
from datetime import datetime, timezone

from . import state as st
from .dispatch import dispatch_energy
from .safety import (
    apply_solar_physics_floor,
    apply_wind_operating_range,
    check_in_distribution,
)
from .weather_api import weather

logger = logging.getLogger(__name__)


def _hour_utc(reading):
    t = datetime.fromisoformat(reading["time"])
    return t.hour + t.minute / 60


def predict_power(raw, solar_history):
    """One weather reading -> (solar_kw, wind_kw), physics guards applied."""
    solar_kw = apply_solar_physics_floor(st.state.solar_model.predict(raw, solar_history), raw)
    wind_kw = apply_wind_operating_range(st.state.wind_model.predict(raw), raw)
    return solar_kw, wind_kw


def _reason_for(d, is_calamity):
    if is_calamity:
        if d["diesel_used"] > 0.05:
            return "Calamity mode: renewables charging battery, diesel covers remaining demand"
        return "Calamity mode: renewables charging battery and covering demand"
    if d["diesel_used"] > 0.05 and d["battery_used"] > 0.05:
        return "Battery and diesel jointly cover the renewable shortfall"
    if d["diesel_used"] > 0.05:
        return "Battery depleted; diesel covers the shortfall"
    if d["battery_used"] > 0.05:
        return "Solar and wind short of demand; battery covers the gap"
    if d["curtailed"] > 0.05:
        return "Solar and wind exceed demand; battery full, excess curtailed"
    if d["battery_charged"] > 0.05:
        return "Solar and wind exceed demand; surplus charging battery"
    return "Solar and wind cover demand"


def _tick_sync():
    """Blocking body of the live cycle (uses `requests`); always invoked via
    tick(), which runs it in a worker thread."""
    try:
        snapshot = weather.fetch_weather(st.LAT, st.LON, st.SCHEDULE_HOURS)
        raw, hourly = snapshot["current"], snapshot["hourly"]
    except weather.WeatherUnavailable as exc:
        logger.warning("Weather unavailable, keeping last good state: %s", exc)
        st.state.record_error(str(exc))
        return

    try:
        interval_hours = st.POLL_INTERVAL_SECONDS / 3600
        severity, battery_kwh, solar_history = st.state.live_inputs()
        solar_kw, wind_kw = predict_power(raw, solar_history)
        demand_kw = st.estimate_demand_kw(_hour_utc(raw))
        dispatch = dispatch_energy(
            consumption=demand_kw,
            solar=solar_kw,
            wind=wind_kw,
            battery_charge=battery_kwh,
            battery_capacity=st.BATTERY_CAPACITY_KWH,
            is_calamity=severity == "emergency",
            interval_hours=interval_hours,
        )
        cycle = {
            "solar_kw": solar_kw,
            "wind_kw": wind_kw,
            "dispatch": dispatch,
            "warnings": check_in_distribution(raw),
        }
        elevation = weather.solar_elevation_deg(st.LAT, st.LON, datetime.now(timezone.utc))
        # H+0 is "now": the live reading replaces the top-of-hour forecast
        # point, so the dashboard's current-hour tile, /status and /predict
        # all see the same weather. H+1.. come from the hourly forecast.
        forecast = [raw] + hourly[1:]
        st.state.apply_tick(cycle, raw, forecast, elevation, interval_hours)
    except Exception as exc:
        logger.exception("Live cycle failed")
        st.state.record_error(f"{type(exc).__name__}: {exc}")


async def tick():
    await asyncio.to_thread(_tick_sync)


async def run_forever():
    """tick() every POLL_INTERVAL_SECONDS; retry quickly until the first
    successful tick so a weather outage at boot doesn't leave the API empty
    for 15 minutes."""
    while True:
        await asyncio.sleep(
            st.POLL_INTERVAL_SECONDS if st.state.ready else st.RETRY_INTERVAL_SECONDS
        )
        await tick()


def build_schedule(is_calamity=None):
    """12-hour dispatch forecast (H+0..H+11). Read-only with respect to live
    state. is_calamity=None follows the live calamity toggle."""
    plan = st.state.planning_inputs()
    calamity = plan["severity"] == "emergency" if is_calamity is None else is_calamity
    max_lag = st.state.solar_model.max_lag

    battery_kwh = plan["battery_kwh"]
    solar_history = plan["solar_history"]
    schedule = []
    for hour, raw in enumerate(plan["forecast"]):
        solar_kw, wind_kw = predict_power(raw, solar_history)
        solar_history = (solar_history + [solar_kw])[-max_lag:]

        demand_kw = st.estimate_demand_kw(_hour_utc(raw))
        d = dispatch_energy(
            consumption=demand_kw,
            solar=solar_kw,
            wind=wind_kw,
            battery_charge=battery_kwh,
            battery_capacity=st.BATTERY_CAPACITY_KWH,
            is_calamity=calamity,
            interval_hours=1.0,
        )
        battery_kwh = d["new_battery_charge"]

        schedule.append({
            "hour": hour,
            "diesel_kw": round(d["diesel_used"], 3),
            "solar_kw": round(solar_kw, 3),
            "wind_kw": round(wind_kw, 3),
            # Frontend contract: kW the battery DELIVERS to the load (>= 0).
            # Charging is not shown here; it appears as a rising battery_soc_after.
            "battery_kw": round(d["battery_used"], 3),
            "demand_kw": round(demand_kw, 3),
            "battery_soc_after": round(battery_kwh, 3),
            "reason": _reason_for(d, calamity),
        })
    return schedule