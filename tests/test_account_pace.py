"""The account-wide pace: limits, day and night, breaks and how it backs off on Facebook's signals."""
from datetime import datetime

import pytest

from fbreviews.skill import account_pace as ap


class Low:  # the low end of every random range, so the tests are exact
    def uniform(self, a, b):
        return a


def at(s):  # local time, e.g. "2026-12-14 10:00" (a Monday)
    return datetime.strptime(s, "%Y-%m-%d %H:%M").timestamp()


MON = "2026-12-14"
assert datetime.strptime(MON, "%Y-%m-%d").weekday() == 0


def test_a_fresh_account_starts_in_the_warm_up_and_spreads_the_day_evenly():
    st = ap.new_state(at(f"{MON} 10:00"))
    st["last"] = at(f"{MON} 10:00") - 5                     # the previous page 5 s ago
    r = ap.check(st, at(f"{MON} 10:00"), Low())
    # the day part (07-23) gets 80% of 200 = 160 pages; 13 h are left -> one every 292.5 s, x0.6 at the low end
    assert r["ok"] and abs(r["gap"] - (13 * 3600 / 160 * 0.6 - 5)) < 1e-6
    assert ap.level_of(st)["day"] == 200


def test_it_runs_at_night_too_but_with_a_smaller_share():
    st = ap.new_state(at(f"{MON} 10:00"))
    r = ap.check(st, at(f"{MON} 23:30"), Low())
    assert r["ok"]                                           # no work window
    assert ap.band_cap(st, at(f"{MON} 23:30")) == 40         # 20% of 200 at night
    assert r["gap"] <= ap.MAX_GAP_S                          # never a long wait inside a helper
    st = ap.new_state(at(f"{MON} 10:00"))
    assert ap.check(st, at("2026-12-13 12:00"), Low())["ok"]  # Sunday too: no rest day
    st = ap.new_state(at(f"{MON} 10:00"))
    st.update(day="2026-12-14", band="2026-12-14:нощ", pages_day=150, pages_band=40)
    r = ap.check(st, at("2026-12-15 03:00"), Low())          # the night's share used up -> wait for the day
    assert r["state"] == "paused" and r["resume_at"] == at("2026-12-15 07:00")
    st = ap.new_state(at(f"{MON} 10:00"))
    st.update(day="2026-12-14", band="2026-12-14:ден", pages_day=160, pages_band=160)
    r = ap.check(st, at(f"{MON} 20:00"), Low())              # the day's share used up -> wait for the night
    assert r["state"] == "paused" and r["resume_at"] == at(f"{MON} 23:00")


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
    assert "дневният лимит" in r["reason"] and r["resume_at"] == at("2026-12-15 07:00")


def test_a_session_ends_in_a_break():
    now = at(f"{MON} 10:00")
    st = ap.new_state(now)
    assert ap.check(st, now, Low())["ok"]
    ap.record_load(st, now)
    now += 30 * 60 + 1   # past the 30-minute session (loads in between keep it going)
    st["last"] = now - 20
    r = ap.check(st, now, Low())
    assert r["state"] == "paused" and r["resume_at"] == now + 5 * 60 and "почивка" in r["reason"]


def test_a_throttle_ends_the_day_halves_tomorrow_and_a_second_one_pauses_three_days():
    now = at(f"{MON} 15:00")
    st = ap.new_state(now)
    st.update(level=3, level_since=now)                     # "fast": 1,500 a day
    ap.record_signal(st, "throttle", now)
    assert st["level"] == 2                                 # one level down
    tomorrow = at("2026-12-15 07:00")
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


def test_pages_counted_earlier_in_the_day_never_take_the_night_s_share():
    st = ap.new_state(at(f"{MON} 07:00"))
    st.update(day="2026-12-14", pages_day=14)                # e.g. counted before a restart
    assert ap.check(st, at(f"{MON} 08:00"), Low())["ok"]
    assert ap.band_cap(st, at(f"{MON} 08:00")) == 146        # 200 - 40 for the night - 14 already
    st.update(pages_day=160, pages_band=146)
    r = ap.check(st, at(f"{MON} 20:00"), Low())
    assert r["state"] == "paused" and r["resume_at"] == at(f"{MON} 23:00")
    st["resume_at"] = 0
    assert ap.check(st, at(f"{MON} 23:30"), Low())["ok"]
    assert ap.band_cap(st, at(f"{MON} 23:30")) == 40         # the night keeps its 40


def test_a_person_can_choose_the_level_and_the_week_count_starts_again():
    st = ap.new_state(1000.0)
    ap.set_level(st, "fast", 5000.0)
    assert ap.level_of(st)["name"] == "fast" and st["level_since"] == 5000.0
    with pytest.raises(ValueError):
        ap.set_level(st, "turbo", 6000.0)
    assert ap.level_of(st)["name"] == "fast"
