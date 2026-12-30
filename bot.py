import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

SCHEDULE_DATA_URL = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
REGION_ID = "kiivska-oblast"
STATE_FILE = "state.txt"
GITHUB_STATE_API = "https://api.github.com/repos/stillserhio-netizen/all-light-bot/contents/state.json"
GITHUB_STATE_BRANCH = "main"
GITHUB_STATE_TOKEN = os.environ.get("GITHUB_STATE_TOKEN", "").strip()
KYIV_TZ = ZoneInfo("Europe/Kyiv")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
CHAT_ID = "-1003802691352"
QUEUE_12_CHAT_ID = "-1004430228294"
QUEUE_32_CHAT_ID = "-1003903972705"
QUEUE_11_CHAT_ID = "-1004402747182"
QUEUE_21_CHAT_ID = os.environ.get("QUEUE_21_CHAT_ID", "").strip()
# Publish queue 1.2 schedule posts by default; an explicit Render env var can still disable them.
QUEUE_12_SCHEDULE_PUBLISH_ENABLED = os.environ.get("QUEUE_12_SCHEDULE_PUBLISH_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
HTTP_TIMEOUT = 30

QUEUE_LABELS = {
    "1.1": "1.1", "1.2": "1.2",
    "2.1": "2.1", "2.2": "2.2",
    "3.1": "3.1", "3.2": "3.2",
    "4.1": "4.1", "4.2": "4.2",
    "5.1": "5.1", "5.2": "5.2",
    "6.1": "6.1", "6.2": "6.2",
}

QUEUE_BLOCK_RE = re.compile(r"^Черг(?:а|и)? (.+?) — (\d{2}\.\d{2}\.\d{4})(?: \((?:сьогодні|на завтра)\))?$")


def split_message(message, max_length=3500):
    """Split long Telegram messages on line boundaries, below Telegram's limit."""
    chunks = []
    current_lines = []
    current_length = 0

    for line in message.splitlines():
        line_length = len(line) + (1 if current_lines else 0)
        if current_lines and current_length + line_length > max_length:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_length = len(line)
        else:
            current_lines.append(line)
            current_length += line_length

    if current_lines:
        chunks.append("\n".join(current_lines))

    if any(len(chunk) > max_length for chunk in chunks):
        raise ValueError("A single schedule line exceeds the Telegram message limit")

    if len(chunks) > 1:
        return [
            f"{chunk}\n\nЧастина {index}/{len(chunks)}"
            for index, chunk in enumerate(chunks, start=1)
        ]
    return chunks


def format_telegram_message(text):
    """Remove the date suffix from any published queue header."""
    lines = []
    for line in text.splitlines():
        if "Черга " in line or line.startswith("Черги "):
            line = re.sub(r" — \d{2}\.\d{2}\.\d{4}(?: \((?:сьогодні|на завтра)\))?", "", line)
        lines.append(line)
    return "\n".join(lines)


def send_message(text, chat_id=CHAT_ID):
    text = format_telegram_message(text)
    log.info("Sending Telegram message to chat_id=%s", chat_id)
    chunks = split_message(text)
    for index, chunk in enumerate(chunks, start=1):
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": chat_id, "text": chunk},
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram API rejected sendMessage: {payload}")
        log.info("Telegram message part %s/%s sent", index, len(chunks))


def state_request_headers():
    if not GITHUB_STATE_TOKEN:
        return None
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_STATE_TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "all-light-bot",
    }


def load_state():
    headers = state_request_headers()
    if headers:
        response = requests.get(
            GITHUB_STATE_API,
            headers=headers,
            params={"ref": GITHUB_STATE_BRANCH},
            timeout=HTTP_TIMEOUT,
        )
        if response.status_code == 404:
            log.info("Persistent GitHub state file does not exist yet")
            return None
        response.raise_for_status()
        payload = response.json()
        raw = base64.b64decode(payload["content"]).decode("utf-8").strip()
        if not raw:
            return None
        state = json.loads(raw)
        if not isinstance(state, dict) or not isinstance(state.get("hash"), str):
            raise ValueError("GitHub state.json has an invalid format")
        return {
            "hash": state["hash"],
            "message": state.get("message") if isinstance(state.get("message"), str) else None,
            "sent_alerts": state.get("sent_alerts", []) if isinstance(state.get("sent_alerts", []), list) else [],
            "queue_12_hash": state.get("queue_12_hash") if isinstance(state.get("queue_12_hash"), str) else None,
            "queue_12_message": state.get("queue_12_message") if isinstance(state.get("queue_12_message"), str) else None,
            "queue_12_bootstrap_sent": state.get("queue_12_bootstrap_sent") is True,
            "queue_12_published_date": state.get("queue_12_published_date") if isinstance(state.get("queue_12_published_date"), str) else None,
            "queue_12_tomorrow_published_date": state.get("queue_12_tomorrow_published_date") if isinstance(state.get("queue_12_tomorrow_published_date"), str) else None,
            "queue_32_hash": state.get("queue_32_hash") if isinstance(state.get("queue_32_hash"), str) else None,
            "queue_32_message": state.get("queue_32_message") if isinstance(state.get("queue_32_message"), str) else None,
            "queue_32_bootstrap_sent": state.get("queue_32_bootstrap_sent") is True,
            "queue_32_published_date": state.get("queue_32_published_date") if isinstance(state.get("queue_32_published_date"), str) else None,
            "queue_32_tomorrow_published_date": state.get("queue_32_tomorrow_published_date") if isinstance(state.get("queue_32_tomorrow_published_date"), str) else None,
            "queue_11_hash": state.get("queue_11_hash") if isinstance(state.get("queue_11_hash"), str) else None,
            "queue_11_message": state.get("queue_11_message") if isinstance(state.get("queue_11_message"), str) else None,
            "queue_11_bootstrap_sent": state.get("queue_11_bootstrap_sent") is True,
            "queue_11_published_date": state.get("queue_11_published_date") if isinstance(state.get("queue_11_published_date"), str) else None,
            "queue_11_tomorrow_published_date": state.get("queue_11_tomorrow_published_date") if isinstance(state.get("queue_11_tomorrow_published_date"), str) else None,
                "queue_21_hash": state.get("queue_21_hash") if isinstance(state.get("queue_21_hash"), str) else None,
                "queue_21_message": state.get("queue_21_message") if isinstance(state.get("queue_21_message"), str) else None,
                "queue_21_bootstrap_sent": state.get("queue_21_bootstrap_sent") is True,
                "queue_21_published_date": state.get("queue_21_published_date") if isinstance(state.get("queue_21_published_date"), str) else None,
                "queue_21_tomorrow_published_date": state.get("queue_21_tomorrow_published_date") if isinstance(state.get("queue_21_tomorrow_published_date"), str) else None,
            "queue_21_hash": state.get("queue_21_hash") if isinstance(state.get("queue_21_hash"), str) else None,
            "queue_21_message": state.get("queue_21_message") if isinstance(state.get("queue_21_message"), str) else None,
            "queue_21_bootstrap_sent": state.get("queue_21_bootstrap_sent") is True,
            "queue_21_published_date": state.get("queue_21_published_date") if isinstance(state.get("queue_21_published_date"), str) else None,
            "queue_21_tomorrow_published_date": state.get("queue_21_tomorrow_published_date") if isinstance(state.get("queue_21_tomorrow_published_date"), str) else None,
            "emergency_status": state.get("emergency_status") if isinstance(state.get("emergency_status"), bool) else None,
            "emergency_message": state.get("emergency_message") if isinstance(state.get("emergency_message"), str) else None,
            "emergency_queue_12_sent": state.get("emergency_queue_12_sent") is True,
            "emergency_queue_12_message": state.get("emergency_queue_12_message") if isinstance(state.get("emergency_queue_12_message"), str) else None,
            "emergency_queue_32_sent": state.get("emergency_queue_32_sent") is True,
            "emergency_queue_11_sent": state.get("emergency_queue_11_sent") is True,
            "emergency_queue_21_sent": state.get("emergency_queue_21_sent") is True,
            "emergency_queue_21_sent": state.get("emergency_queue_21_sent") is True,
            "legacy": False,
            "backend": "github",
            "sha": payload["sha"],
        }

    log.warning("GITHUB_STATE_TOKEN is not configured; using temporary local state")
    try:
        with open(STATE_FILE, encoding="utf-8") as file:
            value = file.read().strip()
    except FileNotFoundError:
        return None

    if not value:
        return None

    try:
        state = json.loads(value)
        if isinstance(state, dict) and isinstance(state.get("hash"), str):
            return {
                "hash": state["hash"],
                "message": state.get("message") if isinstance(state.get("message"), str) else None,
                "sent_alerts": state.get("sent_alerts", []) if isinstance(state.get("sent_alerts", []), list) else [],
                "queue_12_hash": state.get("queue_12_hash") if isinstance(state.get("queue_12_hash"), str) else None,
                "queue_12_message": state.get("queue_12_message") if isinstance(state.get("queue_12_message"), str) else None,
                "queue_12_bootstrap_sent": state.get("queue_12_bootstrap_sent") is True,
                "queue_12_published_date": state.get("queue_12_published_date") if isinstance(state.get("queue_12_published_date"), str) else None,
                "queue_12_tomorrow_published_date": state.get("queue_12_tomorrow_published_date") if isinstance(state.get("queue_12_tomorrow_published_date"), str) else None,
                "queue_32_hash": state.get("queue_32_hash") if isinstance(state.get("queue_32_hash"), str) else None,
                "queue_32_message": state.get("queue_32_message") if isinstance(state.get("queue_32_message"), str) else None,
                "queue_32_bootstrap_sent": state.get("queue_32_bootstrap_sent") is True,
                "queue_32_published_date": state.get("queue_32_published_date") if isinstance(state.get("queue_32_published_date"), str) else None,
                "queue_32_tomorrow_published_date": state.get("queue_32_tomorrow_published_date") if isinstance(state.get("queue_32_tomorrow_published_date"), str) else None,
            "queue_11_hash": state.get("queue_11_hash") if isinstance(state.get("queue_11_hash"), str) else None,
            "queue_11_message": state.get("queue_11_message") if isinstance(state.get("queue_11_message"), str) else None,
            "queue_11_bootstrap_sent": state.get("queue_11_bootstrap_sent") is True,
            "queue_11_published_date": state.get("queue_11_published_date") if isinstance(state.get("queue_11_published_date"), str) else None,
            "queue_11_tomorrow_published_date": state.get("queue_11_tomorrow_published_date") if isinstance(state.get("queue_11_tomorrow_published_date"), str) else None,
                "emergency_status": state.get("emergency_status") if isinstance(state.get("emergency_status"), bool) else None,
                "emergency_message": state.get("emergency_message") if isinstance(state.get("emergency_message"), str) else None,
                "emergency_queue_12_sent": state.get("emergency_queue_12_sent") is True,
            "emergency_queue_12_message": state.get("emergency_queue_12_message") if isinstance(state.get("emergency_queue_12_message"), str) else None,
                "emergency_queue_32_sent": state.get("emergency_queue_32_sent") is True,
            "emergency_queue_11_sent": state.get("emergency_queue_11_sent") is True,
                "legacy": False,
                "backend": "local",
            }
    except json.JSONDecodeError:
        pass

    if re.fullmatch(r"[0-9a-f]{64}", value):
        return {"hash": value, "message": None, "legacy": True, "backend": "local"}

    log.warning("Local state file has an unrecognized format; treating it as missing")
    return None


