from collections import deque
from datetime import datetime
from pathlib import Path
import random
import time

import firebase_admin
import pandas as pd
import streamlit as st
from firebase_admin import credentials, db


MAX_HISTORY = 120
FIREBASE_URL = "https://eltheft-default-rtdb.firebaseio.com/"


st.set_page_config(
    page_title="Electricity Theft Detection",
    page_icon="\u26a1",
    layout="wide",
)


def init_state() -> None:
    if "history" not in st.session_state:
        st.session_state.history = deque(maxlen=MAX_HISTORY)
    if "alerts" not in st.session_state:
        st.session_state.alerts = deque(maxlen=50)
    if "monitoring" not in st.session_state:
        st.session_state.monitoring = True
    if "last_alert_signature" not in st.session_state:
        st.session_state.last_alert_signature = None


def init_firebase():
    try:
        if not firebase_admin._apps:
            if "firebase" in st.secrets:
                cred = credentials.Certificate(dict(st.secrets["firebase"]))
            else:
                cred = credentials.Certificate(str(Path("firebase_key.json")))
            firebase_admin.initialize_app(cred, {"databaseURL": FIREBASE_URL})
        return db.reference("/"), None
    except Exception as exc:
        return None, str(exc)


def demo_reading(seed: int) -> dict:
    voltage = round(random.uniform(178, 258), 2)
    current = round(random.uniform(3.5, 15.8), 2)
    power = round(voltage * current * random.uniform(0.75, 0.98), 2)
    return {
        "timestamp": datetime.now(),
        "voltage": voltage,
        "current": current,
        "power": power,
        "source": f"demo-{seed}",
    }


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_timestamp(timestamp) -> datetime:
    if timestamp in (None, "", 0, "0"):
        return datetime.now()

    try:
        return pd.to_datetime(timestamp, unit="ms").to_pydatetime()
    except Exception:
        pass

    try:
        return pd.to_datetime(timestamp).to_pydatetime()
    except Exception:
        return datetime.now()


def _build_reading(data: dict, source: str) -> dict:
    voltage = _safe_float(data.get("voltage", 0))
    current = _safe_float(data.get("current", 0))
    power = _safe_float(data.get("power", voltage * current))

    return {
        "timestamp": _parse_timestamp(data.get("timestamp")),
        "voltage": round(voltage, 2),
        "current": round(current, 2),
        "power": round(power, 2),
        "source": source,
    }


def _has_signal(reading: dict) -> bool:
    return any(reading[key] > 0 for key in ("voltage", "current", "power"))


def _latest_history_reading(history: dict) -> dict | None:
    if not isinstance(history, dict) or not history:
        return None

    items = [item for item in history.values() if isinstance(item, dict)]
    if not items:
        return None

    latest_item = max(items, key=lambda item: _safe_float(item.get("timestamp", 0)))
    return _build_reading(latest_item, "firebase:history")


def fetch_reading(ref, use_demo_mode: bool) -> tuple[dict | None, str | None]:
    if use_demo_mode or ref is None:
        return demo_reading(len(st.session_state.history) + 1), None

    try:
        data = ref.get()
        if not isinstance(data, dict) or not data:
            return None, "No data available in Firebase Realtime Database."

        latest_data = data.get("latest")
        if isinstance(latest_data, dict):
            latest_reading = _build_reading(latest_data, "firebase:latest")
            if _has_signal(latest_reading):
                return latest_reading, None

        history_reading = _latest_history_reading(data.get("history"))
        if history_reading is not None:
            return history_reading, None

        if isinstance(latest_data, dict):
            return _build_reading(latest_data, "firebase:latest"), None

        return None, "Expected Firebase data under `latest` or `history`, but neither contained a usable reading."
    except Exception as exc:
        return None, str(exc)


def evaluate_alerts(
    reading: dict,
    current_threshold: float,
    low_voltage_threshold: float,
    high_voltage_threshold: float,
) -> tuple[str, str, float]:
    messages: list[str] = []
    severity = "Normal"
    anomaly_score = 0.0

    if reading["current"] > current_threshold:
        severity = "Critical"
        messages.append("Possible power theft detected from abnormal current draw.")
        anomaly_score += min(60, (reading["current"] - current_threshold) * 8)

    if reading["voltage"] < low_voltage_threshold:
        severity = "Warning" if severity == "Normal" else severity
        messages.append("Low-voltage condition detected.")
        anomaly_score += min(20, (low_voltage_threshold - reading["voltage"]) * 0.5)

    if reading["voltage"] > high_voltage_threshold:
        severity = "Warning" if severity == "Normal" else severity
        messages.append("High-voltage condition detected.")
        anomaly_score += min(20, (reading["voltage"] - high_voltage_threshold) * 0.5)

    if not messages:
        messages.append("System operating within expected limits.")

    history = list(st.session_state.history)
    if len(history) >= 5:
        avg_power = sum(item["power"] for item in history[-5:]) / 5
        if avg_power > 0:
            drift_pct = ((reading["power"] - avg_power) / avg_power) * 100
            if abs(drift_pct) > 25:
                severity = "Warning" if severity == "Normal" else severity
                messages.append(f"Power drift anomaly detected ({drift_pct:+.1f}% vs recent average).")
                anomaly_score += min(20, abs(drift_pct) / 5)

    status_message = " ".join(messages)
    anomaly_score = min(100.0, round(anomaly_score, 1))
    return severity, status_message, anomaly_score


