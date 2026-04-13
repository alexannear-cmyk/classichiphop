#!/usr/bin/env python3
"""
Migraine Weather Alert System
==============================
Monitors the hourly weather forecast for dry-to-wet transitions (sunny/cloudy
→ rain) within a configurable look-ahead window and sends a push notification
and/or email so medication can be taken preemptively.

Weather data: Open-Meteo  (https://open-meteo.com)
  Free, no API key required.  Uses models=best_match which selects:
    • HRRR  (US) — 3 km resolution, updated every hour with live radar;
                   the gold standard for short-range (0–6 h) precipitation onset
    • DWD ICON  (Europe) — 1–2 km national-service model
    • ECMWF / GFS blend elsewhere

Notification channels supported:
  • ntfy.sh  — free push notifications to her phone (recommended)
  • SMTP email — works as a fallback or primary channel

Usage:
  python3 weather_alert.py            # normal check (honours cooldown)
  python3 weather_alert.py --test     # send a test notification and exit
  python3 weather_alert.py --status   # show current forecast, no alert
  python3 weather_alert.py --force    # bypass cooldown and alert if warranted
"""

from __future__ import annotations  # allows list[x] / X | Y hints on Py 3.7+

import argparse
import json
import math
import smtplib
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

CONFIG_FILE = Path(__file__).parent / "config.json"
STATE_FILE  = Path(__file__).parent / ".alert_state.json"

# ---------------------------------------------------------------------------
# WMO Weather Code data
# ---------------------------------------------------------------------------

WMO_LABEL: dict[int, str] = {
    0:  "Clear sky",               1:  "Mainly clear",
    2:  "Partly cloudy",           3:  "Overcast",
    45: "Fog",                     48: "Rime fog",
    51: "Light drizzle",           53: "Drizzle",            55: "Heavy drizzle",
    56: "Light freezing drizzle",  57: "Heavy freezing drizzle",
    61: "Light rain",              63: "Rain",               65: "Heavy rain",
    66: "Light freezing rain",     67: "Heavy freezing rain",
    71: "Light snow",              73: "Snow",               75: "Heavy snow",
    77: "Snow grains",
    80: "Rain showers",            81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Snow showers",            86: "Heavy snow showers",
    95: "Thunderstorm",            96: "Thunderstorm + hail",  99: "Thunderstorm + heavy hail",
}

# Conditions where rain is NOT currently falling
_DRY_CODES: set[int] = {0, 1, 2, 3, 45, 48}

# Conditions that count as "wet" (rain, snow, storms)
_WET_CODES: set[int] = {
    51, 53, 55, 56, 57,
    61, 63, 65, 66, 67,
    71, 73, 75, 77,
    80, 81, 82, 85, 86,
    95, 96, 99,
}


def is_dry(code: int) -> bool:
    return code in _DRY_CODES


def wmo_label(code: int) -> str:
    return WMO_LABEL.get(code, f"Unknown (code {code})")


# ---------------------------------------------------------------------------
# Config / state helpers
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if not CONFIG_FILE.exists():
        sys.exit(
            f"ERROR: Config file not found at {CONFIG_FILE}\n"
            "Copy config.example.json to config.json and fill in your details."
        )
    with open(CONFIG_FILE) as f:
        return json.load(f)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ---------------------------------------------------------------------------
# Weather API
# ---------------------------------------------------------------------------

def fetch_forecast(lat: float, lon: float) -> dict:
    """
    Request a 48-hour hourly forecast from Open-Meteo.

    Using models=best_match lets Open-Meteo pick the highest-resolution model
    available for the coordinates:
      - US continental / Alaska → HRRR  (updated hourly, radar-assimilated)
      - Europe                  → DWD ICON or ECMWF blend
      - Global fallback         → GFS + ECMWF ensemble

    HRRR is specifically designed and benchmarked for short-range precipitation
    onset timing, making it well suited to the 3-6 h window used here.
    """
    params = urllib.parse.urlencode({
        "latitude":    lat,
        "longitude":   lon,
        "hourly":      "precipitation_probability,weather_code,precipitation",
        "timezone":    "auto",       # returns local times + utc_offset_seconds
        "forecast_days": 2,
        "models":      "best_match",
    })
    url = f"https://api.open-meteo.com/v1/forecast?{params}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Weather API request failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Transition detection
