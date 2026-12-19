import asyncio
import json
import logging
import os
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("power-schedule-bot")

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "1801693817")
GROUP = os.environ.get("POWER_GROUP", "3.2")
TZ = ZoneInfo("Europe/Kyiv")
SOURCE_URL = "https://api.loe.lviv.ua/api/menus?page=1&type=photo-grafic"
STATE_FILE = Path("bot_state.json")
POLL_SECONDS = 60
TELEGRAM_URL = f"https://api.telegram.org/bot{TOKEN}"


def local_now():
    return datetime.now(TZ)


def parse_date(text):
    match = re.search(r"\b(\d{2})\.(\d{2})\.(\d{4})\b", text)
    if not match:
        return None
    day, month, year = map(int, match.groups())
    return date(year, month, day)


def valid_time(value):
    try:
        hour, minute = map(int, value.split(":"))
        return 0 <= hour <= 23 and 0 <= minute <= 59
    except (ValueError, AttributeError):
        return False


def parse_schedule(html, wanted_group):
    soup = BeautifulSoup(html, "html.parser")
    # Preserve HTML block boundaries: flattening everything with spaces can
    # accidentally mix the times belonging to adjacent groups.
    text = soup.get_text("\n", strip=True)
    today = local_now().date()

    found_date = parse_date(text)
    if not found_date:
        raise ValueError("Не вдалося знайти дату графіка")
    if found_date != today:
        raise ValueError(
            f"API повернуло графік на {found_date:%d.%m.%Y}, а очікувалася дата {today:%d.%m.%Y}"
        )

    group_pattern = re.compile(
        rf"група\s*{re.escape(wanted_group)}(?!\d)",
        re.IGNORECASE,
    )
    group_match = group_pattern.search(text)
    if not group_match:
        raise ValueError(f"Не знайдено групу {wanted_group} у графіку")

    remaining = text[group_match.end():]
    next_group = re.search(r"група\s*\d+\.\d+", remaining, re.IGNORECASE)
    if next_group:
        remaining = remaining[:next_group.start()]

    # Accept only explicit outage ranges, not arbitrary clock values that may
    # appear in headings, notes, or neighboring table cells.
    ranges = re.findall(
        r"з\s*(\d{1,2}:\d{2})\s*до\s*(\d{1,2}:\d{2})",
        remaining,
        re.IGNORECASE,
    )
    intervals = []
    for start, end in ranges:
        start = start.zfill(5)
        end = end.zfill(5)
        if not valid_time(start) or not valid_time(end):
            continue
        start_minutes = int(start[:2]) * 60 + int(start[3:])
        end_minutes = int(end[:2]) * 60 + int(end[3:])
        if end_minutes > start_minutes:
            intervals.append((start, end))

    # Remove duplicates while preserving the source order.
    intervals = list(dict.fromkeys(intervals))
    return {
        "date": found_date.isoformat(),
        "intervals": intervals,
    }


def load_state():
    defaults = {
        "signature": None,
        "daily_sent": None,
        "reminders": [],
        "last_check": None,
    }
    try:
        stored = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            defaults.update(stored)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return defaults


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def schedule_text(schedule, heading):
    intervals = schedule["intervals"]
    if intervals:
        body = "\n".join(f"• {start}–{end}" for start, end in intervals)
    else:
        body = "За оприлюдненим графіком планових відключень для цієї групи не зазначено."
    schedule_date = date.fromisoformat(schedule["date"]).strftime("%d.%m.%Y")
    return f"⚡ {heading}\nГрупа {GROUP} · {schedule_date}\n{body}\n\nДжерело: Львівобленерго"


async def send_message(session, message):
    async with session.post(
        f"{TELEGRAM_URL}/sendMessage",
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_web_page_preview": True,
        },
        timeout=aiohttp.ClientTimeout(total=20),
    ) as response:
        data = await response.json()
        if response.status != 200 or not data.get("ok"):
            raise RuntimeError(f"Telegram API: {data}")
        log.info("Telegram повідомлення успішно доставлено: message_id=%s", data.get("result", {}).get("message_id"))


