"""One pace for the whole Facebook account, shared by every brand and run (output/account_pace.json).

Why: until Dec 2026 the daily cap lived in each run's own workspace, so it never limited the account: 24,197 page
loads in 12 days, 2,200-4,800 a day, day and night, 11-17 s apart, and runs resumed after Facebook's warnings. The
account was then barred from writing reviews. This module keeps the load low and backs off at once:

  levels      warm-up 200 -> 400 -> 700 a day (a week each), then 1,500, then 2,000 after 2 quiet weeks
  window      page loads only inside the level's hours; one rest day a week
  sessions    30-60 min of work, then a 15-40 min break
  signals     soft (errors / empty pages)  -> pause 1 h
              throttle (feed stops loading) -> stop for the day, half the cap tomorrow, one level down;
                                               2 throttles in 7 days -> 72 h pause
              restricted (a feature barred)   -> 72 h of rest, then the warm-up from the start (no stop)
              login / checkpoint              -> hold: no page loads until someone logs in again / clears the
                                               check (auto_release() once the account is logged in), then 24 h
                                               of rest and the warm-up from the start

Pure Python, no imports from the package: the agent's REPL loads it next to agent_helpers.py, and the pipeline and
the queue read the same file. Every function takes `now` (epoch seconds) so tests can move the clock.
"""

import json
import os
import random
import tempfile
from datetime import datetime, timedelta

LEVELS = [
    {"name": "warmup1", "day": 200, "hour": 40, "gap": (25, 50), "window": (9, 22), "min_days": 7},
    {"name": "warmup2", "day": 400, "hour": 50, "gap": (25, 50), "window": (9, 22), "min_days": 7},
    {"name": "warmup3", "day": 700, "hour": 70, "gap": (20, 45), "window": (9, 22), "min_days": 7},
    {"name": "fast", "day": 1500, "hour": 120, "gap": (15, 30), "window": (8, 24), "min_days": 14},
    {"name": "max", "day": 2000, "hour": 150, "gap": (12, 25), "window": (7, 25), "min_days": None},  # 25 = 01:00
]
SESSION_S = (30 * 60, 60 * 60)   # work this long ...
BREAK_S = (15 * 60, 40 * 60)     # ... then rest this long
NEW_SESSION_GAP_S = 15 * 60      # no load for this long = the next load starts a new session
REST_WEEKDAY = 6                 # Sunday: no page loads
DAY_STARTS_AT_H = 4              # a day's counters run 04:00-04:00 (every window ends by 01:00)
SOFT_PAUSE_S = 3600
THROTTLE_REPEAT_DAYS, THROTTLE_REPEAT_PAUSE_S = 7, 72 * 3600
RELEASE_REST_S = 24 * 3600
RESTRICTED_REST_S = 72 * 3600
HOLD_KINDS = ("login", "checkpoint")
CHECKPOINT_MIN_HOLD_S = 24 * 3600   # a check is retried at most once a day, even when the account looks logged in
FILE_NAME = "account_pace.json"   # in output/


def new_state(now):
    return {"level": 0, "level_since": now, "day": None, "pages_day": 0, "hour_start": 0, "pages_hour": 0,
            "last": 0, "session_start": None, "session_len": 0, "resume_at": 0, "resume_reason": "", "hold": None,
            "halve_day": None, "signals": []}


def load(path, now):
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        return {**new_state(now), **st}
    except (OSError, ValueError):
        return new_state(now)


def save(path, st):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def level_of(st):
    return LEVELS[max(0, min(int(st.get("level") or 0), len(LEVELS) - 1))]


def day_key(now):
    return (datetime.fromtimestamp(now) - timedelta(hours=DAY_STARTS_AT_H)).date().isoformat()


def _windows(now, lv):
    """The level's work windows from yesterday on, as (start, end) epoch pairs; none on the rest day."""
    base = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for d in range(-1, 9):
        day = base + timedelta(days=d)
        if day.weekday() == REST_WEEKDAY:
            continue
        out.append(((day + timedelta(hours=lv["window"][0])).timestamp(),
                    (day + timedelta(hours=lv["window"][1])).timestamp()))
    return out


def next_open(now, lv, after_day=False):
    """When page loads may run: now if inside a window, else the next window's start. after_day: the first window
    of a later counting day (the daily cap is used up)."""
    for start, end in _windows(now, lv):
        if after_day and day_key(start) <= day_key(now):
            continue
        if end > now:
            return max(start, now)
    return now + 86400


def _pause(st, until, reason):
    if until > st.get("resume_at", 0):
        st["resume_at"], st["resume_reason"] = until, reason
    return {"ok": False, "state": "paused", "resume_at": st["resume_at"], "reason": st["resume_reason"] or reason}


def _maybe_level_up(st, now):
    lv = level_of(st)
    if lv["min_days"] is None or st["level"] >= len(LEVELS) - 1 or st.get("hold"):
        return
    quiet = not any(s["ts"] >= st["level_since"] for s in st.get("signals", []))
    if quiet and now - st["level_since"] >= lv["min_days"] * 86400:
        st["level"] += 1
        st["level_since"] = now


def cap_today(st, now):
    lv = level_of(st)
    return lv["day"] // 2 if st.get("halve_day") == day_key(now) else lv["day"]