# ---------------------------------------------------------------------------

def _parse_times(raw: list[str], tz: timezone) -> list[datetime]:
    """Attach the location's fixed UTC offset to the naive local-time strings
    that Open-Meteo returns when timezone=auto is set."""
    return [datetime.fromisoformat(t).replace(tzinfo=tz) for t in raw]


def _current_index(times: list[datetime], now: datetime) -> int | None:
    for i, t in enumerate(times):
        if t <= now < t + timedelta(hours=1):
            return i
    return None


def _local_now(forecast: dict) -> datetime:
    """Return the current time expressed in the forecast location's timezone."""
    utc_offset_s = forecast.get("utc_offset_seconds", 0)
    local_tz     = timezone(timedelta(seconds=utc_offset_s))
    return datetime.now(timezone.utc).astimezone(local_tz)


def _overnight_window_hours(now_local: datetime) -> int:
    """Hours from now until 7:30 AM the following morning (always >= 1)."""
    target = now_local.replace(hour=7, minute=30, second=0, microsecond=0)
    if target <= now_local:
        target += timedelta(days=1)
    return max(1, math.ceil((target - now_local).total_seconds() / 3600))


def check_transition(forecast: dict, window_hours: int, threshold: int) -> tuple[bool, dict]:
    """
    Analyse the forecast for a dry-to-wet transition within the given window.

    Returns (should_alert, details_dict).
    details_dict always contains at least 'status' for reporting purposes.
    """
    utc_offset_s = forecast.get("utc_offset_seconds", 0)
    local_tz     = timezone(timedelta(seconds=utc_offset_s))
    now_local    = datetime.now(timezone.utc).astimezone(local_tz)

    raw    = forecast["hourly"]
    times  = _parse_times(raw["time"], local_tz)
    probs  = raw["precipitation_probability"]
    codes  = raw["weather_code"]
    precip = raw["precipitation"]

    cur = _current_index(times, now_local)
    if cur is None:
        return False, {"status": "no_index"}

    current_code = codes[cur] or 0

    # If it's already raining, there is no transition to warn about
    if not is_dry(current_code):
        return False, {"status": "already_wet", "current_code": current_code}

    upcoming = []
    for offset in range(1, window_hours + 1):
        idx = cur + offset
        if idx >= len(times):
            break
        upcoming.append({
            "time":      times[idx],
            "prob":      probs[idx] if probs[idx] is not None else 0,
            "code":      codes[idx] if codes[idx] is not None else 0,
            "precip_mm": precip[idx] if precip[idx] is not None else 0.0,
        })

    # First hour that crosses the confidence threshold
    trigger = next((h for h in upcoming if h["prob"] >= threshold), None)

    details = {
        "status":       "clear" if trigger is None else "transition",
        "current_code": current_code,
        "upcoming":     upcoming,
        "trigger":      trigger,
        "hours_until":  (
            (trigger["time"] - now_local).total_seconds() / 3600
            if trigger else None
        ),
    }
    return (trigger is not None), details


# ---------------------------------------------------------------------------
# Message formatting
# ---------------------------------------------------------------------------