def save_state(value, message, old_state=None, sent_alerts=None, queue_12_hash=None, queue_12_message=None):
    state = {
        "hash": value,
        "message": message,
        "sent_alerts": sent_alerts if sent_alerts is not None else (
            old_state.get("sent_alerts", []) if old_state else []
        ),
        "queue_12_hash": queue_12_hash if queue_12_hash is not None else (
            old_state.get("queue_12_hash") if old_state else None
        ),
        "queue_12_message": queue_12_message if queue_12_message is not None else (
            old_state.get("queue_12_message") if old_state else None
        ),
        "queue_12_bootstrap_sent": old_state.get("queue_12_bootstrap_sent", False) if old_state else False,
        "queue_12_published_date": old_state.get("queue_12_published_date") if old_state else None,
        "queue_12_tomorrow_published_date": old_state.get("queue_12_tomorrow_published_date") if old_state else None,
        "queue_32_hash": old_state.get("queue_32_hash") if old_state else None,
        "queue_32_message": old_state.get("queue_32_message") if old_state else None,
        "queue_32_bootstrap_sent": old_state.get("queue_32_bootstrap_sent", False) if old_state else False,
        "queue_32_published_date": old_state.get("queue_32_published_date") if old_state else None,
        "queue_32_tomorrow_published_date": old_state.get("queue_32_tomorrow_published_date") if old_state else None,
        "queue_11_hash": old_state.get("queue_11_hash") if old_state else None,
        "queue_11_message": old_state.get("queue_11_message") if old_state else None,
        "queue_11_bootstrap_sent": old_state.get("queue_11_bootstrap_sent", False) if old_state else False,
        "queue_11_published_date": old_state.get("queue_11_published_date") if old_state else None,
        "queue_11_tomorrow_published_date": old_state.get("queue_11_tomorrow_published_date") if old_state else None,
        "queue_21_hash": old_state.get("queue_21_hash") if old_state else None,
        "queue_21_message": old_state.get("queue_21_message") if old_state else None,
        "queue_21_bootstrap_sent": old_state.get("queue_21_bootstrap_sent", False) if old_state else False,
        "queue_21_published_date": old_state.get("queue_21_published_date") if old_state else None,
        "queue_21_tomorrow_published_date": old_state.get("queue_21_tomorrow_published_date") if old_state else None,
        "emergency_status": old_state.get("emergency_status") if old_state else None,
        "emergency_message": old_state.get("emergency_message") if old_state else None,
        "emergency_queue_12_sent": old_state.get("emergency_queue_12_sent", False) if old_state else False,
        "emergency_queue_12_message": old_state.get("emergency_queue_12_message") if old_state else None,
        "emergency_queue_32_sent": old_state.get("emergency_queue_32_sent", False) if old_state else False,
        "emergency_queue_11_sent": old_state.get("emergency_queue_11_sent", False) if old_state else False,
        "emergency_queue_21_sent": old_state.get("emergency_queue_21_sent", False) if old_state else False,
    }
    headers = state_request_headers()
    if headers:
        payload = {
            "message": "Update persistent schedule state",
            "branch": GITHUB_STATE_BRANCH,
            "content": base64.b64encode(
                json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).decode("ascii"),
        }
        if old_state and old_state.get("backend") == "github" and old_state.get("sha"):
            payload["sha"] = old_state["sha"]
        response = requests.put(
            GITHUB_STATE_API,
            headers=headers,
            json=payload,
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        log.info("Persistent schedule state saved to GitHub")
        return

    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, separators=(",", ":"))
    log.warning("Schedule state saved locally only; configure GITHUB_STATE_TOKEN for persistence")


def add_update_time(message):
    now = datetime.now(KYIV_TZ)
    timestamp = f"🕒 Час оновлення: {now.strftime('%d.%m.%Y о %H:%M')}"
    return f"{message}\n\n{timestamp}"


def display_date(date_value):
    return datetime.fromisoformat(date_value).strftime("%d.%m.%Y")


def _convert_mirror_day(hourly_data):
    """Convert the mirror's 24 hourly labels into the bot's 48 half-hour status map.

    Definite states are preserved. Possible/uncertain states stay unknown so the
    bot never reports a possible outage as a confirmed disconnection.
    """
    if not isinstance(hourly_data, dict) or not hourly_data:
        return {}

    status_pairs = {
        "yes": (1, 1),
        "no": (2, 2),
        "first": (2, 1),
        "second": (1, 2),
        "maybe": (0, 0),
        "mfirst": (0, 0),
        "msecond": (0, 0),
    }
    result = {}
    for hour_text, raw_status in hourly_data.items():
        try:
            hour = int(hour_text)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid hour in Kyiv region schedule: {hour_text!r}") from exc
        if not 1 <= hour <= 24:
            raise ValueError(f"Hour outside 1..24 in Kyiv region schedule: {hour}")
        status = str(raw_status).strip().lower()
        if status not in status_pairs:
            raise ValueError(f"Unknown schedule status from Kyiv region source: {raw_status!r}")
        first_half, second_half = status_pairs[status]
        start_hour = hour - 1
        result[f"{start_hour:02d}:00"] = first_half
        result[f"{start_hour:02d}:30"] = second_half
    return result


