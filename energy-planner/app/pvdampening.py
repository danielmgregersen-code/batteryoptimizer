"""Learned solar dampening per hour of day: local shading (trees) on top of the Solcast forecast.

Trees block the *direct* sun. On a clear day an hour behind a tree loses most of its output; on an
overcast day the light is diffuse and the tree hardly matters. So the correction is not a fixed
factor per hour but

    factor(hour, day) = 1 - shade[h] * clearness

    clearness = Solcast p50 / clear-sky reference for that hour   (0 = overcast .. 1 = clear)
    clear-sky reference = highest p90 at that local hour over the recent weeks and the coming days

Solcast's own forecast is the cloud forecast, so no weather integration is needed. `shade[h]` is
fitted by least squares over the last `days` days:

    forecast - actual = shade[h] * (forecast * clearness)

which weights the clear, high-output hours (where shading shows) most and lets cloudy hours count
little. It is shrunk towards 0 (no dampening) when there are few hours to learn from.

Everything is learned against the *undampened* Solcast forecast: each recorded hour stores the
dampening that was set in Solcast when it was read (`applied`), and the value is divided by it.
So the add-on can push factors into Solcast without dampening twice or oscillating.

Excluded from learning: hours with the export limit at 0 (the inverter throttles the panels, which
would look like shade) and hours near the inverter's maximum (clipping).
"""
import json
import os
from datetime import datetime, timedelta, timezone

from inputs import forecast_entries_to_hourly

UTC = timezone.utc
MIN_FORECAST_KWH = 0.05     # hours with less forecast sun carry no information
LAMBDA = 0.1                # shrinkage (kWh^2): with few clear hours shade stays near 0
MIN_HOURS = 3               # per hour of day, at least this many usable days
MIN_FACTOR = 0.05           # keeps every factor invertible (value / applied)
CLIP_SHARE = 0.95           # actual above this share of the inverter's power is clipping
HISTORY_DAYS = 180
REF_WINDOW_DAYS = 10.5     # clear-sky reference of a past hour: the highest p90 within this many days of it
CLEAR_REF_DAYS = 21
# Fast reaction when the sun moves behind (or comes out from) the trees: an hour with at least
# RECENT_CLEAR_MIN clear days (clearness >= RECENT_CLEAR_KC) in the last RECENT_CLEAR_DAYS days takes its
# shade from the latest RECENT_CLEAR_N of them alone, instead of weeks of history.
RECENT_CLEAR_DAYS = 10
RECENT_CLEAR_KC = 0.6
RECENT_CLEAR_MIN = 2
RECENT_CLEAR_N = 2


# ---------------------------------------------------------------- persistence
def load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: str, data):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def record(history: dict, hour_utc: datetime, p50: float, p10: float, p90: float,
           applied: float, export_limited: bool, now: datetime) -> dict:
    """Store Solcast's value for the hour as read now (the last read within the hour wins)."""
    history[hour_utc.astimezone(UTC).isoformat()] = {
        "p50": round(p50, 4), "p10": round(p10, 4), "p90": round(p90, 4),
        "applied": round(applied, 3), "limited": bool(export_limited),
    }
    cutoff = (now - timedelta(days=HISTORY_DAYS)).astimezone(UTC).isoformat()
    for k in [k for k in history if k < cutoff]:
        del history[k]
    return history


def parse_forecast_history(resp) -> dict:
    """Solcast's query_forecast_data response -> {utc_hour: (p50, p10, p90)} in kWh per hour.

    Accepts {"service_response": {"data": [...]}}, {"data": [...]} or a bare list; the entries are
    expected like detailedForecast (period_start, pv_estimate[10|90] in kW).
    """
    data = resp
    if isinstance(data, dict):
        data = data.get("service_response", data)
    if isinstance(data, dict):
        data = data.get("data", data)
    if isinstance(data, dict):        # some versions nest one level more (e.g. per site)
        data = next((v for v in data.values() if isinstance(v, list)), [])
    if not isinstance(data, list):
        return {}
    return forecast_entries_to_hourly(data, default_minutes=30)


def backfill(history: dict, hourly: dict, now: datetime, limited_hours: set = frozenset()) -> int:
    """Add Solcast's past (undampened) forecast for hours not recorded by the add-on itself.

    Own recordings win; only finished hours within HISTORY_DAYS are added, with applied = 1.0
    (undampened). `limited_hours`: UTC hours known (from the decision log) to have had the export
    limit at 0. Returns the number of hours added.
    """
    current = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    cutoff = current - timedelta(days=HISTORY_DAYS)
    added = 0
    for t, (p50, p10, p90) in hourly.items():
        t = t.astimezone(UTC)
        key = t.isoformat()
        if t >= current or t < cutoff or key in history:
            continue
        history[key] = {"p50": round(p50, 4), "p10": round(p10, 4), "p90": round(p90, 4),
                        "applied": 1.0, "limited": t in limited_hours}
        added += 1
    return added


# ---------------------------------------------------------------- model
def _undamped(e: dict, key: str) -> float:
    return float(e.get(key, 0.0)) / max(float(e.get("applied", 1.0)), MIN_FACTOR)