async def get_schedule(session):
    # Current LOE API returns a Hydra collection (sometimes a plain list).
    async with session.get(
        SOURCE_URL,
        headers={"Accept": "application/ld+json"},
        timeout=aiohttp.ClientTimeout(total=30),
    ) as response:
        response.raise_for_status()
        payload = await response.json(content_type=None)

    menus = payload.get("hydra:member") if isinstance(payload, dict) else payload
    if not isinstance(menus, list):
        raise ValueError("API Львівобленерго повернуло невідомий формат меню")
    menu = next((item for item in menus if isinstance(item, dict) and item.get("type") == "photo-grafic"), None)
    if menu is None:
        raise ValueError("У відповіді API немає меню photo-grafic")
    items = menu.get("menuItems") or []
    if not isinstance(items, list):
        raise ValueError("Поле menuItems має невідомий формат")

    today = local_now().date()
    errors = []
    for item in items:
        html = item.get("rawHtml") if isinstance(item, dict) else None
        if not isinstance(html, str) or not html.strip():
            continue
        try:
            schedule = parse_schedule(html, GROUP)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if date.fromisoformat(schedule["date"]) == today:
            log.info("Графік успішно отримано: дата=%s, група=%s, інтервалів=%d", schedule["date"], GROUP, len(schedule["intervals"]))
            return schedule
    detail = "; ".join(errors[-3:])
    raise ValueError("Не знайдено коректний графік на сьогодні для групи " + GROUP + ". Деталі: " + (detail or "у menuItems немає придатного rawHtml"))

async def monitor():
    state = load_state()
    async with aiohttp.ClientSession() as session:
        while True:
            now = local_now()
            try:
                schedule = await get_schedule(session)
                signature = json.dumps(
                    {"date": schedule["date"], "intervals": schedule["intervals"]},
                    sort_keys=True,
                )

                previous_signature = None
                if state["signature"] is not None:
                    try:
                        previous_signature = json.loads(state["signature"])
                    except (TypeError, json.JSONDecodeError):
                        previous_signature = None

                # A new calendar day is a new daily schedule, not an intraday change.
                if (
                    previous_signature
                    and previous_signature.get("date") == schedule["date"]
                    and signature != state["signature"]
                ):
                    await send_message(session, schedule_text(schedule, "Графік змінено"))
                    log.info("Надіслано повідомлення про зміну графіка: дата=%s", schedule["date"])
                state["signature"] = signature
                log.info("Моніторинг активний: дата=%s, група=%s, інтервали=%s", schedule["date"], GROUP, schedule["intervals"])

                today_key = now.date().isoformat()
                # Try to deliver today's full schedule as soon as it appears after
                # midnight. Since the monitor retries every minute, 09:00 is the
                # fallback deadline: the first successful fetch after 09:00 is sent.
                if now.time() >= time(0, 5) and state["daily_sent"] != today_key:
                    await send_message(
                        session,
                        schedule_text(schedule, "Повний графік відключень на сьогодні"),
                    )
                    state["daily_sent"] = today_key
                    save_state(state)
                    log.info(
                        "Повний графік надіслано: дата=%s, час_перевірки=%s",
                        today_key, now.strftime("%H:%M:%S"),
                    )
                elif state["daily_sent"] != today_key and now.time() < time(9, 0):
                    log.info(
                        "Очікується публікація графіка на сьогодні; наступна перевірка через %d секунд",
                        POLL_SECONDS,
                    )

                previous = (
                    datetime.fromisoformat(state["last_check"])
                    if state.get("last_check")
                    else now - timedelta(minutes=1)
                )
                schedule_day = date.fromisoformat(schedule["date"])
                for start, _end in schedule["intervals"]:
                    hour, minute = map(int, start.split(":"))
                    outage_start = datetime.combine(
                        schedule_day, time(hour, minute), TZ
                    )
                    reminder_at = outage_start - timedelta(minutes=30)
                    reminder_key = f"{schedule['date']}:{start}"

                    # If the service slept through the exact reminder minute,
                    # send it on the next successful poll, but never after outage start.
                    if (
                        reminder_at <= now < outage_start
                        and reminder_key not in state["reminders"]
                    ):
                        await send_message(
                            session,
                            "⏰ За графіком через 30 хвилин планове відключення.\n"
                            f"Група {GROUP}, початок о {start}.",
                        )
                        state["reminders"].append(reminder_key)
                        state["reminders"] = state["reminders"][-100:]
                        save_state(state)
                        log.info(
                            "Нагадування успішно надіслано: дата=%s, група=%s, початок=%s, запізнення_хв=%d",
                            schedule["date"], GROUP, start,
                            max(0, int((now - reminder_at).total_seconds() // 60)),
                        )

                state["last_check"] = now.isoformat()
                state["reminders"] = state["reminders"][-100:]
                save_state(state)

            except Exception:
                log.exception(
                    "Не вдалося отримати або обробити графік; сповіщення не надсилалися."
                )

            await asyncio.sleep(POLL_SECONDS)


async def health(_request):
    return web.json_response({"status": "ok", "group": GROUP})


async def start_background(app):
    app["monitor_task"] = asyncio.create_task(monitor())


async def stop_background(app):
    app["monitor_task"].cancel()
    await asyncio.gather(app["monitor_task"], return_exceptions=True)


app = web.Application()
app.router.add_get("/", health)
app.router.add_get("/health", health)
app.on_startup.append(start_background)
app.on_cleanup.append(stop_background)

if __name__ == "__main__":
    web.run_app(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "10000")),
    )
