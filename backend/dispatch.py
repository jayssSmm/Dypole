"""
dispatch.py

Dispatch decision layer for the microgrid: given generation and load for
one interval, decides how much comes from renewables, battery and diesel,
and how the battery's state of charge changes.
"""


def dispatch_energy(consumption, solar, wind, battery_charge, battery_capacity,
                    is_calamity=False, interval_hours=1.0):
    """
    Normal mode priority:  solar+wind -> battery -> diesel (diesel assumed sufficient).
    Calamity mode:         solar+wind charge the battery first; whatever is left
                           offsets consumption; diesel covers the rest.

    Parameters:
        consumption (kW), solar (kW), wind (kW): average power over the interval
        battery_charge (kWh), battery_capacity (kWh)
        is_calamity (bool): storm-prep mode
        interval_hours (float): length of the interval. Power flows are kW,
            the battery is kWh, so energy moved = kW * interval_hours.

    Returns a dict of kW flows (renewable_used, battery_used, battery_charged,
    diesel_used, curtailed) plus new_battery_charge (kWh).
    """
    renewable_total = solar + wind
    # Largest average charge / discharge power the battery can absorb / give
    # over this interval without overflowing or going below empty.
    room_kw = max(0.0, battery_capacity - battery_charge) / interval_hours
    available_kw = max(0.0, battery_charge) / interval_hours

    result = {
        "renewable_used": 0.0,
        "battery_used": 0.0,
        "battery_charged": 0.0,
        "diesel_used": 0.0,
        "curtailed": 0.0,
        "new_battery_charge": battery_charge,
    }

    if not is_calamity:
        if renewable_total >= consumption:
            excess = renewable_total - consumption
            charged = min(excess, room_kw)
            result.update(
                renewable_used=consumption,
                battery_charged=charged,
                curtailed=excess - charged,
                new_battery_charge=battery_charge + charged * interval_hours,
            )
        else:
            deficit = consumption - renewable_total
            drawn = min(deficit, available_kw)
            result.update(
                renewable_used=renewable_total,
                battery_used=drawn,
                diesel_used=deficit - drawn,
                new_battery_charge=battery_charge - drawn * interval_hours,
            )
    else:
        charged = min(renewable_total, room_kw)
        leftover = renewable_total - charged
        to_consumption = min(leftover, consumption)
        result.update(
            battery_charged=charged,
            new_battery_charge=battery_charge + charged * interval_hours,
            renewable_used=to_consumption,
            diesel_used=consumption - to_consumption,
            curtailed=leftover - to_consumption,
        )

    return result