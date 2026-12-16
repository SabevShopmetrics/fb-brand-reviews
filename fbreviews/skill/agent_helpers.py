"""Facebook reviews skill: helper functions for the browser-use agent.

browser-harness loads this file into the agent's Python REPL (every public name becomes a global there), next to
js(), goto_url(), wait_for_load(), capture_screenshot() ... The playbook is domain-skills/facebook/reviews.md.

All files live in the agent's workspace (the REPL's working directory):
  locations.json        every location Page found so far (deduplicated)
  results/<slug>.json   one finished location (reviews + replies + status)
  pace.json             page loads today (daily cap) and the last load time
  STOP                  written when Facebook shows a login wall / checkpoint: the whole run must stop
  preflight.json        the last fb_preflight() health report (is the extractor still reading Facebook correctly?)
  fb_extract_override.js  the agent's repair of the extractor after a Facebook UI change (loaded after fb_extract.js)
  override_log.json     what each override changed and whether preflight passed with it
  overrides/            earlier override versions (backups)
"""

import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_HERE = Path(__file__).resolve().parent
_WS = Path(os.environ.get("BU_STATE_DIR", ".browser-use")).resolve().parent  # the agent workspace
_JS = (_HERE / "fb_extract.js").read_text() if (_HERE / "fb_extract.js").exists() else ""
_CFG = json.loads((_HERE / "fb_config.json").read_text()) if (_HERE / "fb_config.json").exists() else {}

PACE_MIN = float(_CFG.get("pace_min_s", 4))        # seconds between page loads, at least
PACE_MAX = float(_CFG.get("pace_max_s", 10))       # ... and at most
DAILY_PAGE_CAP = int(_CFG.get("daily_page_cap", 5000))
# One pace for the whole Facebook account (every brand and run): levels, work hours, breaks, back-off on signals.
# See account_pace.py. Without the file (old configs, lite mode) the per-run pace above is used.
ACCOUNT_PACE_FILE = _CFG.get("account_pace_file")
sys.path.insert(0, str(_HERE))
try:
    import account_pace as _ap
except ImportError:  # the skill was copied without it
    _ap = None
MAX_REVIEWS = int(_CFG.get("max_reviews", 100000))      # 100000 = all
MAX_LOCATIONS = int(_CFG.get("max_locations", 100000))  # 100000 = all
# Facebook does not show comment threads under reviews (recommendations) to viewers: only the count is collected.
# True would open every review with comments to try anyway (one extra page load each).
OPEN_THREADS = bool(_CFG.get("open_threads", False))
# Lite mode: a fresh browser with NO Facebook login. Only the public Page data is read (fb_page_summary); the login
# dialog Facebook shows to visitors is expected and is not a reason to stop (a redirect to /login still is).
LITE = bool(_CFG.get("lite", False))
PHASE = _CFG.get("phase", "reviews")   # "reviews" or "content" (posts and comments rounds)
SEARCH_CHALLENGE = re.compile(r"(bots use|confirm this search was made by a human|verify you are human|потвърдете, че сте "
                              r"човек|unusual traffic|captcha|are you a robot)", re.I)
SCROLL_MAX_S = float(_CFG.get("scroll_max_s", 3600))  # at most this long scrolling one reviews tab

# Preflight / self-repair (see domain-skills/facebook/preflight.md).
OVERRIDE_FILE = "fb_extract_override.js"   # in the workspace: survives rounds and --resume of the same run
PREFLIGHT_FILE = "preflight.json"
PREFLIGHT_MAX_AGE_H = float(_CFG.get("preflight_max_age_h", 6))
# Thresholds of a healthy extraction. coverage_* = reviews read / min(page's own total, max_reviews).
HEALTH = {"coverage_min": 0.8, "coverage_min_run": 0.6, "over_total_factor": 1.2, "empty_text_max": 0.3,
          "null_verdict_max": 0.2, "missing_permalink_max": 0.3, "missing_reviewer_max": 0.2,
          "duplicate_max": 0.1, "missing_date_warn": 0.5, "min_sample": 5, "comment_count_warn_sample": 15,
          "reply_truncated_warn": 0.2, "reply_empty_warn": 0.2, "reply_no_author_warn": 0.2,
          "reply_over_count_warn": 0.1}
HEALTH.update(_CFG.get("health", {}) or {})
# The output contract: every review must have these keys with these types (None = "not shown / unknown").
CONTRACT = {"reviewer": (str, type(None)), "recommends": (bool, type(None)), "rating": (int, type(None)),
            "text": (str, type(None)), "date_text": (str, type(None)), "permalink": (str, type(None)),
            "comment_count": (int, type(None)), "replies": (list,)}

_NON_PAGE = {"search", "groups", "events", "watch", "marketplace", "gaming", "hashtag", "photo", "photo.php",
             "story.php", "permalink.php", "login", "login.php", "sharer", "dialog", "help", "policies", "places",
             "reel", "share", "friends", "notifications", "messages", "bookmarks", "settings"}


def _h():
    return sys.modules["browser_harness.helpers"]


# ------------------------------------------------------------------ files
def _read(name, default):
    try:
        return json.loads((_WS / name).read_text())
    except (OSError, ValueError):
        return default


def _write(name, value):
    p = _WS / name
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1))
    tmp.replace(p)


_COUNTRY_BG = {"българия": "Bulgaria", "румъния": "Romania", "гърция": "Greece", "сърбия": "Serbia", "турция": "Turkey",
               "германия": "Germany", "австрия": "Austria", "италия": "Italy", "испания": "Spain", "франция": "France",
               "великобритания": "United Kingdom", "обединеното кралство": "United Kingdom", "сащ": "United States",
               "македония": "North Macedonia", "северна македония": "North Macedonia", "хърватия": "Croatia",
               "полша": "Poland", "чехия": "Czech Republic", "унгария": "Hungary", "кипър": "Cyprus", "молдова": "Moldova",
               "украйна": "Ukraine", "нидерландия": "Netherlands", "холандия": "Netherlands", "белгия": "Belgium",
               "швейцария": "Switzerland", "португалия": "Portugal", "словения": "Slovenia", "словакия": "Slovakia",
               "черна гора": "Montenegro", "албания": "Albania", "босна и херцеговина": "Bosnia and Herzegovina"}
_COUNTRY_EN = {"us": "United States", "usa": "United States", "uk": "United Kingdom", "bg": "Bulgaria",
               "england": "United Kingdom", "scotland": "United Kingdom", "wales": "United Kingdom",
               "northern ireland": "United Kingdom", "great britain": "United Kingdom", "britain": "United Kingdom",
               "deutschland": "Germany", "the netherlands": "Netherlands", "uae": "United Arab Emirates",
               "türkiye": "Turkey", "românia": "Romania", "ελλάδα": "Greece", "czechia": "Czech Republic",
               "česká republika": "Czech Republic", "česko": "Czech Republic", "polska": "Poland",
               "hrvatska": "Croatia", "slovensko": "Slovakia", "slovenská republika": "Slovakia",
               "republica moldova": "Moldova"}
# an address's last part counts as a country only when it is one ('London W1D 2LT', '10178 Berlin' are not)
_KNOWN_COUNTRIES = set(_COUNTRY_BG.values()) | set(_COUNTRY_EN.values()) | set(
    "United States|Canada|Mexico|Brazil|Argentina|Chile|Colombia|Peru|Ecuador|Venezuela|Panama|Costa Rica|Guatemala|"
    "Dominican Republic|Puerto Rico|Australia|New Zealand|Japan|China|Hong Kong|Taiwan|South Korea|Korea|India|"
    "Pakistan|Bangladesh|Sri Lanka|Indonesia|Malaysia|Singapore|Philippines|Thailand|Vietnam|United Arab Emirates|"
    "Saudi Arabia|Qatar|Kuwait|Bahrain|Oman|Egypt|Morocco|Tunisia|Algeria|South Africa|Nigeria|Kenya|Israel|Lebanon|"
    "Jordan|Ireland|Denmark|Sweden|Norway|Finland|Iceland|Estonia|Latvia|Lithuania|Luxembourg|Malta|Monaco|Georgia|"
    "Armenia|Azerbaijan|Kazakhstan|Russia|Belarus|Kosovo|Andorra|Liechtenstein|San Marino".split("|"))
_US_STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC "
                 "ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())


def fb_country(text):
    """Country from an address like 'Sea Garden, Varna, Bulgaria, 9000' or 'ул. …, София, България' → 'Bulgaria'."""
    parts = [p.strip() for p in str(text or "").split(",") if p.strip()]
    for p in reversed(parts):
        p2 = re.sub(r"\d[\d\s-]*", "", p).strip(" .")
        if not p2:
            continue
        low = p2.lower()
        if low in _COUNTRY_BG:
            return _COUNTRY_BG[low]
        if low in _COUNTRY_EN:
            return _COUNTRY_EN[low]
        if p2 in _US_STATES and len(parts) >= 2:
            return "United States"   # '538 S. National Ave, Springfield, MO'
        if p2 in _KNOWN_COUNTRIES and len(parts) >= 2:
            return p2   # an English country name, as Facebook prints it
        return None
    return None


def _norm_country(c):
    low = str(c or "").strip().lower()
    return _COUNTRY_BG.get(low) or _COUNTRY_EN.get(low) or (str(c).strip() if c else None)


_NAME_COUNTRY = {**{k: v for k, v in _COUNTRY_BG.items() if " " not in k},
                 **{v.lower(): v for v in _COUNTRY_BG.values() if " " not in v},
                 "deutschland": "Germany", "românia": "Romania", "србија": "Serbia", "türkiye": "Turkey",
                 "magyarország": "Hungary", "ελλάδα": "Greece", "hellas": "Greece", "polska": "Poland",
                 "österreich": "Austria", "italia": "Italy", "españa": "Spain", "česko": "Czech Republic",
                 "hrvatska": "Croatia", "slovensko": "Slovakia", "slovenija": "Slovenia", "uk": "United Kingdom",
                 "usa": "United States", "nederland": "Netherlands", "schweiz": "Switzerland"}


def _brand_page_country(it):
    """The country an official Page is for: its scope when that names a country, else a country word in its name
    ('dm-drogerie markt Deutschland' → Germany). None = global / cannot tell."""
    scope = str((it or {}).get("scope") or "").strip()
    if scope and scope.lower() not in ("global", "country", "world", "international"):
        return _norm_country(scope)
    for w in reversed(re.findall(r"[\wÀ-ÿА-яΑ-ω]+", str((it or {}).get("name") or "").lower())):
        if w in _NAME_COUNTRY:
            return _NAME_COUNTRY[w]
    return None


def _loc_country(loc):
    """The country a location dict states: its country field, its address, or an address in its name
    ('Domino's Pizza (538 S. National Ave, Springfield, MO)')."""
    if loc.get("country"):
        return _norm_country(loc["country"])
    for text in [loc.get("address")] + re.findall(r"\(([^()]*,[^()]*)\)", str(loc.get("name") or "")):
        c = fb_country(text)
        if c:
            return c
    return None


def _fill_country(loc):
    if not loc.get("country"):
        c = fb_country(loc.get("address"))
        if c:
            loc["country"] = c
    return loc


def fb_page_url(url):
    """Canonical https://www.facebook.com/<page> (or profile.php?id=N); None when it is not a Page URL."""
    url = (url or "").strip()
    if url.startswith("/"):
        url = "https://www.facebook.com" + url
    u = urlsplit(url if "://" in url else "https://" + url)
    if not (u.netloc.lower().endswith("facebook.com") or u.netloc.lower() == "fb.com"):
        return None
    parts = [p for p in u.path.split("/") if p]
    if not parts:
        return None
    if parts[0] == "profile.php":
        pid = parse_qs(u.query).get("id", [""])[0]
        return f"https://www.facebook.com/profile.php?id={pid}" if pid.isdigit() else None
    if parts[0] == "p" and len(parts) > 1:
        return f"https://www.facebook.com/p/{parts[1]}"
    if parts[0] == "pages" and len(parts) >= 3 and parts[-1].isdigit():
        return f"https://www.facebook.com/{parts[-1]}"
    if parts[0].lower() in _NON_PAGE:
        return None
    return f"https://www.facebook.com/{parts[0]}"


def fb_slug(url):
    u = urlsplit(fb_page_url(url) or url)
    raw = parse_qs(u.query).get("id", [""])[0] or u.path.strip("/").replace("/", "-")
    raw = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-").lower()[:60] or "x"


def fb_reviews_url(url):
    page = fb_page_url(url) or url.rstrip("/")
    return page + ("&sk=reviews" if "profile.php" in page else "/reviews")


# ------------------------------------------------------------------ pacing / safety
def fb_stopped():
    """Text of the STOP file if Facebook demanded a login/check earlier in this run, else None."""
    p = _WS / "STOP"
    return p.read_text() if p.exists() else None


