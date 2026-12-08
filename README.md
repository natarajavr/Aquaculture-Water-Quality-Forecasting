# PondPulse — Aquaculture Water Quality Forecasting & Aerator Control

PondPulse is a zero-build, real-time aquaculture telemetry dashboard for monitoring and forecasting **Dissolved Oxygen (DO)**, **pH**, and **Water Temperature (°C)** in a fish pond, with automated **paddlewheel aerator control** so DO stays safely out of the danger zone.

## Quick Start (No Build Step)

```bash
python -m http.server 5173
```

Then open **http://localhost:5173** in your browser.

---

## Features

- **Simulated Sensor Stream (30-min cadence):** Starts with **3 days (144 readings)** of realistic diurnal history (photosynthesis/respiration DO cycle, afternoon thermal peak, CO₂-driven pH curve, AR(1) weather drift, and Gaussian sensor noise).
- **6-Hour Ahead Forecasting:** Uses `SeasonalDecayForecastModel` (24-hour smoothed seasonal profile + exponentially decaying drift) with a **95% uncertainty band** that widens across the 12-step (6h) horizon.
- **Health Thresholds & Badges:**
  - **Dissolved Oxygen:** Danger `< 4.0 mg/L`, Watch `< 5.0 mg/L`, Healthy `≥ 5.0 mg/L`
  - **pH:** Safe `6.5 – 9.0` (Watch within `0.25` of limits)
  - **Temperature:** Safe `24.0 – 32.0 °C` (Watch within `1.0 °C` of limits)
- **Automated Aerator Control with Hysteresis:**
  - **Auto Mode:** Turns ON when either **current DO** or **3-hour forecast minimum DO** drops below the user-set threshold (default `5.0 mg/L`), and turns OFF only when both recover above `threshold + 0.6 mg/L` hysteresis.
  - **Manual Mode:** Direct ON/OFF override switch.
  - **Physics Feedback:** Running the 1.5 kW aerator actively raises pond DO in the simulation proportional to the saturation deficit, while tracking **Runtime (h)**, **Energy (kWh)**, and **Duty Cycle (%)**.
- **Interactive Ocean-Teal Glass Dashboard:**
  - Three KPI cards (Cyan DO, Violet pH, Amber Temperature) with live deltas and forecast summaries
  - Three responsive SVG line charts with dashed 6h forecasts, widening CI bands, threshold lines, and hover tooltips
  - Animated aerator stage (spinning impeller & rising bubbles) respecting `prefers-reduced-motion`
  - Speed controls (`Pause`, `1x`, `4x`, `12x`), `+30m` manual step, `Test DO Sag` button, and timestamped Event Log
  - Client-side **CSV Import / Export** and **Model Evaluation (MAE / RMSE)** walk-forward backtest modal

---

## Folder Structure

```text
Aquaculture Water Quality Forecasting/
├── index.html          # Complete single-file UI, simulation, forecaster, and charts
├── server.py           # Optional FastAPI backend (/api/readings, /api/forecast, CSV, alerts)
├── requirements.txt    # Optional Python dependencies for server.py
└── README.md           # Setup, architecture, and hardware sensor integration guide
```

---

## Plugging In Real Sensors (CSV, MQTT, Serial, or HTTP)

### 1. CSV Files (Built Into the UI)
Click **Import CSV** in the bottom bar of `index.html` with columns:

```csv
timestamp_iso,do_mg_l,ph,temp_c
2026-12-05T00:00:00Z,6.42,7.68,27.4
2026-12-05T00:30:00Z,6.18,7.63,27.1
```

At least 48 rows are required to build a full 24-hour seasonal profile.

### 2. Swapping the Sensor Stream in `index.html`
`index.html` isolates data ingestion behind a simple two-method contract (`getInitialHistory()` and `nextReading(prev, context)`):

```javascript
class MqttBridgeSensorSource {
  constructor(wsUrl) {
    this.latest = null;
    this.ws = new WebSocket(wsUrl); // e.g., Mosquitto WebSocket or FastAPI bridge
    this.ws.onmessage = (evt) => {
      this.latest = JSON.parse(evt.data); // { timestamp, do, ph, temp }
    };
  }
  getInitialHistory() {
    // Fetch trailing 144 readings from your database or /api/readings
  }
  nextReading(prev, { aeratorOn }) {
    return this.latest ? { ...this.latest, aeratorOn } : prev;
  }
}
```

For **USB/RS-485 Serial** probes (Atlas Scientific, YSI, or Modbus RTU), run a small Python serial reader using `pyserial` that POSTs readings every 30 minutes (or sub-sampled) to `POST /api/readings` in `server.py`.

---

## Replacing the Forecast Model (ARIMA / Prophet / LSTM)

The forecasting engine in `index.html` implements a clean interface:

```javascript
class CustomForecastModel {
  predictAll(history, horizonSteps = 12) {
    // Return { do: Point[], ph: Point[], temp: Point[] }
    // where each Point is { timestamp, mean, lower, upper }
  }
}
```

To use **ARIMA**, **Prophet**, or a **PyTorch/ONNX LSTM**:
1. Run the model inside `server.py` (or a microservice) behind `GET /api/forecast`.
2. Replace `forecaster.predictAll(history, 12)` in `index.html` with a `fetch('/api/forecast')` call returning `{ timestamp, mean, lower, upper }` arrays.

---

## Optional FastAPI Backend (Stretch Goals)

To enable persistent API endpoints, server-side CSV upload, `/api/evaluate` backtesting, and **Telegram / Email alerts**:

```bash
pip install -r requirements.txt
uvicorn server:app --reload --port 8000
```

Available endpoints:
- `GET /api/readings` — Retrieve recent pond telemetry
- `POST /api/readings` — Push a live hardware sensor reading
- `GET /api/forecast` — 6-hour seasonal + decaying drift forecast
- `GET /api/evaluate` — Walk-forward MAE & RMSE evaluation
- `POST /api/upload-csv` — Upload a telemetry CSV file
- `POST /api/alerts/test` — Trigger Telegram (`PONDPULSE_TELEGRAM_BOT_TOKEN`, `PONDPULSE_TELEGRAM_CHAT_ID`) or SMTP email (`PONDPULSE_SMTP_HOST`, `PONDPULSE_ALERT_EMAIL_TO`) alerts
