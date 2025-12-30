import os
import sys
import datetime as dt
from datetime import timezone
from zoneinfo import ZoneInfo
from typing import List, Dict, Any

from mcp.server.fastmcp import FastMCP

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/calendar"]

# ---------- Google Calendar helpers ----------
def _paths():
    base = os.path.dirname(os.path.abspath(__file__))
    gdir = os.path.join(base, "google")
    os.makedirs(gdir, exist_ok=True)
    cred_path = os.path.join(gdir, "credentials.json")
    token_path = os.path.join(gdir, "token.json")
    return cred_path, token_path

def _get_creds():
    cred_path, token_path = _paths()
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(cred_path):
                raise FileNotFoundError(
                    f"Missing credentials.json at {cred_path}. "
                    "Download from Google Cloud Console (Desktop App)."
                )
            flow = InstalledAppFlow.from_client_secrets_file(cred_path, SCOPES)
            # Opens a local browser window at first use.
            creds = flow.run_local_server(port=0)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return creds

def _calendar_service():
    creds = _get_creds()
    return build("calendar", "v3", credentials=creds)

def _parse_time(s: str) -> dt.datetime:
    # Expect ISO 8601 with timezone or naive (assume app tz)
    tzname = os.getenv("APP_TIMEZONE", "Asia/Kolkata")
    tz = ZoneInfo(tzname)
    try:
        # Try fromisoformat for common cases
        x = dt.datetime.fromisoformat(s)
        if x.tzinfo is None:
            x = x.replace(tzinfo=tz)
        return x.astimezone(timezone.utc)  # store in UTC
    except Exception as e:
        raise ValueError(f"Invalid ISO datetime '{s}': {e}")

def _iso(dt_utc: dt.datetime) -> str:
    # RFC3339/ISO string with 'Z'
    return dt_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

def _workday_bounds(day: dt.date) -> (dt.datetime, dt.datetime):
    tzname = os.getenv("APP_TIMEZONE", "Asia/Kolkata")
    tz = ZoneInfo(tzname)
    start_str = os.getenv("WORKDAY_START", "09:00")
    end_str = os.getenv("WORKDAY_END", "17:00")
    s_h, s_m = [int(p) for p in start_str.split(":")]
    e_h, e_m = [int(p) for p in end_str.split(":")]
    start = dt.datetime(day.year, day.month, day.day, s_h, s_m, tzinfo=tz)
    end = dt.datetime(day.year, day.month, day.day, e_h, e_m, tzinfo=tz)
    return (start.astimezone(timezone.utc), end.astimezone(timezone.utc))

def _freebusy(calendar_id: str, start_utc: dt.datetime, end_utc: dt.datetime) -> List[Dict[str, str]]:
    service = _calendar_service()
    body = {
        "timeMin": _iso(start_utc),
        "timeMax": _iso(end_utc),
        "items": [{"id": calendar_id}],
    }
    resp = service.freebusy().query(body=body).execute()
    # returns { 'calendars': { calendarId: { 'busy': [{start, end}, ...] } }, 'timeMin', 'timeMax' }
    busy = resp.get("calendars", {}).get(calendar_id, {}).get("busy", [])
    return busy

def _is_free(busy: List[Dict[str, str]], slot_start_utc: dt.datetime, slot_end_utc: dt.datetime) -> bool:
    for b in busy:
        b_start = dt.datetime.fromisoformat(b["start"].replace("Z", "+00:00"))
        b_end = dt.datetime.fromisoformat(b["end"].replace("Z", "+00:00"))
        # Overlap if start < busy_end and end > busy_start
        if slot_start_utc < b_end and slot_end_utc > b_start:
            return False
    return True

def ensure_google_credentials() -> str:
    _get_creds()
    return "Google Calendar credentials OK."

# ---------- MCP server & tools ----------
mcp = FastMCP("gcal-mcp")

@mcp.tool()
async def list_free_slots(
    start_iso: str,
    end_iso: str,
    meeting_minutes: int = 30,
    max_results: int = 20,
) -> dict:
    """
    Return a list of free slot starts (ISO strings) within [start_iso, end_iso).
    Assumes working hours via WORKDAY_START/END and checks Google Calendar FreeBusy.
    """
    calendar_id = os.getenv("GOOGLE_CALENDAR_ID", "primary")
    start_utc = _parse_time(start_iso)
    end_utc = _parse_time(end_iso)
    if end_utc <= start_utc:
        raise ValueError("end_iso must be after start_iso")

    # Build daily windows
    slots = []
    day = start_utc.date()
    while dt.datetime.combine(day, dt.time(), tzinfo=timezone.utc) < end_utc:
        wd_start, wd_end = _workday_bounds(day)
        s = max(wd_start, start_utc)
        e = min(wd_end, end_utc)
        if s < e:
            busy = _freebusy(calendar_id, s, e)
            step = dt.timedelta(minutes=meeting_minutes)
            ptr = s
            while ptr + step <= e:
                if _is_free(busy, ptr, ptr + step):
                    slots.append(_iso(ptr))
                    if len(slots) >= max_results:
                        return {"slots": slots, "tz": os.getenv("APP_TIMEZONE", "Asia/Kolkata")}
                ptr += step
        day = day + dt.timedelta(days=1)

    return {"slots": slots, "tz": os.getenv("APP_TIMEZONE", "Asia/Kolkata")}

@mcp.tool()
async def book_appointment(
    name: str,
    email: str,
    start_iso: str,
    duration_minutes: int = 30,
    description: str = "Appointment",
) -> dict:
    """
    Create a calendar event if the slot is free. Returns event metadata including htmlLink.
    """
    calendar_id = os.getenv("GOOGLE_CALENDAR_ID", "primary")
    tzname = os.getenv("APP_TIMEZONE", "Asia/Kolkata")
    tz = ZoneInfo(tzname)

    start_utc = _parse_time(start_iso)
    end_utc = start_utc + dt.timedelta(minutes=duration_minutes)

    busy = _freebusy(calendar_id, start_utc, end_utc)
    if not _is_free(busy, start_utc, end_utc):
        return {"status": "conflict", "message": "Time slot is busy. Please choose another."}

    event = {
        "summary": f"Meeting with {name}",
        "description": description,
        "start": {"dateTime": start_utc.astimezone(tz).isoformat(), "timeZone": tzname},
        "end": {"dateTime": end_utc.astimezone(tz).isoformat(), "timeZone": tzname},
        "attendees": [{"email": email}] if email else [],
        "reminders": {"useDefault": True},
    }

    try:
        service = _calendar_service()
        created = service.events().insert(calendarId=calendar_id, body=event).execute()
        return {
            "status": "booked",
            "eventId": created.get("id"),
            "htmlLink": created.get("htmlLink"),
            "start": created["start"]["dateTime"],
            "end": created["end"]["dateTime"],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}

if __name__ == "__main__":
    import sys, traceback, os
    try:
        # unbuffered stdio helps on Windows
        mcp.run(transport="stdio")
    except Exception:
        base = os.path.dirname(os.path.abspath(__file__))
        log_path = os.path.join(base, "google", "mcp_error.log")
        with open(log_path, "w", encoding="utf-8") as f:
            traceback.print_exc(file=f)
        # also echo to stderr so you can see it when run directly
        traceback.print_exc()
        sys.exit(1)
