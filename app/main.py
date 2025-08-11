from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import List, Optional, Literal, Dict, Any, Tuple

import numpy as np
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder="static", static_url_path="/static")


# ----------------------------
# Helpers and validation
# ----------------------------

def parse_timepoint_list(lst: List[Dict[str, Any]]) -> List[Tuple[datetime, float]]:
    out: List[Tuple[datetime, float]] = []
    for item in lst:
        t_raw = item.get("t")
        kwh = float(item.get("kwh", 0.0))
        if isinstance(t_raw, str):
            t = datetime.fromisoformat(t_raw)
        elif isinstance(t_raw, datetime):
            t = t_raw
        else:
            raise ValueError("Invalid timestamp")
        out.append((t, kwh))
    return out


def hhmm_to_time(s: str) -> time:
    return datetime.strptime(s, "%H:%M").time()


def build_tariff_array(timestamps: List[datetime], tariff: List[Dict[str, Any]]) -> np.ndarray:
    if not tariff:
        return np.full(len(timestamps), 26.0, dtype=float)
    bands: List[Tuple[time, time, float]] = []
    for band in tariff:
        bands.append((hhmm_to_time(band["from"]), hhmm_to_time(band["to"]), float(band["yen_per_kwh"])))
    prices: List[float] = []
    for ts in timestamps:
        tt = ts.timetz().replace(tzinfo=None)
        price = bands[-1][2]
        for start, end, p in bands:
            if start <= end:
                if start <= tt < end:
                    price = p
                    break
            else:
                if tt >= start or tt < end:
                    price = p
                    break
        prices.append(price)
    return np.asarray(prices, dtype=float)


def ensure_alignment(gen: List[Tuple[datetime, float]], dem: List[Tuple[datetime, float]]):
    g_map: Dict[datetime, float] = {}
    for t, v in gen:
        g_map[t] = g_map.get(t, 0.0) + float(v)
    d_map: Dict[datetime, float] = {}
    for t, v in dem:
        d_map[t] = d_map.get(t, 0.0) + float(v)
    all_ts = sorted(set(g_map.keys()) | set(d_map.keys()))
    pv = np.asarray([g_map.get(ts, 0.0) for ts in all_ts], dtype=float)
    load = np.asarray([d_map.get(ts, 0.0) for ts in all_ts], dtype=float)
    return all_ts, pv, load


def validate_cadence(timestamps: List[datetime], expected_step: str) -> float:
    if len(timestamps) < 2:
        raise ValueError("Need at least two points")
    delta = timestamps[1] - timestamps[0]
    for i in range(2, len(timestamps)):
        if timestamps[i] - timestamps[i - 1] != delta:
            raise ValueError("Timeseries is not evenly spaced")
    step = {"15min": timedelta(minutes=15), "30min": timedelta(minutes=30), "60min": timedelta(hours=1)}[expected_step]
    if delta != step:
        raise ValueError(f"Timescale mismatch: expected {step}, got {delta}")
    return step.total_seconds() / 3600.0


