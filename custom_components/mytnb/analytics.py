"""Usage analytics over the mobile API's daily usage.

Home Assistant-free and side-effect free. The inputs only need the
attributes of mobile_api.DailyUsage / MonthlyUsage, so this module doesn't
import it.
"""

from __future__ import annotations

import statistics
from typing import Any

# Approximate Peninsular Malaysia grid emission factor (kg CO2 per kWh).
GRID_CO2_KG_PER_KWH = 0.785

# A day is a spike when it is this many standard deviations above the mean
# and this far above the median (so a flat month with one small bump isn't).
SPIKE_Z = 1.5
SPIKE_MEDIAN_RATIO = 1.3

_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _mean(values: list[float]) -> float:
    return round(statistics.mean(values), 2) if values else 0.0


def recent_days(days: list[Any]) -> list[dict[str, Any]]:
    """Per-day records with a 7-day moving average and spike flags.

    Days TNB hasn't published yet (zero kWh and RM) are kept so charts show
    the gap, but are left out of every statistic.
    """
    published = [d.kwh for d in days if d.published]
    mean = statistics.mean(published) if published else 0.0
    median = statistics.median(published) if published else 0.0
    stdev = statistics.pstdev(published) if len(published) > 1 else 0.0

    records = []
    for index, day in enumerate(days):
        window = [d.kwh for d in days[max(0, index - 6) : index + 1] if d.published]
        z_score = round((day.kwh - mean) / stdev, 2) if day.published and stdev else 0.0
        records.append(
            {
                "date": day.day.isoformat(),
                "weekday": _WEEKDAYS[day.day.weekday()],
                "kwh": day.kwh,
                "rm": day.rm,
                "peak_kwh": day.peak_kwh,
                "peak_rm": day.peak_rm,
                "offpeak_kwh": day.offpeak_kwh,
                "offpeak_rm": day.offpeak_rm,
                "effective_rate_sen": round(day.rm / day.kwh * 100, 2) if day.kwh else None,
                "ma7_kwh": round(sum(window) / len(window), 2) if window else None,
                "z_score": z_score,
                "is_spike": bool(
                    day.published and z_score >= SPIKE_Z and day.kwh >= median * SPIKE_MEDIAN_RATIO
                ),
                "estimated": day.estimated,
                "missing": day.missing,
            }
        )
    return records


def recent_months(months: list[Any]) -> list[dict[str, Any]]:
    """Per-month records for charts."""
    return [
        {
            "month": m.month,
            "kwh": m.kwh,
            "rm": m.rm,
            "peak_kwh": m.peak_kwh,
            "offpeak_kwh": m.offpeak_kwh,
            "effective_rate_sen": round(m.rm / m.kwh * 100, 2) if m.kwh else None,
            "not_billed": not m.billed,
        }
        for m in months
    ]


def summarize(
    days: list[Any],
    current_usage_kwh: float | None = None,
    current_cost_rm: float | None = None,
) -> dict[str, Any]:
    """Summary statistics over the published days."""
    published = [d for d in days if d.published]
    kwh = [d.kwh for d in published]
    if not kwh:
        return {}

    by_weekday = []
    for index, name in enumerate(_WEEKDAYS):
        same = [d for d in published if d.day.weekday() == index]
        by_weekday.append(
            {
                "day": name,
                "avg_kwh": _mean([d.kwh for d in same]),
                "avg_peak_kwh": _mean([d.peak_kwh or 0.0 for d in same]),
                "avg_offpeak_kwh": _mean([d.offpeak_kwh or 0.0 for d in same]),
            }
        )
    weekday = _mean([d.kwh for d in published if d.day.weekday() < 5])
    weekend = _mean([d.kwh for d in published if d.day.weekday() >= 5])

    cycle = [d.kwh for d in published if d.current_cycle] or kwh
    cycle_avg = _mean(cycle)

    total_kwh = sum(kwh)
    total_rm = sum(d.rm for d in published)
    tou = [d for d in published if d.peak_kwh is not None]
    peak = sum(d.peak_kwh or 0.0 for d in tou)
    offpeak = sum(d.offpeak_kwh or 0.0 for d in tou)
    peak_pct = round(peak / (peak + offpeak) * 100, 1) if peak + offpeak else None

    if current_usage_kwh and current_cost_rm:
        rate = round(current_cost_rm / current_usage_kwh * 100, 2)
    else:
        rate = round(total_rm / total_kwh * 100, 2) if total_kwh else None

    spikes = [r for r in recent_days(days) if r["is_spike"]]
    ordered = sorted(kwh)
    return {
        "mean_kwh": _mean(kwh),
        "median_kwh": round(statistics.median(kwh), 2),
        "stdev_kwh": round(statistics.pstdev(kwh), 2) if len(kwh) > 1 else 0.0,
        "p90_kwh": round(ordered[int(0.9 * (len(ordered) - 1))], 2),
        "cycle_avg_kwh": cycle_avg,
        "projected_cycle_kwh": round(cycle_avg * 30, 1),
        "weekday_avg_kwh": weekday,
        "weekend_avg_kwh": weekend,
        "weekend_delta_pct": round((weekend - weekday) / weekday * 100, 1) if weekday else None,
        "dow_profile": by_weekday,
        "total_peak_kwh": round(peak, 2) if tou else None,
        "total_offpeak_kwh": round(offpeak, 2) if tou else None,
        "peak_pct": peak_pct,
        "offpeak_pct": round(100 - peak_pct, 1) if peak_pct is not None else None,
        "effective_rate_sen": rate,
        "est_co2_kg": round((current_usage_kwh or total_kwh) * GRID_CO2_KG_PER_KWH, 1),
        "spike_days": len(spikes),
        "spikes": [
            {"date": s["date"], "kwh": s["kwh"], "rm": s["rm"], "z_score": s["z_score"]}
            for s in spikes
        ],
        "estimated_days": sum(1 for d in days if d.estimated),
        "missing_days": sum(1 for d in days if d.missing),
    }