def fetch_schedule_data():
    """Fetch the live Kyiv-region mirror and normalize it for the existing bot logic."""
    response = requests.get(
        SCHEDULE_DATA_URL,
        headers={"Accept": "application/json", "User-Agent": "all-light-bot/1.0"},
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    source = response.json()

    if not isinstance(source, dict) or source.get("regionId") != "kyiv-region":
        raise ValueError("Unexpected schedule source: expected regionId='kyiv-region'")
    update_status = source.get("lastUpdateStatus") or {}
    if update_status.get("ok") is not True:
        raise ValueError(f"Kyiv region schedule source reports unsuccessful update: {update_status}")

    updated_at = source.get("lastUpdated")
    if not isinstance(updated_at, str):
        raise ValueError("Kyiv region schedule source has no lastUpdated timestamp")
    updated_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    age_seconds = (datetime.now(updated_dt.tzinfo) - updated_dt).total_seconds()
    if age_seconds < -300 or age_seconds > 7200:
        raise ValueError(f"Kyiv region schedule data is stale or has an invalid timestamp: age={age_seconds:.0f}s")

    today = datetime.now(KYIV_TZ).date()
    tomorrow = today + timedelta(days=1)
    today_iso = today.isoformat()
    tomorrow_iso = tomorrow.isoformat()

    fact_data = ((source.get("fact") or {}).get("data") or {})
    today_hourly = None
    for epoch_text, queues in fact_data.items():
        source_date = datetime.fromtimestamp(int(epoch_text), KYIV_TZ).date()
        if source_date == today:
            today_hourly = queues
            break
    if not isinstance(today_hourly, dict):
        raise ValueError(f"Kyiv region source has no fact schedule for today ({today_iso})")

    preset_data = ((source.get("preset") or {}).get("data") or {})
    weekday_key = str(tomorrow.isoweekday())
    queue_names = set(today_hourly)
    if len(queue_names) != 12:
        raise ValueError(f"Expected 12 Kyiv region queues in fact data, found {len(queue_names)}")

    schedule = {}
    for raw_queue in sorted(queue_names):
        today_map = _convert_mirror_day(today_hourly.get(raw_queue))
        tomorrow_days = preset_data.get(raw_queue)
        if not isinstance(tomorrow_days, dict) or weekday_key not in tomorrow_days:
            raise ValueError(f"Kyiv region forecast is missing {raw_queue} for weekday {weekday_key}")
        tomorrow_map = _convert_mirror_day(tomorrow_days[weekday_key])
        schedule[raw_queue] = {
            today_iso: today_map,
            tomorrow_iso: tomorrow_map,
        }

    log.info(
        "Loaded Kyiv region schedule mirror: updated_at=%s queues=%s fact_date=%s forecast_date=%s",
        updated_at,
        len(schedule),
        today_iso,
        tomorrow_iso,
    )

    # Emergency status is checked independently from the current DTEK notice page
    # and Telegram channel in process_emergency_status(). The mirror has no
    # equivalent boolean emergency field, so do not infer an emergency from it.
    return {
        "date_today": today_iso,
        "date_tomorrow": tomorrow_iso,
        "regions": [{
            "cpu": REGION_ID,
            "schedule": schedule,
            "emergency": False,
        }],
        "source": "outage-data-ua/kyiv-region",
        "source_updated_at": updated_at,
    }
def find_region(payload):
    for region in payload["regions"]:
        if region.get("cpu") == REGION_ID:
            return region
    available = [region.get("cpu") for region in payload["regions"]]
    raise ValueError(
        f"Region {REGION_ID!r} was not found in API. Available region IDs: {available}"
    )


def queue_label(raw_queue):
    value = str(raw_queue).upper().replace("GPV", "").replace(" ", "")
    if value in QUEUE_LABELS:
        return QUEUE_LABELS[value]
    return value or str(raw_queue)


def normalize_status(value):
    try:
        code = int(value)
    except (TypeError, ValueError):
        return "unknown"
    if code == 1:
        return "on"
    if code == 2:
        return "off"
    return "unknown"


def get_slots(day_map):
    """Convert the API's HH:MM -> status map into 48 half-hour states."""
    if not isinstance(day_map, dict) or not day_map:
        return []
    slots = []
    for hour in range(24):
        for minute in (0, 30):
            key = f"{hour:02d}:{minute:02d}"
            slots.append(normalize_status(day_map.get(key)))
    return slots


def format_time(minutes):
    if minutes == 24 * 60:
        return "24:00"
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def outage_intervals(day_map):
    slots = get_slots(day_map)
    if not slots:
        return [], False

    intervals = []
    start = None
    for index, status in enumerate(slots + ["on"]):
        if status == "off" and start is None:
            start = index * 30
        elif status != "off" and start is not None:
            intervals.append((start, index * 30))
            start = None

    return intervals, "unknown" in slots


def has_schedule_data(day_map):
    return any(status in ("on", "off") for status in get_slots(day_map))

def has_complete_schedule_data(day_map):
    """A publishable tomorrow schedule must define all 48 half-hour slots."""
    slots = get_slots(day_map)
    return len(slots) == 48 and all(status in ("on", "off") for status in slots)


def format_day(queue, date_value, day_map, day_label, hide_past=False):
    intervals, has_unknown = outage_intervals(day_map)
    if hide_past and date_value == datetime.now(KYIV_TZ).date().isoformat():
        now = datetime.now(KYIV_TZ)
        current_minutes = now.hour * 60 + now.minute
        intervals = [(start, end) for start, end in intervals if end > current_minutes]
    lines = [f"Черга {queue} — {display_date(date_value)} ({day_label})"]

    if not has_schedule_data(day_map):
        lines.append("⚪ Немає даних")
        return lines

    if intervals:
        lines.extend(
            f"🔴 {format_time(start)}–{format_time(end)}"
            for start, end in intervals
        )
    elif not has_unknown:
        lines.append("🟢 Без відключень")
    else:
        lines.append("⚪ Немає підтверджених інтервалів відключення")

    if has_unknown:
        lines.append("⚠️ Частина інтервалів невідома")
    return lines


def build_message(payload, only_queue=None, hide_past_today=True):
    region = find_region(payload)
    schedule = region.get("schedule") or {}
    # Use Kyiv's actual calendar date, not potentially stale API date labels.
    # Around midnight the upstream API may temporarily return the same date for today/tomorrow.
    today = datetime.now(KYIV_TZ).date().isoformat()
    tomorrow = (datetime.now(KYIV_TZ).date() + timedelta(days=1)).isoformat()

    queues = sorted(
        schedule.keys(),
        key=lambda value: (
            int("".join(c for c in queue_label(value).split(".")[0] if c.isdigit()) or 99),
            queue_label(value),
        ),
    )
    if only_queue is not None:
        queues = [queue for queue in queues if queue_label(queue) == only_queue]
    if not queues:
        raise ValueError(f"No queues found for region {REGION_ID} and filter {only_queue!r}")

    def day_lines(date_value, day_label, hide_past=False):
        result = []
        for raw_queue in queues:
            day_map = (schedule.get(raw_queue) or {}).get(date_value)
            if date_value == tomorrow:
                if not has_complete_schedule_data(day_map):
                    continue
            elif not has_schedule_data(day_map):
                continue

            intervals, has_unknown = outage_intervals(day_map)
            if hide_past and date_value == datetime.now(KYIV_TZ).date().isoformat():
                now = datetime.now(KYIV_TZ)
                current_minutes = now.hour * 60 + now.minute
                intervals = [(a, b) for a, b in intervals if b > current_minutes]

            result.append(
                f"Черга {queue_label(raw_queue)} — {display_date(date_value)}"
            )
            if intervals:
                result.extend(
                    f"🔴 {format_time(a)}–{format_time(b)}"
                    for a, b in intervals
                )
            elif not has_unknown:
                result.append("🟢 Без відключень")
            else:
                result.append("⚪ Немає підтверджених інтервалів відключення")

            if has_unknown:
                result.append("⚠️ Частина інтервалів невідома")
            result.append("")
        return result

    tomorrow_exists = any(
        has_complete_schedule_data((schedule.get(queue) or {}).get(tomorrow))
        for queue in queues
    )
    lines = [
        f"📅 ГРАФІК НА СЬОГОДНІ — {display_date(today)}",
        "",
    ]
    lines.extend(day_lines(today, "сьогодні", hide_past=hide_past_today))

    if tomorrow_exists:
        lines.extend(["", f"📅 ГРАФІК НА ЗАВТРА — {display_date(tomorrow)}", ""])
        lines.extend(day_lines(tomorrow, "на завтра"))

    return "\n".join(lines).strip()


def extract_queue_blocks(message):
    """Expand grouped queue headers into individual queue/day entries for comparisons."""
    blocks = {}
    current_labels = []
    current_date = None
    current_lines = []

    def store_current():
        if current_date is None:
            return
        body = "\n".join(current_lines).strip() or "⚪ Немає даних"
        for label in current_labels:
            blocks[(label.strip(), current_date)] = body

    for line in message.splitlines():
        match = QUEUE_BLOCK_RE.match(line)
        if match:
            store_current()
            current_labels = [label.strip() for label in match.group(1).split(",")]
            current_date = match.group(2)
            current_lines = []
        elif current_date is not None:
            if not line.strip():
                store_current()
                current_labels = []
                current_date = None
                current_lines = []
            else:
                current_lines.append(line)
    store_current()
    return blocks


def normalize_elapsed_schedule_body(body, current_minutes):
    """Normalize today's schedule by excluding intervals that have already ended."""
    interval_lines = []
    has_unknown = "⚠️ Частина інтервалів невідома" in body
    no_data = "⚪ Немає даних" in body or "⚪ Даних раніше не було" in body
    for line in body.splitlines():
        match = re.search(r"🔴\s*(\d{1,2}:\d{2})–(\d{1,2}:\d{2})", line)
        if not match:
            continue
        end_hour, end_minute = map(int, match.group(2).split(":"))
        if end_hour * 60 + end_minute > current_minutes:
            interval_lines.append(line)
    if interval_lines:
        if has_unknown:
            interval_lines.append("⚠️ Частина інтервалів невідома")
        return "\n".join(interval_lines)
    if has_unknown:
        return "⚪ Немає підтверджених інтервалів відключення\n⚠️ Частина інтервалів невідома"
    if no_data:
        return "⚪ Немає даних"
    return "🟢 Без відключень"


def queue_schedule_has_real_changes(old_message, new_message, today_date):
    """Ignore elapsed intervals for today, but compare future dates in full."""
    old_blocks = extract_queue_blocks(old_message or "")
    new_blocks = extract_queue_blocks(new_message or "")
    today_display = display_date(today_date)
    now = datetime.now(KYIV_TZ)
    current_minutes = now.hour * 60 + now.minute
    # Only compare queue 1.2; the previous full-channel message contains other queues.
    keys = {key for key in set(old_blocks) | set(new_blocks) if key[0] == "1.2"}
    for key in keys:
        _, date_label = key
        # An incomplete tomorrow schedule is intentionally omitted from the new
        # message. Its disappearance is not a schedule change and must not trigger
        # a duplicate publication of today's schedule.
        if date_label != today_display and key not in new_blocks:
            continue
        old_body = old_blocks.get(key, "⚪ Даних раніше не було")
        new_body = new_blocks.get(key, "⚪ Немає даних")
        if date_label == today_display:
            old_body = normalize_elapsed_schedule_body(old_body, current_minutes)
            new_body = normalize_elapsed_schedule_body(new_body, current_minutes)
        if old_body != new_body:
            return True
    return False


def queue_11_schedule_has_real_changes(old_message, new_message, today_date):
    """Ignore elapsed intervals today, comparing only queue 1.1."""
    old_blocks = extract_queue_blocks(old_message or "")
    new_blocks = extract_queue_blocks(new_message or "")
    today_display = display_date(today_date)
    now = datetime.now(KYIV_TZ)
    current_minutes = now.hour * 60 + now.minute
    keys = {key for key in set(old_blocks) | set(new_blocks) if key[0] == "1.1"}

    for key in keys:
        _, date_label = key
        # An incomplete tomorrow schedule is intentionally omitted from the new
        # message. Its disappearance is not a schedule change and must not trigger
        # a duplicate publication of today's schedule.
        if date_label != today_display and key not in new_blocks:
            continue
        old_body = old_blocks.get(key, "⚪ Даних раніше не було")
        new_body = new_blocks.get(key, "⚪ Немає даних")
        if date_label == today_display:
            old_body = normalize_elapsed_schedule_body(old_body, current_minutes)
            new_body = normalize_elapsed_schedule_body(new_body, current_minutes)
        if old_body != new_body:
            return True
    return False


def queue_21_schedule_has_real_changes(old_message, new_message, today_date):
    """Ignore elapsed intervals today, comparing only queue 2.1."""
    old_blocks = extract_queue_blocks(old_message or "")
    new_blocks = extract_queue_blocks(new_message or "")
    today_display = display_date(today_date)
    now = datetime.now(KYIV_TZ)
    current_minutes = now.hour * 60 + now.minute
    keys = {key for key in set(old_blocks) | set(new_blocks) if key[0] == "2.1"}

    for key in keys:
        _, date_label = key
        # An incomplete tomorrow schedule is intentionally omitted from the new
        # message. Its disappearance is not a schedule change and must not trigger
        # a duplicate publication of today's schedule.
        if date_label != today_display and key not in new_blocks:
            continue
        old_body = old_blocks.get(key, "⚪ Даних раніше не було")
        new_body = new_blocks.get(key, "⚪ Немає даних")
        if date_label == today_display:
            old_body = normalize_elapsed_schedule_body(old_body, current_minutes)
            new_body = normalize_elapsed_schedule_body(new_body, current_minutes)
        if old_body != new_body:
            return True
    return False


def queue_32_schedule_has_real_changes(old_message, new_message, today_date):
    """Ignore elapsed intervals today, comparing only queue 3.2."""
    old_blocks = extract_queue_blocks(old_message or "")
    new_blocks = extract_queue_blocks(new_message or "")
    today_display = display_date(today_date)
    now = datetime.now(KYIV_TZ)
    current_minutes = now.hour * 60 + now.minute
    keys = {key for key in set(old_blocks) | set(new_blocks) if key[0] == "3.2"}
    for key in keys:
        _, date_label = key
        # An incomplete tomorrow schedule is intentionally omitted from the new
        # message. Its disappearance is not a schedule change and must not trigger
        # a duplicate publication of today's schedule.
        if date_label != today_display and key not in new_blocks:
            continue
        old_body = old_blocks.get(key, "⚪ Даних раніше не було")
        new_body = new_blocks.get(key, "⚪ Немає даних")
        if date_label == today_display:
            old_body = normalize_elapsed_schedule_body(old_body, current_minutes)
            new_body = normalize_elapsed_schedule_body(new_body, current_minutes)
        if old_body != new_body:
            return True
    return False


def build_schedule_with_changes(old_message, new_message, today_date):
    """Mark real schedule changes, ignoring outages that have already ended."""
    old_blocks = extract_queue_blocks(old_message or "")
    today_display = display_date(today_date)
    now = datetime.now(KYIV_TZ)
    current_minutes = now.hour * 60 + now.minute

    def normalize_today_body(body):
        """Ignore elapsed outage intervals while preserving unknown-data status."""
        interval_lines = []
        has_unknown = "⚠️ Частина інтервалів невідома" in body
        no_data = "⚪ Немає даних" in body or "⚪ Даних раніше не було" in body
        for line in body.splitlines():
            match = re.search(r"🔴\s*(\d{1,2}:\d{2})–(\d{1,2}:\d{2})", line)
            if not match:
                continue
            end_hour, end_minute = map(int, match.group(2).split(":"))
            if end_hour * 60 + end_minute > current_minutes:
                interval_lines.append(line)

        if interval_lines:
            normalized = interval_lines
            if has_unknown:
                normalized.append("⚠️ Частина інтервалів невідома")
            return "\n".join(normalized)
        if has_unknown:
            return "⚪ Немає підтверджених інтервалів відключення\n⚠️ Частина інтервалів невідома"
        if no_data:
            return "⚪ Немає даних"
        return "🟢 Без відключень"
    output = []
    current_labels = []
    current_date = None
    current_day_label = ""
    current_lines = []

    def flush_block():
        if current_date is None:
            return
        header = f"Черга {', '.join(current_labels)} — {current_date}"
        body = "\n".join(current_lines).strip()
        changed_labels = []
        if current_date is not None:
            changed_labels = [
                label for label in current_labels
                if (
                    (label, current_date) in old_blocks
                    and (
                        normalize_today_body(old_blocks[(label, current_date)])
                        != normalize_today_body(body or "⚪ Немає даних")
                        if current_date == today_display
                        else old_blocks[(label, current_date)] != (body or "⚪ Немає даних")
                    )
                )
            ]

        unchanged_labels = [label for label in current_labels if label not in changed_labels]

        if changed_labels:
            previous_parts = []
            for label in changed_labels:
                previous = old_blocks.get((label, current_date))
                if previous is None:
                    previous = "⚪ Даних раніше не було"
                else:
                    previous = normalize_today_body(previous)
                previous_parts.append(f"{label}:\n{previous}")
            changed_header = f"Черга {', '.join(changed_labels)} — {current_date}"
            output.append(f"🚨 {changed_header}")
            output.append("Було → Стало:")
            output.append("")
            output.append(f"🔻 Було: {'; '.join(previous_parts)}")
            output.append("")
            output.append(f"🔺 Стало:\n{body}")
            output.append("")

        # Do not lose queues grouped with a changed queue if their own schedule did not change.
        if unchanged_labels:
            unchanged_header = f"Черга {', '.join(unchanged_labels)} — {current_date}"
            output.append(unchanged_header)
            if body:
                output.extend(current_lines)
            output.append("")
        elif not changed_labels:
            output.append(header)
            if body:
                output.extend(current_lines)
            output.append("")

    for line in new_message.splitlines():
        match = QUEUE_BLOCK_RE.match(line)
        if match:
            flush_block()
            current_labels = [label.strip() for label in match.group(1).split(",")]
            current_date = match.group(2)
            current_day_label = line
            current_lines = []
        elif line.startswith("📅 ГРАФІК НА "):
            flush_block()
            current_labels = []
            current_date = None
            current_lines = []
            output.append(line)
        elif current_date is None:
            output.append(line)
        elif not line.strip():
            continue
        else:
            current_lines.append(line)

    flush_block()
    return "\n".join(output).strip()


def scheduled_period_duration_minutes(queue_days, event_date, event_minute, expected_status):
    """Return the scheduled contiguous period before an event, or None if unknown."""
    try:
        target_date = datetime.fromisoformat(event_date).date()
    except (TypeError, ValueError):
        return None

    valid_dates = []
    for value in queue_days:
        try:
            parsed = datetime.fromisoformat(value).date()
        except (TypeError, ValueError):
            continue
        if parsed <= target_date:
            valid_dates.append(parsed)
    if target_date not in valid_dates or not valid_dates:
        return None

    first_date = min(valid_dates)
    day_count = (target_date - first_date).days
    timeline = []
    for offset in range(day_count + 1):
        day_value = (first_date + timedelta(days=offset)).isoformat()
        slots = get_slots(queue_days.get(day_value))
        timeline.extend(slots if len(slots) == 48 else ["unknown"] * 48)

    target_index = day_count * 48 + (event_minute // 30)
    if target_index <= 0 or target_index >= len(timeline):
        return None

    # Unknown data must never be treated as a transition.
    index = target_index - 1
    if timeline[index] != expected_status:
        return None
    while index > 0 and timeline[index - 1] == expected_status:
        index -= 1
    previous_status = timeline[index - 1] if index > 0 else "unknown"
    opposite_status = "off" if expected_status == "on" else "on"
    if previous_status != opposite_status:
        return None

    start_dt = datetime.combine(first_date + timedelta(days=index // 48), datetime.min.time(), tzinfo=KYIV_TZ)
    start_dt += timedelta(minutes=(index % 48) * 30)
    event_dt = datetime.combine(target_date, datetime.min.time(), tzinfo=KYIV_TZ)
    event_dt += timedelta(minutes=event_minute)
    duration = int((event_dt - start_dt).total_seconds() // 60)
    return duration if duration > 0 else None


def format_scheduled_duration(minutes):
    """Format a positive duration in whole hours and half-hour increments."""
    if minutes is None or minutes <= 0 or minutes % 30:
        return None
    hours, remainder = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} год")
    if remainder:
        parts.append(f"{remainder} хв")
    return " ".join(parts)

def send_upcoming_event_alerts(payload, old_state):
    """Send alerts for transitions within the next 45 minutes, with persistent deduplication."""
    now = datetime.now(KYIV_TZ)
    sent_alerts = list(old_state.get("sent_alerts", [])) if old_state else []
    sent_set = set(sent_alerts)
    region = find_region(payload)
    schedule = region.get("schedule") or {}
    today = payload.get("date_today") or now.date().isoformat()
    tomorrow = payload.get("date_tomorrow") or (datetime.fromisoformat(today).date() + timedelta(days=1)).isoformat()
    changed = False

    for raw_queue, queue_days in schedule.items():
        queue = queue_label(raw_queue)
        for date_value in (today, tomorrow):
            day_map = (queue_days or {}).get(date_value)
            slots = get_slots(day_map)
            if not slots:
                continue

            # At 00:00, compare against the final half-hour of the previous
            # calendar day's schedule. This prevents a continuous outage that
            # crosses midnight from generating a second "power off" alert.
            previous_date = (datetime.fromisoformat(date_value).date() - timedelta(days=1)).isoformat()
            previous_day_slots = get_slots((queue_days or {}).get(previous_date))
            previous_day_last_status = previous_day_slots[-1] if previous_day_slots else "unknown"

            for minute in range(0, 24 * 60, 30):
                idx = minute // 30
                status = slots[idx]
                previous = (
                    slots[idx - 1]
                    if idx > 0
                    else previous_day_last_status
                )
                next_status = slots[idx + 1] if idx + 1 < len(slots) else "unknown"
                events = []
                if status == "off" and previous != "off":
                    events.append(("off", minute))
                if status == "on" and previous == "off":
                    events.append(("on", minute))
                for event, event_minute in events:
                    event_dt = datetime.fromisoformat(date_value).replace(tzinfo=KYIV_TZ) + timedelta(minutes=event_minute)
                    minutes_until = (event_dt - now).total_seconds() / 60
                    # Diagnostic mode: log upcoming transitions within 2 hours without sending test messages.
                    if 0 < minutes_until <= 120:
                        log.info(
                            "ALERT_DIAGNOSTIC queue=%s event=%s scheduled_at=%s minutes_until=%.1f window_match=%s",
                            queue,
                            event,
                            f"{date_value} {format_time(event_minute)}",
                            minutes_until,
                            0 < minutes_until <= 45,
                        )
                    if 0 < minutes_until <= 45:
                        # Version the deduplication key so stale keys from earlier buggy
                        # deployments cannot suppress delivery of current alerts.
                        key = f"v2|{queue}|{date_value}|{event}|{event_minute}"
                        if key in sent_set:
                            log.info("Upcoming %s alert deduplicated for queue %s at %s (key=%s)", event, queue, format_time(event_minute), key)
                            continue
                        if event == "off":
                            text = f"🔦 Черга {queue} — вимкнення світла о {format_time(event_minute)}"
                            duration = format_scheduled_duration(
                                scheduled_period_duration_minutes(queue_days, date_value, event_minute, "on")
                            )
                            if duration:
                                text += f"\n\n💡 За графіком світло було доступне {duration}."
                        else:
                            text = f"💡 Черга {queue} — ввімкнення світла о {format_time(event_minute)}"
                            duration = format_scheduled_duration(
                                scheduled_period_duration_minutes(queue_days, date_value, event_minute, "off")
                            )
                            if duration:
                                text += f"\n\n🔦 За графіком світло було відсутнє {duration}."
                        # Deliver queue 1.2 to its dedicated channel first, so a failure in the main channel cannot suppress it.
                        if queue == "1.2":
                            send_message(text, chat_id=QUEUE_12_CHAT_ID)
                            log.info("Upcoming %s alert sent to queue 1.2 channel at %s", event, format_time(event_minute))
                        elif queue == "3.2":
                            send_message(text, chat_id=QUEUE_32_CHAT_ID)
                            log.info("Upcoming %s alert sent to queue 3.2 channel at %s", event, format_time(event_minute))
                        elif queue == "1.1":
                            send_message(text, chat_id=QUEUE_11_CHAT_ID)
                            log.info("Upcoming %s alert sent to queue 1.1 channel at %s", event, format_time(event_minute)) 
                        elif queue == "2.1":
                            send_message(text, chat_id=QUEUE_21_CHAT_ID)
                            log.info("Upcoming %s alert sent to queue 2.1 channel at %s", event, format_time(event_minute))
                        send_message(text)
                        sent_set.add(key)
                        changed = True
                        log.info("Upcoming %s alert sent for queue %s at %s", event, queue, format_time(event_minute))

    # Keep state bounded to recent and upcoming days.
    cutoff = (now.date() - timedelta(days=2)).isoformat()
    sent_alerts = [key for key in sent_set if len(key.split("|")) == 5 and key.split("|")[2] >= cutoff and key.split("|")[0] == "v2"]
    return sent_alerts, changed



class DtekNoticeParser(HTMLParser):
    """Extract visible text from likely DTEK alert/banner containers."""
    TARGET_CLASSES = {"m-attention__text", "modal-content", "popup-content", "modal-body", "tgme_widget_message_text"}
    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.capture_depth = None
        self.capture_parts = []
        self.candidates = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        is_target = bool(classes & self.TARGET_CLASSES) or attrs.get("role") == "dialog"
        if is_target and self.capture_depth is None:
            self.capture_depth = len(self.stack) + 1
            self.capture_parts = []
        if tag not in self.VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self.capture_depth is not None and data.strip():
            self.capture_parts.append(data.strip())

    def handle_endtag(self, tag):
        # Recover gracefully from imperfect HTML by closing through the matching tag.
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index] == tag:
                del self.stack[index:]
                break
        if self.capture_depth is not None and len(self.stack) < self.capture_depth:
            text = " ".join(self.capture_parts)
            text = re.sub(r"\s+", " ", unescape(text)).strip()
            if text:
                self.candidates.append(text)
            self.capture_depth = None
            self.capture_parts = []


def classify_emergency_notice(text):
    """Classify only explicit current outage statements; warnings about avoiding outages are not active."""
    low = re.sub(r"\s+", " ", (text or "").lower()).strip()
    cancellation_phrases = (
        "екстрені відключення скасовуються",
        "екстрені відключення скасовано",
        "екстрені відключення скасовані",
        "скасовано екстрені відключення",
        "аварійні відключення скасовуються",
        "аварійні відключення скасовано",
        "аварійні відключення скасовані",
        "скасовано аварійні відключення",
        "аварійні відключення припинено",
        "аварійні відключення завершено",
        "повертаємось до графіків",
        "повертаємося до графіків",
    )
    if any(phrase in low for phrase in cancellation_phrases):
        return "cancelled"

    # A general appeal like "щоб уникнути екстрених/аварійних відключень" is not evidence
    # that outages are currently in force. Require explicit present-tense status.
    active_patterns = (
        r"(?:діють|застосовуються|застосовано|введені|введено|тривають|діють наразі)"
        r".{0,100}(?:екстрен\w*|аварійн\w*).{0,40}відключ",
        r"(?:екстрен\w*|аварійн\w*).{0,40}відключ\w*.{0,100}"
        r"(?:діють|застосовуються|застосовано|введені|введено|тривають)",
    )
    if any(re.search(pattern, low) for pattern in active_patterns):
        return "active"
    return "unknown"


def fetch_dtek_emergency_notice():
    """Read a current regional notice. Never infer cancellation from a missing banner."""
    urls = (
        ("website", "https://www.dtek-krem.com.ua/ua/shutdowns"),
        ("telegram", "https://t.me/s/dtek_ua"),
    )
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; all-light-bot/1.0)",
        "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.5",
    }
    for source, url in urls:
        try:
            response = requests.get(url, headers=headers, timeout=15)
            response.raise_for_status()
            parser = DtekNoticeParser()
            parser.feed(response.text)
            candidates = [
                text for text in parser.candidates
                if any(word in text.lower() for word in ("екстрен", "аварійн", "відключ"))
            ]
            if source == "telegram":
                candidates = [
                    text for text in candidates
                    if any(place in text.lower() for place in (
                        "київщина", "київська область", "київській області", "київської області",
                        "бучанському", "обухівському", "фастівському"
                    ))
                ]
            if not candidates:
                log.warning("No emergency/cancellation notice found in %s response", source)
                continue
            # Prefer the candidate containing the most explicit Kyiv-region district
            # references; only then use length as a tie-breaker. A short banner can
            # otherwise hide the full notice listing several affected districts.
            district_markers = (
                "обухівськ", "бучанськ", "фастівськ", "білоцерківськ",
                "бориспільськ", "броварськ", "вишгородськ",
            )
            def notice_score(candidate):
                low_candidate = candidate.lower()
                district_count = sum(1 for marker in district_markers if marker in low_candidate)
                return (district_count, len(candidate))
            notice = max(candidates, key=notice_score)
            log.info(
                "Selected DTEK %s notice candidate: district_mentions=%s length=%s",
                source, notice_score(notice)[0], len(notice)
            )
            status = classify_emergency_notice(notice)
            if status != "unknown":
                log.info("DTEK notice classified as %s from %s", status, source)
                return {"status": status, "text": notice[:1500], "source": source}
        except Exception as exc:
            log.warning("Could not read DTEK notice from %s: %s", source, exc)
    return None

def format_emergency_notice(notice_text):
    """Format DTEK emergency notice with affected districts clearly highlighted."""
    text = (notice_text or "").replace("\\n", "\n").replace("\\r", "")
    text = re.sub(r"\s+", " ", text).strip()
    low = text.lower()
    district_names = (
        ("БУЧАНСЬКИЙ РАЙОН", r"бучанськ\w*"),
        ("ОБУХІВСЬКИЙ РАЙОН", r"обухівськ\w*|обуховск\w*"),
        ("ФАСТІВСЬКИЙ РАЙОН", r"фастівськ\w*"),
    )
    affected = [
        label for label, pattern in district_names
        if re.search(pattern, low)
    ]
    if affected:
        districts = "\n".join("📍 " + label for label in affected)
        return (
            "🚨 ЕКСТРЕНІ ВІДКЛЮЧЕННЯ — КИЇВСЬКА ОБЛАСТЬ\n\n"
            "‼️ Екстрені відключення застосовуються в таких районах:\n\n"
            + districts
            + "\n\n⚠️ Під час екстрених відключень графіки не діють.\n"
            "💡 Про зміни повідомимо в цьому Telegram-каналі."
        )
    return "🚨 ЕКСТРЕНІ ВІДКЛЮЧЕННЯ — КИЇВСЬКА ОБЛАСТЬ\n\n" + text


def should_forward_emergency_to_queue_12(notice_text):
    """Forward region-wide emergency notices, or district notices that include Obukhiv district."""
    low = re.sub(r"\s+", " ", (notice_text or "").lower()).strip()
    if not low:
        return False

    # If Obukhiv district is named, the additional channel should receive the alert.
    if re.search(r"\bобухівськ\w*\b|\bобуховск\w*\b", low):
        return True

    # If the notice names other Kyiv-region districts, do not forward it to the additional channel.
    other_district_patterns = (
        r"\bбілоцерківськ\w*\b",
        r"\bбориспільськ\w*\b",
        r"\bброварськ\w*\b",
        r"\bбучанськ\w*\b",
        r"\bвишгородськ\w*\b",
        r"\bфастівськ\w*\b",
    )
    if any(re.search(pattern, low) for pattern in other_district_patterns):
        return False

    # No district is specified: a general Kyiv Oblast emergency notice is relevant.
    return bool(re.search(r"\bкиївськ\w*\s+област\w*\b|\bкиївщин\w*\b", low))

def process_emergency_status(payload, old_state):
    """Publish only evidence-backed emergency transitions; API false alone is not cancellation."""
    region = find_region(payload)
    raw_status = region.get("emergency")
    if not isinstance(raw_status, bool):
        log.warning("API response has no boolean emergency field for %s", REGION_ID)
        return False

    previous_status = old_state.get("emergency_status")
    previous_message = old_state.get("emergency_message")
    notice_info = fetch_dtek_emergency_notice()
    notice_status = notice_info.get("status") if notice_info else None
    notice_text = notice_info.get("text") if notice_info else None

    # A current DTEK notice is the source for message text. The API boolean is
    # only a fallback for detecting an emergency when no prior alert exists.
    if notice_status == "active" and notice_text:
        alert_text = format_emergency_notice(notice_text)
        changed = previous_status is not True or previous_message != alert_text
        if changed:
            send_message(alert_text)
            log.info("Emergency active alert published; notice_source=%s", notice_info.get("source") if notice_info else "telegram")

        # Forward the confirmed DTEK notice to queue 1.2 only when its district filter matches.
        forward_to_queue_12 = should_forward_emergency_to_queue_12(notice_text)
        was_forwarded_to_queue_12 = old_state.get("emergency_queue_12_sent") is True
        previously_forwarded_message_12 = old_state.get("emergency_queue_12_message")
        forwarding_changed = False
        # Track the exact notice delivered to queue 1.2. A legacy True flag without
        # its message fingerprint is not proof of delivery, so resend it once.
        queue_12_delivery_needed = (
            forward_to_queue_12
            and (
                changed
                or not was_forwarded_to_queue_12
                or previously_forwarded_message_12 != alert_text
            )
        )
        if queue_12_delivery_needed:
            send_message(alert_text, chat_id=QUEUE_12_CHAT_ID)
            log.info(
                "Emergency active alert forwarded to queue 1.2 channel; source=%s; reason=%s",
                notice_info.get("source") if notice_info else "telegram",
                "new_or_changed_notice" if changed or previously_forwarded_message_12 != alert_text else "delivery_flag_not_set",
            )
            forwarding_changed = True
        # A district missing from a newer notice is not a cancellation.
        # Preserve prior delivery state until DTEK explicitly confirms cancellation.
        if forward_to_queue_12:
            old_state["emergency_queue_12_sent"] = True
            old_state["emergency_queue_12_message"] = alert_text
        forward_to_queue_32 = should_forward_emergency_to_queue_12(notice_text)
        was_forwarded_to_queue_32 = old_state.get("emergency_queue_32_sent") is True
        if forward_to_queue_32 and (changed or not was_forwarded_to_queue_32):
            send_message(alert_text, chat_id=QUEUE_32_CHAT_ID)
            log.info("Emergency active alert forwarded to queue 3.2 channel")
            forwarding_changed = True
        if forward_to_queue_32:
            old_state["emergency_queue_32_sent"] = True
        forward_to_queue_11 = should_forward_emergency_to_queue_12(notice_text)
        was_forwarded_to_queue_11 = old_state.get("emergency_queue_11_sent") is True
        if forward_to_queue_11 and (changed or not was_forwarded_to_queue_11):
            send_message(alert_text, chat_id=QUEUE_11_CHAT_ID)
            log.info("Emergency active alert forwarded to queue 1.1 channel")
            forwarding_changed = True
        if forward_to_queue_11:
            old_state["emergency_queue_11_sent"] = True
        forward_to_queue_21 = should_forward_emergency_to_queue_12(notice_text)
        was_forwarded_to_queue_21 = old_state.get("emergency_queue_21_sent") is True
        if forward_to_queue_21 and (changed or not was_forwarded_to_queue_21):
            send_message(alert_text, chat_id=QUEUE_21_CHAT_ID)
            log.info("Emergency active alert forwarded to queue 2.1 channel")
            forwarding_changed = True
        if forward_to_queue_21:
            old_state["emergency_queue_21_sent"] = True
        old_state["emergency_status"] = True
        old_state["emergency_message"] = alert_text
        return changed or forwarding_changed

    # If the API still reports an active emergency but DTEK's notice is temporarily
    # unavailable, do not replace a previously published detailed notice with a
    # generic fallback message every polling cycle. Preserve the last confirmed text.
    if raw_status is True and previous_status is True:
        log.warning(
            "Emergency remains active but DTEK notice is unavailable; keeping the last published alert and suppressing fallback duplicate"
        )
        return False

    # First-ever detection may use one generic fallback alert. It is sent once and
    # then protected by the previous_status check above until DTEK provides a notice.
    if raw_status is True:
        alert_text = (
            "🚨 У Київській області діють екстрені відключення світла. "
            "Перелік районів тимчасово не вдалося підтвердити за повідомленням ДТЕК."
        )
        send_message(alert_text)
        log.info("Emergency active fallback alert published once; notice_source=API")
        if should_forward_emergency_to_queue_12(alert_text):
            send_message(alert_text, chat_id=QUEUE_12_CHAT_ID)
            old_state["emergency_queue_12_sent"] = True
            log.info("Emergency fallback alert forwarded to additional channel")
            send_message(alert_text, chat_id=QUEUE_32_CHAT_ID)
            old_state["emergency_queue_32_sent"] = True
            log.info("Emergency fallback alert forwarded to queue 3.2 channel")
            send_message(alert_text, chat_id=QUEUE_11_CHAT_ID)
            old_state["emergency_queue_11_sent"] = True
            log.info("Emergency fallback alert forwarded to queue 1.1 channel")
            send_message(alert_text, chat_id=QUEUE_21_CHAT_ID)
            old_state["emergency_queue_21_sent"] = True
            log.info("Emergency fallback alert forwarded to queue 2.1 channel")
        old_state["emergency_status"] = True
        old_state["emergency_message"] = alert_text
        return True

    # A cancellation requires an explicit cancellation notice from DTEK.
    if notice_status == "cancelled":
        changed = previous_status is True
        if changed:
            cancellation_message = (
                "✅ ДТЕК повідомив про скасування екстрених відключень. "
                "Перевірте актуальне повідомлення на сайті ДТЕК: https://www.dtek-krem.com.ua/ua/shutdowns"
            )
            send_message(cancellation_message)
            if old_state.get("emergency_queue_12_sent") is True:
                send_message(cancellation_message, chat_id=QUEUE_12_CHAT_ID)
                log.info("Emergency cancellation forwarded to additional channel")
            if old_state.get("emergency_queue_32_sent") is True:
                send_message(cancellation_message, chat_id=QUEUE_32_CHAT_ID)
                log.info("Emergency cancellation forwarded to queue 3.2 channel")
            if old_state.get("emergency_queue_11_sent") is True:
                send_message(cancellation_message, chat_id=QUEUE_11_CHAT_ID)
                log.info("Emergency cancellation forwarded to queue 1.1 channel")
            if old_state.get("emergency_queue_21_sent") is True:
                send_message(cancellation_message, chat_id=QUEUE_21_CHAT_ID)
                log.info("Emergency cancellation forwarded to queue 2.1 channel")
            log.info("Explicit DTEK emergency cancellation published")
        old_state["emergency_queue_12_sent"] = False
        old_state["emergency_queue_32_sent"] = False
        old_state["emergency_queue_11_sent"] = False
        old_state["emergency_queue_21_sent"] = False
        old_state["emergency_status"] = False
        old_state["emergency_message"] = None
        return changed

    # API false + missing/unclear DTEK notice is not sufficient evidence to announce cancellation.
    if previous_status is True:
        log.warning("API says emergency=false, but no explicit DTEK cancellation notice; preserving emergency state")
        return False

    old_state["emergency_status"] = False
    old_state["emergency_message"] = None
    return False

def process():
    payload = fetch_schedule_data()
    message = build_message(payload)
    message_12 = build_message(payload, only_queue="1.2")
    message_32 = build_message(payload, only_queue="3.2")
    message_11 = build_message(payload, only_queue="1.1")
    message_21 = build_message(payload, only_queue="2.1")
    # Hash the full schedule, including elapsed intervals, so the rendered message changing as time passes does not trigger duplicate posts.
    canonical_message = build_message(payload, hide_past_today=False)
    canonical_message_12 = build_message(payload, only_queue="1.2", hide_past_today=False)
    canonical_message_32 = build_message(payload, only_queue="3.2", hide_past_today=False)
    canonical_message_11 = build_message(payload, only_queue="1.1", hide_past_today=False)
    canonical_message_21 = build_message(payload, only_queue="2.1", hide_past_today=False)
    new_hash = hashlib.sha256(("schedule-v7|publish-tomorrow-separately|" + canonical_message).encode("utf-8")).hexdigest()
    new_hash_12 = hashlib.sha256(("schedule-v7|" + canonical_message_12).encode("utf-8")).hexdigest()
    new_hash_32 = hashlib.sha256(("schedule-v7|queue-3.2|" + canonical_message_32).encode("utf-8")).hexdigest()
    new_hash_11 = hashlib.sha256(("schedule-v7|queue-1.1|" + canonical_message_11).encode("utf-8")).hexdigest()
    new_hash_21 = hashlib.sha256(("schedule-v7|queue-2.1|" + canonical_message_21).encode("utf-8")).hexdigest()
    old_state = load_state()
    first_run = old_state is None
    if old_state is None:
        old_state = {
            "hash": None,
            "message": None,
            "sent_alerts": [],
            "queue_12_hash": None,
            "queue_12_message": None,
            "queue_32_hash": None,
            "queue_32_message": None,
            "queue_32_bootstrap_sent": False,
            "queue_32_published_date": None,
            "queue_32_tomorrow_published_date": None,
            "queue_11_hash": None,
            "queue_11_message": None,
            "queue_11_bootstrap_sent": False,
            "queue_11_published_date": None,
            "queue_11_tomorrow_published_date": None,
            "queue_21_hash": None,
            "queue_21_message": None,
            "queue_21_bootstrap_sent": False,
            "queue_21_published_date": None,
            "queue_21_tomorrow_published_date": None,
            "emergency_status": None,
            "emergency_message": None,
            "emergency_queue_12_sent": False,
            "emergency_queue_32_sent": False,
            "emergency_queue_11_sent": False,
            "emergency_queue_21_sent": False,
        }

    # Emergency alerts are independent of schedule changes and have their own persistent deduplication.
    emergency_changed = process_emergency_status(payload, old_state)

    log.info("Parsed schedules for all available queues in %s", REGION_ID)
    # Log raw queue 1.2 source data (today/tomorrow) for diagnosis.
    raw_schedule = find_region(payload).get("schedule") or {}
    today_diag = payload.get("date_today") or datetime.now(KYIV_TZ).date().isoformat()
    tomorrow_diag = payload.get("date_tomorrow") or (datetime.fromisoformat(today_diag).date() + timedelta(days=1)).isoformat()
    for raw_queue, queue_days in raw_schedule.items():
        if queue_label(raw_queue) == "1.2":
            for diag_date in (today_diag, tomorrow_diag):
                log.info("RAW_QUEUE_SCHEDULE queue=1.2 date=%s data=%s", diag_date, json.dumps((queue_days or {}).get(diag_date), ensure_ascii=False, sort_keys=True))
    log.info("QUEUE_12_SCHEDULE_PUBLISH_ENABLED=%s", QUEUE_12_SCHEDULE_PUBLISH_ENABLED)

    # Upcoming event alerts are independent of whether the overall schedule changed.
    sent_alerts, _ = send_upcoming_event_alerts(payload, old_state)
    if first_run:
        # Seed all dedicated queue channels; keep main-channel initial-post behavior unchanged.
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if QUEUE_12_SCHEDULE_PUBLISH_ENABLED:
            if tomorrow_heading in message_12:
                today_part_12, tomorrow_part_12 = message_12.split(tomorrow_heading, 1)
                if today_part_12.strip():
                    send_message(add_update_time(today_part_12.strip()), chat_id=QUEUE_12_CHAT_ID)
                tomorrow_part_12 = (tomorrow_heading + tomorrow_part_12).strip()
                if tomorrow_part_12:
                    send_message(add_update_time(tomorrow_part_12), chat_id=QUEUE_12_CHAT_ID)
            else:
                send_message(add_update_time(message_12), chat_id=QUEUE_12_CHAT_ID)
            old_state["queue_12_bootstrap_sent"] = True
            old_state["queue_12_published_date"] = datetime.now(KYIV_TZ).date().isoformat()
            if tomorrow_heading in message_12:
                old_state["queue_12_tomorrow_published_date"] = payload.get("date_tomorrow")
        else:
            log.warning("Queue 1.2 schedule publication paused; diagnostic data logged")

        for queue_message, queue_chat_id, queue_key, queue_hash in (
            (message_32, QUEUE_32_CHAT_ID, "32", new_hash_32),
            (message_11, QUEUE_11_CHAT_ID, "11", new_hash_11),
            (message_21, QUEUE_21_CHAT_ID, "21", new_hash_21),
        ):
            if queue_message.strip():
                if tomorrow_heading in queue_message:
                    today_part, tomorrow_part = queue_message.split(tomorrow_heading, 1)
                    if today_part.strip():
                        send_message(add_update_time(today_part.strip()), chat_id=queue_chat_id)
                    tomorrow_part = (tomorrow_heading + tomorrow_part).strip()
                    if tomorrow_part:
                        send_message(add_update_time(tomorrow_part), chat_id=queue_chat_id)
                else:
                    send_message(add_update_time(queue_message), chat_id=queue_chat_id)
            old_state[f"queue_{queue_key}_hash"] = queue_hash
            old_state[f"queue_{queue_key}_message"] = queue_message
            old_state[f"queue_{queue_key}_bootstrap_sent"] = True
            old_state[f"queue_{queue_key}_published_date"] = datetime.now(KYIV_TZ).date().isoformat()
            if tomorrow_heading in queue_message:
                old_state[f"queue_{queue_key}_tomorrow_published_date"] = payload.get("date_tomorrow")

        save_state(new_hash, message, old_state, sent_alerts, new_hash_12, message_12)
        log.info("Initial schedule baseline saved; queue 1.2, 3.2, 1.1 and 2.1 schedules published")
        return

    # Publish queue 1.2 whenever its actual addressable schedule blocks change.
    # Compare the queue-specific message against queue 1.2 blocks extracted from the
    # previous full-channel message; do not infer changes from the global hash.
    schedule_today = payload.get("date_today") or datetime.now(KYIV_TZ).date().isoformat()
    old_hash_12 = old_state.get("queue_12_hash")
    # Older state files may not contain queue_12_message yet. Fall back to the
    # last full schedule message, then compare only queue 1.2 blocks.
    previous_queue_message = old_state.get("queue_12_message") or old_state.get("message") or ""
    queue_12_message_sent = False
    # One-time recovery publication: after enabling the dedicated channel, send its
    # current schedule once even if the stored hash says "unchanged".
    today_publish_date = datetime.now(KYIV_TZ).date().isoformat()
    needs_queue_12_bootstrap = (
        not old_state.get("queue_12_bootstrap_sent", False)
        or old_state.get("queue_12_published_date") != today_publish_date
    )
    if QUEUE_12_SCHEDULE_PUBLISH_ENABLED and needs_queue_12_bootstrap:
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_12:
            today_part_12, tomorrow_part_12 = message_12.split(tomorrow_heading, 1)
            if today_part_12.strip():
                send_message(add_update_time(today_part_12.strip()), chat_id=QUEUE_12_CHAT_ID)
            tomorrow_part_12 = (tomorrow_heading + tomorrow_part_12).strip()
            if tomorrow_part_12:
                send_message(add_update_time(tomorrow_part_12), chat_id=QUEUE_12_CHAT_ID)
        else:
            send_message(add_update_time(message_12), chat_id=QUEUE_12_CHAT_ID)
        old_state["queue_12_bootstrap_sent"] = True
        old_state["queue_12_published_date"] = today_publish_date
        tomorrow_date_for_state = payload.get("date_tomorrow")
        if tomorrow_heading in message_12 and tomorrow_date_for_state:
            old_state["queue_12_tomorrow_published_date"] = tomorrow_date_for_state
        queue_12_message_sent = True
        log.info("Queue 1.2 recovery/current-day schedule published (published_date=%s)", today_publish_date)
    elif QUEUE_12_SCHEDULE_PUBLISH_ENABLED and (old_hash_12 != new_hash_12 or previous_queue_message != message_12):
        old_blocks_12 = extract_queue_blocks(previous_queue_message)
        new_blocks_12 = extract_queue_blocks(message_12)
        old_queue_blocks = {date: body for (queue, date), body in old_blocks_12.items() if queue == "1.2"}
        new_queue_blocks = {date: body for (queue, date), body in new_blocks_12.items() if queue == "1.2"}
        # A hash can differ because an outage interval ended and disappeared from
        # today's rendered message. Publish only if remaining intervals or future dates changed.
        actual_change_12 = queue_schedule_has_real_changes(
            previous_queue_message, message_12, schedule_today
        )

        # If the queue-specific rendered schedule/hash changed, publish to the
        # dedicated channel. Do not let the "real changes" filter suppress a genuine
        # queue 1.2 update that the main channel already considers publishable.
        if actual_change_12:
            # Keep queue 1.2's existing schedule flow, but mark today's real interval changes
            # using the same 🚨 Было -> Стало format as the main channel.
            previous_message = previous_queue_message
            changed_message_12 = build_schedule_with_changes(previous_message, message_12, schedule_today)
            tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
            if tomorrow_heading in changed_message_12:
                today_part_12, tomorrow_part_12 = changed_message_12.split(tomorrow_heading, 1)
                today_part_12 = today_part_12.strip()
                tomorrow_part_12 = (tomorrow_heading + tomorrow_part_12).strip()
                if today_part_12:
                    send_message(add_update_time(today_part_12), chat_id=QUEUE_12_CHAT_ID)
                if tomorrow_part_12:
                    send_message(add_update_time(tomorrow_part_12), chat_id=QUEUE_12_CHAT_ID)
            else:
                send_message(add_update_time(changed_message_12), chat_id=QUEUE_12_CHAT_ID)
            tomorrow_date_for_state = payload.get("date_tomorrow")
            if tomorrow_date_for_state:
                old_state["queue_12_tomorrow_published_date"] = tomorrow_date_for_state
            queue_12_message_sent = True
            log.info("Queue 1.2 schedule changed; published change-marked update (old blocks=%s, new blocks=%s)",
                     old_queue_blocks, new_queue_blocks)
        else:
            log.info("Queue 1.2 schedule unchanged; duplicate post suppressed")
    # Publish the tomorrow section to the dedicated queue 1.2 channel once per target date,
    # even when tomorrow has no outages and the schedule hash is unchanged.
    tomorrow_publish_date = (datetime.now(KYIV_TZ).date() + timedelta(days=1)).isoformat()
    if QUEUE_12_SCHEDULE_PUBLISH_ENABLED and tomorrow_publish_date and (
        old_state.get("queue_12_tomorrow_published_date") != tomorrow_publish_date
        or "📅 ГРАФІК НА ЗАВТРА" not in (old_state.get("queue_12_message") or "")
    ):
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_12:
            _, tomorrow_part_12 = message_12.split(tomorrow_heading, 1)
            tomorrow_part_12 = (tomorrow_heading + tomorrow_part_12).strip()
            if tomorrow_part_12:
                send_message(add_update_time(tomorrow_part_12), chat_id=QUEUE_12_CHAT_ID)
                old_state["queue_12_tomorrow_published_date"] = tomorrow_publish_date
                queue_12_message_sent = True
                log.info("Queue 1.2 tomorrow schedule published (date=%s), including no-outage schedules", tomorrow_publish_date)
        else:
            log.warning("Queue 1.2 tomorrow section not found in rendered message (date=%s)", tomorrow_publish_date)

    # Queue 3.2 has its own schedule state and publication flow.
    old_hash_32 = old_state.get("queue_32_hash")
    previous_queue_32_message = old_state.get("queue_32_message") or ""
    queue_32_message_sent = False
    today_publish_date_32 = datetime.now(KYIV_TZ).date().isoformat()
    needs_queue_32_bootstrap = (
        not old_state.get("queue_32_bootstrap_sent", False)
        or old_state.get("queue_32_published_date") != today_publish_date_32
    )
    if needs_queue_32_bootstrap and message_32.strip():
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_32:
            today_part_32, tomorrow_part_32 = message_32.split(tomorrow_heading, 1)
            if today_part_32.strip():
                send_message(add_update_time(today_part_32.strip()), chat_id=QUEUE_32_CHAT_ID)
            tomorrow_part_32 = (tomorrow_heading + tomorrow_part_32).strip()
            if tomorrow_part_32:
                send_message(add_update_time(tomorrow_part_32), chat_id=QUEUE_32_CHAT_ID)
        else:
            send_message(add_update_time(message_32), chat_id=QUEUE_32_CHAT_ID)
        old_state["queue_32_bootstrap_sent"] = True
        old_state["queue_32_published_date"] = today_publish_date_32
        old_state["queue_32_tomorrow_published_date"] = payload.get("date_tomorrow")
        queue_32_message_sent = True
        log.info("Queue 3.2 current schedule published")
    elif old_hash_32 != new_hash_32 or previous_queue_32_message != message_32:
        if queue_32_schedule_has_real_changes(previous_queue_32_message, message_32, schedule_today):
            changed_message_32 = build_schedule_with_changes(previous_queue_32_message, message_32, schedule_today)
            tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
            if tomorrow_heading in changed_message_32:
                today_part_32, tomorrow_part_32 = changed_message_32.split(tomorrow_heading, 1)
                if today_part_32.strip():
                    send_message(add_update_time(today_part_32.strip()), chat_id=QUEUE_32_CHAT_ID)
                tomorrow_part_32 = (tomorrow_heading + tomorrow_part_32).strip()
                if tomorrow_part_32:
                    send_message(add_update_time(tomorrow_part_32), chat_id=QUEUE_32_CHAT_ID)
            else:
                send_message(add_update_time(changed_message_32), chat_id=QUEUE_32_CHAT_ID)
            queue_32_message_sent = True
            if tomorrow_heading in changed_message_32:
                old_state["queue_32_tomorrow_published_date"] = payload.get("date_tomorrow")
            log.info("Queue 3.2 schedule change published")
    tomorrow_publish_date_32 = (datetime.now(KYIV_TZ).date() + timedelta(days=1)).isoformat()
    if (old_state.get("queue_32_tomorrow_published_date") != tomorrow_publish_date_32
            or "📅 ГРАФІК НА ЗАВТРА" not in (old_state.get("queue_32_message") or "")):
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_32:
            _, tomorrow_part_32 = message_32.split(tomorrow_heading, 1)
            tomorrow_part_32 = (tomorrow_heading + tomorrow_part_32).strip()
            if tomorrow_part_32:
                send_message(add_update_time(tomorrow_part_32), chat_id=QUEUE_32_CHAT_ID)
                old_state["queue_32_tomorrow_published_date"] = tomorrow_publish_date_32
                queue_32_message_sent = True

    # Queue 1.1 has independent schedule state and publication, mirroring queue 3.2.
    old_hash_11 = old_state.get("queue_11_hash")
    previous_queue_11_message = old_state.get("queue_11_message") or ""
    queue_11_message_sent = False
    today_publish_date_11 = datetime.now(KYIV_TZ).date().isoformat()
    needs_queue_11_bootstrap = (
        not old_state.get("queue_11_bootstrap_sent", False)
        or old_state.get("queue_11_published_date") != today_publish_date_11
    )
    if needs_queue_11_bootstrap and message_11.strip():
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_11:
            today_part_11, tomorrow_part_11 = message_11.split(tomorrow_heading, 1)
            if today_part_11.strip():
                send_message(add_update_time(today_part_11.strip()), chat_id=QUEUE_11_CHAT_ID)
            tomorrow_part_11 = (tomorrow_heading + tomorrow_part_11).strip()
            if tomorrow_part_11:
                send_message(add_update_time(tomorrow_part_11), chat_id=QUEUE_11_CHAT_ID)
        else:
            send_message(add_update_time(message_11), chat_id=QUEUE_11_CHAT_ID)
        old_state["queue_11_bootstrap_sent"] = True
        old_state["queue_11_published_date"] = today_publish_date_11
        old_state["queue_11_tomorrow_published_date"] = payload.get("date_tomorrow")
        queue_11_message_sent = True
        log.info("Queue 1.1 current schedule published")
    elif old_hash_11 != new_hash_11 or previous_queue_11_message != message_11:
        if queue_11_schedule_has_real_changes(previous_queue_11_message, message_11, schedule_today):
            changed_message_11 = build_schedule_with_changes(previous_queue_11_message, message_11, schedule_today)
            tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
            if tomorrow_heading in changed_message_11:
                today_part_11, tomorrow_part_11 = changed_message_11.split(tomorrow_heading, 1)
                if today_part_11.strip():
                    send_message(add_update_time(today_part_11.strip()), chat_id=QUEUE_11_CHAT_ID)
                tomorrow_part_11 = (tomorrow_heading + tomorrow_part_11).strip()
                if tomorrow_part_11:
                    send_message(add_update_time(tomorrow_part_11), chat_id=QUEUE_11_CHAT_ID)
            else:
                send_message(add_update_time(changed_message_11), chat_id=QUEUE_11_CHAT_ID)
            queue_11_message_sent = True
            if tomorrow_heading in changed_message_11:
                old_state["queue_11_tomorrow_published_date"] = payload.get("date_tomorrow")
            log.info("Queue 1.1 schedule change published")
    tomorrow_publish_date_11 = (datetime.now(KYIV_TZ).date() + timedelta(days=1)).isoformat()
    if (old_state.get("queue_11_tomorrow_published_date") != tomorrow_publish_date_11
            or "📅 ГРАФІК НА ЗАВТРА" not in (old_state.get("queue_11_message") or "")):
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_11:
            _, tomorrow_part_11 = message_11.split(tomorrow_heading, 1)
            tomorrow_part_11 = (tomorrow_heading + tomorrow_part_11).strip()
            if tomorrow_part_11:
                send_message(add_update_time(tomorrow_part_11), chat_id=QUEUE_11_CHAT_ID)
                old_state["queue_11_tomorrow_published_date"] = tomorrow_publish_date_11
                queue_11_message_sent = True


    # Queue 2.1 has independent schedule state and publication, mirroring queue 3.2.
    old_hash_21 = old_state.get("queue_21_hash")
    previous_queue_21_message = old_state.get("queue_21_message") or ""
    queue_21_message_sent = False
    today_publish_date_21 = datetime.now(KYIV_TZ).date().isoformat()
    needs_queue_21_bootstrap = (
        not old_state.get("queue_21_bootstrap_sent", False)
        or old_state.get("queue_21_published_date") != today_publish_date_21
    )
    if needs_queue_21_bootstrap and message_21.strip():
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_21:
            today_part_21, tomorrow_part_21 = message_21.split(tomorrow_heading, 1)
            if today_part_21.strip():
                send_message(add_update_time(today_part_21.strip()), chat_id=QUEUE_21_CHAT_ID)
            tomorrow_part_21 = (tomorrow_heading + tomorrow_part_21).strip()
            if tomorrow_part_21:
                send_message(add_update_time(tomorrow_part_21), chat_id=QUEUE_21_CHAT_ID)
        else:
            send_message(add_update_time(message_21), chat_id=QUEUE_21_CHAT_ID)
        old_state["queue_21_bootstrap_sent"] = True
        old_state["queue_21_published_date"] = today_publish_date_21
        old_state["queue_21_tomorrow_published_date"] = payload.get("date_tomorrow")
        queue_21_message_sent = True
        log.info("Queue 2.1 current schedule published")
    elif old_hash_21 != new_hash_21 or previous_queue_21_message != message_21:
        if queue_21_schedule_has_real_changes(previous_queue_21_message, message_21, schedule_today):
            changed_message_21 = build_schedule_with_changes(previous_queue_21_message, message_21, schedule_today)
            tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
            if tomorrow_heading in changed_message_21:
                today_part_21, tomorrow_part_21 = changed_message_21.split(tomorrow_heading, 1)
                if today_part_21.strip():
                    send_message(add_update_time(today_part_21.strip()), chat_id=QUEUE_21_CHAT_ID)
                tomorrow_part_21 = (tomorrow_heading + tomorrow_part_21).strip()
                if tomorrow_part_21:
                    send_message(add_update_time(tomorrow_part_21), chat_id=QUEUE_21_CHAT_ID)
            else:
                send_message(add_update_time(changed_message_21), chat_id=QUEUE_21_CHAT_ID)
            queue_21_message_sent = True
            if tomorrow_heading in changed_message_21:
                old_state["queue_21_tomorrow_published_date"] = payload.get("date_tomorrow")
            log.info("Queue 2.1 schedule change published")
    tomorrow_publish_date_21 = (datetime.now(KYIV_TZ).date() + timedelta(days=1)).isoformat()
    if (old_state.get("queue_21_tomorrow_published_date") != tomorrow_publish_date_21
            or "📅 ГРАФІК НА ЗАВТРА" not in (old_state.get("queue_21_message") or "")):
        tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
        if tomorrow_heading in message_21:
            _, tomorrow_part_21 = message_21.split(tomorrow_heading, 1)
            tomorrow_part_21 = (tomorrow_heading + tomorrow_part_21).strip()
            if tomorrow_part_21:
                send_message(add_update_time(tomorrow_part_21), chat_id=QUEUE_21_CHAT_ID)
                old_state["queue_21_tomorrow_published_date"] = tomorrow_publish_date_21
                queue_21_message_sent = True

    old_state["queue_11_hash"] = new_hash_11
    old_state["queue_11_message"] = message_11
    old_state["queue_21_hash"] = new_hash_21
    old_state["queue_21_message"] = message_21
    old_state["queue_32_hash"] = new_hash_32
    old_state["queue_32_message"] = message_32
    # Main-channel schedule handling remains independent of both dedicated channels.
    if old_state["hash"] == new_hash:
        if (old_state.get("message") != message or old_state.get("legacy")
                or sent_alerts != old_state.get("sent_alerts", [])
                or old_hash_12 != new_hash_12 or emergency_changed or queue_12_message_sent
                or queue_32_message_sent or old_hash_32 != new_hash_32
                or queue_11_message_sent or old_hash_11 != new_hash_11
                or queue_21_message_sent or old_hash_21 != new_hash_21):
            save_state(new_hash, message, old_state, sent_alerts, new_hash_12,
                       message_12 if queue_12_message_sent else None)
        log.info("Schedule unchanged in main channel; no main schedule update sent")
        return

    old_message = old_state.get("message")
    schedule_today = payload.get("date_today") or datetime.now(KYIV_TZ).date().isoformat()
    schedule_with_changes = build_schedule_with_changes(old_message, message, schedule_today)
    tomorrow_heading = "📅 ГРАФІК НА ЗАВТРА"
    if tomorrow_heading in schedule_with_changes:
        today_part, tomorrow_part = schedule_with_changes.split(tomorrow_heading, 1)
        today_part = today_part.strip()
        tomorrow_part = (tomorrow_heading + tomorrow_part).strip()
        if today_part:
            send_message(add_update_time(today_part))
        if tomorrow_part:
            send_message(add_update_time(tomorrow_part))
    else:
        send_message(add_update_time(schedule_with_changes))

    # Save only after all required schedule posts were sent successfully.
    save_state(new_hash, message, old_state, sent_alerts, new_hash_12,
               message_12 if queue_12_message_sent else None)
    log.info("Main schedule update published; state saved")


class HealthHandler(BaseHTTPRequestHandler):
    def _respond_health(self, include_body):
        if self.path not in ("/", "/health"):
            self.send_response(404)
            self.end_headers()
            return

        body = b"all-light-bot is running"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self):
        self._respond_health(include_body=True)

    def do_HEAD(self):
        self._respond_health(include_body=False)

    def log_message(self, format_string, *args):
        log.info("HTTP %s - %s", self.address_string(), format_string % args)


def seconds_until_next_run(now):
    """Check every 15 minutes around the clock so upcoming-event alerts are not skipped overnight."""
    return 15 * 60


def run_scheduler():
    while True:
        try:
            process()
        except Exception:
            log.exception("Schedule check failed; keeping service alive for the next attempt")

        now = datetime.now(KYIV_TZ)
        delay = seconds_until_next_run(now)
        log.info("Next schedule check in %.0f seconds", delay)
        time.sleep(delay)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, name="health-server", daemon=True).start()
    log.info("Health endpoint listening on port %s", port)
    run_scheduler()