def _say(msg):
    """One line of progress for the user (Bulgarian): progress.log in the workspace, shown live in the run log."""
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    try:
        with open(_WS / "progress.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print("•", msg)


def _short(url):
    return (url or "").replace("https://www.facebook.com/", "facebook/").replace("https://", "")[:90]


def _stop(reason):
    (_WS / "STOP").write_text(reason)


def _override_src():
    try:
        return (_WS / OVERRIDE_FILE).read_text()
    except OSError:
        return ""


_CHUNK = 20000  # characters per request: browser-harness takes at most 64 KiB per Runtime.evaluate


def _bundle_src(override=None):
    """The bundled extractor, then the workspace override (if any). The override runs inside try/catch (a runtime
    error is reported as __fbx.overrideError) and can never replace pageState() (window.__fbxBasePageState keeps
    the bundled one for the safety check)."""
    src = _override_src() if override is None else override
    parts = [_JS, "window.__fbxBasePageState = window.__fbx.pageState;"]
    if src.strip():
        parts += ["var __fbxSafePageState = window.__fbx.pageState;",
                  "try {", src, "} catch (e) { window.__fbx.overrideError = String((e && e.stack) || e); }",
                  "window.__fbx.pageState = __fbxSafePageState;"]
    return "\n".join(parts)


def _bundle(expression, override=None):
    """Extractor + override + expression as ONE script (only for writing the bundle to a file / syntax checks;
    pages get it in pieces through _inject, since the whole is larger than one request may be)."""
    return _bundle_src(override) + "\n" + expression


def _inject(h, override=None):
    """Load the extractor (+ override) into the current page once: sent in pieces of _CHUNK characters, joined in
    the page and evaluated there. Nothing is sent when the page already has this exact version (a navigation
    clears it, so every new page gets it again)."""
    src = _bundle_src(override)
    sig = hashlib.sha1(src.encode()).hexdigest()[:12]
    try:
        if h.js(f"!!(window.__fbx && window.__fbx.__sig === {json.dumps(sig)})") is True:
            return
    except Exception:
        pass
    h.js("window.__fbxSrc = []; true")
    for k in range(0, len(src), _CHUNK):
        h.js("window.__fbxSrc.push(" + json.dumps(src[k:k + _CHUNK], ensure_ascii=False) + "); true")
    h.js("(function () { var s = window.__fbxSrc.join(''); window.__fbxSrc = null; (0, eval)(s); "
         f"window.__fbx.__sig = {json.dumps(sig)}; return true; }})()")


def _js(expression, override=None):
    """Run `expression` against the injected extractor; inject first (and again if a navigation cleared it)."""
    h = _h()
    _inject(h, override)
    return h.js(expression)


def _run(expression):
    """Evaluate expression with the extractor (+ override) in the page. If the override itself does not even parse,
    record that (override_status.json, shown by fb_override / fb_preflight) and fall back to the bundled extractor."""
    if not _override_src().strip() or _read("override_status.json", {}).get("sig") == _override_sig():
        return _js(expression, override="")  # no override, or one already known not to parse
    try:
        _inject(_h())
    except Exception as e2:  # the override is broken, not the expression
        _write("override_status.json", {"error": f"{type(e2).__name__}: {e2}"[:2000], "sig": _override_sig(),
                                        "at": datetime.now().isoformat(timespec="seconds")})
        return _js(expression, override="")
    return _h().js(expression)


def _done_guard(name):
    """A reviews round with nothing left to do ends: the agent's own page reads are refused (it once spent a whole
    round re-reading the brand Page of a chain with no store Pages, Domino's)."""
    if PHASE != "reviews" or LITE:
        return
    nxt = fb_progress()["next"]
    if nxt.startswith("DONE"):
        _refuse(f"{name}: {nxt}. Return your final summary now (complete=true).")


_OPEN_RECENT = []
OPEN_REPEAT_LIMIT = 5   # the agent's own fb_open of one URL within its last 10 opens (the helpers' loads never count)


def fb_open(url):
    """goto_url with the skill's pacing (pause between page loads, daily cap) and a safety check afterwards.
    Returns {'ok': bool, 'state': 'ok'|'login_required'|'blocked'|'not_found'|'cap_reached'|'stopped', 'url': ...}.
    The agent opening the same page again and again is refused (Domino's: one brand Page opened 30+ times)."""
    if sys._getframe(1).f_globals is not globals():   # called by the agent, not by a helper
        _held_guard("fb_open")
        _done_guard("fb_open")
        key = str(url or "").split("?")[0].rstrip("/").lower()
        _OPEN_RECENT.append(key)
        del _OPEN_RECENT[:-10]
        if _OPEN_RECENT.count(key) > OPEN_REPEAT_LIMIT:
            _refuse(
                f"fb_open: you opened {_short(url)} {_OPEN_RECENT.count(key) - 1} times already; reading it again "
                f"will not change anything. Do what fb_progress()['next'] says: {fb_progress()['next']}")
    _JS_SEEN.clear()   # a new page: the same check may now give a new answer
    if fb_stopped():
        return {"ok": False, "state": "stopped", "reason": fb_stopped()}
    account = _account_pace_before()
    if account is not None and not account.get("ok", True):
        return account
    if account is None:  # per-run pace (lite mode / no account file)
        pace = _read("pace.json", {})
        today = date.today().isoformat()
        if pace.get("day") != today:
            pace = {"day": today, "pages": 0, "last": 0}
        if pace["pages"] >= DAILY_PAGE_CAP:
            _say(f"⏸ Дневният лимит от {DAILY_PAGE_CAP} страници е достигнат — продължава утре (--resume)")
            return {"ok": False, "state": "cap_reached", "reason": f"daily cap of {DAILY_PAGE_CAP} page loads reached"}
        gap = random.uniform(PACE_MIN, PACE_MAX) - (time.time() - pace.get("last", 0))
    else:
        gap = account["gap"]
    if gap > 0:
        time.sleep(gap)
    h = _h()
    _say(f"Отварям {_short(url)}")
    h.goto_url(url)
    try:
        h.wait_for_load(20)
    except Exception:
        pass
    time.sleep(3)
    if account is None:
        pace["pages"] += 1
        pace["last"] = time.time()
        _write("pace.json", pace)
    else:
        _account_pace_loaded()
    state = {"state": "ok"}
    if _JS:  # the bundled check only, never an override's; a page still loading may not answer at once
        for attempt in range(3):
            try:
                _inject(h, override="")
                state = h.js("(window.__fbxBasePageState || window.__fbx.pageState)()") or {"state": "ok"}
                break
            except Exception as e:
                if attempt == 2:
                    _say(f"  страницата не отговаря ({str(e)[:60]}) — пропускам я")
                    _account_soft_signal()
                    return {"ok": False, "state": "unknown", "reason": str(e)[:200]}
                time.sleep(4)
    _FAILED_LOADS[0] = 0
    if LITE and state.get("state") == "login_required" and "/login" not in (state.get("url") or ""):
        state = {**state, "state": "ok", "logged_out": True}
    if state.get("state") in ("login_required", "blocked"):
        _say("⛔ Facebook поиска вход или проверка за сигурност — спирам (не я заобикалям)")
        _stop(f"{state['state']} at {url}")
        _account_signal("login" if state["state"] == "login_required" else "checkpoint")
    return {"ok": state.get("state") == "ok", **state}


_FAILED_LOADS = [0]
SOFT_FAILS = 3   # pages in a row that do not answer = a soft signal (pause 1 h)


def _account_on():
    return bool(ACCOUNT_PACE_FILE and _ap and not LITE)


def _account_pace_before():
    """Ask the account-wide pace before a page load. None = not in use; {'ok': True, 'gap': s}; or a stop the
    caller returns as is (cap_reached for a pause, stopped for a hold)."""
    if not _account_on():
        return None
    now = time.time()
    st = _ap.load(ACCOUNT_PACE_FILE, now)
    r = _ap.check(st, now)
    _ap.save(ACCOUNT_PACE_FILE, st)
    if r["ok"]:
        return r
    if r["state"] == "hold":
        _say(f"⛔ Акаунтът е задържан: {r['reason']} — спирам (fbreviews pace release, щом Facebook е наред)")
        _stop(f"account hold: {r['reason']}")
        return {"ok": False, "state": "stopped", "reason": r["reason"]}
    until = datetime.fromtimestamp(r["resume_at"]).strftime("%d.%m %H:%M")
    _say(f"⏸ Дневният лимит / темпо на акаунта: {r['reason']} — пауза до {until}; спирам рунда")
    return {"ok": False, "state": "cap_reached", "reason": f"account pace: {r['reason']} (until {until})",
            "resume_at": r["resume_at"]}


def _account_pace_loaded():
    if not _account_on():
        return
    now = time.time()
    st = _ap.load(ACCOUNT_PACE_FILE, now)
    _ap.record_load(st, now)
    _ap.save(ACCOUNT_PACE_FILE, st)


def _account_signal(kind):
    if not _account_on():
        return
    now = time.time()
    st = _ap.load(ACCOUNT_PACE_FILE, now)
    _ap.record_signal(st, kind, now)
    _ap.save(ACCOUNT_PACE_FILE, st)


def _account_soft_signal():
    _FAILED_LOADS[0] += 1
    if _FAILED_LOADS[0] >= SOFT_FAILS:
        _FAILED_LOADS[0] = 0
        _say(f"⏸ {SOFT_FAILS} страници подред не отговарят — пауза 1 ч за акаунта")
        _account_signal("soft")


_JS_REPEAT = {"expr": None, "n": 0}
JS_REPEAT_LIMIT = 6
_JS_IDLE = {"sig": None, "n": 0}
JS_IDLE_LIMIT = 30   # own page checks, all different, with nothing saved in between (Five Guys UK: 100+ in a row)
_JS_SEEN = {}   # (expression, answer) -> times, on the current page (fb_open clears it)


REFUSAL_LIMIT = 10   # guard refusals the agent may ignore in one round before it is held to the helpers
_REFUSED = {"n": 0}


def _refuse(msg):
    """A guard says no. The agent once ignored 43 refusals in a row and then went around fb_js (Vapiano): after
    REFUSAL_LIMIT refusals in a round its own page reads (fb_js, fb_open, raw js) are all refused — only the helpers
    that collect (fb_extract_reviews / fb_extract_brand / fb_extract_posts / fb_extract_comments ...) still work."""
    _REFUSED["n"] += 1
    raise RuntimeError(msg)


def _held_guard(name):
    if _REFUSED["n"] >= REFUSAL_LIMIT:
        _REFUSED["n"] += 1
        raise RuntimeError(
            f"{name}: refused — you ignored {REFUSAL_LIMIT}+ refusals this round, so your own page reads are switched "
            f"off until the round ends. Only the collecting helpers work now. Do exactly this: {_next_step_now()} "
            "— or, if that is not possible, return your final summary now.")


def _agent_js(expression, run):
    """The repeat guards for the agent's own page checks (fb_js, and the browser's raw js the agent may call)."""
    _held_guard("fb_js")
    _done_guard("fb_js")
    sig = _work_sig()
    if sig == _JS_IDLE["sig"]:
        _JS_IDLE["n"] += 1
    else:
        _JS_IDLE.update(sig=sig, n=1)
    if _JS_IDLE["n"] > JS_IDLE_LIMIT:
        _refuse(
            f"fb_js: {_JS_IDLE['n'] - 1} page checks of your own in a row and nothing was saved or loaded in between. "
            "Poking the page by hand does not collect anything. Use the helpers — fb_extract_reviews(url, name=...) "
            "for a location (it saves what it gets, a short list as partial), fb_extract_brand(url) for a brand Page, "
            f"fb_extract_posts / fb_extract_comments for content. Do what fb_progress()['next'] says: {_next_step_now()}")
    if expression == _JS_REPEAT["expr"]:
        _JS_REPEAT["n"] += 1
    else:
        _JS_REPEAT.update(expr=expression, n=1)
    if _JS_REPEAT["n"] > JS_REPEAT_LIMIT:
        _refuse(
            f"fb_js: this exact check ran {_JS_REPEAT['n'] - 1} times in a row and the page does not change. Stop "
            "polling. For a location's reviews call fb_extract_reviews(url, name=...) once and save what it returns "
            "(a short list Facebook ends itself is saved as partial); then go on to the next item of "
            "fb_progress()['todo'] — never wait on one page.")
    out = run(expression)
    key = (expression, str(out)[:4000])
    _JS_SEEN[key] = _JS_SEEN.get(key, 0) + 1
    if _JS_SEEN[key] > JS_REPEAT_LIMIT:
        # KFC: scroll + count alternated 70 times, the count stuck at 174 — "in a row" never fired
        _refuse(
            f"fb_js: this check gave the same answer {_JS_SEEN[key] - 1} times on this page; scrolling or polling "
            "by hand will not get more. Never collect reviews or posts with your own fb_js loops: use the "
            "helpers (fb_extract_brand(url) for a brand Page, fb_extract_reviews(url, name=...) for a location). "
            f"Do what fb_progress()['next'] says: {_next_step_now()}")
    return out


def fb_js(expression):
    """Run the bundled extractor (+ the workspace override, if any) plus `expression` in the page, e.g.
    fb_js("__fbx.extract({})"), fb_js("__fbx.pageState()"), fb_js("__fbx.posts().length").
    The same expression run again and again (polling a page that does not change) is refused after a few times:
    the agent once spent 60 steps on one check (Fornetti)."""
    if sys._getframe(1).f_globals is not globals():   # the agent's own check, not a helper's
        return _agent_js(expression, _run)
    return _run(expression)


def _from_agent_cell(f):
    """The agent's own code runs as '<cell N>' in the REPL (directly, or through the REPL's counting wrapper)."""
    if f.f_code.co_filename.startswith("<cell"):
        return True
    return f.f_code.co_name == "counted" and bool(f.f_back) and f.f_back.f_code.co_filename.startswith("<cell")


def _guard_raw_js():
    """The browser's own js() (browser_harness.helpers.js) goes through the same guards when the agent calls it
    directly; the helpers and the browser library itself call it freely."""
    h = sys.modules.get("browser_harness.helpers")
    if h is None or not hasattr(h, "js"):
        return
    raw = getattr(h.js, "_fbx_raw", h.js)

    def js(expression, *a, **k):
        if not _from_agent_cell(sys._getframe(1)):   # the helpers, browser-harness, the REPL's own page checks
            return raw(expression, *a, **k)
        return _agent_js(expression, lambda e: raw(e, *a, **k))
    js._fbx_raw = raw
    h.js = js


_guard_raw_js()


# ------------------------------------------------------------------ discovery
SEARCH_IDLE_LIMIT = int(_CFG.get("search_idle_limit", 3))
# Page fields read from the header (no extra page load) and from the transparency tab (one extra paced page)
PAGE_KEYS = ("category", "followers", "price", "website", "phone", "address", "email", "hours", "likes", "verified",
             "response_badge", "instagram", "socials", "intro_locations")
DETAIL_KEYS = ("created", "name_changes", "ads_running", "admin_countries", "ads_active", "page_id")
PAGE_DETAILS = bool(_CFG.get("page_details", True))   # the Page's ads in the Ad Library (one extra page)
ADS = bool(_CFG.get("ads", True))
# 1,188 of 1,188 store checks said "no active ads" (Lidl, Kaufland too): one page per store for nothing.
# The brand's own Page is still checked; a store Page only when the run asks for it.
ADS_LOCATIONS = bool(_CFG.get("ads_locations", False))
POSTS = bool(_CFG.get("posts", True))                  # the Pages' posts (Phase 3) …
POST_COMMENTS = bool(_CFG.get("post_comments", True))  # … and the comments under them (Phase 4)
MAX_POSTS = int(_CFG.get("max_posts", 100000))         # 100000 = all
POSTS_SINCE = _CFG.get("posts_since")                  # 'YYYY-MM-DD' = only posts since then; None = all
CONTENT_BUDGET_S = int(_CFG.get("content_budget_s", 2400))  # one helper call returns after this; call it again
# with NO location found yet the 3-search rule does not apply (don't give up before the first find), but this cap
# does: many brands (e.g. one restaurant chain with a single Page) have no Page per location at all
SEARCH_EMPTY_LIMIT = int(_CFG.get("search_empty_limit", 6))


def _search_state():
    return _read("search_state.json", {"queries": {}, "idle": 0, "closed": False})


def _search_gate(query, kind):
    """Repeated queries are answered from the cache (no page load); after SEARCH_IDLE_LIMIT searches in a row that
    added no location, searching is closed for the run so the agent moves on to extracting."""
    st = _search_state()
    key = f"{kind}:{query.strip().lower()}"
    if key in st["queries"]:  # a repeat: answered from memory, and it does not count as an empty search
        _say(f"  (вече търсено: „{query}“ — връщам запомнения резултат)")
        return st, key, st["queries"][key]
    if st.get("pending"):  # the previous NEW search was not followed by fb_add_locations: it added nothing
        st["idle"] = st.get("idle", 0) + 1
        st.pop("pending", None)
        if st["idle"] >= SEARCH_IDLE_LIMIT:
            st["closed"] = True
        _write("search_state.json", st)
    if st.get("closed") and fb_locations():
        _say("  търсенето е приключено (3 поредни без нова локация) — минавам към извличането")
        return st, key, {"error": "search_closed", "message": "Search is closed for this run: the last searches added no "
                         "new location. Go to Phase 1b / Phase 2 now: extract the brand Page(s) and every location in "
                         "fb_progress()['todo']."}
    if not fb_locations() and st.get("idle", 0) >= SEARCH_EMPTY_LIMIT:
        _say(f"  {SEARCH_EMPTY_LIMIT} търсения без нито една страница на локация — брандът явно няма отделни страници "
             "по обекти; спирам търсенето и вадя страницата на бранда")
        return st, key, {"error": "search_closed", "message": f"Search is closed for this run: {SEARCH_EMPTY_LIMIT} searches "
                         "found no location Page. This brand most likely has no Page per location. Do Phase 1b now: "
                         "record the brand's official Page(s) with fb_add_brand_pages and extract every one in "
                         "fb_progress()['brand_todo'], then finish (0 locations is a valid result; say so in notes)."}
    return st, key, None


def _search_note(st, key, results):
    st["queries"][key] = results
    st["pending"] = key
    _write("search_state.json", st)


class _NoResults(list):
    """An empty result list that also says why (r.error, r.message, r['error'])."""

    def __init__(self, info):
        super().__init__()
        self.info = dict(info or {})
        self.error, self.message = self.info.get("error"), self.info.get("message", "")

    def __getitem__(self, k):
        return self.info[k] if isinstance(k, str) else super().__getitem__(k)

    def get(self, k, default=None):
        return self.info.get(k, default)


def fb_search_pages(query, kind="pages", scrolls=6):
    """Facebook search results for `query` (kind 'pages' or 'places'): [{name, url, snippet}].
    The snippet holds what Facebook shows under the name (category, address, followers, rating)."""
    from urllib.parse import quote

    st, key, cached = _search_gate(query, kind)
    if isinstance(cached, dict):  # search closed: still a list (code that loops over results keeps working)
        print(f"fb_search_pages: {cached.get('error')} — {cached.get('message', '')}")
        return _NoResults(cached)
    if cached is not None:
        return cached
    _say(f"Търся във Facebook: „{query}“")
    r = fb_open(f"https://www.facebook.com/search/{kind}/?q={quote(query)}")
    if not isinstance(r, dict) or not r.get("ok"):
        print(f"fb_search_pages: the search page did not open: {r}")
        return _NoResults({"error": (r or {}).get("state", "unknown") if isinstance(r, dict) else "unknown", "state": r})
    h = _h()
    seen = {}
    for _ in range(scrolls):
        for item in _run("__fbx.searchResults()") or []:
            url = fb_page_url(item.get("href", ""))
            if url and url not in seen and item.get("name"):
                seen[url] = {"name": item["name"], "url": url, "snippet": item.get("snippet", "")}
        before = len(seen)
        h.js("window.scrollBy(0, Math.round(innerHeight * 0.9))")
        time.sleep(random.uniform(1.5, 3.0))
        if before == len(seen) and _ > 1:
            break
    _say(f"  → {len(seen)} страници в резултатите")
    out = list(seen.values())
    _search_note(st, key, out)
    return out


def fb_add_locations(items):
    """Merge location dicts {name, url, address, city, country, category, rating_text, source} into locations.json.
    Returns {'added': n, 'total': n}. URLs are normalized and deduplicated; the cap is max_locations."""
    locs = _read("locations.json", [])
    known = {l["url"] for l in locs} | {b["url"] for b in _read("brand_pages.json", [])}
    target = _norm_country(_CFG.get("country")) if str(_CFG.get("country") or "all").lower() not in (
        "all", "world", "всички") else None
    added, refused = 0, []
    for it in items or []:
        url = fb_page_url((it or {}).get("url", ""))
        if not url or url in known or len(locs) >= MAX_LOCATIONS:
            continue
        loc = _fill_country({k: it.get(k) for k in ("name", "address", "city", "country", "category", "rating_text", "source")}
                            | {"url": url})
        c = _loc_country(loc)
        if target and c and c.lower() != target.lower():
            refused.append(f"{loc.get('name') or url} ({c})")   # this run is for one country (e.g. 'Domino's Pizza България')
            continue
        locs.append(loc)
        known.add(url)
        added += 1
    _write("locations.json", locs)
    if refused:
        _say(f"Пропускам локации извън {target}: " + ", ".join(refused)[:300])
    st = _search_state()
    if st.get("pending"):  # one count per search: did the last search bring a new location?
        st["idle"] = 0 if added else st.get("idle", 0) + 1
        st.pop("pending", None)
        if st["idle"] >= SEARCH_IDLE_LIMIT:
            st["closed"] = True
        _write("search_state.json", st)
    if added:
        _say(f"Добавени локации: +{added} (общо {len(locs)}): " + ", ".join(l.get("name") or l["url"] for l in locs[-added:])[:300])
    out = {"added": added, "total": len(locs), "cap": MAX_LOCATIONS}
    if refused:
        out["refused"] = refused
        out["note"] = (f"this run is for {target} only: Pages in another country were not added. Search with {target} "
                       "city names (in the local language too) and add only locations in that country.")
    return out


_IDLE = {"sig": None, "n": 0}
IDLE_READ_LIMIT = 8   # the agent reading the lists again and again while nothing changes (Costa: 80 steps)


def _work_sig():
    """Changes whenever real work happens: a page load, a saved location / brand Page / posts file, a new location."""
    def count(folder):
        return len(list((_WS / folder).glob("*.json"))) if (_WS / folder).exists() else 0
    loc = _WS / "locations.json"
    return (_read("pace.json", {}).get("pages"), loc.stat().st_mtime if loc.exists() else 0,
            count("results"), count("brand"), count("posts"))


def _idle_guard(name):
    sig = _work_sig()
    if sig == _IDLE["sig"]:
        _IDLE["n"] += 1
    else:
        _IDLE.update(sig=sig, n=1)
    if _IDLE["n"] > IDLE_READ_LIMIT:
        _refuse(
            f"{name}: you read the lists {_IDLE['n'] - 1} times and nothing changed in between — analysing them "
            f"again will not move the run. Do what fb_progress()['next'] says: {_next_step_now()}")


def fb_locations():
    if sys._getframe(1).f_globals is not globals():   # called by the agent, not by a helper
        _idle_guard("fb_locations")
    return _read("locations.json", [])


# ------------------------------------------------------------------ one location
def fb_extract_reviews(url, max_reviews=None, name=None, location=None, save=True):
    """Like _extract_reviews below, and saves the result right away (results/<slug>.json) unless save=False.
    Statuses that mean "stop the run" (login_required / blocked / stopped / cap_reached) are not saved, so the
    location is retried after a resume. Neither are `unknown` and `suspect` (the health check says the extractor
    misreads the page, see preflight.md): repair, then extract that location again."""
    res = _extract_reviews(url, max_reviews=max_reviews, name=name)
    if ADS_LOCATIONS and res.get("status") in ("ok", "partial", "no_reviews", "reviews_disabled"):
        diag = res.setdefault("diagnostics", {})
        det = _page_details(url, diag.get("page_id"))
        if det:
            diag["ads"] = det.pop("ads", None)
            diag["page"] = {**(diag.get("page") or {}), **det}
    if save and res.get("status") not in ("login_required", "blocked", "stopped", "cap_reached", "unknown", "suspect"):
        res["saved"] = fb_save_result(location or {"url": url, "name": name}, res)
    return res


def _extract_reviews(url, max_reviews=None, name=None):
    """Reviews + replies of one location Page. Opens the reviews tab, scrolls (Facebook lazy-loads and also empties
    reviews far above the viewport, so they are collected while scrolling), then opens each review that has more
    comments than were captured to read its thread. Returns
    {status, reviews_url, reviews, diagnostics, notes, health}; status is ok | partial | no_reviews | reviews_disabled |
    not_found | login_required | blocked | stopped | cap_reached | unknown | suspect (+ fallback_status)."""
    max_reviews = max_reviews or MAX_REVIEWS
    rurl = fb_reviews_url(url)
    locs = fb_locations()
    pos = next((i for i, l in enumerate(locs, 1) if fb_page_url(l.get("url", "")) == fb_page_url(url)), None)
    where = f"Локация {pos}/{len(locs)}" if pos else "Страница"
    _say(f"{where}: {name or _short(url)} — отварям ревютата")
    # 282 reloads: a page whose reviews were read minutes ago (preflight, an interrupted round) was opened again
    hit = _cached_reviews(fb_page_url(url) or url, max_reviews)
    if hit:
        reviews, diag = hit
    else:
        r = fb_open(rurl)
        if r.get("state") == "not_found" and rurl != (fb_page_url(url) or url):
            # Vapiano Deutschland: the store Pages exist but have no reviews tab (/reviews is "not available") — the
            # Page itself decides: there = reviews switched off (its posts are still collected), gone = not_found
            p = fb_open(fb_page_url(url) or url)
            if p.get("ok"):
                diag = {"tab_state": "reviews_disabled"}
                try:
                    diag["page_id"] = _run("__fbx.pageId()")
                    head = _run("__fbx.pageSummary()") or {}
                    diag["page"] = {k: head.get(k) for k in ("name",) + PAGE_KEYS if head.get(k)}
                except Exception:
                    pass
                _say("  → страницата съществува, но няма раздел с ревюта")
                return {"status": "reviews_disabled", "reviews_url": rurl, "reviews": [], "diagnostics": diag,
                        "notes": "the Page has no reviews tab (reviews switched off)"}
            r = p if p.get("state") != "not_found" else r
        if not r.get("ok"):
            return {"status": r.get("state", "unknown"), "reviews_url": rurl, "reviews": [], "notes": r.get("reason", "")}
        opts = {"pageName": name or "", "maxReviews": max_reviews, "steps": 4, "delayMs": 900}
        reviews, diag = _collect(opts)
        try:
            diag["page_id"] = _run("__fbx.pageId()")
        except Exception:
            pass
        try:  # the Page header on the same tab (no extra page load): category, followers, price, % recommend
            head = _run("__fbx.pageSummary()") or {}
            diag["page"] = {k: head.get(k) for k in ("name",) + PAGE_KEYS if head.get(k)}
            if diag.get("recommend_pct") is None and head.get("recommend_pct") is not None:
                diag["recommend_pct"] = head["recommend_pct"]
        except Exception:
            pass
        ck = f"cache/{fb_slug(fb_page_url(url) or url)}.json"
        cache = _read(ck, {})
        if cache.get("reviews"):  # the cached pass keeps the Page's id and header too (a cache hit opens nothing)
            _write(ck, {**cache, "diag": diag})
    page_replies = sum(1 for rv in reviews for c in (rv.get("replies") or []) if not c.get("truncated"))
    _say(f"  → {len(reviews)} ревюта (във Facebook: {diag.get('review_total') or '?'}), "
         f"{page_replies} отговора/коментара с текст")
    notes = []
    if not reviews:
        status = diag.get("tab_state") or "unknown"
        if (diag.get("review_total") or 0) > 0:
            status = "unknown"  # the page says it has reviews but none were read: the extractor may be broken
        return {"status": status, "reviews_url": rurl, "reviews": [], "diagnostics": diag,
                "notes": "no reviews found on the reviews tab" if status == "no_reviews" else
                         "check the page (if the page shows reviews, run fb_preflight(reload=False))"}
    _write(f"results/_partial_{fb_slug(url)}.json", reviews)  # nothing is lost if the thread pass stops

    if not OPEN_THREADS:
        with_comments = [rv for rv in reviews if (rv.get("comment_count") or 0) > len(rv.get("replies") or [])]
        for rv in with_comments:
            rv["replies_unavailable"] = True  # counted, not shown by Facebook
        total = sum(rv.get("comment_count") or 0 for rv in reviews)
        notes.append(f"{len(with_comments)} review(s) with {total} comment(s) counted; "
                     "Facebook does not show comment threads under reviews")
        expect = min(max_reviews, diag.get("review_total") or 0)
        status = "ok"
        if len(reviews) < expect:
            status = "partial"
            notes.append(f"only {len(reviews)} of {expect} reviews loaded (page total {diag.get('review_total')}, "
                         f"scroll stopped: {diag.get('scroll_reason') or 'unknown'})")
        res = {"status": status, "reviews_url": rurl, "reviews": reviews, "diagnostics": diag,
               "notes": "; ".join(notes)}
        return _guard(res, max_reviews)

    # Reply threads: the reviews list shows only the comment count.
    misses, tried = 0, 0
    for rv in reviews:
        want = rv.get("comment_count") or 0
        if not rv.get("permalink") or want <= len(rv.get("replies") or []):
            continue
        if misses >= 3:
            rv["replies_unavailable"] = True
            continue
        tried += 1
        o = fb_open(rv["permalink"])
        if not o.get("ok"):
            if o.get("state") in ("login_required", "blocked", "stopped", "cap_reached"):
                notes.append(f"thread pass stopped: {o.get('state')}")
                break
            rv["replies_unavailable"] = True
            misses += 1
            continue
        got = _run("__fbx.extractPost(" + json.dumps(opts) + ")") or {}
        replies = ((got.get("review") or {}).get("replies")) or []
        if replies:
            rv["replies"], misses = replies, 0
        else:
            rv["replies_unavailable"] = True
            misses += 1
    if misses >= 3:
        notes.append("Facebook did not load comment threads (3 in a row); remaining marked replies_unavailable")
    missing = sum(1 for rv in reviews if rv.get("replies_unavailable"))
    status = "partial" if missing or len(reviews) < min(max_reviews, diag.get("review_total") or 0) else "ok"
    if missing:
        notes.append(f"{missing} review(s) with comments that could not be loaded")
    return _guard({"status": status, "reviews_url": rurl, "reviews": reviews, "diagnostics": diag,
                   "notes": "; ".join(notes), "threads_tried": tried}, max_reviews)


COLLECT_CACHE_S = 3 * 3600  # a page's reviews collected in the last 3 h are reused (preflight + extract = one pass)


def _cached_reviews(page, max_reviews=None):
    """(reviews, diag) collected from this Page in the last 3 h when they cover the request, else None."""
    cache = _read(f"cache/{fb_slug(page)}.json", {}) if page else {}
    want = int(max_reviews or 100000)
    cached = cache.get("reviews") or []
    complete = (cache.get("diag") or {}).get("scroll_reason") in ("reached_total", "no_more")
    # reuse only what covers this request: the preflight's 60 do not stand in for "all", and never return more than asked
    if cached and time.time() - cache.get("at", 0) < COLLECT_CACHE_S and (len(cached) >= want or complete):
        _say(f"  използвам току-що извлечените ревюта: {min(len(cached), want)} (без ново скролване)")
        return cached[:want], dict(cache.get("diag") or {})
    return None


def _collect(opts, reset=False):
    """Scroll the open reviews tab until everything is loaded, then extract → (reviews, diagnostics).
    The result is cached per page for 3 h: the preflight's sample page is not scrolled again in Phase 2."""
    try:
        here = fb_page_url(_h().js("location.href") or "") or ""
    except Exception:
        here = ""
    hit = None if reset else _cached_reviews(here, opts.get("maxReviews"))
    if hit:
        return hit
    reviews, diag = _collect_live(opts, reset)
    if here and reviews:
        _write(f"cache/{fb_slug(here)}.json", {"at": time.time(), "reviews": reviews, "diag": diag})
    return reviews, diag


def _collect_live(opts, reset=False):
    if reset:
        _run("__fbx.reset()")
    st = {}
    deadline = time.time() + SCROLL_MAX_S
    last_count = -1
    while time.time() < deadline:
        _stamp_posts(kind="review")
        try:
            st = _run("__fbx.scroll(" + json.dumps(opts) + ")") or {}
        except RuntimeError as e:   # a slow, heavy page: keep what is loaded instead of losing it all
            if not _eval_timeout(e):
                raise
            _say("  страницата не отговори навреме при скролването — вадя заредените досега")
            st = {**st, "done": False, "reason": "page_timeout"}
            break
        if st.get("count") != last_count:
            last_count = st.get("count")
            _say(f"  зареждам ревюта: {st.get('count')}/{st.get('target') if (st.get('target') or 0) < 100000 else '?'}")
        if st.get("done"):
            break
    sw = {}
    need = _run("__fbx.needsSweep(" + json.dumps(opts) + ")") or {}
    if isinstance(need, dict) and need.get("reviews") and not need.get("need"):
        _say("  няма ревюта с коментари — второто минаване не е нужно")
        sw = {"skipped": "no_comments"}
    elif time.time() < deadline:   # second pass in the same page: late reply previews, expanded texts
        _say(f"  второ минаване по списъка за отговорите на страницата ({need.get('need', '?') if isinstance(need, dict) else '?'} ревюта с коментари)…")
        first = True
        while time.time() < deadline:   # short chunks: one js() call must finish within ~25 s
            try:
                sw = _run("__fbx.sweep(" + json.dumps({**opts, "restart": first, "chunkMs": 12000,
                                                        "maxMs": int(max(30, min(1800, deadline - time.time())) * 1000)}) + ")") or {}
            except RuntimeError as e:
                # Dec 2026, McDonald's: one sweep call timed out and the 370 reviews already loaded were lost, so
                # the whole Page was read again (an hour of loads); now the sweep ends and the loaded ones are kept
                if not _eval_timeout(e):
                    raise
                _say("  второто минаване спря (страницата не отговори навреме) — пазя прочетеното")
                sw = {"stopped": "page_timeout"}
                break
            first = False
            if not isinstance(sw, dict):
                sw = {}
            if sw.get("done") or not sw:
                break
    try:
        data = _run("__fbx.extract(" + json.dumps(opts) + ")") or {}
    except RuntimeError as e:   # the page was just busy: one more try after a short rest
        if not _eval_timeout(e):
            raise
        time.sleep(10)
        data = _run("__fbx.extract(" + json.dumps(opts) + ")") or {}
    diag = data.get("diagnostics", {}) or {}
    diag["sweep"] = sw
    diag["scroll_reason"] = st.get("reason") or ("time_limit" if not st.get("done") else None)
    diag["scroll"] = {k: st.get(k) for k in ("count", "target", "stable", "nudges", "waited_ms")}
    return data.get("reviews", []) or [], diag


def _eval_timeout(e):
    """True for the browser's 'Runtime.evaluate timed out' (a heavy page), not for a script error."""
    return "timed out" in str(e).lower()


def _guard(res, max_reviews):
    """Health check of one location's result (same checks as fb_preflight, lenient coverage). When the data looks
    wrong (Facebook changed its UI), the result is NOT saved: status 'suspect', the agent repairs and redoes it."""
    health = fb_check_reviews(res["reviews"], res.get("diagnostics"), max_reviews=max_reviews, mode="run")
    res["health"] = health
    if health["healthy"] is False:
        res["fallback_status"] = res["status"]
        res["status"] = "suspect"
        res["notes"] = "; ".join(x for x in (res.get("notes"), "extractor health failed: " + ", ".join(health["failed"])) if x)
        _record_alert(res.get("reviews_url"), health)
    return res


_CHAT_TEXT = re.compile(r"Съобщението (не е възстановено|е изпратено)|Message (not restored|sent)\b", re.I)


def _drop_chat_units(reviews):
    """Never save the account's own Messenger chat previews as reviews (Wagamama UK / Five Guys UK: the docked chat
    units were read as reviews, with no reviewer, verdict or link). A review with none of those three is dropped too."""
    keep = []
    for r in reviews or []:
        if not isinstance(r, dict):
            continue
        if _CHAT_TEXT.search(str(r.get("text") or "")[:400]):
            continue
        if not r.get("reviewer") and not r.get("permalink") and r.get("recommends") is None:
            continue
        keep.append(r)
    return keep


def fb_save_result(location, result, notes="", folder="results"):
    """Save one finished location (call it for EVERY location, also for no_reviews / errors)."""
    loc = dict(location if isinstance(location, dict) else {"url": str(location)})
    url = fb_page_url(loc.get("url", "")) or loc.get("url")
    if not loc.get("name"):  # fb_extract_reviews(url) with no name: the name (and address) from the location list
        known = next((l for l in _read("locations.json", []) if fb_page_url(l.get("url", "")) == url), {})
        loc = {**known, **{k: v for k, v in loc.items() if v not in (None, "")}}
    if folder == "results":  # one Page = one set of reviews: a store with the brand's / another store's Page has none
        owner = next((b for b in fb_brand_pages() if fb_page_url(b.get("url", "")) == url), None)
        if owner and (loc.get("name") or "").strip().lower() == (owner.get("name") or "").strip().lower():
            _say(f"  {owner.get('name')} е страницата на бранда — тя е в раздела „Бранд“, не като локация")
            return {"saved": None, "status": "is_brand_page", "reviews": 0}
        other = None
        for p in sorted((_WS / "results").glob("*.json")) if (_WS / "results").exists() else []:
            d = _read(f"results/{p.name}", {})
            dl = (d.get("location") if isinstance(d, dict) else None) or {}
            if not isinstance(dl, dict):
                continue
            if not p.stem.startswith("_") and fb_page_url(dl.get("url", "")) == url and dl.get("name") != loc.get("name"):
                other = dl.get("name")
                break
        if owner or other:
            import hashlib
            who = f"на бранда „{owner.get('name')}“" if owner else f"на „{other}“"
            key = fb_slug(url) + "--" + hashlib.md5((loc.get("name") or "").encode()).hexdigest()[:8]
            _write(f"results/{key}.json", {"location": {**loc, "url": url}, "status": "no_own_page", "reviews": [],
                                           "review_total": None,
                                           "notes": f"няма собствена Facebook страница — ревютата са в страницата {who}"})
            _say(f"✓ Записах обекта {loc.get('name')}: без своя страница (ревютата са в страницата {who})")
            return {"saved": f"results/{key}.json", "status": "no_own_page", "reviews": 0}
    for k, v in ((result.get("diagnostics") or {}).get("page") or {}).items():
        if v and not loc.get(k) and k != "name":
            loc[k] = v
    _fill_country(loc)
    # The agent may save a Page again from the saved file itself (no "diagnostics"): Kaufland Slovensko re-saved all 56
    # and lost every Facebook total. Keep what is known: diagnostics, else the result's own field, else the file's.
    before = _read(f"{folder}/{fb_slug(url)}.json", {}) if url else {}
    before = before if isinstance(before, dict) else {}
    total = (result.get("diagnostics") or {}).get("review_total") or result.get("review_total") or before.get("review_total")
    parts = []
    for x in (result.get("notes", ""), notes):
        for n in str(x or "").split("; "):
            if n and n not in parts:   # the same note saved twice is said once
                parts.append(n)
    out = {"location": {**loc, "url": url}, "status": result.get("status", "unknown"),
           "reviews_url": result.get("reviews_url"), "reviews": _drop_chat_units(result.get("reviews", [])),
           "review_total": total, "notes": "; ".join(parts)}
    rp = result.get("recommend_pct")
    if rp is None:
        rp = (result.get("diagnostics") or {}).get("recommend_pct")   # "80% препоръка" on the reviews tab
    if rp is None:
        rp = before.get("recommend_pct")
    if rp is not None:
        out["recommend_pct"] = rp
    ads = (result.get("diagnostics") or {}).get("ads")
    if ads is None:
        ads = result.get("ads", before.get("ads"))
    if ads is not None:
        out["ads"] = ads
    _write(f"{folder}/{fb_slug(url)}.json", out)
    _say(f"✓ Записах {'бранда' if folder == 'brand' else 'локацията'} {loc.get('name') or _short(url)}: "
         f"{out['status']}, {len(out['reviews'])} ревюта")
    partial = _WS / "results" / f"_partial_{fb_slug(url)}.json"
    if partial.exists():
        partial.unlink()
    return {"saved": f"{folder}/{fb_slug(url)}.json", "status": out["status"], "reviews": len(out["reviews"])}


def fb_progress():
    """{'locations': n, 'done': n, 'todo': [location dicts not saved yet], 'stopped': reason|None}."""
    if sys._getframe(1).f_globals is not globals():
        _idle_guard("fb_progress")
    locs = fb_locations()
    done = {p.stem for p in (_WS / "results").glob("*.json") if not p.stem.startswith("_")} if (_WS / "results").exists() else set()
    todo = [l for l in locs if fb_slug(l["url"]) not in done]
    pf = _read(PREFLIGHT_FILE, {})
    brands = fb_brand_pages()
    bdone = {p.stem for p in (_WS / "brand").glob("*.json")} if (_WS / "brand").exists() else set()
    return {"locations": len(locs), "done": len(locs) - len(todo), "todo": todo, "stopped": fb_stopped(),
            "brand_pages": len(brands), "brand_todo": [b for b in brands if fb_slug(b["url"]) not in bdone],
            "preflight": {"healthy": pf.get("healthy"), "at": pf.get("at"), "failed": pf.get("failed", []),
                          "due": (not LITE) and _preflight_due(pf), "unhealthy_streak": pf.get("unhealthy_streak", 0)},
            "override_active": bool(_override_src().strip()),
            "posts_todo": _posts_todo(), "comments_todo": _comments_todo(),
            "next": _next_step(locs, todo, [b for b in brands if fb_slug(b["url"]) not in bdone])}


def _next_step_now():
    p = fb_progress()
    return p["next"]


def _next_step(locs, todo, brand_todo):
    """One plain instruction: what the agent does now (the round ends with done once there is nothing left)."""
    if fb_stopped():
        return f"STOPPED: {fb_stopped()} — finish the round now and report it"
    if PHASE == "content":
        if brand_todo:  # found from the store Pages' posts during this phase
            return ("extract the brand Page(s) in brand_todo with fb_extract_brand(url, name=...) first (the store "
                    "Pages show its posts), then continue with fb_extract_posts() / fb_extract_comments()")
        if _posts_todo() or _comments_todo():
            return "content: call fb_extract_posts() / fb_extract_comments() as content.md says"
        return "DONE: posts and comments are complete — finish the round now with the summary; open no more pages"
    if brand_todo:
        return "extract the brand Page(s) in brand_todo with fb_extract_brand(url, name=...)"
    if todo:
        return f"extract the next location in todo with fb_extract_reviews(url, name=...) ({len(todo)} left)"
    if not (_search_state().get("closed") or _CFG.get("locations_given")):
        return "find location Pages: fb_search_pages with the brand plus city names, then fb_add_locations"
    return (f"DONE: the reviews are complete ({len(locs)} locations, brand Page(s) extracted) — finish the round now "
            "with the summary; open no more pages (0 location Pages is a valid result: say so in notes)")


# ------------------------------------------------------------------ preflight / self-repair
def _share(n, total):
    return round(n / total, 3) if total else 0.0


def fb_check_reviews(reviews, diagnostics=None, max_reviews=None, mode="preflight"):
    """Health of an extraction against the output contract (pure: no page access).
    → {healthy: True|False|None, failed: [check names], warnings: [...], stats: {...}, details: {check: why}}.
    healthy None = inconclusive (the sample page has no reviews: pick another sample)."""
    diag = diagnostics or {}
    reviews = reviews or []
    n = len(reviews)
    total = diag.get("review_total")
    failed, warnings, details = [], [], {}

    def fail(name, why):
        failed.append(name)
        details[name] = why

    if diag.get("override_error"):
        fail("override_runs", f"the override threw: {str(diag['override_error'])[:300]}")
    bad = []
    for i, rv in enumerate(reviews):
        if not isinstance(rv, dict):
            bad.append(f"#{i} is {type(rv).__name__}, not an object")
            continue
        for k, types in CONTRACT.items():
            if k not in rv:
                bad.append(f"#{i} lacks '{k}'")
            elif not isinstance(rv[k], types) or (k in ("rating", "comment_count") and isinstance(rv[k], bool)):
                bad.append(f"#{i} '{k}' is {type(rv[k]).__name__}")
    if bad:
        fail("schema", "; ".join(bad[:5]) + (f" (+{len(bad) - 5} more)" if len(bad) > 5 else ""))
    rv_ok = [rv for rv in reviews if isinstance(rv, dict)]

    stats = {"reviews": n, "review_total": total, "tab_state": diag.get("tab_state"),
             # a review with a reviewer, a verdict and a date but no text is real (Facebook allowed text-less
             # recommendations until ~2019); only units with none of that are broken / placeholder units
             "empty_text": _share(sum(1 for r in rv_ok if not (r.get("text") or "").strip()
                                      and not (r.get("reviewer") and r.get("recommends") is not None
                                               and (r.get("date_text") or r.get("date_full")))), n),
             "textless": _share(sum(1 for r in rv_ok if not (r.get("text") or "").strip()), n),
             "null_verdict": _share(sum(1 for r in rv_ok if r.get("recommends") is None), n),
             "missing_permalink": _share(sum(1 for r in rv_ok if not r.get("permalink")), n),
             "missing_reviewer": _share(sum(1 for r in rv_ok if not (r.get("reviewer") or "").strip()), n),
             "missing_date": _share(sum(1 for r in rv_ok if not r.get("date_text")), n),
             "with_comment_count": sum(1 for r in rv_ok if r.get("comment_count") is not None),
             "comments_counted": sum(r.get("comment_count") or 0 for r in rv_ok
                                     if isinstance(r.get("comment_count"), int))}
    keys = [r.get("permalink") or f"{r.get('reviewer')}|{(r.get('text') or '')[:80]}" for r in rv_ok]
    stats["duplicates"] = _share(len(keys) - len(set(keys)), n)

    if n == 0:
        if total:
            fail("found_reviews", f"the page says {total} reviews, the extractor read 0 (posts/units not found)")
        elif diag.get("tab_state") in ("no_reviews", "reviews_disabled", "not_found"):
            return {"healthy": None, "failed": failed, "warnings": ["sample page has no reviews: use another sample"],
                    "stats": stats, "details": details}
        else:
            fail("found_reviews", "0 reviews read and the page total is unknown (tab_state "
                                  f"{diag.get('tab_state')!r}): look at the page")
    else:
        if total:
            expect = min(total, max_reviews or total)
            cov = round(n / expect, 3) if expect else 1.0
            stats["coverage"] = cov
            need = HEALTH["coverage_min"] if mode == "preflight" else HEALTH["coverage_min_run"]
            # the list ended by itself: a long one (30+ read), or a short one with a fair share read (Fornetti
            # Falatozó: 6 of 11, Pásztó: 3 of 6 — Facebook counts ratings it does not list on small pages too)
            list_end = diag.get("scroll_reason") == "no_more" and (n >= 30 or (n >= 2 and cov >= 0.3))
            if cov < need and expect - n > 2 and list_end:
                # the list itself stopped loading after a long wait with a healthy sample: Facebook's count includes
                # old ratings it no longer lists. Keep what was read (partial), do not "repair" the extractor.
                warnings.append(f"list_end: Facebook stopped listing at {n} of {expect} reviews (its count includes "
                                "old ratings it does not show) — saved as partial")
            elif cov < need and expect - n > 2 and mode != "preflight" and n >= 1:
                # during the run a gap alone is Facebook's own limit far more often than a broken extractor (the
                # preflight sample already proved the extractor): save as partial, never start a "repair" over it
                warnings.append(f"low_coverage: read {n} of {expect} reviews ({cov:.0%}) — saved as partial")
            elif cov < need and expect - n > 2:  # a tiny page (3 of 4): Facebook counts ratings it does not show
                fail("coverage", f"read {n} of {expect} reviews ({cov:.0%} < {need:.0%}): units/scrolling/accumulation")
            if n > total * HEALTH["over_total_factor"] + 2:
                fail("over_total", f"read {n} but the page says {total}: non-review units or duplicates are parsed")
        else:
            warnings.append("page total ('N reviews') not parsed: coverage unchecked (check __fbx.reviewTotal)")
        small = n < HEALTH["min_sample"]  # on tiny samples only "all missing" fails
        for key, lim, what in (("empty_text", "empty_text_max", "review text (message / text blocks)"),
                               ("null_verdict", "null_verdict_max", "recommends verdict (re.POS / re.NEG)"),
                               ("missing_permalink", "missing_permalink_max", "permalink (re.POST_LINK)"),
                               ("missing_reviewer", "missing_reviewer_max", "reviewer (header link)"),
                               ("duplicates", "duplicate_max", "duplicates (permalink / key)")):
            limit = 0.999 if small and key != "duplicates" else HEALTH[lim]
            if stats[key] > limit:
                fail(key, f"{stats[key]:.0%} of reviews lack/break the {what} (limit {limit:.0%})")
        if "empty_text" not in failed and n >= 5 and stats["textless"] > 0.8:   # old text-less recs are a part, never ~all
            fail("empty_text", f"{stats['textless']:.0%} of reviews have no text: the text parsing broke (text blocks)")
        if stats["missing_date"] > HEALTH["missing_date_warn"]:
            warnings.append(f"{stats['missing_date']:.0%} of reviews have no date_text")
        if n >= HEALTH["comment_count_warn_sample"] and not stats["with_comment_count"]:
            warnings.append("no review has a comment_count: check re.COMMENT_COUNT if the page shows comment counts")
        leaks = sum(1 for r in rv_ok if r.get("header") and r.get("text") and r["header"][:40] in r["text"])
        if leaks > n * 0.3:
            warnings.append(f"{leaks} review text(s) contain the header line (verdict text leaks into the review)")
        warnings += _reply_warnings(rv_ok, stats)
    return {"healthy": not failed, "failed": failed, "warnings": warnings, "stats": stats, "details": details}


_REPLY_BADGE = re.compile(r"^(от автора|автор|author|by the author|top fan|топ фен)\b", re.I)
_REPLY_MORE = re.compile(r"(вижте повече|виж още|see more|read more)\s*$", re.I)


def _reply_warnings(reviews, stats):
    """Warnings (never failures) about the Page's replies shown under reviews; fills stats['replies']."""
    reps = [c for r in reviews for c in (r.get("replies") or [])]
    bad = sum(1 for c in reps if not isinstance(c, dict))
    reps = [c for c in reps if isinstance(c, dict)]
    m = len(reps)
    counted = [r for r in reviews if isinstance(r.get("comment_count"), int)]
    over = sum(1 for r in counted if len(r.get("replies") or []) > r["comment_count"])
    st = {"replies": m, "reviews_with_replies": sum(1 for r in reviews if r.get("replies")),
          "truncated": _share(sum(1 for c in reps if c.get("truncated")), m),
          "empty_text": _share(sum(1 for c in reps if not (c.get("text") or "").strip()), m),
          "no_author": _share(sum(1 for c in reps if not (c.get("author") or "").strip()), m),
          "badge_in_text": sum(1 for c in reps if _REPLY_BADGE.match((c.get("text") or "").strip())),
          "see_more_in_text": sum(1 for c in reps if _REPLY_MORE.search((c.get("text") or "").strip())),
          "more_than_counted": over}
    stats["replies"] = st
    out = []
    if bad:
        out.append(f"replies: {bad} entr(y/ies) are not objects")
    if not m:
        return out
    if st["truncated"] > HEALTH["reply_truncated_warn"]:
        out.append(f"replies: {st['truncated']:.0%} still cut off at 'See more / Вижте повече' (check re.EXPAND / sweep)")
    if st["empty_text"] > HEALTH["reply_empty_warn"]:
        out.append(f"replies: {st['empty_text']:.0%} have no text (check parseComment / textBlocks)")
    if st["no_author"] > HEALTH["reply_no_author_warn"]:
        out.append(f"replies: {st['no_author']:.0%} have no author (check labelAuthor / re.COMMENT_LABEL)")
    if st["badge_in_text"]:
        out.append(f"replies: {st['badge_in_text']} text(s) start with the author badge ('от автора' / 'Author')")
    if st["see_more_in_text"]:
        out.append(f"replies: {st['see_more_in_text']} text(s) end with 'See more / Вижте повече' (expander text kept)")
    if counted and over > len(counted) * HEALTH["reply_over_count_warn"]:
        out.append(f"replies: {over} review(s) have more replies than their comment_count (non-replies parsed as replies?)")
    return out


def fb_check_search(results):
    """Health of fb_search_pages() output → {healthy, failed, warnings, stats}."""
    if isinstance(results, dict) and results.get("error"):
        st = (results["error"] or {}).get("state")
        return {"healthy": False, "failed": ["search_open"], "warnings": [], "stats": {"state": st},
                "details": {"search_open": f"search page did not open: {st}"}}
    results = results or []
    n = len(results)
    with_snip = sum(1 for r in results if (r.get("snippet") or "").strip())
    stats = {"results": n, "with_snippet": with_snip, "sample": [r.get("name") for r in results[:5]]}
    failed, warnings, details = [], [], {}
    if n == 0:
        failed.append("search_results")
        details["search_results"] = "0 Page results parsed (check __fbx.searchResults on the search page)"
    elif with_snip < n * 0.5:
        warnings.append(f"only {with_snip}/{n} results have a snippet (address / category)")
    return {"healthy": not failed, "failed": failed, "warnings": warnings, "stats": stats, "details": details}


def _preflight_due(pf=None):
    pf = _read(PREFLIGHT_FILE, {}) if pf is None else pf
    if not pf.get("healthy") or pf.get("reviews_checked") is False:
        return True
    if pf.get("override_sig") != _override_sig():
        return True
    try:
        age_h = (datetime.now() - datetime.fromisoformat(pf["at"])).total_seconds() / 3600
    except (KeyError, ValueError, TypeError):
        return True
    return age_h > PREFLIGHT_MAX_AGE_H


def _override_sig():
    src = _override_src()
    return hashlib.sha1(src.encode()).hexdigest()[:12] if src.strip() else None


def _record_alert(url, health):
    pf = _read(PREFLIGHT_FILE, {})
    pf.setdefault("run_alerts", []).append({"at": datetime.now().isoformat(timespec="seconds"), "url": url,
                                            "failed": health["failed"], "stats": health["stats"]})
    pf["run_alerts"] = pf["run_alerts"][-20:]
    _write(PREFLIGHT_FILE, pf)


def _trim(rv):
    return {k: (v[:160] if isinstance(v, str) else v) for k, v in rv.items() if k != "replies"} | \
        {"replies": len(rv.get("replies") or [])}


PREFLIGHT_NONE_LIMIT = 3  # health checks in a row that found no review on any sample page


def fb_preflight(sample_url=None, search_query=None, reload=True, max_reviews=60):
    """Is the extractor still reading Facebook correctly? Runs it on one known reviews page and checks the result
    against the output contract (see preflight.md).
      sample_url    a location / reviews URL; default: the first locations in locations.json (up to 3 are tried
                    when a page has no reviews)
      search_query  also check fb_search_pages(search_query) (one more page load), e.g. the brand
      reload=False  re-check the page that is open now, without a new page load (use this while repairing)
    → {healthy: True|False|None, failed, warnings, reviews: {...}, search: {...}, override, next}.
    healthy None: nothing to check yet (no location known) → run it again after the first fb_add_locations.
    Saved to preflight.json; fb_progress() shows it."""
    if LITE:  # logged-out visitors see no review list: nothing to check or repair here (lite reads public Page data)
        return {"healthy": None, "lite": True, "note": "lite mode: reviews are not visible logged out; no review checks, "
                "do not repair the extractor for missing reviews"}
    if fb_stopped():
        return {"healthy": False, "stop": True, "reason": fb_stopped()}
    rep = {"at": datetime.now().isoformat(timespec="seconds"), "override": fb_override(code=False)}
    opts = {"pageName": "", "maxReviews": max_reviews, "steps": 4, "delayMs": 900}
    rev = None
    if not reload:
        reviews, diag = _collect(opts, reset=True)
        rev = {"url": diag.get("url"), **fb_check_reviews(reviews, diag, max_reviews, "preflight"),
               "sample": [_trim(r) for r in reviews[:3] if isinstance(r, dict)], "diagnostics": diag}
    else:
        last = _read(PREFLIGHT_FILE, {})
        if not sample_url and last.get("none_streak", 0) >= PREFLIGHT_NONE_LIMIT:
            # Lidl BG: 33 preflights, every one "0 of 60" (the stores show no reviews) — nothing more to learn
            return {**last, "skipped": True, "next": "the first locations show no reviews in several checks: go on "
                    "with the run, do not call fb_preflight() again (fb_extract_reviews checks each page itself)"}
        cands = [sample_url] if sample_url else [l["url"] for l in fb_locations()[:3]]
        short = None   # a page that only shows part of its reviews (Facebook does that) is not proof of a broken
        for u in cands:  # extractor: try the next sample page before calling the run unhealthy (Domino's, Fornetti)
            rurl = u if re.search(r"/reviews|sk=reviews", u) else fb_reviews_url(u)
            o = fb_open(rurl)
            if o.get("state") in ("login_required", "blocked", "stopped", "cap_reached"):
                rep.update(healthy=False, stop=True, reason=o.get("reason") or o.get("state"))
                return rep
            if not o.get("ok"):
                rev = {"url": rurl, "healthy": None, "failed": [], "warnings": [f"page state {o.get('state')}"]}
                continue
            reviews, diag = _collect(opts)
            rev = {"url": rurl, **fb_check_reviews(reviews, diag, max_reviews, "preflight"),
                   "sample": [_trim(r) for r in reviews[:3] if isinstance(r, dict)], "diagnostics": diag}
            if rev["healthy"] is False and rev.get("failed") == ["coverage"] and not sample_url:
                short = short or rev
                continue
            if rev["healthy"] is not None:
                break
        if short and (rev is None or rev.get("healthy") is not True):
            rev = short
    rep["reviews"] = rev
    rep["override"] = fb_override(code=False)
    if rep["override"]["error"] and rev is not None:
        rev["healthy"] = False
        rev["failed"] = ["override_parses"] + rev.get("failed", [])
        rev.setdefault("details", {})["override_parses"] = "the override does not parse (bundled extractor was used): " \
            + rep["override"]["error"][:300]
    if search_query:
        rep["search"] = {"query": search_query, **fb_check_search(fb_search_pages(search_query, scrolls=2))}
        if rep["search"]["stats"].get("state") in ("login_required", "blocked", "stopped", "cap_reached"):
            rep.update(healthy=False, stop=True, reason=rep["search"]["stats"]["state"])
            return rep
    parts = [x for x in (rev, rep.get("search")) if x]
    failed = [f for x in parts for f in x.get("failed", [])]
    if failed:
        healthy = False
    elif rev is None or rev.get("healthy") is None:
        healthy = None
    else:
        healthy = True
    old = _read(PREFLIGHT_FILE, {})
    rep.update(healthy=healthy, failed=failed, reviews_checked=bool(rev and rev.get("healthy") is not None),
               warnings=[w for x in parts for w in x.get("warnings", [])], override_sig=_override_sig(),
               unhealthy_streak=(old.get("unhealthy_streak", 0) + 1) if healthy is False else 0,
               none_streak=(old.get("none_streak", 0) + 1) if healthy is None and reload and not sample_url
               and rev is not None else 0,
               run_alerts=[] if healthy else old.get("run_alerts", []))
    if healthy is True:
        rep["next"] = "healthy: continue with the run"
    elif healthy is None:
        rep["next"] = "no reviews page checked yet: run fb_preflight() again once locations.json has locations"
    else:
        rep["next"] = ("UNHEALTHY: do not collect reviews. Repair (preflight.md → Repair): inspect the page, "
                       "fb_save_override(js, note), then fb_preflight(reload=False) until healthy")
    _write(PREFLIGHT_FILE, {k: v for k, v in rep.items() if k != "reviews"} |
           {"reviews": {k: v for k, v in (rev or {}).items() if k not in ("diagnostics", "sample")}})
    if rep["override"]["active"] and healthy is not None:
        log = _read("override_log.json", [])
        if log and log[-1].get("action") == "save":
            log[-1].setdefault("preflight", []).append({"at": rep["at"], "healthy": healthy, "failed": failed})
            _write("override_log.json", log)
    return rep


def fb_override(code=True):
    """The current extractor override: {active, path, error, log (last 5), code}."""
    src = _override_src()
    st = _read("override_status.json", {})
    out = {"active": bool(src.strip()), "path": str(_WS / OVERRIDE_FILE),
           "error": st.get("error") if src.strip() and st.get("sig") == _override_sig() else None,
           "log": _read("override_log.json", [])[-5:]}
    if code:
        out["code"] = src
    return out


def _js_syntax_error(code):
    """Syntax check of the full bundle with node (if installed); None = fine or cannot check."""
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(_bundle("true", override=code))
        path = f.name
    try:
        r = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=20)
        return None if r.returncode == 0 else (r.stderr or r.stdout).strip()[-1500:]
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        os.unlink(path)