def clear_reference(history: dict, forecast_p90: dict, applied: list, tz, now: datetime) -> list:
    """Per local hour: the highest undampened p90 over the last weeks. The coming days' forecast is
    only used for hours without history: learning and applying must measure clearness against the
    same reference, or one unusually clear forecast would rescale the whole history."""
    ref = [0.0] * 24
    cutoff = now - timedelta(days=CLEAR_REF_DAYS)
    for k, e in history.items():
        t = datetime.fromisoformat(k)
        if t >= cutoff:
            h = t.astimezone(tz).hour
            ref[h] = max(ref[h], _undamped(e, "p90"))
    fallback = [0.0] * 24
    for t, v in forecast_p90.items():
        h = t.astimezone(tz).hour
        fallback[h] = max(fallback[h], v / max(applied[h], MIN_FACTOR))
    return [r if r > 0 else f for r, f in zip(ref, fallback)]


def clearness(p50_undamped: float, ref: float) -> float:
    if ref <= MIN_FORECAST_KWH:
        return 0.0
    return min(max(p50_undamped / ref, 0.0), 1.0)


def _reference_index(history: dict, tz) -> list:
    """Per local hour: [(utc time, undampened p90)], for the clear-sky reference around a date."""
    idx = [[] for _ in range(24)]
    for k, e in history.items():
        t = datetime.fromisoformat(k)
        idx[t.astimezone(tz).hour].append((t, _undamped(e, "p90")))
    return idx


def reference_at(idx: list, h: int, t: datetime, fallback: float) -> float:
    """The clear-sky reference for hour h around the date of t (the sun's path changes over the
    season, so an old hour is measured against the clear sky of its own weeks)."""
    win = timedelta(days=REF_WINDOW_DAYS)
    vals = [v for (u, v) in idx[h] if abs(u - t) <= win]
    return max(vals) if vals else fallback


def fit(history: dict, actual_w: dict, ref: list, tz, now: datetime, days: int, inverter_kw: float,
        half_life_days: float = None, recent_clear: bool = True) -> dict:
    """-> {"shade": [24], "hours": [24] usable hours, "weight": [24] effective (weighted) hours,
    "forecast": [24] mean undampened kWh, "actual": [24] mean kWh, "corrected": [24] mean kWh
    after correction}.

    half_life_days: an hour `age` days old counts 0.5^(age / half_life) in the fit, so recent weeks
    (the sun's path, growing trees) count most while older clear days still help. None = equal.
    recent_clear: an hour with RECENT_CLEAR_MIN clear days in the last RECENT_CLEAR_DAYS takes its shade
    from its latest RECENT_CLEAR_N clear days only ("source" per hour: "recent" or "history"), so the sun
    moving behind or out from the trees shows after one or two clear days."""
    sxy, sxx, n, wsum = [0.0] * 24, [0.0] * 24, [0] * 24, [0.0] * 24
    sum_f, sum_a = [0.0] * 24, [0.0] * 24
    samples = []
    idx = _reference_index(history, tz)
    cutoff = now - timedelta(days=days)
    for k, e in history.items():
        t = datetime.fromisoformat(k)
        if t < cutoff or t >= now - timedelta(hours=1) or e.get("limited"):
            continue
        a_w = actual_w.get(t)
        if a_w is None:
            continue
        a = max(0.0, a_w) / 1000.0
        f = _undamped(e, "p50")
        if f < MIN_FORECAST_KWH or a >= CLIP_SHARE * inverter_kw:
            continue
        h = t.astimezone(tz).hour
        kc = clearness(f, reference_at(idx, h, t, ref[h]))
        x = f * kc
        w = 0.5 ** (((now - t).total_seconds() / 86400.0) / half_life_days) if half_life_days else 1.0
        sxy[h] += w * x * (f - a)
        sxx[h] += w * x * x
        n[h] += 1
        wsum[h] += w
        sum_f[h] += f
        sum_a[h] += a
        samples.append((h, f, kc, a, t))
    shade, source, clear_days = [], [], []
    recent_cut = now - timedelta(days=RECENT_CLEAR_DAYS)
    for h in range(24):
        s = sxy[h] / (sxx[h] + LAMBDA) if n[h] >= MIN_HOURS else 0.0
        src = "history" if n[h] >= MIN_HOURS else None
        clear = sorted(((t, f, kc, a) for hh, f, kc, a, t in samples
                        if hh == h and kc >= RECENT_CLEAR_KC and t >= recent_cut), key=lambda x: x[0])
        clear_days.append(len(clear))
        if recent_clear and len(clear) >= RECENT_CLEAR_MIN:
            last = clear[-RECENT_CLEAR_N:]
            num = sum(f * kc * (f - a) for _, f, kc, a in last)
            den = sum((f * kc) ** 2 for _, f, kc, a in last)
            s, src = num / (den + 0.01), "recent"
        shade.append(round(min(max(s, 0.0), 1.0 - MIN_FACTOR), 3))
        source.append(src)
    corr = [0.0] * 24
    for h, f, kc, a, _ in samples:
        corr[h] += f * (1.0 - shade[h] * kc)
    return {
        "shade": shade,
        "hours": n,
        "weight": [round(v, 1) for v in wsum],
        "forecast": [round(sum_f[h] / n[h], 3) if n[h] else None for h in range(24)],
        "actual": [round(sum_a[h] / n[h], 3) if n[h] else None for h in range(24)],
        "corrected": [round(corr[h] / n[h], 3) if n[h] else None for h in range(24)],
        "source": source, "recent_clear_days": clear_days,
    }