def build_message(details: dict, location_name: str) -> tuple[str, str]:
    trigger   = details["trigger"]
    upcoming  = details["upcoming"]
    hours     = details["hours_until"]
    conf      = trigger["prob"]
    cur_label = wmo_label(details["current_code"])
    t_str     = trigger["time"].strftime("%-I:%M %p")   # e.g. "2:00 PM"

    if details.get("is_overnight", False):
        timing = f"overnight around {t_str}"
    elif hours < 1.25:
        timing = "within the next hour"
    elif hours < 1.75:
        timing = f"in about an hour (around {t_str})"
    else:
        timing = f"in about {round(hours)} hours (around {t_str})"

    subject = f"Migraine Alert: Rain expected {timing} — {conf}% confidence"

    rows = []
    for h in upcoming:
        marker = "  ← rain incoming" if h is trigger else ""
        t      = h["time"].strftime("%-I:%M %p")
        rows.append(f"  {t:<8s}  {wmo_label(h['code']):<26s}  {h['prob']:3d}%{marker}")

    body = "\n".join([
        f"Weather transition alert for {location_name}",
        "=" * 52,
        "",
        f"  Current conditions : {cur_label}",
        f"  Rain expected      : {timing}",
        f"  Confidence         : {conf}%",
        "",
        "This is a good time to take your medication to",
        "get ahead of the incoming weather change.",
        "",
        "Hour-by-hour forecast:",
        *rows,
        "",
        "Feel better soon!",
    ])

    return subject, body


# ---------------------------------------------------------------------------
# Notification dispatch
# ---------------------------------------------------------------------------

