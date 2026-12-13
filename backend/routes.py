"""
routes.py

HTTP surface. The frontend (src/services/api.ts) calls exactly two of
these, with no parameters, every 30 s:

    GET /status    -> {severity, battery{capacity_kwh, usable_kwh,
                       current_kwh, discharge_kw}, diesel_health,
                       restock_days_remaining, ...extras}
    GET /schedule  -> 12 x {hour, diesel_kw, solar_kw, wind_kw, battery_kw,
                       demand_kw, battery_soc_after, reason}
                       (battery_kw = power the battery delivers, >= 0; H+0 = now)

Both only read cached state, so they are cheap and side-effect free. When
there is no data yet (weather unreachable since boot) they answer 503 and
the frontend falls back to its own live-weather mode.
"""

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from . import scheduler
from . import state as st
from .extension import CalamityRequest, PredictRequest
from .safety import check_in_distribution
from .weather_api import weather

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/status")
def get_status():
    snap = st.state.snapshot()
    if snap["status"] is None:
        raise HTTPException(status_code=503, detail=snap["last_error"] or "Status not computed yet")
    return {
        **snap["status"],
        # The live calamity toggle takes effect immediately; the severity
        # inside last_status only refreshes once per tick.
        "severity": snap["severity"],
        "telemetry": snap["telemetry"],
        "last_updated": snap["last_updated"],
        "last_error": snap["last_error"],
        "warnings": snap["warnings"],
        "units": st.STATUS_UNITS,
    }


@router.get("/schedule")
def get_schedule(
    is_calamity: Optional[bool] = Query(None, description="Override storm-prep mode; defaults to the live calamity toggle"),
):
    try:
        return scheduler.build_schedule(is_calamity)
    except st.NotReady as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get("/history")
def get_history():
    return st.state.snapshot()["history"]


@router.post("/calamity")
def set_calamity(req: CalamityRequest):
    """Toggle storm-prep mode. Affects /status severity and /schedule at once."""
    logger.info("POST /calamity active=%s", req.active)
    return {"severity": st.state.set_calamity(req.active)}


def _predict_now(lat, lon):
    try:
        raw = weather.fetch_weather(lat, lon, st.SCHEDULE_HOURS)["current"]
    except weather.WeatherUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    solar_kw, wind_kw = scheduler.predict_power(raw, st.state.solar_history())
    result = {
        **raw,
        "solar_power_kw": solar_kw,
        "wind_power_kw": wind_kw,
        "units": {**weather.WEATHER_UNITS, "solar_power_kw": "kW", "wind_power_kw": "kW"},
    }
    warnings = check_in_distribution(raw)
    if warnings:
        result["_warnings"] = warnings
    return result


@router.get("/predict")
def predict_get(lat: float = Query(...), lon: float = Query(...)):
    """Raw model output for any lat/lon (debug endpoint; does not touch state)."""
    return _predict_now(lat, lon)


@router.post("/predict")
def predict_post(req: PredictRequest):
    return _predict_now(req.lat, req.lon)


@router.get("/health")
def health():
    return {"status": "ok"}


@router.api_route("/ping", methods=["GET", "HEAD"])
def ping():
    return {"status": "ok"}