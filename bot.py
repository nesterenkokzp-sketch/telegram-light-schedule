import asyncio
import json
import logging
import os
import re
from datetime import datetime, date, time, timedelta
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
SOURCE_URL = "https://api.loe.lviv.ua/api/menu_items/238"
STATE_FILE = Path("bot_state.json")
POLL_SECONDS = 60
TELEGRAM_URL = f"https://api.telegram.org/bot{TOKEN}"


def local_now():
    return datetime.now(TZ)


def parse_date(text):
    match = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    if not match:
        return None
    day, month, year = map(int, match.groups())
    return date(year, month, day)


def parse_intervals(line):
    # Example: Група 3.2. Електроенергії немає з 18:00 до 20:00, з 22:00 до 23:00.
    intervals = []
    for start, end in re.findall(r"з\s+(\d{2}:\d{2})\s+до\s+(\d{2}:\d{2})", line):
        sh, sm = map(int, start.split(":"))
        eh, em = map(int, end.split(":"))
        if sh > 24 or eh > 24 or sm > 59 or em > 59:
            continue
        intervals.append((start, end))
    return intervals


def parse_schedule(html, wanted_group):
    soup = BeautifulSoup(html, "html.parser")
    paragraphs = [p.get_text(" ", strip=True) for p in soup.select(".power-off__text p")]
    if not paragraphs:
        paragraphs = [x.strip() for x in soup.stripped_strings]

    schedules = []
    current_date = None
    current_updated = None
    current_groups = {}

    def save_section():
        if current_date and wanted_group in current_groups:
            schedules.append({
                "date": current_date.isoformat(),
                "updated_at": current_updated,
                "intervals": current_groups[wanted_group],
            })

    for line in paragraphs:
        if "Графік погодинних відключень" in line or re.search(r"\bна\s+\d{2}\.\d{2}\.\d{4}", line):
            found_date = parse_date(line)
            if found_date:
                save_section()
                current_date = found_date
                current_updated = None
                current_groups = {}
                continue

        if current_date and "станом на" in line:
            tm = re.search(r"станом на\s+(\d{2}:\d{2})\s+(\d{2}\.\d{2}\.\d{4})", line)
            if tm:
                current_updated = f"{tm.group(2)} {tm.group(1)}"
                continue

        if current_date and line.startswith("Група"):
            match = re.match(r"^Група\s+(\d\.\d)\.\s*(.*)$", line)
            if not match:
                continue
            group_id, detail = match.groups()
            if group_id == wanted_group:
                if "Електроенергія є" in detail:
                    current_groups[group_id] = []
                elif "Електроенергії немає" in detail:
                    current_groups[group_id] = parse_intervals(detail)
                else:
                    # Unknown wording: do not invent an empty schedule.
                    current_groups[group_id] = None

    save_section()
    today = local_now().date().isoformat()
    for item in schedules:
        if item["date"] == today and item["intervals"] is not None:
            return item
    raise ValueError(f"Не вдалося надійно прочитати графік групи {wanted_group} на сьогодні")


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"signature": None, "daily_sent": None, "reminders": [], "last_check": None}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def schedule_text(schedule, heading):
    intervals = schedule["intervals"]
    if intervals:
        body = "\n".join(f"• {start}–{end}" for start, end in intervals)
    else:
        body = "За оприлюдненим графіком планових відключень для цієї групи не зазначено."
    d = date.fromisoformat(schedule["date"]).strftime("%d.%m.%Y")
    return f"⚡ {heading}\nГрупа {GROUP} · {d}\n{body}\n\nДжерело: Львівобленерго"


async def send_message(session, text):
    async with session.post(
        f"{TELEGRAM_URL}/sendMessage",
        json={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": True},
        timeout=aiohttp.ClientTimeout(total=20),
    ) as response:
        data = await response.json()
        if response.status != 200 or not data.get("ok"):
            raise RuntimeError(f"Telegram API: {data}")


async def get_schedule(session):
    async def get_schedule(session):
    async with session.get(SOURCE_URL, timeout=aiohttp.ClientTimeout(total=30)) as response:
        response.raise_for_status()
        payload = await response.json(content_type=None)

    html = payload.get("rawHtml")
    if not isinstance(html, str) or not html.strip():
        raise ValueError("API Львівобленерго не повернуло rawHtml графіка")

    return parse_schedule(html, GROUP)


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
                if state["signature"] is not None and signature != state["signature"]:
                    await send_message(session, schedule_text(schedule, "Графік змінено"))
                state["signature"] = signature

                today_key = now.date().isoformat()
                if now.time() >= time(11, 0) and state["daily_sent"] != today_key:
                    await send_message(session, schedule_text(schedule, "Графік відключень на сьогодні"))
                    state["daily_sent"] = today_key

                # If a check is delayed, send a reminder when the 30-minute point
                # was crossed since the previous successful check.
                previous = datetime.fromisoformat(state["last_check"]) if state.get("last_check") else now - timedelta(minutes=1)
                for start, end in schedule["intervals"]:
                    hh, mm = map(int, start.split(":"))
                    outage_start = datetime.combine(date.fromisoformat(schedule["date"]), time(hh, mm), TZ)
                    reminder_at = outage_start - timedelta(minutes=30)
                    key = f'{schedule["date"]}:{start}'
                    if previous < reminder_at <= now and key not in state["reminders"]:
                        await send_message(
                            session,
                            f"⏰ За графіком через 30 хвилин планове відключення.\nГрупа {GROUP}, початок о {start}.",
                        )
                        state["reminders"].append(key)

                state["last_check"] = now.isoformat()
                # Keep state bounded.
                state["reminders"] = state["reminders"][-100:]
                save_state(state)
            except Exception:
                log.exception("Не вдалося отримати або обробити графік; сповіщення не надсилалися.")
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
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