def fb_save_override(js_code, note):
    """Save a repair of the extractor: JS that runs right after fb_extract.js and changes parts of window.__fbx
    (__fbx.sel.*, __fbx.re.*, __fbx.posts, __fbx.parsePost, __fbx.reviewTotal, __fbx.searchResults ...).
    `note` = what Facebook changed and what you changed (kept in override_log.json). The previous version is kept
    in overrides/. Every helper loads the override from now on. Then run fb_preflight(reload=False)."""
    code = (js_code or "").strip()
    if not code:
        return {"saved": False, "error": "empty override: use fb_clear_override(note) to remove it"}
    if not (note or "").strip():
        return {"saved": False, "error": "say in `note` what Facebook changed and what the override changes"}
    if re.search(r"pageState\s*=", code):
        return {"saved": False, "error": "pageState (login / checkpoint detection) cannot be overridden"}
    err = _js_syntax_error(code)
    if err:
        return {"saved": False, "error": "syntax error: " + err}
    prev = _override_src()
    n = len(_read("override_log.json", [])) + 1
    if prev.strip():
        (_WS / "overrides").mkdir(exist_ok=True)
        (_WS / "overrides" / f"fb_extract_override.{n - 1}.js").write_text(prev)
    stamp = datetime.now().isoformat(timespec="seconds")
    header = f"// fb_extract_override.js v{n} — {stamp}\n// " + note.strip().replace("\n", "\n// ") + "\n"
    if "__fbx.override" not in code:
        code += f"\nwindow.__fbx.override = {json.dumps({'version': n, 'note': note.strip()[:300]}, ensure_ascii=False)};"
    (_WS / OVERRIDE_FILE).write_text(header + code + "\n")
    p = _WS / "override_status.json"
    if p.exists():
        p.unlink()
    log = _read("override_log.json", [])
    log.append({"version": n, "at": stamp, "action": "save", "note": note.strip(), "chars": len(code)})
    _write("override_log.json", log)
    return {"saved": True, "version": n, "path": str(_WS / OVERRIDE_FILE),
            "next": "fb_preflight(reload=False) on the open reviews page"}


