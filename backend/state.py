"""
state.py

Single source of truth for configuration and in-memory application state.
One process, one station -- a module-level singleton behind a lock is
enough; no database.

All power figures are kW, all battery/fuel figures kWh / litres, at the
real site scale (~220 kW load). Nothing else in the app hardcodes these.

REAL (derived from weather -> models -> dispatch): battery charge, diesel
use, fuel balance, restock days, diesel wear.
PLACEHOLDER (no meter feed exists yet): the demand curve. Replace
estimate_demand_kw() with a load-meter read when there is one.
"""

import math
import threading
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Site and cadence. Coordinates match the frontend's live-weather site
# (Maitri station).
# --------------------------------------------------------------------------
LAT = -70.7667
LON = 11.7333

POLL_INTERVAL_SECONDS = 15 * 60
RETRY_INTERVAL_SECONDS = 60  # used until the first successful tick
SCHEDULE_HOURS = 12
HISTORY_MAX_ENTRIES = 500

# --------------------------------------------------------------------------
# Plant. Battery numbers are still a spec placeholder -- set them to the
# real BESS values.
# --------------------------------------------------------------------------
BATTERY_CAPACITY_KWH = 200.0
BATTERY_USABLE_KWH = 150.0
BATTERY_INITIAL_KWH = 100.0

DIESEL_HEALTH_INITIAL = 78.0
DIESEL_HEALTH_DECAY_PER_RUN_HOUR = 0.01  # % lost per hour the genset runs

FUEL_TANK_CAPACITY_LITERS = 27_000.0
FUEL_RESERVE_INITIAL_LITERS = 14_200.0
FUEL_BURN_RATE_L_PER_KWH = 0.32

# Demand: 220 kW +/- 10 kW daily swing (deterministic, so repeated calls
# agree with each other).
DEMAND_BASE_KW = 220.0
DEMAND_DAILY_SWING_KW = 10.0
DEMAND_PEAK_HOUR_UTC = 14


def estimate_demand_kw(hour_utc: float) -> float:
    return round(
        DEMAND_BASE_KW
        + DEMAND_DAILY_SWING_KW * math.sin(2 * math.pi * (hour_utc - DEMAND_PEAK_HOUR_UTC) / 24),
        2,
    )


# Unit of every numeric field in /status (flat, keyed by field path).
STATUS_UNITS = {
    "battery.capacity_kwh": "kWh",
    "battery.usable_kwh": "kWh",
    "battery.current_kwh": "kWh",
    "battery.discharge_kw": "kW",
    "diesel_health": "% (0-100)",
    "restock_days_remaining": "days",
    "telemetry.ambientTemp": "°C",
    "telemetry.windSpeed": "m/s",
    "telemetry.solarElevation": "degrees above horizon",
    "telemetry.fuelReservePct": "% of tank",
    "telemetry.fuelReserveLiters": "L",
}


class NotReady(RuntimeError):
    """No weather-driven state has been computed yet."""


