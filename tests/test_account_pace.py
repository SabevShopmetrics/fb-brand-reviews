"""The account-wide pace: limits, work hours, breaks and how it backs off on Facebook's signals."""
from datetime import datetime

from fbreviews.skill import account_pace as ap


class Low:  # the low end of every random range, so the tests are exact
    def uniform(self, a, b):
        return a


def at(s):  # local time, e.g. "2026-12-14 10:00" (a Monday)
    return datetime.strptime(s, "%Y-%m-%d %H:%M").timestamp()


MON = "2026-12-14"
assert datetime.strptime(MON, "%Y-%m-%d").weekday() == 0


def test_a_fresh_account_starts_in_the_warm_up_and_waits_between_pages():
    st = ap.new_state(at(f"{MON} 10:00"))
    st["last"] = at(f"{MON} 10:00") - 5                     # the previous page 5 s ago
    r = ap.check(st, at(f"{MON} 10:00"), Low())
    assert r == {"ok": True, "gap": 20}                      # 25-50 s apart in the warm-up
    assert ap.level_of(st)["day"] == 200


def test_no_page_loads_outside_the_work_hours_or_on_the_rest_day():
    st = ap.new_state(at(f"{MON} 10:00"))
    r = ap.check(st, at(f"{MON} 23:00"), Low())
    assert r["state"] == "paused" and r["resume_at"] == at("2026-12-15 09:00")
    st = ap.new_state(at(f"{MON} 10:00"))
    r = ap.check(st, at("2026-12-13 12:00"), Low())   # Sunday
    assert r["resume_at"] == at(f"{MON} 09:00")


def test_the_daily_and_hourly_limits_hold_for_the_whole_account(tmp_path):
    path = tmp_path / "account_pace.json"
    now = at(f"{MON} 10:00")
    for brand in range(2):  # two brands, one after the other: one counter
        st = ap.load(path, now)
        for _ in range(20):
            assert ap.check(st, now, Low())["ok"]
            ap.record_load(st, now)
            now += 30
        ap.save(path, st)
    st = ap.load(path, now)
    r = ap.check(st, now, Low())
    assert r["state"] == "paused" and "на час" in r["reason"]          # 40 an hour in the warm-up
    st = ap.load(path, now)
    st.update(pages_day=200, pages_hour=0, hour_start=now, resume_at=0)
    r = ap.check(st, now, Low())
    assert "дневният лимит" in r["reason"] and r["resume_at"] == at("2026-12-15 09:00")


def test_a_session_ends_in_a_break():
    now = at(f"{MON} 10:00")
    st = ap.new_state(now)
    assert ap.check(st, now, Low())["ok"]
    ap.record_load(st, now)
    now += 30 * 60 + 1   # past the 30-minute session (loads in between keep it going)
    st["last"] = now - 20
    r = ap.check(st, now, Low())
    assert r["state"] == "paused" and r["resume_at"] == now + 15 * 60 and "почивка" in r["reason"]


def test_a_throttle_ends_the_day_halves_tomorrow_and_a_second_one_pauses_three_days():
    now = at(f"{MON} 15:00")
    st = ap.new_state(now)
    st.update(level=3, level_since=now)                     # "fast": 1,500 a day
    ap.record_signal(st, "throttle", now)
    assert st["level"] == 2                                 # one level down
    tomorrow = at("2026-12-15 09:00")
    assert ap.check(st, now, Low())["resume_at"] == tomorrow
    assert ap.cap_today(st, tomorrow) == ap.LEVELS[2]["day"] // 2
    later = at("2026-12-16 11:00")
    ap.record_signal(st, "throttle", later)
    assert ap.check(st, later, Low())["resume_at"] >= later + 72 * 3600


def test_a_login_holds_page_loads_until_the_account_is_logged_in_again():
    now = at(f"{MON} 12:00")
    st = ap.new_state(now)
    st.update(level=4)
    ap.record_signal(st, "login", now)
    assert ap.check(st, now, Low())["state"] == "hold"
    assert ap.wait_seconds(st, now + 30 * 86400) is None    # never runs out on its own
    assert not ap.auto_release(st, now + 3600, logged_in=False)
    assert ap.auto_release(st, now + 3600, logged_in=True)  # someone logged in again
    assert st["level"] == 0 and st["hold"] is None
    assert ap.wait_seconds(st, now + 3600) == 24 * 3600     # 24 h of rest first


def test_a_check_is_retried_at_most_once_a_day():
    now = at(f"{MON} 12:00")
    st = ap.new_state(now)
    ap.record_signal(st, "checkpoint", now)
    assert not ap.auto_release(st, now + 3600, logged_in=True)
    assert ap.auto_release(st, now + 25 * 3600, logged_in=True)


def test_a_restriction_rests_three_days_and_starts_the_warm_up_again_without_stopping():
    now = at(f"{MON} 12:00")
    st = ap.new_state(now)
    st.update(level=4)
    ap.record_signal(st, "restricted", now)
    assert st["hold"] is None and st["level"] == 0
    assert ap.check(st, now, Low())["resume_at"] == now + 72 * 3600


def test_the_level_goes_up_only_after_quiet_time():
    now = at(f"{MON} 10:00")
    st = ap.new_state(now)
    ap.check(st, now + 7 * 86400, Low())
    assert st["level"] == 1                                 # a quiet week: 200 -> 400
    st = ap.new_state(now)
    ap.record_signal(st, "soft", now + 86400)
    ap.check(st, now + 7 * 86400, Low())
    assert st["level"] == 0                                 # a signal in that week: stays
