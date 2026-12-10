"""One pace for the whole Facebook account, shared by every brand and run (output/account_pace.json).

Why: until Dec 2026 the daily cap lived in each run's own workspace, so it never limited the account: 24,197 page
loads in 12 days, 2,200-4,800 a day, 11-17 s apart in bursts, and runs resumed after Facebook's warnings. The
account was then barred from writing reviews. This module keeps the load low and even, and backs off at once:

  levels      warm-up 200 -> 400 -> 700 a day (a week each), then 1,500, then 2,000 after 2 quiet weeks
  day/night   runs around the clock: the day (07-23) gets 80% of the day's pages, the night (23-07) 20%;
              inside each part the pages are spread evenly over the time left (no bursts, no idle hours)
  sessions    30-60 min of work, then a 5-15 min break
  signals     soft (errors / empty pages)  -> pause 1 h
              throttle (feed stops loading) -> nothing more until the next day (07:00), half the cap that day,
                                               one level down; 2 throttles in 7 days -> 72 h pause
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
    {"name": "warmup1", "day": 200, "hour": 40, "gap": (25, 50), "min_days": 7},
    {"name": "warmup2", "day": 400, "hour": 50, "gap": (25, 50), "min_days": 7},
    {"name": "warmup3", "day": 700, "hour": 70, "gap": (20, 45), "min_days": 7},
    {"name": "fast", "day": 1500, "hour": 120, "gap": (15, 30), "min_days": 14},
    {"name": "max", "day": 2000, "hour": 150, "gap": (12, 25), "min_days": None},
]
# (name, start hour, end hour, share of the day's pages); the counting day runs 07:00-07:00
BANDS = [("ден", 7, 23, 0.8), ("нощ", 23, 31, 0.2)]
DAY_STARTS_AT_H = 7
JITTER = (0.6, 1.4)              # spread interval x this
MAX_GAP_S = 600                  # the longest wait inside a page-reading helper (cell / content budgets)
SESSION_S = (30 * 60, 60 * 60)   # work this long ...
BREAK_S = (5 * 60, 15 * 60)      # ... then rest this long
NEW_SESSION_GAP_S = 15 * 60      # no load for this long = the next load starts a new session
SOFT_PAUSE_S = 3600
THROTTLE_REPEAT_DAYS, THROTTLE_REPEAT_PAUSE_S = 7, 72 * 3600
RELEASE_REST_S = 24 * 3600
RESTRICTED_REST_S = 72 * 3600
HOLD_KINDS = ("login", "checkpoint")
CHECKPOINT_MIN_HOLD_S = 24 * 3600   # a check is retried at most once a day, even when the account looks logged in
FILE_NAME = "account_pace.json"   # in output/


def new_state(now):
    return {"level": 0, "level_since": now, "day": None, "pages_day": 0, "band": None, "pages_band": 0,
            "hour_start": 0, "pages_hour": 0, "last": 0, "session_start": None, "session_len": 0, "resume_at": 0,
            "resume_reason": "", "hold": None, "halve_day": None, "signals": []}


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


def _day_start(now):
    t = datetime.fromtimestamp(now)
    d = t.replace(hour=DAY_STARTS_AT_H, minute=0, second=0, microsecond=0)
    return d if t >= d else d - timedelta(days=1)


def day_key(now):
    return _day_start(now).date().isoformat()


def next_day_start(now):
    return (_day_start(now) + timedelta(days=1)).timestamp()


def band_of(now):
    """(name, start, end, share) of the part of the day `now` is in."""
    d0 = _day_start(now)
    for name, a, b, share in BANDS:
        start, end = d0 + timedelta(hours=a - DAY_STARTS_AT_H), d0 + timedelta(hours=b - DAY_STARTS_AT_H)
        if start.timestamp() <= now < end.timestamp():
            return name, start.timestamp(), end.timestamp(), share
    name, a, b, share = BANDS[-1]
    return name, (d0 + timedelta(hours=a - DAY_STARTS_AT_H)).timestamp(), next_day_start(now), share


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


def set_level(st, name, now):
    """A person's choice of level (e.g. 'fast'); the 7-day count for the next step starts again."""
    names = [lv["name"] for lv in LEVELS]
    if name not in names:
        raise ValueError(f"unknown level {name!r}: {', '.join(names)}")
    st["level"], st["level_since"] = names.index(name), now


def cap_today(st, now):
    lv = level_of(st)
    return lv["day"] // 2 if st.get("halve_day") == day_key(now) else lv["day"]


