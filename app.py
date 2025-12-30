import os
import re
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, flash

from agent_runner import run_agent_once

load_dotenv()  # load .env so OPENAI_API_KEY, APP_TIMEZONE, etc. are available

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "change-this")

# ---------- Timezone helper with safe fallback ----------
def get_local_tz():
    """
    Returns a tzinfo for APP_TIMEZONE. If ZoneInfo database is missing on Windows,
    uses a safe fixed-offset fallback for Asia/Kolkata (UTC+05:30).
    """
    tzname = os.getenv("APP_TIMEZONE", "Asia/Kolkata")
    try:
        return ZoneInfo(tzname)
    except Exception:
        # Safe non-DST fallback for India
        if tzname.lower() in ("asia/kolkata", "asia/calcutta", "ist"):
            return timezone(timedelta(hours=5, minutes=30))
        # For other zones, instruct to install tzdata
        raise ValueError(
            f"No time zone found with key {tzname}. "
            "Install tzdata with: pip install tzdata"
        )

# ---------- Helpers: interpret natural language -> UTC ISO window ----------
def _to_int(x, default=0):
    try:
        return int(x)
    except Exception:
        return default

def interpret_time_window(details: str) -> tuple[str, str]:
    """
    Turns phrases like 'sunday 07sep after 2pm' into a UTC ISO window
    [start_iso_utc, end_iso_utc], using APP_TIMEZONE and WORKDAY_*.
    Supports day+month (with or without space) and 'after HH[:MM][am|pm]'.
    """
    tz = get_local_tz()
    now_local = datetime.now(tz)
    text = details.lower().strip()

    # Month map (3-letter keys)
    months = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    }

    # Try to find explicit date like "07 sep" or "07sep"
    m_date = re.search(r"\b(\d{1,2})\s*([a-z]{3,})\b", text)
    if m_date:
        day = _to_int(m_date.group(1))
        mon3 = m_date.group(2)[:3]
        if mon3 not in months:
            raise ValueError(f"Unknown month: {m_date.group(2)}")
        month = months[mon3]

        # If year present, use it; otherwise current year (or next if already passed)
        m_year = re.search(r"\b(20\d{2})\b", text)
        year = int(m_year.group(1)) if m_year else now_local.year

        try:
            candidate = datetime(year, month, day, tzinfo=tz)
        except ValueError as e:
            raise ValueError(f"Invalid date: {e}")

        if not m_year and candidate.date() < now_local.date():
            year += 1
    else:
        # Weekday only (e.g., 'sunday')
        dows = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        m_dow = re.search(r"\b(" + "|".join(dows) + r")\b", text)
        if not m_dow:
            raise ValueError("Couldn't understand the date. Please include a date like '07 Sep' or a weekday.")
        dow_idx = dows.index(m_dow.group(1))
        days_ahead = (dow_idx - now_local.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7  # next occurrence of that weekday
        target_date = (now_local.date() + timedelta(days=days_ahead))
        year, month, day = target_date.year, target_date.month, target_date.day

    # Find "after hh[:mm] [am|pm]" (optional)
    m_after = re.search(r"after\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", text)
    if m_after:
        hh = _to_int(m_after.group(1))
        mm = _to_int(m_after.group(2), 0)
        ampm = (m_after.group(3) or "").lower()
        if ampm == "pm" and hh != 12:
            hh += 12
        if ampm == "am" and hh == 12:
            hh = 0
    else:
        # default to WORKDAY_START if not specified
        start_h, start_m = os.getenv("WORKDAY_START", "09:00").split(":")
        hh = _to_int(start_h, 9)
        mm = _to_int(start_m, 0)

    # End bound: WORKDAY_END (same day)
    end_h, end_m = os.getenv("WORKDAY_END", "17:00").split(":")
    end_hh = _to_int(end_h, 17)
    end_mm = _to_int(end_m, 0)

    # Build localized datetimes
    start_local = datetime(year, month, day, hh, mm, tzinfo=tz)
    end_local = datetime(year, month, day, end_hh, end_mm, tzinfo=tz)

    # If end <= start (e.g., user says "after 10pm" but WORKDAY_END is 17:00),
    # ensure at least a 30-minute window
    if end_local <= start_local:
        end_local = start_local + timedelta(minutes=30)

    # Return UTC ISO strings with Z
    start_iso_utc = start_local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    end_iso_utc = end_local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return start_iso_utc, end_iso_utc

@app.get("/")
def index():
    return render_template("index.html")

@app.post("/book")
def book():
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip()
    details = request.form.get("details", "").strip()
    if not name or not email or not details:
        flash("Please fill in name, email, and details.")
        return redirect(url_for("index"))

    # Turn user's natural language into explicit UTC window
    try:
        start_iso, end_iso = interpret_time_window(details)
    except Exception as e:
        flash(f"Could not understand the date/time: {e}")
        return redirect(url_for("index"))

    tzname = os.getenv("APP_TIMEZONE", "Asia/Kolkata")

    # Give the agent clear instructions and exact bounds to use with tools
    prompt = (
        "You are an appointment booking assistant.\n"
        f"User: {name} <{email}>\n"
        f"Intent: {details}\n"
        f"Timezone: {tzname}\n"
        f"WindowUTC: {start_iso} to {end_iso}\n"
        "Steps:\n"
        "1) Call ensure_google_credentials if needed.\n"
        "2) Call list_free_slots(start_iso=<WindowUTC start>, end_iso=<WindowUTC end>, meeting_minutes=30) "
        "   and pick the earliest available slot.\n"
        "3) Call book_appointment(name, email, start_iso=<chosen UTC ISO>, duration_minutes=30, description=Intent).\n"
        "Return only a short confirmation like: 'Booked <local date/time> — <htmlLink>' or 'No free slots'.\n"
    )

    try:
        result_text = run_agent_once(prompt)

        # Extract the first URL (if any) so the template can show a clickable link
        m = re.search(r'https?://\S+', result_text)
        link = m.group(0) if m else None

        return render_template("done.html", result=result_text, link=link)
    except Exception as e:
        flash(f"Error: {e}")
        return redirect(url_for("index"))

if __name__ == "__main__":
    # Single-threaded, no reloader → avoids asyncio/thread issues during integration
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=False, use_reloader=False)
