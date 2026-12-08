"""
Optional FastAPI backend for PondPulse (stretch goals):
- GET  /api/readings  : Returns pond sensor readings (3-day starting history + live stream)
- POST /api/readings  : Ingests a real sensor reading (MQTT bridge / serial / webhook)
- GET  /api/forecast  : Returns 6-hour seasonal + decaying drift forecast with 95% CI bands
- GET  /api/evaluate  : Computes rolling walk-forward MAE and RMSE across trailing 24h
- POST /api/upload-csv: Replaces reading buffer from an uploaded CSV file
- POST /api/alerts/test: Sends Telegram or SMTP email alert when configured via env vars

Run (optional):
  pip install -r requirements.txt
  uvicorn server:app --reload --port 8000
"""

from __future__ import annotations

import csv
import io
import math
import os
import random
import smtplib
import urllib.request
import json
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Dict, List, Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

STEP_MINUTES = 30
SLOTS_PER_DAY = 48
HISTORY_POINTS = 3 * SLOTS_PER_DAY  # 144 readings

app = FastAPI(title="PondPulse API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class SensorReading(BaseModel):
    timestamp: int  # epoch ms
    do: float
    ph: float
    temp: float
    aeratorOn: bool = False


class AlertRequest(BaseModel):
    message: str
    severity: str = "watch"


def _diurnal_targets(ts_ms: int) -> tuple[float, float, float]:
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    hour = dt.hour + dt.minute / 60.0
    temp_base = 27.9 + 1.9 * math.sin(((hour - 9.0) / 24.0) * 2 * math.pi)
    do_base = 5.95 + 1.85 * math.sin(((hour - 9.5) / 24.0) * 2 * math.pi)
    ph_base = 7.65 + 0.42 * math.sin(((hour - 9.5) / 24.0) * 2 * math.pi)
    return do_base, ph_base, temp_base


def _generate_initial_history() -> List[SensorReading]:
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    minute = 0 if now.minute < 30 else 30
    end_dt = now.replace(minute=minute)
    start_dt = end_dt - timedelta(minutes=STEP_MINUTES * (HISTORY_POINTS - 1))

    readings: List[SensorReading] = []
    do_drift = ph_drift = temp_drift = 0.0
    prev_do = 6.2

    for i in range(HISTORY_POINTS):
        ts_ms = int((start_dt + timedelta(minutes=STEP_MINUTES * i)).timestamp() * 1000)
        do_base, ph_base, temp_base = _diurnal_targets(ts_ms)
        temp_drift = 0.92 * temp_drift + random.gauss(0, 0.11)
        ph_drift = 0.88 * ph_drift + random.gauss(0, 0.035)
        do_drift = 0.86 * do_drift + random.gauss(0, 0.14)

        temp = max(20.0, min(36.0, temp_base + temp_drift + random.gauss(0, 0.07)))
        ph = max(5.8, min(9.6, ph_base + ph_drift + random.gauss(0, 0.025)))
        raw_do = do_base + do_drift + random.gauss(0, 0.09)
        sim_aerator = prev_do < 4.9
        sat_do = 14.6 - 0.38 * temp + 0.004 * temp * temp
        boost = 0.55 * max(0.0, (sat_do - prev_do) / 4.0) if sim_aerator else 0.0
        do_val = max(2.2, min(12.0, 0.45 * prev_do + 0.55 * raw_do + boost))
        prev_do = do_val

        readings.append(
            SensorReading(
                timestamp=ts_ms,
                do=round(do_val, 2),
                ph=round(ph, 2),
                temp=round(temp, 2),
                aeratorOn=sim_aerator,
            )
        )
    return readings


READINGS_STORE: List[SensorReading] = _generate_initial_history()


def _slot_of(ts_ms: int) -> int:
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    return dt.hour * 2 + (1 if dt.minute >= 30 else 0)


def _predict_metric(history: List[SensorReading], metric: str, horizon_steps: int = 12, decay_steps: float = 6.0):
    sums = [0.0] * SLOTS_PER_DAY
    counts = [0] * SLOTS_PER_DAY
    for r in history:
        s = _slot_of(r.timestamp)
        sums[s] += getattr(r, metric)
        counts[s] += 1

    global_mean = sum(getattr(r, metric) for r in history) / max(1, len(history))
    raw = [sums[i] / counts[i] if counts[i] > 0 else global_mean for i in range(SLOTS_PER_DAY)]
    seasonal = [
        0.25 * raw[(i - 1) % SLOTS_PER_DAY] + 0.5 * raw[i] + 0.25 * raw[(i + 1) % SLOTS_PER_DAY]
        for i in range(SLOTS_PER_DAY)
    ]

    sq_err = sum((getattr(r, metric) - seasonal[_slot_of(r.timestamp)]) ** 2 for r in history)
    sigma_res = max(0.06, math.sqrt(sq_err / max(1, len(history))))

    latest = history[-1]
    prev = history[-2] if len(history) > 1 else latest
    r0 = getattr(latest, metric) - seasonal[_slot_of(latest.timestamp)]
    r1 = getattr(prev, metric) - seasonal[_slot_of(prev.timestamp)]
    d0 = 0.72 * r0 + 0.28 * r1

    step_ms = STEP_MINUTES * 60 * 1000
    out = []
    for h in range(1, horizon_steps + 1):
        ts = latest.timestamp + h * step_ms
        mean = seasonal[_slot_of(ts)] + d0 * math.exp(-h / decay_steps)
        half_w = 1.96 * sigma_res * math.sqrt(0.28 + 0.14 * h)
        out.append(
            {
                "timestamp": ts,
                "mean": round(mean, 2),
                "lower": round(mean - half_w, 2),
                "upper": round(mean + half_w, 2),
            }
        )
    return out


@app.get("/")
def serve_dashboard():
    if os.path.exists("index.html"):
        return FileResponse("index.html")
    return {"status": "ok", "message": "PondPulse API running"}


@app.get("/api/readings")
def get_readings(limit: int = 144):
    return {"readings": READINGS_STORE[-limit:]}


@app.post("/api/readings")
def post_reading(reading: SensorReading):
    READINGS_STORE.append(reading)
    if len(READINGS_STORE) > 500:
        del READINGS_STORE[:-500]
    return {"status": "accepted", "count": len(READINGS_STORE)}


@app.get("/api/forecast")
def get_forecast(horizon_steps: int = 12):
    if len(READINGS_STORE) < 12:
        raise HTTPException(status_code=400, detail="Insufficient history for forecast")
    return {
        "model": "SeasonalDecayForecastModel",
        "horizon_steps": horizon_steps,
        "do": _predict_metric(READINGS_STORE, "do", horizon_steps),
        "ph": _predict_metric(READINGS_STORE, "ph", horizon_steps),
        "temp": _predict_metric(READINGS_STORE, "temp", horizon_steps),
    }


@app.get("/api/evaluate")
def evaluate_model():
    horizon = 12
    if len(READINGS_STORE) < SLOTS_PER_DAY + horizon + 4:
        raise HTTPException(status_code=400, detail="Need at least 64 readings to backtest")
    results: Dict[str, Dict[str, float]] = {}
    start_idx = max(SLOTS_PER_DAY, len(READINGS_STORE) - 48 - horizon)
    for m in ("do", "ph", "temp"):
        sum_abs = sum_sq = base_abs = 0.0
        n = 0
        for i in range(start_idx, len(READINGS_STORE) - horizon):
            train = READINGS_STORE[: i + 1]
            preds = _predict_metric(train, m, horizon)
            persist = getattr(train[-1], m)
            for h in range(horizon):
                actual = getattr(READINGS_STORE[i + 1 + h], m)
                err = actual - preds[h]["mean"]
                sum_abs += abs(err)
                sum_sq += err * err
                base_abs += abs(actual - persist)
                n += 1
        mae = sum_abs / max(1, n)
        rmse = math.sqrt(sum_sq / max(1, n))
        base_mae = base_abs / max(1, n)
        results[m] = {"mae": round(mae, 4), "rmse": round(rmse, 4), "persistence_mae": round(base_mae, 4)}
    return {"evaluation": results}


@app.post("/api/upload-csv")
async def upload_csv(file: UploadFile = File(...)):
    content = (await file.read()).decode("utf-8", errors="ignore")
    reader = csv.reader(io.StringIO(content))
    parsed: List[SensorReading] = []
    for row in reader:
        if len(row) < 4:
            continue
        try:
            raw_ts = row[0].strip()
            ts = int(float(raw_ts)) if raw_ts.isdigit() else int(datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp() * 1000)
            parsed.append(SensorReading(timestamp=ts, do=float(row[1]), ph=float(row[2]), temp=float(row[3])))
        except ValueError:
            continue
    if len(parsed) < 24:
        raise HTTPException(status_code=400, detail=f"Need >= 24 valid CSV rows, got {len(parsed)}")
    READINGS_STORE[:] = parsed
    return {"status": "loaded", "rows": len(parsed)}


@app.post("/api/alerts/test")
def send_alert(req: AlertRequest):
    dispatched: List[str] = []

    tg_token = os.getenv("PONDPULSE_TELEGRAM_BOT_TOKEN")
    tg_chat = os.getenv("PONDPULSE_TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
        payload = json.dumps({"chat_id": tg_chat, "text": f"[PondPulse {req.severity.upper()}] {req.message}"}).encode()
        request = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as resp:
            if resp.status == 200:
                dispatched.append("telegram")

    smtp_host = os.getenv("PONDPULSE_SMTP_HOST")
    smtp_to = os.getenv("PONDPULSE_ALERT_EMAIL_TO")
    smtp_from = os.getenv("PONDPULSE_ALERT_EMAIL_FROM", "pondpulse@localhost")
    if smtp_host and smtp_to:
        msg = EmailMessage()
        msg["Subject"] = f"PondPulse Alert ({req.severity.upper()})"
        msg["From"] = smtp_from
        msg["To"] = smtp_to
        msg.set_content(req.message)
        with smtplib.SMTP(smtp_host, int(os.getenv("PONDPULSE_SMTP_PORT", "25")), timeout=10) as server:
            server.send_message(msg)
        dispatched.append("email")

    return {"status": "ok", "dispatched": dispatched or ["dry-run (set env vars to enable Telegram/SMTP)"]}