def fb_clear_override(note):
    """Remove the override (back to the bundled extractor); the file is kept in overrides/."""
    prev = _override_src()
    if not prev.strip():
        return {"cleared": False, "reason": "no override active"}
    log = _read("override_log.json", [])
    (_WS / "overrides").mkdir(exist_ok=True)
    (_WS / "overrides" / f"fb_extract_override.{len(log)}.cleared.js").write_text(prev)
    (_WS / OVERRIDE_FILE).unlink()
    log.append({"version": len(log) + 1, "at": datetime.now().isoformat(timespec="seconds"), "action": "clear",
                "note": note})
    _write("override_log.json", log)
    return {"cleared": True}


# ------------------------------------------------------------------ lite mode (no Facebook login)
_last_search = [0.0]


def fb_web_search(query, pages=1):
    """Bing web search (no login anywhere) → [{title, url, snippet}] of facebook.com results; or {'error': ...}.
    Paced (6–12 s between searches). A search-engine challenge (CAPTCHA) is never solved: the result says
    'search_challenge' and you stop using web search for this run."""
    from urllib.parse import quote

    st, key, cached = _search_gate(query, "web")
    if cached is not None:
        return cached
    h = _h()
    out, seen = [], set()
    for page in range(max(1, pages)):
        gap = random.uniform(6, 12) - (time.time() - _last_search[0])
        if gap > 0:
            time.sleep(gap)
        first = page * 10 + 1
        h.goto_url(f"https://www.bing.com/search?q={quote(query)}&setlang=bg&first={first}")
        try:
            h.wait_for_load(15)
        except Exception:
            pass
        time.sleep(2.5)
        _last_search[0] = time.time()
        text = h.js("document.body.innerText.slice(0, 1500)") or ""
        _say(f"Търся в Bing: „{query}“")
        if SEARCH_CHALLENGE.search(text):
            _say("  Bing поиска CAPTCHA — спирам търсенето там (не я решавам)")
            return {"error": "search_challenge", "engine": "bing", "query": query}
        for r in _js("__fbx.webResults()") or []:
            url = fb_page_url(r.get("url", ""))
            if url and url not in seen:
                seen.add(url)
                out.append({**r, "page_url": url})
    _search_note(st, key, out)
    return out