class AppState:
    """Thread-safe container the API routes read and the scheduler writes."""

    def __init__(self):
        self._lock = threading.Lock()

        # Set once at startup (see backend/__init__.py), read-only afterwards.
        self.solar_model = None
        self.wind_model = None

        self.severity = "normal"  # "normal" | "emergency" -- the calamity toggle
        self.battery_charge_kwh = BATTERY_INITIAL_KWH
        self.solar_power_history = []  # the solar model's own past outputs (autoregressive lags)

        self.diesel_health = DIESEL_HEALTH_INITIAL
        self.fuel_reserve_liters = FUEL_RESERVE_INITIAL_LITERS
        self.recent_daily_burn_liters = []

        self.forecast = []  # hourly weather readings used by build_schedule()
        self.telemetry = {}
        self.last_status = None
        self.history = []
        self.last_updated = None
        self.last_error = None
        self.warnings = []

    # ---- reads ------------------------------------------------------------
    @property
    def ready(self):
        with self._lock:
            return self.last_status is not None

    def solar_history(self):
        with self._lock:
            return list(self.solar_power_history)

    def live_inputs(self):
        """Consistent (severity, battery_kwh, solar_history) for one live cycle."""
        with self._lock:
            return self.severity, self.battery_charge_kwh, list(self.solar_power_history)

    def snapshot(self):
        with self._lock:
            return {
                "severity": self.severity,
                "status": self.last_status,
                "telemetry": dict(self.telemetry),
                "history": list(self.history),
                "last_updated": self.last_updated,
                "last_error": self.last_error,
                "warnings": list(self.warnings),
            }

    def planning_inputs(self):
        """Everything build_schedule() needs, copied so the forecast can
        never mutate live state."""
        with self._lock:
            if not self.forecast:
                raise NotReady(self.last_error or "No weather forecast available yet")
            return {
                "forecast": list(self.forecast),
                "battery_kwh": self.battery_charge_kwh,
                "solar_history": list(self.solar_power_history),
                "severity": self.severity,
            }

    # ---- writes -----------------------------------------------------------
    def set_calamity(self, active: bool):
        with self._lock:
            self.severity = "emergency" if active else "normal"
            return self.severity

    def record_error(self, message: str):
        with self._lock:
            self.last_error = message

    def apply_tick(self, cycle, raw, forecast, solar_elevation, interval_hours):
        """Commit one live cycle: battery, fuel/diesel bookkeeping, the
        solar lag history, the cached forecast and the status snapshot."""
        dispatch = cycle["dispatch"]
        with self._lock:
            self.battery_charge_kwh = dispatch["new_battery_charge"]

            diesel_kw = dispatch["diesel_used"]
            liters_burned = diesel_kw * interval_hours * FUEL_BURN_RATE_L_PER_KWH
            self.fuel_reserve_liters = max(0.0, self.fuel_reserve_liters - liters_burned)
            if diesel_kw > 0:
                self.diesel_health = max(
                    0.0, self.diesel_health - DIESEL_HEALTH_DECAY_PER_RUN_HOUR * interval_hours
                )

            self.recent_daily_burn_liters = (
                self.recent_daily_burn_liters + [liters_burned * (24 / interval_hours)]
            )[-24:]
            avg_daily_burn = sum(self.recent_daily_burn_liters) / len(self.recent_daily_burn_liters)
            # With no recent diesel use the average is ~0; fall back to the
            # burn at nominal demand so restock days stays a usable number.
            nominal_daily_burn = FUEL_BURN_RATE_L_PER_KWH * DEMAND_BASE_KW * 24
            effective_burn = avg_daily_burn if avg_daily_burn > 0.01 else nominal_daily_burn
            restock_days = round(self.fuel_reserve_liters / effective_burn, 1)

            self.solar_power_history = (
                self.solar_power_history + [cycle["solar_kw"]]
            )[-self.solar_model.max_lag:]
            self.forecast = list(forecast)

            self.telemetry = {
                "ambientTemp": round(raw["temp"], 1),
                "windSpeed": round(raw["wind_speed"], 1),
                "windDir": raw.get("wind_direction_compass"),
                "solarElevation": round(solar_elevation, 1),
                "fuelReservePct": round(100 * self.fuel_reserve_liters / FUEL_TANK_CAPACITY_LITERS, 1),
                "fuelReserveLiters": round(self.fuel_reserve_liters, 1),
            }

            self.last_status = {
                "severity": self.severity,
                "battery": {
                    "capacity_kwh": BATTERY_CAPACITY_KWH,
                    "usable_kwh": BATTERY_USABLE_KWH,
                    "current_kwh": round(self.battery_charge_kwh, 2),
                    "discharge_kw": round(dispatch["battery_used"], 2),
                },
                "diesel_health": round(self.diesel_health, 1),
                "restock_days_remaining": restock_days,
            }

            self.last_updated = datetime.now(timezone.utc).isoformat()
            self.last_error = None
            self.warnings = list(cycle["warnings"])

            self.history.append({
                "time": self.last_updated,
                "status": self.last_status,
                "dispatch": dispatch,
            })
            self.history = self.history[-HISTORY_MAX_ENTRIES:]


state = AppState()