# Migraine Weather Alert System

Sends push notifications and/or email when the forecast shows a dry-to-wet weather
transition (clear/cloudy → rain) within the next 3–6 hours — or overnight if it's
already evening — giving enough lead time to take medication before a migraine advances.

---

## How it works

Every time the script runs it:

1. Pulls the latest hourly forecast from **Open-Meteo** (free, no API key needed).
2. Checks whether current conditions are dry (clear, partly cloudy, overcast, or foggy).
3. Looks ahead **6 hours** (or **10 hours** after 7 PM, to cover overnight).
4. If any upcoming hour has **≥ 50% precipitation probability** (configurable), sends an alert.
5. Writes a timestamp so it won't send a duplicate alert for the same rain event (4-hour cooldown by default).

### Why Open-Meteo + HRRR?

Rain-onset timing — predicting *exactly when* it starts to rain — is the hardest
problem in short-range forecasting. Research consistently shows two models excel here:

| Model | Coverage | Resolution | Update cycle | Best for |
|-------|----------|-----------|--------------|---------|
| **HRRR** (NOAA) | US + Alaska | 3 km | Every **hour**, ingests live radar | 0–18 h precipitation onset |
| **ECMWF HRES** | Global | 9 km | Every 6 h | 1–5 day precision |
| **DWD ICON** | Europe | 1–2 km | Every 3 h | European short range |

Open-Meteo's `models=best_match` automatically picks the highest-resolution model
available for your coordinates — HRRR in the US, DWD or ECMWF in Europe, GFS/ECMWF
blend everywhere else. You get the best available accuracy with zero configuration.

---

## Setup

### Prerequisites

- **Python 3.7+** — check with `python3 --version`
- No additional packages required (uses Python's standard library only)

### Step 1 — Clone / download

```bash
cd migraine-alerts
```

### Step 2 — Create your config

```bash
cp config.example.json config.json
```

Open `config.json` in a text editor and fill in:

| Field | What to enter |
|-------|--------------|
| `location.name` | A human-readable name for notifications |
| `location.latitude / longitude` | Find yours at [latlong.net](https://www.latlong.net) |
| `notification.ntfy.topic` | A unique string — see ntfy setup below |
| `notification.email.*` | SMTP credentials if you want email too |

Remove the `_comment` and `_note` keys before running (or leave them — they are ignored).

### Step 3 — Set up ntfy (push notifications to her phone)

ntfy.sh is a free, open-source push notification service. No account is required.

1. Install the **ntfy** app on her phone:
   - [iOS App Store](https://apps.apple.com/us/app/ntfy/id1625396347)
   - [Google Play Store](https://play.google.com/store/apps/details?id=io.heckel.ntfy)
2. In the app, tap **"+" / Subscribe to topic** and enter the exact topic name from your `config.json`.
3. Enable notifications for the ntfy app in her phone settings.
4. Done — she will receive push notifications instantly when the script fires.

> **Pick a non-obvious topic name** (e.g. `marias-migraine-alerts-lk9q3f`).
> Anyone who knows the topic name can subscribe, so avoid simple words.

### Step 4 — Test the notification

```bash
python3 weather_alert.py --test
```

Her phone should buzz within a few seconds. If it doesn't, double-check the topic
name in config.json matches exactly what she subscribed to in the app.

### Step 5 — Check that detection works

```bash
python3 weather_alert.py --status
```

This prints the current conditions and the next few hours without sending an alert.
Useful to see what the script sees.

---

## Automating with cron (run every 30 minutes)

The script is stateless between runs — it just checks and exits. A cron job is the
simplest way to keep it running continuously.

```bash
crontab -e
```

Add this line (adjust the path to wherever you cloned the repo):

```cron
*/30 * * * * cd /path/to/classichiphop/migraine-alerts && python3 weather_alert.py >> weather_alert.log 2>&1
```

This runs every 30 minutes. Logs go to `weather_alert.log` in the same folder.

To run every 15 minutes instead:

```cron
*/15 * * * * cd /path/to/classichiphop/migraine-alerts && python3 weather_alert.py >> weather_alert.log 2>&1
```

---

## Email setup (optional)

If you want email alerts in addition to (or instead of) push notifications, keep the
`email` block in `config.json`.

### Gmail

1. Enable 2-Step Verification on the sending Gmail account.
2. Go to **myaccount.google.com → Security → App passwords**.
3. Create an app password for "Mail" on "Other (custom name)".
4. Use that 16-character password as `"password"` in config.json.

```json
"email": {
  "smtp_host":    "smtp.gmail.com",
  "smtp_port":    587,
  "ssl":          false,
  "username":     "you@gmail.com",
  "password":     "abcd efgh ijkl mnop",
  "from_address": "you@gmail.com",
  "to_address":   "wife@example.com"
}
```

### Other providers

| Provider | `smtp_host` | `smtp_port` | `ssl` |
|----------|-------------|-------------|-------|
| Gmail | smtp.gmail.com | 587 | false |
| Outlook / Hotmail | smtp-mail.outlook.com | 587 | false |
| iCloud Mail | smtp.mail.me.com | 587 | false |
| Yahoo Mail | smtp.mail.yahoo.com | 587 | false |
| Generic SSL | your.host.com | 465 | true |

---

## Configuration reference

```json
{
  "location": {
    "name":      "City, ST",
    "latitude":  37.7749,
    "longitude": -122.4194
  },
  "confidence_threshold": 50,
  "alert_cooldown_hours": 4,
  "notification": {
    "ntfy": {
      "topic": "your-unique-topic"
    },
    "email": { ... }
  }
}
```

| Key | Default | Description |
|-----|---------|-------------|
| `confidence_threshold` | `50` | % precipitation probability to trigger an alert. Lower = more lead time, more false positives. |
| `alert_cooldown_hours` | `4` | Hours before a second alert can be sent for the same event. |

---

## Command reference

```
python3 weather_alert.py            Run a normal check (respects cooldown)
python3 weather_alert.py --test     Send a test notification and exit
python3 weather_alert.py --status   Print current forecast, no alert
python3 weather_alert.py --force    Alert immediately if conditions are met (ignores cooldown)
```

---

## Tuning tips

- **Too many false alarms?** Raise `confidence_threshold` to 60–70%.
- **Missing events?** Lower it to 35–40% (you'll catch earlier-stage forecasts but may get more misses).
- **Want more lead time?** Increase the look-ahead in `weather_alert.py` — change `window_hours = 10 if is_evening else 6` to `window_hours = 12 if is_evening else 8`.
- **Different city than where the phone is?** That's fine — the script monitors whatever lat/lon is in config.json regardless of where the machine running it is located.