def _page_details(url, page_id=None):
    """The Page's active ads in Meta's Ad Library (public, no login): {ads_running, ads_active, ads: [...]}.
    ("Page transparency" — creation date, name changes — is no longer shown on Pages, 2026.) One extra paced page;
    nothing, and never a stop, when the Page id is unknown or the library does not answer."""
    if not (PAGE_DETAILS and ADS) or fb_stopped():
        return {}
    page = fb_page_url(url) or url
    pid = page_id or (re.search(r"[?&]id=(\d+)", page) or [None, None])[1]
    if not pid:
        try:
            pid = _run("__fbx.pageId()")
        except Exception:
            pid = None
    if not pid:
        return {}
    lib = ("https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=ALL"
           f"&is_targeted_country=false&media_type=all&search_type=page&view_all_page_id={pid}")
    r = fb_open(lib)
    if not isinstance(r, dict) or not r.get("ok"):
        return {}
    res, seen = {}, -1
    for _ in range(12):  # the library loads cards as you scroll
        time.sleep(2)
        res = _run("__fbx.adsLibrary()")
        res = res if isinstance(res, dict) else {}
        n = len(res.get("ads") or [])
        if res.get("total") == 0 or n == seen or n >= 200:
            break
        seen = n
        try:
            _h().js("window.scrollTo(0, document.documentElement.scrollHeight)")
        except Exception:
            break
    total = res.get("total")
    if total is None:
        return {}
    _say(f"  реклами в Ad Library: {total} активни" if total else "  реклами в Ad Library: няма активни")
    return {"page_id": pid, "ads_running": bool(total), "ads_active": total, "ads": (res.get("ads") or [])[:200]}