def parse_manual(text: str) -> dict:
    """'14:0.3, 15:0,2' -> {14: 0.3, 15: 0.2}: the clear-sky factor for those hours, fixed.
    Decimal point or comma both work; pairs are separated by comma, semicolon or space."""
    import re
    out = {}
    for h, v in re.findall(r"(\d{1,2})\s*:\s*(\d+(?:[.,]\d+(?!\d)(?!\s*:))?)", text or ""):
        hour, val = int(h), float(v.replace(",", "."))
        if 0 <= hour <= 23:
            out[hour] = min(max(val, MIN_FACTOR), 1.0)
    return out


def effective_shade(model_shade: list, manual: dict, mode: str) -> list:
    """Shade per hour after the mode and the manual hours (manual factor f means shade 1 - f)."""
    if mode == "off":
        return [0.0] * 24
    base = model_shade if mode == "auto" else [0.0] * 24
    return [round(1.0 - manual[h], 3) if h in manual else base[h] for h in range(24)]


def factor(shade_h: float, kc: float) -> float:
    return max(MIN_FACTOR, 1.0 - shade_h * kc)


def correct(p50: dict, p10: dict, p90: dict, applied: list, shade: list, ref: list, tz) -> tuple:
    """Undampen Solcast's values and apply the learned correction. -> (p50, p10, p90, factors{hour: f})."""
    o50, o10, o90, fac = {}, {}, {}, {}
    for t, v in p50.items():
        h = t.astimezone(tz).hour
        a = max(applied[h], MIN_FACTOR)
        u50 = v / a
        f = factor(shade[h], clearness(u50, ref[h]))
        fac[t] = round(f, 3)
        o50[t] = u50 * f
        o10[t] = p10.get(t, v) / a * f
        o90[t] = p90.get(t, v) / a * f
    return o50, o10, o90, fac


def static_factors(shade: list, p50_today: dict, applied: list, ref: list, tz) -> list:
    """24 factors for Solcast (it only takes a fixed factor per hour): today's clearness per hour,
    or the clear-sky factor where there is no forecast for the hour today."""
    out = [round(1.0 - s, 2) for s in shade]
    for t, v in p50_today.items():
        h = t.astimezone(tz).hour
        u = v / max(applied[h], MIN_FACTOR)
        if u >= MIN_FORECAST_KWH:
            out[h] = round(factor(shade[h], clearness(u, ref[h])), 2)
    return [min(max(f, MIN_FACTOR), 1.0) for f in out]


def parse_get_dampening(resp) -> list:
    """Solcast's get_dampening response -> 24 hourly factors, or None if not hourly / unknown."""
    if not isinstance(resp, dict):
        return None
    data = resp.get("service_response", resp)
    data = data.get("data", data) if isinstance(data, dict) else data
    items = data if isinstance(data, list) else [data]
    for it in items:
        if not isinstance(it, dict):
            continue
        raw = it.get("damp_factor")
        if raw is None:
            continue
        vals = raw if isinstance(raw, list) else str(raw).split(",")
        try:
            vals = [float(v) for v in vals]
        except ValueError:
            return None
        if len(vals) == 24:
            return vals
        if len(vals) == 48:   # half-hourly: average each hour's two halves
            return [round((vals[2 * i] + vals[2 * i + 1]) / 2, 3) for i in range(24)]
    return None


def solcast_auto_dampening(attrs_list: list) -> bool:
    """Solcast's own automated dampening adds a dampening_factor to every detailedForecast entry."""
    for attrs in attrs_list:
        for e in (attrs or {}).get("detailedForecast") or []:
            if "dampening_factor" in e:
                return True
    return False


def mean_daylight(factors: list, ref: list) -> float:
    vals = [f for f, r in zip(factors, ref) if r > MIN_FORECAST_KWH]
    return round(sum(vals) / len(vals), 3) if vals else 1.0


def push_due(desired: list, applied: list, last_push: str, now: datetime, tz) -> bool:
    """Push once per local day (after midnight), or sooner if a factor moved a lot (>= 3 h apart)."""
    if last_push is None:
        return True
    last = datetime.fromisoformat(last_push)
    if last.astimezone(tz).date() != now.astimezone(tz).date():
        return True
    big = max(abs(d - a) for d, a in zip(desired, applied)) > 0.1
    return big and now - last >= timedelta(hours=3)


def csv(factors: list) -> str:
    return ",".join(f"{f:.2f}" for f in factors)