def mvp_simulate_curve(
    pv: np.ndarray,
    load: np.ndarray,
    delta_hours: float,
    capacity_kwh: float,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    transmission_factor = float(params.get("transmission_factor", 0.80))
    charge_eff = float(params.get("charge_eff", 0.90))
    discharge_eff = float(params.get("discharge_eff", 0.90))
    dod = float(params.get("dod", 0.90))
    max_charge_kw = params.get("max_charge_kw")
    max_discharge_kw = params.get("max_discharge_kw")

    usable_capacity = capacity_kwh * dod
    soc_state = 0.5 * usable_capacity

    charge_limit_kwh = None if max_charge_kw is None else float(max_charge_kw) * delta_hours
    discharge_limit_kwh = None if max_discharge_kw is None else float(max_discharge_kw) * delta_hours

    surplus = np.maximum(pv - load, 0.0)
    deficit = np.maximum(load - pv, 0.0)

    n = len(pv)
    soc_trace = np.zeros(n, dtype=float)
    charge_trace = np.zeros(n, dtype=float)
    discharge_trace = np.zeros(n, dtype=float)
    grid_buy_trace = np.zeros(n, dtype=float)

    for i in range(n):
        potential_charge_input = surplus[i] * transmission_factor
        remaining_capacity = max(usable_capacity - soc_state, 0.0)
        charge_energy = min(
            potential_charge_input,
            remaining_capacity,
            charge_limit_kwh if charge_limit_kwh is not None else potential_charge_input,
        )
        soc_increase = charge_energy * charge_eff

        available_discharge = min(
            soc_state,
            discharge_limit_kwh if discharge_limit_kwh is not None else soc_state,
        )
        discharge_energy = min(deficit[i] / max(discharge_eff, 1e-9), available_discharge)
        soc_decrease = discharge_energy

        soc_state = min(max(soc_state + soc_increase - soc_decrease, 0.0), usable_capacity)

        remaining_deficit = deficit[i] - discharge_energy * discharge_eff
        grid_buy = max(remaining_deficit, 0.0)

        soc_trace[i] = soc_state
        charge_trace[i] = soc_increase
        discharge_trace[i] = discharge_energy
        grid_buy_trace[i] = grid_buy

    self_consumption_amount = (load - deficit) + discharge_trace * discharge_eff
    total_pv = float(pv.sum())
    total_self_consumption = float(self_consumption_amount.sum())

    self_consumption_rate = (total_self_consumption / total_pv) if total_pv > 0 else 0.0
    utilization_rate = self_consumption_rate

    result: Dict[str, Any] = {
        "soc": soc_trace,
        "charge": charge_trace,
        "discharge": discharge_trace,
        "grid_buy": grid_buy_trace,
        "self_consumption_rate": float(self_consumption_rate),
        "utilization_rate": float(utilization_rate),
        "annual_grid_buy_kwh": float(grid_buy_trace.sum()),
    }

    co2_factor = params.get("co2_factor_kg_per_kwh")
    if co2_factor is not None:
        result["annual_co2_kg"] = float(grid_buy_trace.sum() * float(co2_factor))

    return result


def compute_costs(timestamps: List[datetime], grid_buy_kwh: np.ndarray, pv: np.ndarray, surplus: np.ndarray, params: Dict[str, Any]) -> float:
    price_array = build_tariff_array(timestamps, params.get("tariff", []))
    purchase_cost = float((price_array * grid_buy_kwh).sum())
    sell_allowed = bool(params.get("sell_allowed", True))
    sell_price = float(params.get("sell_price", 10.0))
    export_revenue = float((surplus * sell_price).sum()) if sell_allowed and sell_price > 0 else 0.0
    return purchase_cost - export_revenue


def pick_recommended_capacity(capacities: List[float], metric: List[float], mode: Literal["max", "min"], marginal_threshold: float = 0.002) -> float:
    best_idx = int(np.argmin(metric)) if mode == "min" else int(np.argmax(metric))
    deltas = np.diff(metric)
    if len(deltas) == 0:
        return capacities[best_idx]
    baseline = abs(metric[1] - metric[0]) if len(metric) > 1 else abs(metric[best_idx])
    for i in range(1, len(metric)):
        m = abs(metric[i] - metric[i - 1])
        if baseline > 0 and m / baseline < marginal_threshold:
            return capacities[i]
    return capacities[best_idx]


@app.post("/api/simulate")
def simulate():
    try:
        body = request.get_json(silent=True)
        if body is None:
            import json
            raw = request.get_data(as_text=True)
            s = raw.strip()
            if not s:
                return jsonify({"detail": "Empty request body"}), 400
            # tolerant JSON slice
            start = s.find('{')
            end = s.rfind('}')
            if start == -1 or end == -1 or end <= start:
                return jsonify({"detail": "Invalid JSON"}), 400
            body = json.loads(s[start:end+1])
        timescale = body["timescale"]
        generation = parse_timepoint_list(body["generation"])
        demand = parse_timepoint_list(body["demand"])
        params: Dict[str, Any] = body.get("params", {})
        capacity_scan: Dict[str, Any] = body.get("capacity_scan", {"min": 0, "max": 20000, "step": 50})

        timestamps, pv, load = ensure_alignment(generation, demand)
        if not timestamps:
            return jsonify({"detail": "Empty timeseries"}), 400

        delta_hours = validate_cadence(timestamps, timescale)

        surplus = np.maximum(pv - load, 0.0)
        deficit = np.maximum(load - pv, 0.0)

        self_consumption_before = float((load - deficit).sum())
        total_pv = float(pv.sum())
        self_rate_before = float(self_consumption_before / total_pv) if total_pv > 0 else 0.0
        utilization_before = self_rate_before
        grid_buy_before = float(deficit.sum())

        cost_before = compute_costs(timestamps, deficit, pv, surplus, params)

        cmin = float(capacity_scan.get("min", 0))
        cmax = float(capacity_scan.get("max", 20000))
        cstep = float(capacity_scan.get("step", 50))
        capacities = np.arange(cmin, cmax + 1e-9, cstep, dtype=float)

        self_rates: List[float] = []
        util_rates: List[float] = []
        annual_costs: List[float] = []
        grid_buys: List[float] = []
        results_cache: List[Dict[str, Any]] = []

        for c in capacities:
            r = mvp_simulate_curve(
                pv=pv,
                load=load,
                delta_hours=delta_hours,
                capacity_kwh=float(c),
                params=params,
            )
            results_cache.append(r)
            self_rates.append(float(r["self_consumption_rate"]))
            util_rates.append(float(r["utilization_rate"]))
            grid_buys.append(float(r["annual_grid_buy_kwh"]))
            annual_costs.append(compute_costs(timestamps, r["grid_buy"], pv, surplus, params))

        objective = params.get("objective", "utilization")
        if objective == "utilization":
            recommended = pick_recommended_capacity(list(capacities), list(util_rates), mode="max")
        elif objective == "cost":
            recommended = pick_recommended_capacity(list(capacities), list(annual_costs), mode="min")
        else:
            recommended = pick_recommended_capacity(list(capacities), list(annual_costs), mode="min")

        if recommended in capacities:
            rec_idx = int(np.where(capacities == recommended)[0][0])
        else:
            rec_idx = int(np.argmin(np.abs(capacities - recommended)))
        rec_result = results_cache[rec_idx]

        kpis_before = {
            "self_consumption_rate": self_rate_before,
            "utilization_rate": utilization_before,
            "annual_grid_buy_kwh": grid_buy_before,
            "annual_cost_yen": cost_before,
            "annual_co2_kg": None,
        }

        kpis_after = {
            "self_consumption_rate": float(rec_result["self_consumption_rate"]),
            "utilization_rate": float(rec_result["utilization_rate"]),
            "annual_grid_buy_kwh": float(rec_result["annual_grid_buy_kwh"]),
            "annual_cost_yen": float(annual_costs[rec_idx]),
            "annual_co2_kg": float(rec_result.get("annual_co2_kg")) if "annual_co2_kg" in rec_result else None,
        }

        def pick_day(months: List[int]) -> List[Dict[str, Any]]:
            if not timestamps:
                return []
            chosen_start: Optional[datetime] = None
            for ts in timestamps:
                if ts.month in months:
                    chosen_start = ts
                    break
            if chosen_start is None:
                chosen_start = timestamps[0]
            date0 = chosen_start.date()
            start = datetime(date0.year, date0.month, date0.day, tzinfo=chosen_start.tzinfo)
            end = start + timedelta(days=1)
            idxs = [i for i, ts in enumerate(timestamps) if start <= ts < end]
            if not idxs:
                return []
            pv_day = pv[idxs]
            load_day = load[idxs]
            rday = mvp_simulate_curve(
                pv=pv_day,
                load=load_day,
                delta_hours=delta_hours,
                capacity_kwh=float(capacities[rec_idx]),
                params=params,
            )
            out: List[Dict[str, Any]] = []
            for j, i in enumerate(idxs):
                out.append({
                    "t": timestamps[i].isoformat(),
                    "pv": float(pv[i]),
                    "load": float(load[i]),
                    "ch": float(rday["charge"][j]),
                    "dis": float(rday["discharge"][j]),
                    "grid_buy": float(rday["grid_buy"][j]),
                })
            return out

        samples = {
            "summer_day": pick_day([7, 8]),
            "winter_day": pick_day([1, 2]),
            "shoulder_day": pick_day([4, 5, 10, 11]),
        }

        resp = {
            "recommended_capacity_kwh": float(capacities[rec_idx]),
            "curves": {
                "capacity": list(map(float, capacities)),
                "self_consumption": list(map(float, self_rates)),
                "utilization": list(map(float, util_rates)),
                "annual_cost": list(map(float, annual_costs)),
            },
            "kpis_before": kpis_before,
            "kpis_after": kpis_after,
            "samples": samples,
        }
        return jsonify(resp)
    except Exception as e:
        return jsonify({"detail": str(e)}), 400


@app.get("/")
def root_index():
    return send_from_directory(app.static_folder, "index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)