def fb_page_summary(url, ads=None):
    """Public data of a Facebook Page WITHOUT login: {name, category, address, phone, website, hours, followers,
    recommend_pct, review_total, first_review, state}. state 'ok' = read; 'not_found' / 'blocked' / 'stopped' as
    fb_open says (a redirect to the login page counts as 'login_required' and stops the run)."""
    page = fb_page_url(url) or url
    r = fb_open(page)
    if not r.get("ok"):
        return {"url": page, "state": r.get("state", "unknown"), "reason": r.get("reason")}
    s = {}
    for _ in range(10):  # the public view loads slowly: wait until the header data is there (≤ ~20 s)
        s = _js("__fbx.pageSummary()") or {}
        if s.get("name") and (s.get("recommend_pct") is not None or s.get("category")):
            break
        time.sleep(2)
    s["state"] = "ok"
    s["url"] = page
    try:
        s["page_id"] = _js("__fbx.pageId()")
    except Exception:
        pass
    det = _page_details(page, s.get("page_id")) if (ADS_LOCATIONS if ads is None else ads) else {}
    s["ads"] = det.pop("ads", None)
    s.update(det)
    rec = (f"{s['recommend_pct']}% препоръка, {s.get('review_total')} ревюта" if s.get("recommend_pct") is not None
           else "без препоръки/ревюта")
    _say(f"  публични данни: {s.get('name') or _short(page)} — {rec}, {s.get('address') or 'без адрес'}")
    return s


