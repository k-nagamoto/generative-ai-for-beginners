# PV-Battery Simulation API (MVP)

Run server:

```
pip install -r requirements-api.txt
python app/main.py
```

Endpoint:

POST /api/simulate

Body example:

```
{
  "timescale": "60min",
  "generation": [{"t":"2025-07-01T00:00:00+09:00","kwh":1.2}],
  "demand":     [{"t":"2025-07-01T00:00:00+09:00","kwh":1.5}],
  "params": {
    "transmission_factor": 0.80,
    "charge_eff": 0.90,
    "discharge_eff": 0.90,
    "dod": 0.90,
    "tariff": [{"from":"00:00","to":"06:00","yen_per_kwh":18}],
    "sell_price": 10,
    "sell_allowed": true,
    "objective": "utilization"
  },
  "capacity_scan": { "min":0, "max":100, "step":50 }
}
```