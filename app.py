"""Remote Work Buddy - a Slack bot that tracks work time, schedules breaks,
sends reminders and analyzes productivity.

Everything is driven by one slash command:  /buddy <subcommand>
"""
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("buddy")

DB_PATH = os.environ.get("BUDDY_DB", "buddy.db")
DEFAULT_INTERVAL, DEFAULT_BREAK = 50, 10  # minutes

app = App(token=os.environ["SLACK_BOT_TOKEN"])
scheduler = BackgroundScheduler(timezone="UTC")


# --------------------------------------------------------------------- DB
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions(
                id INTEGER PRIMARY KEY, user_id TEXT, start_ts REAL, end_ts REAL);
            CREATE TABLE IF NOT EXISTS breaks(
                id INTEGER PRIMARY KEY, user_id TEXT, ts REAL);
            CREATE TABLE IF NOT EXISTS reminders(
                id INTEGER PRIMARY KEY, user_id TEXT, text TEXT,
                due_ts REAL, sent INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS settings(
                user_id TEXT PRIMARY KEY, interval_min INTEGER, break_min INTEGER);
            """
        )


def get_settings(uid):
    with db() as con:
        r = con.execute("SELECT * FROM settings WHERE user_id=?", (uid,)).fetchone()
    return (r["interval_min"], r["break_min"]) if r else (DEFAULT_INTERVAL, DEFAULT_BREAK)


def set_settings(uid, interval, brk):
    with db() as con:
        con.execute(
            "INSERT INTO settings VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE "
            "SET interval_min=excluded.interval_min, break_min=excluded.break_min",
            (uid, interval, brk),
        )


def active_session(uid):
    with db() as con:
        return con.execute(
            "SELECT * FROM sessions WHERE user_id=? AND end_ts IS NULL", (uid,)
        ).fetchone()


def last_break_or_start(uid):
    s = active_session(uid)
    if not s:
        return None
    with db() as con:
        r = con.execute(
            "SELECT MAX(ts) m FROM breaks WHERE user_id=? AND ts>=?", (uid, s["start_ts"])
        ).fetchone()
    return max(s["start_ts"], r["m"] or 0)


# ---------------------------------------------------------------- helpers
def fmt(seconds):
    m = int(seconds // 60)
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def user_tz(client, uid):
    try:
        return ZoneInfo(client.users_info(user=uid)["user"].get("tz") or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def parse_duration(s):
    m = re.fullmatch(r"(\d+)\s*([mh])", s.strip().lower())
    if not m:
        return None
    n = int(m.group(1))
    return n * 60 if m.group(2) == "m" else n * 3600


def dm(uid, text, blocks=None):
    app.client.chat_postMessage(channel=uid, text=text, blocks=blocks)


# --------------------------------------------------------------- scheduler
def schedule_breaks(uid):
    interval, _ = get_settings(uid)
    scheduler.add_job(
        send_break_reminder, "interval", minutes=interval,
        args=[uid], id=f"break:{uid}", replace_existing=True,
    )


def cancel_breaks(uid):
    if scheduler.get_job(f"break:{uid}"):
        scheduler.remove_job(f"break:{uid}")


def send_break_reminder(uid):
    ref = last_break_or_start(uid)
    if ref is None:
        cancel_breaks(uid)
        return
    _, brk = get_settings(uid)
    text = f"☕ You've been working for {fmt(time.time() - ref)}. Time for a {brk}-minute break!"
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {
            "type": "actions",
            "elements": [
                {"type": "button", "action_id": "break_taken", "style": "primary",
                 "text": {"type": "plain_text", "text": "Taking a break"}},
                {"type": "button", "action_id": "break_snooze",
                 "text": {"type": "plain_text", "text": "Snooze 10 min"}},
            ],
        },
    ]
    dm(uid, text, blocks)


def schedule_reminder(rid, uid, text, due_ts):
    run = datetime.fromtimestamp(max(due_ts, time.time() + 2), tz=timezone.utc)
    scheduler.add_job(fire_reminder, "date", run_date=run, args=[rid, uid, text], id=f"rem:{rid}")


def fire_reminder(rid, uid, text):
    dm(uid, f"🔔 Reminder: {text}")
    with db() as con:
        con.execute("UPDATE reminders SET sent=1 WHERE id=?", (rid,))


def restore_jobs():
    with db() as con:
        for r in con.execute("SELECT user_id FROM sessions WHERE end_ts IS NULL"):
            schedule_breaks(r["user_id"])
        for r in con.execute("SELECT * FROM reminders WHERE sent=0"):
            schedule_reminder(r["id"], r["user_id"], r["text"], r["due_ts"])


# -------------------------------------------------------------- analytics
def compute(uid, start, end):
    """Clipped work stats for [start, end) as UTC timestamps."""
    now = time.time()
    total, longest, n = 0.0, 0.0, 0
    with db() as con:
        rows = con.execute(
            "SELECT start_ts, end_ts FROM sessions WHERE user_id=? "
            "AND start_ts<? AND COALESCE(end_ts, ?)>?",
            (uid, end, now, start),
        ).fetchall()
        breaks = con.execute(
            "SELECT COUNT(*) c FROM breaks WHERE user_id=? AND ts>=? AND ts<?",
            (uid, start, end),
        ).fetchone()["c"]
    for r in rows:
        d = min(r["end_ts"] or now, end) - max(r["start_ts"], start)
        if d > 0:
            total += d
            longest = max(longest, d)
            n += 1
    return {"total": total, "longest": longest, "sessions": n, "breaks": breaks}


def midnight(tz, days_back=0):
    d = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return (d - timedelta(days=days_back)).timestamp()


def tips(stats, interval):
    out = []
    hours = stats["total"] / 3600
    expected = hours * 60 / interval
    if stats["longest"] > 2 * 3600 and stats["breaks"] == 0:
        out.append("You had a 2h+ stretch with no break. Try shorter focus blocks.")
    elif expected >= 1 and stats["breaks"] < expected * 0.5:
        out.append(f"You took {stats['breaks']} break(s); about {round(expected)} would match your {interval}-min rhythm.")
    if hours > 9:
        out.append("Long day! Make sure you log off on time tomorrow.")
    if 0 < hours < 2:
        out.append("Light day so far. Try one focused block next.")
    return out or ["Nice balance of focus and rest. Keep it up!"]


def report(client, uid, period):
    tz = user_tz(client, uid)
    interval, _ = get_settings(uid)
    if period == "week":
        days = [(midnight(tz, i), midnight(tz, i - 1)) for i in range(6, -1, -1)]
        lines, tot = [], {"total": 0, "longest": 0, "sessions": 0, "breaks": 0}
        for s, e in days:
            st = compute(uid, s, e)
            for k in ("total", "sessions", "breaks"):
                tot[k] += st[k]
            tot["longest"] = max(tot["longest"], st["longest"])
            label = datetime.fromtimestamp(s, tz).strftime("%a")
            lines.append(f"`{label}` {'█' * int(st['total'] // 1800)} {fmt(st['total'])}")
        head = f"*Last 7 days*: {fmt(tot['total'])} worked, {tot['sessions']} sessions, {tot['breaks']} breaks"
        return head + "\n" + "\n".join(lines) + "\n\n💡 " + "\n💡 ".join(tips(tot, interval))
    st = compute(uid, midnight(tz), midnight(tz, -1))
    avg = fmt(st["total"] / st["sessions"]) if st["sessions"] else "-"
    return (
        f"*Today*: {fmt(st['total'])} worked\n"
        f"• Sessions: {st['sessions']} (avg {avg}, longest {fmt(st['longest'])})\n"
        f"• Breaks taken: {st['breaks']}\n\n💡 " + "\n💡 ".join(tips(st, interval))
    )


# --------------------------------------------------------------- commands
HELP = (
    "*Remote Work Buddy*\n"
    "`/buddy start` - start tracking work (break reminders begin)\n"
    "`/buddy stop` - stop tracking\n"
    "`/buddy status` - current session info\n"
    "`/buddy break <every_min> [break_min]` - set break schedule (default 50/10)\n"
    "`/buddy remind <30m|2h> <text>` - one-off reminder\n"
    "`/buddy report [today|week]` - productivity analysis"
)


@app.command("/buddy")
def buddy(ack, respond, command, client):
    ack()
    uid = command["user_id"]
    parts = (command.get("text") or "").strip().split(maxsplit=2)
    cmd = parts[0].lower() if parts else "help"

    if cmd == "start":
        if active_session(uid):
            return respond("You're already tracking. Use `/buddy status`.")
        with db() as con:
            con.execute("INSERT INTO sessions(user_id,start_ts) VALUES(?,?)", (uid, time.time()))
        schedule_breaks(uid)
        interval, brk = get_settings(uid)
        respond(f"▶️ Tracking started. I'll nudge you every {interval} min for a {brk}-min break.")

    elif cmd == "stop":
        s = active_session(uid)
        if not s:
            return respond("No active session. Start one with `/buddy start`.")
        with db() as con:
            con.execute("UPDATE sessions SET end_ts=? WHERE id=?", (time.time(), s["id"]))
        cancel_breaks(uid)
        respond(f"⏹️ Session ended: {fmt(time.time() - s['start_ts'])}.\n\n" + report(client, uid, "today"))

    elif cmd == "status":
        s = active_session(uid)
        if not s:
            return respond("Not tracking right now.")
        since = time.time() - last_break_or_start(uid)
        respond(f"🟢 Working for {fmt(time.time() - s['start_ts'])} (last break {fmt(since)} ago).")

    elif cmd == "break":
        try:
            interval = int(parts[1])
            brk = int(parts[2]) if len(parts) > 2 else DEFAULT_BREAK
            assert 5 <= interval <= 240 and 1 <= brk <= 60
        except Exception:
            return respond("Usage: `/buddy break <every_min 5-240> [break_min 1-60]`")
        set_settings(uid, interval, brk)
        if active_session(uid):
            schedule_breaks(uid)
        respond(f"✅ Break reminder every {interval} min, {brk}-min breaks.")

    elif cmd == "remind":
        secs = parse_duration(parts[1]) if len(parts) > 1 else None
        if secs is None or len(parts) < 3:
            return respond("Usage: `/buddy remind 30m Stretch your legs`")
        due = time.time() + secs
        with db() as con:
            rid = con.execute(
                "INSERT INTO reminders(user_id,text,due_ts) VALUES(?,?,?)", (uid, parts[2], due)
            ).lastrowid
        schedule_reminder(rid, uid, parts[2], due)
        respond(f"⏰ Okay, I'll remind you in {parts[1]}.")

    elif cmd == "report":
        period = parts[1].lower() if len(parts) > 1 else "today"
        respond(report(client, uid, "week" if period == "week" else "today"))

    else:
        respond(HELP)


@app.action("break_taken")
def break_taken(ack, body, respond):
    ack()
    uid = body["user"]["id"]
    _, brk = get_settings(uid)
    with db() as con:
        con.execute("INSERT INTO breaks(user_id,ts) VALUES(?,?)", (uid, time.time()))
    run = datetime.now(timezone.utc) + timedelta(minutes=brk)
    scheduler.add_job(dm, "date", run_date=run, args=[uid, "⏰ Break's over. Ready to get back to it?"])
    respond(replace_original=True, text=f"☕ Enjoy your break! I'll ping you in {brk} min.")


@app.action("break_snooze")
def break_snooze(ack, body, respond):
    ack()
    uid = body["user"]["id"]
    run = datetime.now(timezone.utc) + timedelta(minutes=10)
    scheduler.add_job(send_break_reminder, "date", run_date=run, args=[uid])
    respond(replace_original=True, text="😴 Snoozed for 10 minutes.")


if __name__ == "__main__":
    init_db()
    scheduler.start()
    restore_jobs()
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