def check(st, now, rnd=random):
    """May a page load now? Updates the counters and the session in st (save it after). Returns
    {'ok': True, 'gap': seconds to wait first} or {'ok': False, 'state': 'paused'|'hold', 'resume_at', 'reason'}."""
    if st.get("hold"):
        return {"ok": False, "state": "hold", "resume_at": None,
                "reason": f"Facebook сигнал ({st['hold']}) — чака потвърждение от потребителя"}
    if st.get("resume_at", 0) > now:
        return {"ok": False, "state": "paused", "resume_at": st["resume_at"], "reason": st.get("resume_reason", "")}
    _maybe_level_up(st, now)
    lv = level_of(st)
    if st.get("day") != day_key(now):
        st["day"], st["pages_day"] = day_key(now), 0
    opens = next_open(now, lv)
    if opens > now:
        st["session_start"] = None
        return _pause(st, opens, "извън работните часове" if datetime.fromtimestamp(now).weekday() != REST_WEEKDAY
                      else "почивен ден")
    if st["pages_day"] >= cap_today(st, now):
        st["session_start"] = None
        return _pause(st, next_open(now, lv, after_day=True), f"дневният лимит от {cap_today(st, now)} страници")
    if now - st.get("hour_start", 0) >= 3600:
        st["hour_start"], st["pages_hour"] = now, 0
    if st["pages_hour"] >= lv["hour"]:
        return _pause(st, st["hour_start"] + 3600, f"лимитът от {lv['hour']} страници на час")
    if st.get("session_start") is None or now - st.get("last", 0) >= NEW_SESSION_GAP_S:
        st["session_start"], st["session_len"] = now, rnd.uniform(*SESSION_S)
    elif now - st["session_start"] >= st["session_len"]:
        st["session_start"] = None
        return _pause(st, now + rnd.uniform(*BREAK_S), "почивка между сесиите")
    return {"ok": True, "gap": max(0.0, rnd.uniform(*lv["gap"]) - (now - st.get("last", 0)))}


def record_load(st, now):
    st["pages_day"] = st.get("pages_day", 0) + 1
    st["pages_hour"] = st.get("pages_hour", 0) + 1
    st["last"] = now


def record_signal(st, kind, now):
    """What Facebook showed: soft | throttle | login | checkpoint | restricted."""
    st["signals"] = [s for s in st.get("signals", []) if now - s["ts"] < 30 * 86400] + [{"ts": now, "kind": kind}]
    if kind == "soft":
        _pause(st, now + SOFT_PAUSE_S, "грешки / празни страници — пауза 1 ч")
    elif kind == "throttle":
        st["level"], st["level_since"] = max(0, int(st.get("level") or 0) - 1), now
        lv = level_of(st)
        tomorrow = next_open(now, lv, after_day=True)
        st["halve_day"] = day_key(tomorrow)
        recent = [s for s in st["signals"] if s["kind"] == "throttle" and now - s["ts"] < THROTTLE_REPEAT_DAYS * 86400]
        if len(recent) >= 2:
            _pause(st, max(tomorrow, now + THROTTLE_REPEAT_PAUSE_S), "второ ограничение за 7 дни — пауза 72 ч")
        else:
            _pause(st, tomorrow, "Facebook ограничи зареждането — край за днес")
    elif kind == "restricted":
        st["level"], st["level_since"], st["session_start"] = 0, now, None
        _pause(st, now + RESTRICTED_REST_S, "ограничение от Facebook — 72 ч почивка, после загряване")
    elif kind in HOLD_KINDS:
        st["hold"], st["hold_since"], st["level"], st["level_since"] = kind, now, 0, now
        st["session_start"] = None


def auto_release(st, now, logged_in):
    """The queue checks the account while it is on hold: once Facebook is logged in again (someone logged in /
    cleared the check), the hold ends by itself — a check only after a day. True if released."""
    if not st.get("hold") or not logged_in:
        return False
    if st["hold"] == "checkpoint" and now - st.get("hold_since", now) < CHECKPOINT_MIN_HOLD_S:
        return False
    release(st, now)
    return True


def release(st, now, rest=True):
    """The account is fine again: the warm-up starts again, after 24 h of rest."""
    st["hold"], st["level"], st["level_since"], st["session_start"] = None, 0, now, None
    st["resume_at"], st["resume_reason"] = (now + RELEASE_REST_S, "почивка след сигнал от Facebook") if rest else (0, "")


def wait_seconds(st, now):
    """Seconds until a page load may run (0 = now), or None while on hold. Reads only."""
    r = check(json.loads(json.dumps(st)), now)
    if r["ok"]:
        return 0
    return None if r["state"] == "hold" else max(0, int(r["resume_at"] - now))


def describe(st, now):
    lv = level_of(st)
    w = wait_seconds(st, now)
    when = "задържано до потвърждение" if w is None else "сега" if w == 0 else \
        datetime.fromtimestamp(now + w).strftime("%Y-%m-%d %H:%M")
    return (f"ниво {lv['name']} ({lv['day']}/ден, {lv['hour']}/час, {lv['window'][0]:02d}-{lv['window'][1] % 24:02d} ч); "
            f"днес {st.get('pages_day', 0)}/{cap_today(st, now)}; следващо зареждане: {when}"
            + (f" ({st.get('resume_reason')})" if w else ""))
