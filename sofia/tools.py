"""Business tools the voice agent can call during a live phone call.

Appointments are stored as JSON in data/appointments.json. Every new
booking fires a desktop notification on this Mac (and an optional webhook
POST if OWNER_WEBHOOK_URL is set), so the owner hears about bookings even
while the phone conversation is still going.
"""
import json
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from sofia.config import DATA_DIR

BUSINESS_FILE = Path(__file__).resolve().parent.parent / "business.json"
APPOINTMENTS_FILE = DATA_DIR / "appointments.json"


def load_business() -> dict:
    if BUSINESS_FILE.exists():
        return json.loads(BUSINESS_FILE.read_text())
    return {}


def _load_appointments() -> list:
    if APPOINTMENTS_FILE.exists():
        return json.loads(APPOINTMENTS_FILE.read_text())
    return []


def _save_appointments(items: list) -> None:
    APPOINTMENTS_FILE.write_text(json.dumps(items, indent=2, ensure_ascii=False))


def _notify_owner(title: str, message: str) -> None:
    """Desktop notification (best-effort) + optional webhook POST."""
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{message}" with title "{title}"'],
            capture_output=True, timeout=5)
    except Exception:
        pass
    import os
    webhook = os.environ.get("OWNER_WEBHOOK_URL", "").strip()
    if webhook:
        try:
            body = json.dumps({"title": title, "message": message}).encode()
            req = urllib.request.Request(
                webhook, data=body,
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5)
        except Exception:
            pass


async def check_availability(date: str) -> dict:
    """Return the times already booked for a date (YYYY-MM-DD)."""
    date = date.strip()
    booked = [
        {"time": a["time"], "service": a["service"], "customer": a["customer_name"]}
        for a in _load_appointments() if a.get("date") == date
    ]
    booked.sort(key=lambda x: x["time"])
    return {"date": date, "booked_times": booked,
            "free_hint": "any time inside opening hours that is not listed"}


async def book_appointment(customer_name: str, service: str, date: str, time: str) -> dict:
    """Book an appointment and alert the owner immediately."""
    business = load_business()
    valid_services = {s["name"].lower() for s in business.get("services", [])}
    if service.strip().lower() not in valid_services:
        return {"ok": False,
                "message": "that service is not on the list; offer the closest one or take a message"}

    appointments = _load_appointments()
    for a in appointments:
        if a["date"] == date.strip() and a["time"] == time.strip():
            return {"ok": False,
                    "message": "that slot is already taken; offer another time"}

    record = {
        "id": f"apt_{int(datetime.now(timezone.utc).timestamp())}",
        "customer_name": customer_name.strip(),
        "service": service.strip(),
        "date": date.strip(),
        "time": time.strip(),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    appointments.append(record)
    _save_appointments(appointments)

    _notify_owner(
        "Sofía — new booking",
        f"{record['customer_name']}: {record['service']} on {record['date']} at {record['time']}")

    return {"ok": True, "confirmation": "booked", "appointment": record}


async def save_voicemail(from_number: str, recording_url: str, duration_secs: int = 0) -> dict:
    """Store an overflow voicemail (capacity gate) in the messages feed.

    Called by the /recording-done webhook when a caller left a message
    because Sofía was at capacity with no cloud lane configured.
    """
    messages_file = DATA_DIR / "messages.json"
    messages = json.loads(messages_file.read_text()) if messages_file.exists() else []
    entry = {
        "caller": (from_number or "unknown number").strip(),
        "message": f"[voicemail · {duration_secs}s] {recording_url}",
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    messages.append(entry)
    messages_file.write_text(json.dumps(messages, indent=2, ensure_ascii=False))
    _notify_owner("Sofía — overflow voicemail", f"{entry['caller']} left a message ({duration_secs}s)")
    return {"ok": True, "message": "voicemail saved; owner notified"}


async def leave_message_for_owner(caller_name: str, message: str) -> dict:
    """Save a message the caller wants to leave for the owner."""
    messages_file = DATA_DIR / "messages.json"
    messages = json.loads(messages_file.read_text()) if messages_file.exists() else []
    entry = {
        "caller": caller_name.strip(),
        "message": message.strip(),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    messages.append(entry)
    messages_file.write_text(json.dumps(messages, indent=2, ensure_ascii=False))
    _notify_owner("Sofía — message taken", f"{entry['caller']}: {entry['message']}")
    return {"ok": True, "message": "saved; tell the caller the owner will call back"}


# ---------------------------------------------------------------------------
# shared tool specs + handlers: the phone pipeline (server.py) wraps these in
# pipecat FunctionSchemas; the Telegram body sends them as OpenAI tool JSON.
# One source of truth, no drift between channels.
# ---------------------------------------------------------------------------

TOOL_SPECS = [
    {
        "name": "check_availability",
        "description": "Look up which times are already booked on a date, before offering a slot.",
        "parameters": {
            "type": "object",
            "properties": {
                "date": {"type": "string",
                         "description": "The date to check, formatted YYYY-MM-DD."},
            },
            "required": ["date"],
        },
    },
    {
        "name": "book_appointment",
        "description": "Book an appointment after the customer confirms day and time.",
        "parameters": {
            "type": "object",
            "properties": {
                "customer_name": {"type": "string", "description": "The customer's name."},
                "service": {"type": "string",
                            "description": "Service name exactly as listed in the knowledge section."},
                "date": {"type": "string", "description": "Date, formatted YYYY-MM-DD."},
                "time": {"type": "string",
                         "description": "Start time in 24-hour format, e.g. 15:00."},
            },
            "required": ["customer_name", "service", "date", "time"],
        },
    },
    {
        "name": "leave_message_for_owner",
        "description": "Take a message for the owner (questions you cannot answer, callbacks).",
        "parameters": {
            "type": "object",
            "properties": {
                "caller_name": {"type": "string", "description": "Who is leaving the message."},
                "message": {"type": "string",
                            "description": "What they want the owner to know."},
            },
            "required": ["caller_name", "message"],
        },
    },
]

TOOL_HANDLERS = {
    "check_availability": check_availability,
    "book_appointment": book_appointment,
    "leave_message_for_owner": leave_message_for_owner,
}