def fb_save_summary(location, summary, folder="results"):
    """Save one location in lite mode (results/<slug>.json, status 'summary_only'; or the failure state)."""
    loc = dict(location if isinstance(location, dict) else {"url": str(location)})
    url = fb_page_url(loc.get("url", "")) or loc.get("url")
    for k in PAGE_KEYS + DETAIL_KEYS:
        if summary.get(k) not in (None, "", []) and not loc.get(k):
            loc[k] = summary[k]
    if summary.get("name") and (not loc.get("name") or " " not in loc["name"]):  # a slug like "HappyRakovski"
        loc["name"] = summary["name"]
    _fill_country(loc)
    if summary.get("recommend_pct") is not None:
        loc["rating_text"] = f"{summary['recommend_pct']}% препоръка ({summary.get('review_total')} отзива)"
    state = summary.get("state", "unknown")
    status = "summary_only" if state == "ok" else ("not_found" if state == "not_found" else "error")
    first = summary.get("first_review")
    reviews = [{"reviewer": None, "recommends": first.get("recommends"), "text": first.get("text"),
                "date_text": None, "permalink": None, "replies": []}] if first else []
    out = {"location": {**loc, "url": url}, "status": status, "reviews_url": None, "reviews": reviews,
           "review_total": summary.get("review_total"), "recommend_pct": summary.get("recommend_pct"),
           "notes": ("публични данни без вход (лек режим)" if LITE else "публични данни; страницата няма ревюта/препоръки")
                    + (f"; {summary.get('reason')}" if summary.get("reason") else "")}
    if summary.get("ads") is not None:
        out["ads"] = summary["ads"]
    _write(f"{folder}/{fb_slug(url)}.json", out)
    _say(f"✓ Записах {'бранда' if folder == 'brand' else 'локацията'} {loc.get('name') or _short(url)}: {status}")
    return {"saved": f"{folder}/{fb_slug(url)}.json", "status": status, "recommend_pct": summary.get("recommend_pct"),
            "review_total": summary.get("review_total")}



# ------------------------------------------------------------------ the brand's own Pages (a separate section)
def fb_add_brand_pages(items):
    """Record the brand's official Pages (global / country), [{name, url, scope}] → brand_pages.json. They are a
    separate section of the report and are never counted as locations."""
    pages = _read("brand_pages.json", [])
    known = {b["url"] for b in pages}
    target = _norm_country(_CFG.get("country")) if str(_CFG.get("country") or "all").lower() not in (
        "all", "world", "всички") else None
    added, refused, refused_urls = 0, [], set()
    for it in items or []:
        url = fb_page_url((it or {}).get("url", ""))
        if not url or url in known:
            continue
        c = _brand_page_country(it)
        if target and c and c.lower() != target.lower():  # 'dm България' → not dm Deutschland
            refused.append(f"{it.get('name') or _short(url)} ({c})")
            refused_urls.add(url)
            continue
        pages.append({"name": it.get("name"), "url": url, "scope": it.get("scope")})
        _say(f"Официална страница на бранда: {it.get('name') or _short(url)}")
        known.add(url)
        added += 1
    if target and any((_brand_page_country(b) or "").lower() == target.lower() for b in pages):
        # 'KFC България' has its own Page: the worldwide one (another language, another market) is not this run's
        world = [b for b in pages if str(b.get("scope") or "").strip().lower() in ("global", "world", "international")]
        if world:
            pages = [b for b in pages if b not in world]
            refused += [f"{b.get('name') or _short(b['url'])} (global)" for b in world]
            refused_urls |= {b["url"] for b in world}
            added -= len([b for b in world if b["url"] not in {x["url"] for x in _read("brand_pages.json", [])}])
    _write("brand_pages.json", pages)
    if refused_urls:  # remembered, so the agent cannot extract one later (Kaufland Polska read the German Page)
        _write("brand_refused.json", sorted(set(_read("brand_refused.json", [])) | refused_urls))
    # a brand page that slipped into the location list is moved out of it
    locs = _read("locations.json", [])
    kept = [l for l in locs if l.get("url") not in known]
    if len(kept) != len(locs):
        _write("locations.json", kept)
    out = {"added": added, "total": len(pages)}
    if refused:
        _say(f"Пропускам страници на бранда извън {target}: " + ", ".join(refused)[:300])
        out["refused"] = refused
        out["note"] = f"this run is for {target} only; Pages of other countries are not part of it"
    return out


BRAND_MIN_FOLLOWERS = 300


def _count(text):
    """'1' → 1, '36,837' → 36837, '1.2K' / '456 хил.' → 1200 / 456000; None when there is no number."""
    m = re.match(r"\s*([\d.,\s]*\d)\s*(хил\.|млн\.|[KkMm])?", str(text or "").replace("\xa0", " "))
    if not m:
        return None
    num, unit = m.group(1).replace(" ", ""), (m.group(2) or "").lower()
    if not unit and re.fullmatch(r"\d{1,3}([.,]\d{3})+", num):
        num = re.sub(r"[.,]", "", num)
    try:
        return int(float(num.replace(",", ".")) * {"хил.": 1e3, "k": 1e3, "млн.": 1e6, "m": 1e6}.get(unit, 1))
    except ValueError:
        return None


def fb_brand_pages():
    return _read("brand_pages.json", [])


def fb_extract_brand(url, name=None, max_reviews=None):
    """The brand's own Page as its own section (brand/<slug>.json): its public data (category, followers, address,
    website, % recommend, number of reviews) and — when logged in (not lite) — its reviews with the Page's replies,
    exactly like a location. Returns what was saved, or the stop state."""
    page = fb_page_url(url) or url
    if page in _read("brand_refused.json", []) and page not in {b.get("url") for b in fb_brand_pages()}:
        _say(f"  {name or _short(page)} е страница на бранда за друга държава / глобална — не е част от този рунд")
        return {"status": "other_country", "url": page,
                "note": "this Page was left out as another country's (or the global) Page; do not extract it"}
    _say(f"Бранд: извличам „{name or _short(page)}“ (отделен раздел)")
    summary = fb_page_summary(page, ads=True)
    if summary.get("state") in ("login_required", "blocked", "stopped", "cap_reached"):
        return {"status": summary["state"], "url": page, "reason": summary.get("reason")}
    fol = _count(summary.get("followers"))
    if fol is not None and fol < BRAND_MIN_FOLLOWERS and not summary.get("review_total"):
        # Leon UK: a one-follower grocery Page of a private person was taken for the chain's Page
        _write("brand_pages.json", [b for b in fb_brand_pages() if b.get("url") != page])
        _say(f"  {summary.get('name') or _short(page)} има {summary.get('followers')} последователи — не е "
             f"официалната страница на бранда, не я извличам")
        return {"status": "not_brand", "url": page, "followers": summary.get("followers"),
                "note": "not the brand's own Page (too few followers). Search the bare brand name for its real Page; "
                        "if none is found, go on without a brand Page."}
    entry = next((b for b in fb_brand_pages() if b.get("url") == page), {})
    scope = entry.get("scope")
    if entry.get("found_by") == "store_pages":
        same = _same_brand_page(page)
        if same:  # e.g. the brand Page saved as profile.php?id=N and its handle: one Page, one section
            _write("brand_pages.json", [b for b in fb_brand_pages() if b.get("url") != page])
            _write("mirror_skip.json", sorted(set(_read("mirror_skip.json", [])) | {urlsplit(page).path.strip("/").lower()}))
            _say(f"  {_short(page)} е същата страница като {_short(same)} — не я добавям втори път")
            return {"status": "duplicate", "url": page, "same_as": same}
        if summary.get("name"):
            _write("brand_pages.json", [dict(b, name=summary["name"]) if b.get("url") == page else b
                                        for b in fb_brand_pages()])
    loc = {"name": summary.get("name") or name or page, "url": page, "source": "brand_page",
           "country": (scope if scope and str(scope).lower() not in ("global", "country", "world") else None)}
    for k in PAGE_KEYS + DETAIL_KEYS:
        if summary.get(k) not in (None, "", []):
            loc[k] = summary[k]
    if LITE or summary.get("state") != "ok":
        return fb_save_summary(loc, summary, folder="brand")
    res = _extract_reviews(page, max_reviews=max_reviews, name=loc["name"])
    if res.get("status") in ("login_required", "blocked", "stopped", "cap_reached"):
        return res
    if not res.get("reviews"):  # reviews switched off or not shown: keep the public data
        return fb_save_summary(loc, summary, folder="brand")
    res["recommend_pct"] = summary.get("recommend_pct")
    diag = dict(res.get("diagnostics") or {})
    diag["review_total"] = diag.get("review_total") or summary.get("review_total")
    if summary.get("ads") is not None:
        diag["ads"] = summary["ads"]
    res["diagnostics"] = diag
    return fb_save_result(loc, res, folder="brand")


def _same_brand_page(page):
    """The open Page's id equals another brand Page's id (profile.php?id=N, or the id saved with its posts) → that
    Page's URL, else None."""
    try:
        pid = str(_run("__fbx.pageId()") or "")
    except Exception:
        return None
    if not pid:
        return None
    for b in fb_brand_pages():
        if b.get("url") == page:
            continue
        ids = {parse_qs(urlsplit(b["url"]).query).get("id", [""])[0],
               str((_read(f"posts/{fb_slug(b['url'])}.json", {}) or {}).get("page_id") or "")}
        if pid in ids:
            return b["url"]
    return None


# ------------------------------------------------------------------ Phase 3 / 4: the Pages' posts and their comments
# "suspect" is only ever saved for a brand Page (its reviews looked misread); its posts are still collected
CONTENT_STATUSES = ("ok", "partial", "no_reviews", "reviews_disabled", "summary_only", "suspect")


def _saved_pages():
    """Every saved Page (brand first, then locations) that has a Page of its own: [{name, url, folder}]."""
    out, seen = [], set()
    for folder in ("brand", "results"):
        d = _WS / folder
        for f in sorted(d.glob("*.json")) if d.exists() else []:
            if f.stem.startswith("_"):
                continue
            r = _read(f"{folder}/{f.name}", {})
            if not isinstance(r, dict) or r.get("status") not in CONTENT_STATUSES:
                continue
            loc = r.get("location") or {}
            url = fb_page_url(loc.get("url", "")) or loc.get("url")
            if url and url not in seen:
                seen.add(url)
                out.append({"name": loc.get("name") or _short(url), "url": url, "folder": folder})
    return out


# A big Page is read in parts: one scroll holds every post in memory (Facebook's new layout never drops them) and the
# tab died after ~350 posts (Kaufland Bulgaria). So a scroll stops at SEGMENT_POSTS ("segment"), and the next part
# opens the Page again and jumps with its own "Filters -> Go to: year / month" to the month the last part reached.
# A part that ended on a lost browser ("errors") continues the same way. At most POSTS_TRIES parts per Page.
SEGMENT_POSTS, POSTS_TRIES = 250, 24


def _posts_unfinished(data):
    return isinstance(data, dict) and data.get("reason") in ("errors", "segment") and (data.get("tries") or 1) < POSTS_TRIES


def _posts_todo():
    if LITE or not POSTS:
        return []
    out = []
    for p in _saved_pages():
        f = _WS / "posts" / f"{fb_slug(p['url'])}.json"
        if not f.exists() or _posts_unfinished(_read(f"posts/{f.name}", {})):
            out.append(p)
    return out


def _comments_todo():
    if LITE or not POSTS or not POST_COMMENTS:
        return 0
    todo, read = _comment_groups()
    return sum(1 for k in todo if k not in read)  # a post already read under another Page is only copied


def _post_key(url):
    """Same as fburl.post_key: one key per post, whichever Page's feed showed it."""
    u = urlsplit(str(url or "").strip())
    host = u.netloc.lower().replace("m.facebook.com", "www.facebook.com").replace("web.facebook.com", "www.facebook.com")
    q = parse_qs(u.query)
    keep = "&".join(f"{k}={q[k][0]}" for k in ("story_fbid", "fbid", "v", "id") if k in q)
    return f"{host}{u.path.rstrip('/').lower()}" + (f"?{keep}" if keep else "")


def _comment_groups():
    """({post key: [(posts file, index, page name, page url)] still to read}, {post key: comments already read}).
    A location Page often shows the brand's own posts: the same post is opened once, not once per Page."""
    names = {p["url"]: p["name"] for p in _saved_pages()}
    todo, read = {}, {}
    for f in sorted((_WS / "posts").glob("*.json")) if (_WS / "posts").exists() else []:
        data = _read(f"posts/{f.name}", {}) or {}
        for i, p in enumerate(data.get("posts", [])):
            if not ((p.get("comments") or 0) > 0 and p.get("permalink")) or _older_than_since(p.get("date_full")):
                continue   # (posts older than the last year, saved by an earlier run: not opened)
            k = _post_key(p["permalink"])
            if p.get("comments_list") is not None:
                read.setdefault(k, p)
            else:
                todo.setdefault(k, []).append((f.name, i, data.get("name") or names.get(data.get("url"), ""),
                                               data.get("url") or ""))
    return todo, read


def _owner_first(entries, permalink):
    """The Page whose own address is in the permalink (the post's author) reads it: its name finds its own replies."""
    for e in entries:
        tail = (urlsplit(e[3]).path.strip("/") or "").lower()
        pid = parse_qs(urlsplit(e[3]).query).get("id", [""])[0]
        if (tail and tail != "profile.php" and f"/{tail}/" in permalink.lower() + "/") or (pid and pid in permalink):
            return e
    return entries[0]


def _set_comments(entries, src):
    """Write one read result to every Page's copy of the post."""
    by_file = {}
    for fname, i, *_ in entries:
        by_file.setdefault(fname, []).append(i)
    for fname, idx in by_file.items():
        data = _read(f"posts/{fname}", {}) or {}
        for i in idx:
            p = data["posts"][i]
            p["comments_list"] = src.get("comments_list") or []
            if src.get("comments_error"):
                p["comments_error"] = src["comments_error"]
            data["posts"][i] = p
        _write(f"posts/{fname}", data)


def _safe_posts():
    try:
        got = _run("__fbx.collectedPosts()")
    except Exception:
        return []
    return got if isinstance(got, list) else []


MIRROR_MIN, MIRROR_SHARE = 40, 0.9   # a store Page whose last 40 posts are 90% another Page's: stop scrolling it