def _send_ntfy(cfg: dict, subject: str, body: str) -> None:
    ntfy   = cfg["notification"]["ntfy"]
    topic  = ntfy["topic"]
    server = ntfy.get("server", "https://ntfy.sh")
    url    = f"{server.rstrip('/')}/{topic}"

    payload = json.dumps({
        "title":    subject,
        "message":  body,
        "priority": 4,                  # 4 = high in ntfy
        "tags":     ["warning", "pill"],
    }).encode()

    headers = {"Content-Type": "application/json"}
    if "token" in ntfy:
        headers["Authorization"] = f"Bearer {ntfy['token']}"

    req = urllib.request.Request(url, data=payload, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status not in (200, 201):
            raise RuntimeError(f"ntfy returned HTTP {resp.status}")


def _send_email(cfg: dict, subject: str, body: str) -> None:
    ecfg = cfg["notification"]["email"]
    msg  = MIMEMultipart()
    msg["From"]    = ecfg["from_address"]
    msg["To"]      = ecfg["to_address"]
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    host    = ecfg["smtp_host"]
    port    = ecfg.get("smtp_port", 587)
    use_ssl = ecfg.get("ssl", port == 465)

    if use_ssl:
        with smtplib.SMTP_SSL(host, port) as srv:
            srv.login(ecfg["username"], ecfg["password"])
            srv.send_message(msg)
    else:
        with smtplib.SMTP(host, port) as srv:
            srv.starttls()
            srv.login(ecfg["username"], ecfg["password"])
            srv.send_message(msg)


def dispatch(cfg: dict, subject: str, body: str) -> bool:
    """Send via every configured channel. Returns True if at least one succeeded."""
    notif  = cfg.get("notification", {})
    any_ok = False

    if "ntfy" in notif:
        try:
            _send_ntfy(cfg, subject, body)
            print(f"  [ntfy]  Sent to topic '{notif['ntfy']['topic']}'")
            any_ok = True
        except Exception as exc:
            print(f"  [ntfy]  FAILED: {exc}", file=sys.stderr)

    if "email" in notif:
        try:
            _send_email(cfg, subject, body)
            print(f"  [email] Sent to {notif['email']['to_address']}")
            any_ok = True
        except Exception as exc:
            print(f"  [email] FAILED: {exc}", file=sys.stderr)

    if not any_ok:
        print("WARNING: All notification channels failed.", file=sys.stderr)
    return any_ok


# ---------------------------------------------------------------------------
# Cooldown guard
# ---------------------------------------------------------------------------

def _cooldown_ok(state: dict, hours: float, key: str = "last_alert_time") -> bool:
    last = state.get(key)
    if not last:
        return True
    elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(last)
    return elapsed >= timedelta(hours=hours)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Check for rain-onset transitions that may trigger migraines."
    )
    ap.add_argument("--test",   action="store_true",
                    help="Send a test notification and exit")
    ap.add_argument("--status", action="store_true",
                    help="Print current conditions without sending an alert")
    ap.add_argument("--force",  action="store_true",
                    help="Bypass cooldown; alert immediately if conditions are met")
    args = ap.parse_args()

    cfg           = load_config()
    state         = load_state()
    lat           = cfg["location"]["latitude"]
    lon           = cfg["location"]["longitude"]
    location_name = cfg["location"].get("name", f"{lat}, {lon}")
    cooldown_h    = cfg.get("alert_cooldown_hours", 4)

    # ── Test mode ────────────────────────────────────────────────────────────
    if args.test:
        subj = "Migraine Alert System — test notification (all good!)"
        body = "\n".join([
            "This is a test from the migraine weather alert system.",
            "",
            "If you received this, push notifications are working correctly.",
            "",
            f"Location          : {location_name}",
            f"Confidence thresh : {cfg.get('confidence_threshold', 50)}%",
            f"Alert cooldown    : {cooldown_h} h",
        ])
        print("Sending test notification ...")
        dispatch(cfg, subj, body)
        return

    # ── Fetch forecast ───────────────────────────────────────────────────────
    print(f"Checking weather for {location_name} ...")
    try:
        forecast = fetch_forecast(lat, lon)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    # ── Determine check mode ─────────────────────────────────────────────────
    # 9 PM – 10 PM: bedtime scan — lower threshold, looks ahead to 7:30 AM
    # All other times: daytime scan — 6-hour window, standard threshold
    now_local = _local_now(forecast)
    if 21 <= now_local.hour < 22:
        window_hours = _overnight_window_hours(now_local)
        threshold    = cfg.get("overnight_confidence_threshold", 30)
        cooldown_key = "last_bedtime_alert_time"
        cooldown_h   = 12          # one bedtime alert per night is enough
        is_overnight = True
    else:
        window_hours = 6
        threshold    = cfg.get("confidence_threshold", 50)
        cooldown_key = "last_alert_time"
        cooldown_h   = cfg.get("alert_cooldown_hours", 4)
        is_overnight = False

    should_alert, details = check_transition(forecast, window_hours, threshold)
    details["is_overnight"] = is_overnight

    # ── Status mode ──────────────────────────────────────────────────────────
    if args.status:
        status = details.get("status", "unknown")
        if status == "already_wet":
            print(f"Currently: {wmo_label(details['current_code'])} — already wet, no transition needed.")
        elif status == "clear":
            print(f"Currently: {wmo_label(details['current_code'])} — no rain in the alert window.")
            for h in details.get("upcoming", []):
                t = h["time"].strftime("%-I:%M %p")
                print(f"  {t:<8s}  {wmo_label(h['code']):<26s}  {h['prob']:3d}%")
        elif status == "transition":
            print(f"Currently: {wmo_label(details['current_code'])} — TRANSITION DETECTED")
            for h in details.get("upcoming", []):
                t      = h["time"].strftime("%-I:%M %p")
                marker = "  <-- RAIN" if h is details["trigger"] else ""
                print(f"  {t:<8s}  {wmo_label(h['code']):<26s}  {h['prob']:3d}%{marker}")
        return

    # ── No transition found ──────────────────────────────────────────────────
    if not should_alert:
        status = details.get("status", "")
        if status == "already_wet":
            print(f"Currently {wmo_label(details['current_code'])} — already wet, no alert needed.")
        else:
            print("No rain transition detected in the alert window — all clear.")
        return

    # ── Cooldown guard ───────────────────────────────────────────────────────
    if not args.force and not _cooldown_ok(state, cooldown_h, cooldown_key):
        last_dt = datetime.fromisoformat(state[cooldown_key])
        next_ok = last_dt + timedelta(hours=cooldown_h)
        next_str = next_ok.strftime("%-I:%M %p %Z")
        print(
            f"Rain transition detected, but an alert was already sent recently.\n"
            f"Cooldown active until {next_str}. Use --force to override."
        )
        return

    # ── Send alert ───────────────────────────────────────────────────────────
    subject, body = build_message(details, location_name)
    print(f"ALERT: {subject}")
    ok = dispatch(cfg, subject, body)
    if ok:
        state[cooldown_key] = datetime.now(timezone.utc).isoformat()
        save_state(state)


if __name__ == "__main__":
    main()