def band_cap(st, now):
    """This part's pages: its share of the day, but never so many that a later part loses its own share (pages
    counted earlier in the day, e.g. before a restart, come out of this part, not out of the night)."""
    cap, name = cap_today(st, now), band_of(now)[0]
    names = [b[0] for b in BANDS]
    later = sum(round(cap * b[3]) for b in BANDS[names.index(name) + 1:])
    before = st.get("pages_day", 0) - (st.get("pages_band", 0) if st.get("band") == f"{day_key(now)}:{name}" else 0)
    return max(1, min(round(cap * band_of(now)[3]), cap - later - before))


def check(st, now, rnd=random):
    """May a page load now? Updates the counters and the session in st (save it after). Returns
    {'ok': True, 'gap': seconds to wait first} or {'ok': False, 'state': 'paused'|'hold', 'resume_at', 'reason'}."""
    if st.get("hold"):
        return {"ok": False, "state": "hold", "resume_at": None,
                "reason": f"Facebook сигнал ({st['hold']}) — чака някой да влезе / провери акаунта"}
    if st.get("resume_at", 0) > now:
        return {"ok": False, "state": "paused", "resume_at": st["resume_at"], "reason": st.get("resume_reason", "")}
    _maybe_level_up(st, now)
    lv = level_of(st)
    if st.get("day") != day_key(now):
        st["day"], st["pages_day"] = day_key(now), 0
    if st["pages_day"] >= cap_today(st, now):
        st["session_start"] = None
        return _pause(st, next_day_start(now), f"дневният лимит от {cap_today(st, now)} страници")
    name, b_start, b_end, _ = band_of(now)
    key = f"{day_key(now)}:{name}"
    if st.get("band") != key:
        st["band"], st["pages_band"] = key, 0
    allow = band_cap(st, now)
    if st["pages_band"] >= allow:
        st["session_start"] = None
        return _pause(st, b_end, f"делът за {name}та ({allow} страници)")
    if now - st.get("hour_start", 0) >= 3600:
        st["hour_start"], st["pages_hour"] = now, 0
    if st["pages_hour"] >= lv["hour"]:
        return _pause(st, st["hour_start"] + 3600, f"лимитът от {lv['hour']} страници на час")
    if st.get("session_start") is None or now - st.get("last", 0) >= NEW_SESSION_GAP_S:
        st["session_start"], st["session_len"] = now, rnd.uniform(*SESSION_S)
    elif now - st["session_start"] >= st["session_len"]:
        st["session_start"] = None
        return _pause(st, now + rnd.uniform(*BREAK_S), "почивка между сесиите")
    # spread what is left of this part's pages evenly over its time left
    interval = (b_end - now) / max(1, allow - st["pages_band"])
    # (never longer than MAX_GAP_S inline: a slow night just ends its share earlier and waits for 07:00)
    want = min(MAX_GAP_S, max(rnd.uniform(*lv["gap"]), interval * rnd.uniform(*JITTER)))
    return {"ok": True, "gap": max(0.0, want - (now - st.get("last", 0)))}


def record_load(st, now):
    st["pages_day"] = st.get("pages_day", 0) + 1
    st["pages_band"] = st.get("pages_band", 0) + 1
    st["pages_hour"] = st.get("pages_hour", 0) + 1
    st["last"] = now


def record_signal(st, kind, now):
    """What Facebook showed: soft | throttle | login | checkpoint | restricted."""
    st["signals"] = [s for s in st.get("signals", []) if now - s["ts"] < 30 * 86400] + [{"ts": now, "kind": kind}]
    if kind == "soft":
        _pause(st, now + SOFT_PAUSE_S, "грешки / празни страници — пауза 1 ч")
    elif kind == "throttle":
        st["level"], st["level_since"] = max(0, int(st.get("level") or 0) - 1), now
        tomorrow = next_day_start(now)
        st["halve_day"] = day_key(tomorrow)
        recent = [s for s in st["signals"] if s["kind"] == "throttle" and now - s["ts"] < THROTTLE_REPEAT_DAYS * 86400]
        if len(recent) >= 2:
            _pause(st, max(tomorrow, now + THROTTLE_REPEAT_PAUSE_S), "второ ограничение за 7 дни — пауза 72 ч")
        else:
            _pause(st, tomorrow, "Facebook ограничи зареждането — до утре")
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
    name = band_of(now)[0]
    when = "задържано до потвърждение" if w is None else "сега" if w == 0 else \
        datetime.fromtimestamp(now + w).strftime("%Y-%m-%d %H:%M")
    return (f"ниво {lv['name']} ({lv['day']}/ден: ден 80% / нощ 20%, до {lv['hour']}/час); днес "
            f"{st.get('pages_day', 0)}/{cap_today(st, now)}, сега е {name} ({st.get('pages_band', 0)}/"
            f"{band_cap(st, now)}); следващо зареждане: {when}" + (f" ({st.get('resume_reason')})" if w else ""))