def _posts_saved_elsewhere(page):
    """Post keys already saved under other Pages, or None for a brand Page (always read to the end)."""
    slug = fb_slug(page)
    if (_WS / "brand" / f"{slug}.json").exists() or slug in {fb_slug(b.get("url", "")) for b in
                                                              _read("brand_pages.json", []) if isinstance(b, dict)}:
        return None
    keys = set()
    for f in (_WS / "posts").glob("*.json") if (_WS / "posts").exists() else []:
        if f.stem != slug:
            keys |= {_post_key(p["permalink"]) for p in (_read(f"posts/{f.name}", {}) or {}).get("posts", [])
                     if isinstance(p, dict) and p.get("permalink")}
    return keys


def _only_mirrors(posts, elsewhere):
    tail = [p for p in posts if isinstance(p, dict) and p.get("permalink")][-MIRROR_MIN:]
    return bool(elsewhere) and len(tail) >= MIRROR_MIN and \
        sum(_post_key(p["permalink"]) in elsewhere for p in tail) >= MIRROR_SHARE * len(tail)


_MONTHS = {m: i for i, m in enumerate(["януари", "февруари", "март", "април", "май", "юни", "юли", "август",
                                        "септември", "октомври", "ноември", "декември"], 1)}
_MONTHS.update({m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                            "september", "october", "november", "december"], 1)})


def _date_iso(s):
    """'Петък, 9 октомври 2026 г. в 2:29' / 'Friday, October 9, 2026' -> '2026-10-09'; None if there is no full date."""
    s = str(s or "").lower()
    m = re.search(r"(\d{1,2})\s+([a-zа-я]+)\s*,?\s*(\d{4})", s)
    if m and m.group(2) in _MONTHS:
        return f"{m.group(3)}-{_MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}"
    m = re.search(r"([a-z]+)\s+(\d{1,2}),?\s*(\d{4})", s)
    if m and m.group(1) in _MONTHS:
        return f"{m.group(3)}-{_MONTHS[m.group(1)]:02d}-{int(m.group(2)):02d}"
    return None


def _older_than_since(date_full):
    d = _date_iso(date_full)
    return bool(POSTS_SINCE and d and d < POSTS_SINCE)


def fb_extract_posts(url, name=None):
    """Phase 3. All posts of one Page (its timeline): date, text, type (photo / album / video / reel / link / text),
    photos, reactions, comments, shares, views, permalink → posts/<slug>.json. Paced like everything else; returns
    {status, posts} or the stop state. A big Page is read part after part (see SEGMENT_POSTS) in this one call."""
    page = fb_page_url(url) or url
    while True:
        r = _extract_posts_part(page, name)
        if r.get("status") != "ok" or not _posts_unfinished(_read(f"posts/{fb_slug(page)}.json", {}) or {}) \
                or fb_stopped():
            return r


def _extract_posts_part(page, name=None):
    _say(f"Постове: {name or _short(page)} — отварям страницата")
    r = fb_open(page)
    if not isinstance(r, dict) or not r.get("ok"):
        return {"status": (r or {}).get("state", "unknown"), "posts": 0}
    opts = {"steps": 6, "delayMs": 1100, "maxPosts": MAX_POSTS, "since": POSTS_SINCE, "budgetMs": 8000}
    deadline, last, st, errors, posts, k = time.time() + SCROLL_MAX_S, -1, {}, 0, [], 0
    elsewhere = _posts_saved_elsewhere(page)
    prev = _read(f"posts/{fb_slug(page)}.json", {}) or {}
    before = (prev.get("posts") or []) if _posts_unfinished(prev) else []
    tries = (prev.get("tries") or 1) + 1 if before else 1
    oldest_before = min((d for d in (_date_iso(p.get("date_full")) for p in before) if d), default=None)
    if before:   # the last part stopped mid-way: its posts are known (no hover again), new ones are added
        try:
            _run("__fbx.setKnown(" + json.dumps([{"t": (p.get("text") or "")[:120], "d": p.get("date_full"),
                                                    "h": p.get("permalink")} for p in before], ensure_ascii=False) + ")")
        except Exception:
            pass
        jumped = None
        if oldest_before:
            try:
                jumped = _run(f"__fbx.goToMonth({int(oldest_before[:4])}, {int(oldest_before[5:7])})")
            except Exception as e:
                jumped = {"ok": False, "reason": str(e)[:60]}
        where = f"от {oldest_before[:7]}" if isinstance(jumped, dict) and jumped.get("ok") else "отгоре (филтърът по месец не се отвори)"
        _say(f"  продължавам {where}: {len(before)} поста вече са записани (част {tries})")
    while time.time() < deadline:
        try:
            _stamp_posts()
            st = _run("__fbx.scrollPosts(" + json.dumps(opts) + ")")
            errors = 0
        except Exception as e:  # a slow step or a hiccup: keep what is collected, retry, never hand the error up
            errors += 1
            _say(f"  бавна стъпка при постовете ({str(e)[:80]}) — опитвам пак ({errors}/3)")
            if errors >= 3:
                st = {"reason": "errors"}
                break
            time.sleep(3)
            continue
        if not isinstance(st, dict):
            st = {}
            break
        k += 1
        if st.get("count") != last:
            last = st.get("count")
            _say(f"  вадя постове: {last}")
        if k % 5 == 0:  # keep a snapshot, also on disk: a lost browser or a stuck step never loses what was read
            got = _safe_posts()
            posts = got if len(got) >= len(posts) else posts
            _save_posts_part(page, name, posts, before, "errors", tries)
            if _only_mirrors(posts, elsewhere):
                _say(f"  постовете тук са на друга страница (вече записани) — спирам на {len(posts)}")
                st = {"reason": "mirror"}
                break
        if st.get("done"):
            break
        if (st.get("count") or 0) >= SEGMENT_POSTS and elsewhere is None:   # a brand Page: the rest in the next part
            st = {"reason": "segment"}
            _say(f"  {st_count(st, last)} поста в тази част — записвам и продължавам в следваща част от месеца, докъдето стигнах")
            break
    if st.get("reason") == "throttled":   # Facebook stopped serving the feed: nothing here is the Page's real timeline
        pace = _read("pace.json", {})
        _write("pace.json", {**pace, "day": date.today().isoformat(), "pages": DAILY_PAGE_CAP, "last": time.time()})
        _account_signal("throttle")   # the whole account: end of the day, half tomorrow, one level down
        _say("⏸ Facebook спря да зарежда постове (временно ограничение на акаунта) — Дневният лимит се смята за "
             "изчерпан; продължава утре (--resume), тази страница остава за по-късно")
        return {"status": "cap_reached", "posts": 0, "reason": "Facebook throttled the feed"}
    got = _safe_posts()
    posts = got if len(got) >= len(posts) else posts
    older = [p for p in posts if _older_than_since(p.get("date_full"))]
    if older:   # the last scroll step passes the cut-off by a few posts: only the last year is kept
        posts = [p for p in posts if p not in older]
        _say(f"  {len(older)} поста са по-стари от {POSTS_SINCE} — не ги пазя")
    reason = st.get("reason") or "time_limit"
    if before and reason in ("errors", "segment"):
        oldest = min((d for d in (_date_iso(p.get("date_full")) for p in posts) if d), default=None)
        if not oldest or (oldest_before and oldest >= oldest_before):
            reason = "no_progress"   # this part reached nothing older than the last one: no more parts
    posts = _save_posts_part(page, name, posts, before, reason, tries)
    with_c = sum(1 for p in posts if (p.get("comments") or 0) > 0)
    _say(f"✓ Постове на {name or _short(page)}: {len(posts)} ({with_c} с коментари)")
    return {"status": "ok", "posts": len(posts), "with_comments": with_c, "reason": reason}


def st_count(st, last):
    return last if last and last > 0 else st.get("count") or SEGMENT_POSTS


def _merge_parts(posts, before):
    """This part's posts plus the earlier parts': this part's copy of a post wins (fresher counts), comments already
    read stay with it, none is lost; newest first."""
    if not before:
        return list(posts)
    old = {_post_key(p["permalink"]): p for p in before if p.get("permalink")}
    posts = [dict(p) for p in posts]
    for p in posts:
        o = old.get(_post_key(p.get("permalink"))) if p.get("permalink") else None
        if o and p.get("comments_list") is None and o.get("comments_list") is not None:
            p["comments_list"] = o["comments_list"]
    seen = {_post_key(p.get("permalink")) for p in posts if p.get("permalink")}
    out = posts + [p for p in before if not p.get("permalink") or _post_key(p["permalink"]) not in seen]
    out.sort(key=lambda p: _date_iso(p.get("date_full")) or "", reverse=True)
    return out


def _save_posts_part(page, name, posts, before, reason, tries):
    merged = _merge_parts(posts, before)
    pid = None
    if reason != "errors":
        try:
            pid = _run("__fbx.pageId()")
        except Exception:
            pass
    old = _read(f"posts/{fb_slug(page)}.json", {}) or {}
    _write(f"posts/{fb_slug(page)}.json", {"url": page, "name": name, "page_id": pid or old.get("page_id"),
                                         "posts": merged, "reason": reason, "at": time.time(), "tries": tries})
    return merged


def _stamp_posts(limit=12, kind="post"):
    """The timeline layout of Dec 2026 shows a post's date and link only while the mouse rests on its timestamp
    (Facebook writes the full date into a tooltip and fills in the link). For each post near the screen not read yet:
    move the mouse there, wait for both, read them; a post where they never show is kept without them. No-op in the
    older layout (stampTarget() finds nothing). kind "review": the same for the reviews tab."""
    n = 0
    while n < limit:
        t = _run(f"__fbx.stampTarget({json.dumps(kind)})")
        if not isinstance(t, dict):
            break
        h = _h()
        n += 1
        ident = json.dumps(t["id"])
        for _ in range(8):   # the previous post's date tooltip must be gone first, never read twice
            if not _run("__fbx.stampTip()"):
                break
            time.sleep(0.2)
        try:
            h.cdp("Input.dispatchMouseEvent", type="mouseMoved", x=float(t["x"]), y=float(t["y"]))
        except Exception:
            _run(f"__fbx.readStamp({ident}, true)")
            continue
        for k in range(8):
            time.sleep(0.25)
            r = _run(f"__fbx.readStamp({ident}, {'true' if k == 7 else 'false'})") or {}
            if r.get("ok") or r.get("gone"):
                break
        try:
            h.cdp("Input.dispatchMouseEvent", type="mouseMoved", x=2.0, y=2.0)   # away, so the tooltip closes
        except Exception:
            pass
        time.sleep(0.15)
    return n


def _comment_value(entries, files):
    """Sort key: the posts that bring the most comments are opened first; a post with 1–2 comments and under 100
    reactions (34% of the opened posts, 4% of the comments) waits at the end, still read, never dropped."""
    fname, i = entries[0][0], entries[0][1]
    if fname not in files:
        files[fname] = (_read(f"posts/{fname}", {}) or {}).get("posts") or []
    p = files[fname][i] if i < len(files[fname]) else {}
    c, r = _count(p.get("comments")) or 0, _count(p.get("reactions")) or 0
    return (c <= 2 and r < 100, -c, -r)


def fb_extract_comments(budget_s=None):
    """Phase 4. Opens every saved post that has comments (most comments first, across all Pages) and reads its comments
    (author, text, date, reply level, the Page's own replies). Saves after every post, so it continues where it
    stopped. Works for `budget_s` seconds, then returns {done: False, left}: call it again until done is True."""
    t0, opened = time.time(), 0
    budget = budget_s or CONTENT_BUDGET_S
    todo, read = _comment_groups()
    for k in [k for k in todo if k in read]:  # the same post was already read under another Page
        _set_comments(todo.pop(k), read[k])
    files = {}
    queue = sorted(todo.items(), key=lambda kv: _comment_value(kv[1], files))
    total = len(queue)
    for n, (k, entries) in enumerate(queue, 1):
        if time.time() - t0 > budget:
            return {"done": False, "opened": opened, "left": total - n + 1}
        fname, i, page_name, _ = _owner_first(entries, k)
        p = (_read(f"posts/{fname}", {}) or {})["posts"][i]
        shown = f" (вижда се в {len(entries)} страници)" if len(entries) > 1 else ""
        _say(f"Коментари: пост {n}/{total} на {page_name or fname} ({p.get('comments')} коментара){shown}")
        r = fb_open(p["permalink"])
        if not isinstance(r, dict) or r.get("state") in ("login_required", "blocked", "stopped", "cap_reached"):
            return {"done": False, "stopped": (r or {}).get("state"), "opened": opened, "left": total - n + 1}
        opened += 1
        res = {}
        if not r.get("ok"):
            res = {"comments_list": [], "comments_error": r.get("state")}
        else:
            time.sleep(2)
            try:
                _run("__fbx.expandComments({})")
                c = _run("__fbx.postComments(" + json.dumps(page_name) + ")")
            except Exception as e:
                c = {"comments": [], "error": str(e)[:200]}
            res = {"comments_list": (c or {}).get("comments", []) if isinstance(c, dict) else []}
        _set_comments(entries, res)
    return {"done": True, "opened": opened, "left": 0, **_comment_gaps(),
            "next": "Phase 4 is complete. Finish the round now with the summary; do not open posts again or read the "
                    "page yourself. Fewer comments read than the post's count is a known limit (reels, link posts, "
                    "hidden or deleted comments): say the numbers in notes."}


def _comment_gaps():
    """How complete the read comments are, so nobody has to open posts again to check."""
    read = fewer = none = reels = 0
    for f in sorted((_WS / "posts").glob("*.json")) if (_WS / "posts").exists() else []:
        for p in (_read(f"posts/{f.name}", {}) or {}).get("posts", []):
            if not (p.get("comments") or 0) or p.get("comments_list") is None:
                continue
            got = len(p["comments_list"])
            read += 1
            if got == 0:
                none += 1
                reels += "/reel/" in str(p.get("permalink"))
            elif got < (p.get("comments") or 0):
                fewer += 1
    return {"posts_read": read, "posts_fewer_than_count": fewer, "posts_none_read": none, "of_them_reels": reels}