def push_alert_if_needed(severity: str, reading: dict, status_message: str) -> None:
    if severity == "Normal":
        st.session_state.last_alert_signature = None
        return

    signature = (severity, round(reading["voltage"], 1), round(reading["current"], 1))
    if st.session_state.last_alert_signature == signature:
        return

    st.session_state.last_alert_signature = signature
    st.session_state.alerts.appendleft(
        {
            "time": reading["timestamp"].strftime("%Y-%m-%d %H:%M:%S"),
            "severity": severity,
            "status": status_message,
            "voltage": reading["voltage"],
            "current": reading["current"],
            "power": reading["power"],
            "source": reading["source"],
        }
    )
    toast_icon = "\U0001f6a8" if severity == "Critical" else "\u26a0\ufe0f"
    st.toast(status_message, icon=toast_icon)


def history_frame() -> pd.DataFrame:
    if not st.session_state.history:
        return pd.DataFrame(columns=["timestamp", "voltage", "current", "power", "source"])
    frame = pd.DataFrame(list(st.session_state.history))
    frame["timestamp"] = pd.to_datetime(frame["timestamp"])
    return frame


def render_status_banner(severity: str, status_message: str, anomaly_score: float) -> None:
    if severity == "Critical":
        st.error(f"Critical alert: {status_message}")
    elif severity == "Warning":
        st.warning(f"Warning: {status_message}")
    else:
        st.success(status_message)

    st.progress(min(int(anomaly_score), 100), text=f"Anomaly score: {anomaly_score}/100")


def main() -> None:
    init_state()
    firebase_ref, firebase_error = init_firebase()

    st.title("Electricity Theft Detection System")
    st.caption("Real-time monitoring dashboard with analytics, anomaly tracking, and alert history.")

    with st.sidebar:
        st.header("Settings")
        use_demo_mode = st.toggle("Demo mode", value=False)
        current_threshold = st.slider("Theft current threshold (A)", 0.0, 30.0, 10.0, 0.5)
        low_voltage_threshold = st.slider("Low voltage alert (V)", 120, 230, 180)
        high_voltage_threshold = st.slider("High voltage alert (V)", 220, 320, 260)
        refresh_rate = st.slider("Refresh rate (seconds)", 1, 10, 3)

        controls = st.columns(2)
        if controls[0].button("Start", use_container_width=True):
            st.session_state.monitoring = True
        if controls[1].button("Pause", use_container_width=True):
            st.session_state.monitoring = False
        manual_refresh = st.button("Refresh now", use_container_width=True)
        clear_history = st.button("Clear analytics history", use_container_width=True)

        if clear_history:
            st.session_state.history.clear()
            st.session_state.alerts.clear()
            st.session_state.last_alert_signature = None

        st.markdown("---")
        st.write(f"Monitoring: {'Running' if st.session_state.monitoring else 'Paused'}")
        st.write(f"Data source: {'Demo simulator' if use_demo_mode else 'Firebase RTDB'}")

    if firebase_error and not use_demo_mode:
        st.info("Firebase is unavailable right now. Switch on Demo mode to preview the full dashboard.")
        st.caption(firebase_error)

    should_poll = st.session_state.monitoring or manual_refresh
    fetch_error = None

    if should_poll:
        latest_reading, fetch_error = fetch_reading(firebase_ref, use_demo_mode)
        if latest_reading:
            st.session_state.history.append(latest_reading)

    data = history_frame()

    if fetch_error:
        st.error(f"Data fetch error: {fetch_error}")

    if data.empty:
        st.warning("No telemetry has been collected yet. Start monitoring or enable Demo mode.")
        return

    latest = data.iloc[-1]
    severity, status_message, anomaly_score = evaluate_alerts(
        latest.to_dict(),
        current_threshold,
        low_voltage_threshold,
        high_voltage_threshold,
    )
    push_alert_if_needed(severity, latest.to_dict(), status_message)

    prev = data.iloc[-2] if len(data) > 1 else latest
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Voltage (V)", f"{latest['voltage']:.2f}", f"{latest['voltage'] - prev['voltage']:+.2f}")
    col2.metric("Current (A)", f"{latest['current']:.2f}", f"{latest['current'] - prev['current']:+.2f}")
    col3.metric("Power (W)", f"{latest['power']:.2f}", f"{latest['power'] - prev['power']:+.2f}")
    col4.metric("Alerts logged", len(st.session_state.alerts), severity)

    render_status_banner(severity, status_message, anomaly_score)

    summary = st.columns(4)
    summary[0].metric("Avg Voltage", f"{data['voltage'].mean():.2f} V")
    summary[1].metric("Peak Current", f"{data['current'].max():.2f} A")
    summary[2].metric("Energy Trend", f"{(data['power'].sum() / 1000):.2f} kWh*")
    summary[3].metric("Stability Index", f"{max(0.0, 100 - data['voltage'].std(ddof=0)):.1f}")
    st.caption("*Energy trend is an estimate from sampled power readings, not a calibrated billing value.")

    chart_data = data.set_index("timestamp")[["voltage", "current", "power"]]
    st.line_chart(chart_data, height=320)

    left, right = st.columns([1.3, 1])
    with left:
        st.subheader("Recent Telemetry")
        recent = data.tail(15).copy()
        recent["timestamp"] = recent["timestamp"].dt.strftime("%H:%M:%S")
        st.dataframe(
            recent[["timestamp", "voltage", "current", "power", "source"]],
            use_container_width=True,
            hide_index=True,
        )

    with right:
        st.subheader("Alert Center")
        if st.session_state.alerts:
            st.dataframe(pd.DataFrame(list(st.session_state.alerts)), use_container_width=True, hide_index=True)
        else:
            st.write("No alerts have been logged.")

    if st.session_state.monitoring and not manual_refresh:
        time.sleep(refresh_rate)
        st.rerun()


if __name__ == "__main__":
    main()
