import importlib.util
import json
import sys
from pathlib import Path

from fbreviews.agents import install_skill, task_text, task_text_content
from fbreviews.pipeline import load_results, progress_of

ROOT = Path(__file__).resolve().parents[1]


def load_helpers(ws: Path):
    """Load agent_helpers.py the way browser-harness does, with the workspace as BU_STATE_DIR's parent."""
    aw = install_skill(ws, {"max_locations": 3, "pace_min_s": 0, "pace_max_s": 0})
    import os
    os.environ["BU_STATE_DIR"] = str(ws / ".browser-use")
    spec = importlib.util.spec_from_file_location("agent_helpers_test", aw / "agent_helpers.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m, aw


def test_install_and_task(tmp_path):
    m, aw = load_helpers(tmp_path)
    assert (aw / "domain-skills" / "facebook" / "reviews.md").exists()
    assert (aw / "fb_extract.js").exists() and m._JS
    t = task_text("Zara", aw, 50, None, 1, False)
    assert "reviews.md" in t and "fb_progress()" in t


def test_content_task_names_the_brand_pages_found_from_store_posts(tmp_path):
    # Billa: the brand Page found from the store feeds sat in brand_todo, but the content task only named posts_todo,
    # so the agent read files for three rounds and never opened it.
    _, aw = load_helpers(tmp_path)
    t = task_text_content("Billa", aw, 1)
    assert "fb_progress()['brand_todo']" in t and "fb_extract_brand(" in t
    assert t.index("brand_todo") < t.index("posts_todo")
    # the Pages still to collect are named, so older notes in the workspace cannot talk the agent out of it
    t = task_text_content("Аладин", aw, 2, [{"name": "Aladin Foods", "url": "https://www.facebook.com/aladinfoods"}])
    assert "Aladin Foods: https://www.facebook.com/aladinfoods" in t and "out of date" in t
    assert "NOT DONE YET" not in task_text_content("Аладин", aw, 2, [])


def test_helpers_files(tmp_path):
    m, _ = load_helpers(tmp_path)
    assert m.fb_page_url("https://m.facebook.com/ZaraSofia/reviews?x=1") == "https://www.facebook.com/ZaraSofia"
    assert m.fb_reviews_url("https://www.facebook.com/profile.php?id=5") == "https://www.facebook.com/profile.php?id=5&sk=reviews"
    r = m.fb_add_locations([
        {"name": "Zara A", "url": "https://www.facebook.com/zaraa/"},
        {"name": "dup", "url": "https://facebook.com/zaraa"},
        {"name": "Zara B", "url": "https://www.facebook.com/profile.php?id=7&sk=about"},
        {"name": "Zara C", "url": "https://www.facebook.com/zarac"},
        {"name": "over cap", "url": "https://www.facebook.com/zarad"},
        {"name": "search", "url": "https://www.facebook.com/search/pages?q=x"},
    ])
    assert r == {"added": 3, "total": 3, "cap": 3}
    p = m.fb_progress()
    assert p["locations"] == 3 and p["done"] == 0 and p["stopped"] is None
    loc = p["todo"][0]
    res = {"status": "ok", "reviews_url": m.fb_reviews_url(loc["url"]), "notes": "",
           "reviews": [{"reviewer": "A", "recommends": True, "text": "ok", "comment_count": 1, "replies_unavailable": True,
                        "replies": [{"author": "Zara A", "text": "Thanks!", "depth": 1}]}]}
    assert m.fb_save_result(loc, res)["reviews"] == 1
    assert m.fb_progress()["done"] == 1

    run_dir = tmp_path.parent / tmp_path.name  # tmp_path plays the role of run_dir/workspace's parent
    (tmp_path / "workspace").mkdir(exist_ok=True)
    for f in ("locations.json",):
        (tmp_path / "workspace" / f).write_text((tmp_path / f).read_text())
    (tmp_path / "workspace" / "results").mkdir(exist_ok=True)
    for f in (tmp_path / "results").glob("*.json"):
        (tmp_path / "workspace" / "results" / f.name).write_text(f.read_text())
    out = load_results(run_dir)
    assert len(out) == 1 and out[0].reviews[0].replies_unavailable and out[0].reviews[0].comment_count == 1
    assert progress_of(run_dir) == {"locations": 3, "done": 1, "stopped": None, "posts_todo": 1, "comments_todo": 0}


def test_stop_file_blocks_navigation(tmp_path):
    m, _ = load_helpers(tmp_path)
    (tmp_path / "STOP").write_text("blocked at x")
    assert m.fb_open("https://www.facebook.com/x") == {"ok": False, "state": "stopped", "reason": "blocked at x"}


# ------------------------------------------------------------------ preflight / self-repair
import re
import shutil
import subprocess
import types

import pytest


def _review(i, **kw):
    r = {"reviewer": f"R{i}", "recommends": True, "rating": None, "text": f"text {i}", "date_text": "2 г.",
         "permalink": f"https://www.facebook.com/r{i}/posts/pfbid{i}", "comment_count": None, "replies": [],
         "header": f"R{i} препоръчва Zara"}
    r.update(kw)
    return r


class FakePage:
    """Stands in for browser_harness.helpers: records every js() source and answers by the trailing __fbx call."""

    def __init__(self, reviews, total, tab_state="ok", search=None, broken=None):
        self.reviews, self.total, self.tab_state = reviews, total, tab_state
        self.search = search or []
        self.broken = broken  # a substring: js() raises if the source contains it (an override that does not parse)
        self.sources, self.urls = [], []
        self.injected, self.sig, self._buf = [], None, []  # the extractor arrives in pieces, once per page

    def goto_url(self, url):
        self.urls.append(url)
        self.sig = None  # a navigation clears the injected extractor

    def wait_for_load(self, timeout=20):
        return True

    def js(self, src):
        self.sources.append(src)
        if src.startswith("!!(window.__fbx"):
            return bool(self.sig) and self.sig in src
        if src.startswith("window.__fbxSrc = []"):
            self._buf = []
            return True
        if src.startswith("window.__fbxSrc.push("):
            self._buf.append(json.loads(src[len("window.__fbxSrc.push("):-len("); true")]))
            return True
        if "(0, eval)(s)" in src:
            code = "".join(self._buf)
            if self.broken and self.broken in code:
                raise RuntimeError("SyntaxError: Unexpected token")
            self.injected.append(code)
            self.sig = re.search(r'__sig = "(\w+)"', src).group(1)
            return True
        assert self.sig, "an __fbx call before the extractor was injected"
        tail = src.rsplit("\n", 1)[-1]
        if "pageState" in tail:
            return {"state": "ok", "url": self.urls[-1] if self.urls else ""}
        if "__fbx.scroll(" in tail:
            return {"count": len(self.reviews), "done": True}
        if "__fbx.extract(" in tail:
            return {"reviews": [dict(r) for r in self.reviews],
                    "diagnostics": {"review_total": self.total, "tab_state": self.tab_state, "url": "u"}}
        if "searchResults()" in tail:
            return self.search
        return True


@pytest.fixture
def fake(tmp_path, monkeypatch):
    m, aw = load_helpers(tmp_path)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)

    def use(page):
        mod = types.ModuleType("browser_harness.helpers")
        for k in ("goto_url", "wait_for_load", "js"):
            setattr(mod, k, getattr(page, k))
        monkeypatch.setitem(sys.modules, "browser_harness.helpers", mod)
        return page
    return m, use, tmp_path


def test_preflight_skill_is_installed_and_referenced(tmp_path):
    m, aw = load_helpers(tmp_path)
    pre = aw / "domain-skills" / "facebook" / "preflight.md"
    assert pre.exists() and "fb_save_override" in pre.read_text()
    assert "preflight.md" in (aw / "domain-skills" / "facebook" / "reviews.md").read_text()
    t = task_text("Zara", aw, 50, None, 1, False)
    assert t.index("preflight.md") < t.index("reviews.md") and "fb_preflight()" in t
    from fbreviews.agents import SYSTEM_RULES
    assert "preflight.md" in SYSTEM_RULES and "fb_save_override" in SYSTEM_RULES
    assert m.OPEN_THREADS is False


def test_check_reviews_thresholds(tmp_path):
    m, _ = load_helpers(tmp_path)
    good = [_review(i) for i in range(10)]
    h = m.fb_check_reviews(good, {"review_total": 10, "tab_state": "ok"})
    assert h["healthy"] is True and h["failed"] == [] and h["stats"]["coverage"] == 1.0

    # Facebook changed the verdict wording: every recommends is null; text holds the header line
    bad = [_review(i, recommends=None, text=None) for i in range(10)]
    h = m.fb_check_reviews(bad, {"review_total": 10})
    assert h["healthy"] is False and {"null_verdict", "empty_text"} <= set(h["failed"])

    assert m.fb_check_reviews([], {"review_total": 12})["failed"] == ["found_reviews"]
    assert m.fb_check_reviews([], {"review_total": None, "tab_state": "no_reviews"})["healthy"] is None
    h = m.fb_check_reviews(good[:5], {"review_total": 40})
    assert h["failed"] == ["coverage"]
    assert m.fb_check_reviews(good[:5], {"review_total": 40}, max_reviews=5)["healthy"] is True
    assert "coverage" not in m.fb_check_reviews(good[:3], {"review_total": 4})["failed"]   # 3 of 4: a tiny page
    old_recs = [_review(i) for i in range(10)] + [dict(_review(100 + i), text="") for i in range(10)]
    assert "empty_text" not in m.fb_check_reviews(old_recs, {"review_total": 20})["failed"]   # text-less 2018 recs
    assert "empty_text" in m.fb_check_reviews([dict(r, text="", reviewer=None) for r in old_recs],
                                              {"review_total": 20})["failed"]
    many = [_review(i) for i in range(102)]
    assert m.fb_check_reviews(many, {"review_total": 304})["failed"] == ["coverage"]
    h = m.fb_check_reviews(many, {"review_total": 304, "scroll_reason": "no_more"}, mode="run")
    assert "coverage" not in h["failed"] and any(w.startswith("list_end") for w in h["warnings"])   # Supa Star
    for n, total in ((6, 11), (3, 6)):  # Fornetti Falatozó / Pásztó: a short list Facebook ended itself
        h = m.fb_check_reviews(good[:n], {"review_total": total, "scroll_reason": "no_more"}, mode="run")
        assert "coverage" not in h["failed"] and any(w.startswith("list_end") for w in h["warnings"])
    assert m.fb_check_reviews(good[:6], {"review_total": 11})["failed"] == ["coverage"]  # preflight: still strict
    assert m.fb_check_reviews(good[:2], {"review_total": 40, "scroll_reason": "no_more"})["failed"] == ["coverage"]
    # during the run a gap alone never fails (no "repair" over Facebook's own limit): partial + a warning
    h = m.fb_check_reviews(good[:2], {"review_total": 40}, mode="run")
    assert h["failed"] == [] and any(w.startswith("low_coverage") for w in h["warnings"])
    assert "over_total" in m.fb_check_reviews(good, {"review_total": 3})["failed"]
    h = m.fb_check_reviews([_review(1, recommends="yes", comment_count="2")], {"review_total": 1})
    assert h["failed"] == ["schema"] and "recommends" in h["details"]["schema"]
    # tiny sample: one missing permalink out of 2 is fine, all missing is not
    assert m.fb_check_reviews([_review(1), _review(2, permalink=None)], {"review_total": 2})["healthy"] is True
    assert "missing_permalink" in m.fb_check_reviews([_review(1, permalink=None)], {"review_total": 1})["failed"]
    assert any("not parsed" in w for w in m.fb_check_reviews(good, {})["warnings"])
    assert m.fb_check_search([])["failed"] == ["search_results"]
    assert m.fb_check_search([{"name": "Zara", "url": "u", "snippet": "Clothing store · Sofia"}])["healthy"] is True


def test_preflight_healthy_and_unhealthy(fake):
    m, use, ws = fake
    m.fb_add_locations([{"name": "Zara A", "url": "https://www.facebook.com/zaraa"}])
    assert m.fb_progress()["preflight"]["due"] is True
    page = use(FakePage([_review(i) for i in range(8)], 8,
                        search=[{"name": "Zara A", "href": "https://www.facebook.com/zaraa", "snippet": "Store"}]))
    rep = m.fb_preflight(search_query="Zara")
    assert rep["healthy"] is True and rep["reviews"]["url"] == "https://www.facebook.com/zaraa/reviews"
    assert rep["search"]["healthy"] is True and len(page.urls) == 2  # reviews page + search page
    pf = m.fb_progress()["preflight"]
    assert pf["healthy"] is True and pf["due"] is False

    use(FakePage([_review(i, recommends=None) for i in range(8)], 8))
    rep = m.fb_preflight(reload=False)
    assert rep["healthy"] is False and rep["failed"] == ["null_verdict"] and "Repair" in rep["next"]
    assert m.fb_progress()["preflight"] == {**m.fb_progress()["preflight"], "healthy": False, "due": True,
                                             "unhealthy_streak": 1}

    (ws / "STOP").write_text("blocked at x")
    assert m.fb_preflight()["stop"] is True


def test_preflight_without_locations_is_inconclusive(fake):
    m, use, _ = fake
    use(FakePage([], None, search=[{"name": "Zara", "href": "https://www.facebook.com/zara", "snippet": "x"}]))
    rep = m.fb_preflight(search_query="Zara")
    assert rep["healthy"] is None and rep["search"]["healthy"] is True
    assert m.fb_progress()["preflight"]["due"] is True


def test_suspect_result_is_not_saved(fake):
    m, use, ws = fake
    loc = {"name": "Zara A", "url": "https://www.facebook.com/zaraa"}
    use(FakePage([_review(i, text="") for i in range(6)], 6))
    res = m.fb_extract_reviews(loc["url"], name=loc["name"], location=loc)
    assert res["status"] == "suspect" and res["fallback_status"] == "ok" and "empty_text" in res["notes"]
    assert "saved" not in res and not (ws / "results" / "zaraa.json").exists()
    assert m._read("preflight.json", {})["run_alerts"][0]["failed"] == ["empty_text"]

    use(FakePage([_review(i, comment_count=1 if i == 0 else None) for i in range(6)], 6))
    res = m.fb_extract_reviews(loc["url"], name=loc["name"], location=loc)
    assert res["status"] == "ok" and res["health"]["healthy"] is True and res["saved"]["reviews"] == 6
    assert res["reviews"][0]["replies_unavailable"] is True

    # the page says it has reviews but none were read: unknown (not saved), not "no_reviews"
    use(FakePage([], 9, tab_state="no_reviews"))
    assert m.fb_extract_reviews("https://www.facebook.com/zarab")["status"] == "unknown"


def test_override_is_saved_loaded_and_logged(fake):
    m, use, ws = fake
    page = use(FakePage([_review(i) for i in range(6)], 6))
    assert m.fb_save_override("__fbx.sel.unit = 'div.x';", "")["saved"] is False  # a note is required
    assert m.fb_save_override("__fbx.pageState = function () { return {state: 'ok'}; };", "x")["saved"] is False
    r = m.fb_save_override("__fbx.sel.unit = 'div.unit-v9';", "units lost aria-posinset")
    assert r["saved"] is True and r["version"] == 1
    src = (ws / "fb_extract_override.js").read_text()
    assert "units lost aria-posinset" in src and "__fbx.override" in src

    m.fb_js("__fbx.posts().length")
    assert "div.unit-v9" in page.injected[-1]
    assert page.injected[-1].index("div.unit-v9") < page.injected[-1].index("window.__fbx.pageState = __fbxSafePageState")
    assert all(len(x) < 64 * 1024 for x in page.sources)  # every request fits browser-harness's limit
    m.fb_open("https://www.facebook.com/zaraa/reviews")
    assert "div.unit-v9" not in page.injected[-1]  # login / checkpoint check: bundled extractor only
    m.fb_extract_reviews("https://www.facebook.com/zaraa", save=False)
    assert "div.unit-v9" in page.injected[-1]

    m.fb_add_locations([{"name": "Zara A", "url": "https://www.facebook.com/zaraa"}])
    assert m.fb_preflight()["healthy"] is True
    assert m.fb_override()["log"][-1]["preflight"][-1]["healthy"] is True

    # a new helper load (next round / --resume) still uses the override from the workspace
    m2, _ = load_helpers(ws)
    assert "div.unit-v9" in m2._bundle("true")
    assert m2.fb_progress()["override_active"] is True

    assert m.fb_save_override("__fbx.sel.unit = 'div.y';", "v2")["version"] == 2
    assert (ws / "overrides" / "fb_extract_override.1.js").exists()
    assert m.fb_clear_override("back to bundled")["cleared"] is True
    assert not (ws / "fb_extract_override.js").exists() and m.fb_override()["active"] is False


def test_broken_override_falls_back_and_fails_preflight(fake):
    m, use, ws = fake
    m.fb_add_locations([{"name": "Zara A", "url": "https://www.facebook.com/zaraa"}])
    (ws / "fb_extract_override.js").write_text("__fbx.sel.unit = BROKEN(;")  # written by hand, not checked
    page = use(FakePage([_review(i) for i in range(6)], 6, broken="BROKEN(;"))
    assert m.fb_js("__fbx.posts().length") is True  # fell back to the bundled extractor
    assert "SyntaxError" in m.fb_override()["error"]
    rep = m.fb_preflight()
    assert rep["healthy"] is False and "override_parses" in rep["failed"]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_override_reaches_extractor_internals(tmp_path):
    """Run the real fb_extract.js + an override in node with a stub DOM: internal calls go through __fbx, so
    replacing a selector / function changes what scroll() and extract() use; pageState stays the bundled one."""
    m, _ = load_helpers(tmp_path)
    assert m.fb_save_override("__fbx.sel.unit = 'div.review-v2'; __fbx.reviewTotal = function () { return 77; };",
                              "test")["saved"]
    stub = """
var seen = [];
var el = {innerText: '', textContent: '', getAttribute: function () { return null; }};
global.window = global; global.innerHeight = 800; global.scrollBy = function () {}; global.scrollTo = function () {};
global.location = {href: 'https://www.facebook.com/x/reviews', pathname: '/x/reviews', search: ''};
global.document = {title: 't', visibilityState: 'visible', body: el,
  querySelectorAll: function (s) { seen.push(s); return []; }, querySelector: function () { return null; }};
"""
    src = stub + m._bundle("__fbx.extract({}).then(function (r) { console.log(JSON.stringify({seen: seen, d: r.diagnostics, "
                           "same: __fbx.pageState === window.__fbx.pageState})); });")
    f = tmp_path / "run.js"
    f.write_text(src)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert "div.review-v2" in res["seen"] and "[aria-posinset]" not in res["seen"]
    assert res["d"]["review_total"] == 77 and res["d"]["override"]["version"] == 1 and res["same"] is True


def test_counts_only_branch_reports_partial(fake):
    m, use, ws = fake
    # live case: the page says 522, max_reviews 20, only 14 were loaded → partial (saved), not ok
    use(FakePage([_review(i) for i in range(14)], 522))
    res = m.fb_extract_reviews("https://www.facebook.com/HappyMorskaGara", max_reviews=20)
    assert res["status"] == "partial" and "only 14 of 20 reviews loaded" in res["notes"]
    assert res["saved"]["status"] == "partial"
    # everything up to max_reviews loaded → ok
    use(FakePage([_review(i) for i in range(20)], 522))
    assert m.fb_extract_reviews("https://www.facebook.com/x1", max_reviews=20)["status"] == "ok"
    # far too few during the run → still saved as partial with a warning (a gap alone never starts a "repair":
    # Supa Star and Fornetti were Facebook's own limit, not a broken extractor)
    use(FakePage([_review(i) for i in range(8)], 522))
    res = m.fb_extract_reviews("https://www.facebook.com/x2", max_reviews=20)
    assert res["status"] == "partial" and not res["health"]["failed"]
    assert any(w.startswith("low_coverage") for w in res["health"]["warnings"])
    # preflight flags the same shortfall (80% rule)
    assert m.fb_check_reviews([_review(i) for i in range(14)], {"review_total": 522}, max_reviews=20)["failed"] == ["coverage"]


def test_reply_warnings_never_fail(tmp_path):
    m, _ = load_helpers(tmp_path)
    good_reply = {"author": "Zara A", "text": "Благодарим за отзива!", "truncated": False, "depth": 1}
    good = [_review(i, comment_count=1, replies=[dict(good_reply)]) for i in range(10)]
    h = m.fb_check_reviews(good, {"review_total": 10})
    assert h["healthy"] is True and not [w for w in h["warnings"] if w.startswith("replies")]
    assert h["stats"]["replies"]["replies"] == 10 and h["stats"]["replies"]["reviews_with_replies"] == 10

    broken = [_review(i, comment_count=1, replies=[
        {"author": None, "text": "от автора Благодарим … Вижте повече", "truncated": True, "depth": 1},
        {"author": "Zara A", "text": "", "truncated": False, "depth": 1}]) for i in range(10)]
    h = m.fb_check_reviews(broken, {"review_total": 10})
    assert h["healthy"] is True  # replies only warn
    w = " | ".join(h["warnings"])
    for part in ("cut off", "no text", "no author", "author badge", "end with", "more replies than"):
        assert part in w, part
    assert h["stats"]["replies"]["badge_in_text"] == 10 and h["stats"]["replies"]["truncated"] == 0.5


def test_lite_summary_saved(tmp_path):
    m, _ = load_helpers(tmp_path)
    loc = {"name": "Happy Morska Gara", "url": "https://www.facebook.com/HappyMorskaGara"}
    summary = {"state": "ok", "name": "Happy Bar & Grill (Morska Gara Varna)", "category": "European Restaurant",
               "address": "Sea Garden, Varna, Bulgaria", "phone": "0700 20 888", "website": "happy.bg",
               "followers": "3.1K", "recommend_pct": 94, "review_total": 522, "first_review": None}
    r = m.fb_save_summary(loc, summary)
    assert r["status"] == "summary_only" and r["recommend_pct"] == 94
    d = json.loads((tmp_path / "results" / "happymorskagara.json").read_text())
    assert d["review_total"] == 522 and d["location"]["phone"] == "0700 20 888"
    assert m.fb_save_summary(loc, {"state": "not_found"})["status"] == "not_found"

    (tmp_path / "workspace" / "results").mkdir(parents=True, exist_ok=True)
    (tmp_path / "workspace" / "results" / "happymorskagara.json").write_text(json.dumps(d))
    out = load_results(tmp_path)
    assert out[0].status == "summary_only" and out[0].recommend_pct == 94 and out[0].location.phone == "0700 20 888"


def test_brand_pages_separate_from_locations(tmp_path):
    m, _ = load_helpers(tmp_path)
    m.fb_add_locations([{"name": "Lidl Varna", "url": "https://www.facebook.com/lidlvarna"},
                        {"name": "Lidl България", "url": "https://www.facebook.com/lidlbulgaria"}])
    r = m.fb_add_brand_pages([{"name": "Lidl България", "url": "https://www.facebook.com/lidlbulgaria/", "scope": "country"}])
    assert r == {"added": 1, "total": 1}
    assert [l["url"] for l in m.fb_locations()] == ["https://www.facebook.com/lidlvarna"]  # moved out of locations
    assert m.fb_add_locations([{"name": "x", "url": "https://www.facebook.com/lidlbulgaria"}])["added"] == 0
    p = m.fb_progress()
    assert p["brand_pages"] == 1 and len(p["brand_todo"]) == 1 and p["locations"] == 1
    m.fb_save_summary({"name": "Lidl България", "url": "https://www.facebook.com/lidlbulgaria", "source": "brand_page"},
                      {"state": "ok", "category": "Supermarket", "recommend_pct": 71, "review_total": 1200}, folder="brand")
    assert m.fb_progress()["brand_todo"] == []

    ws = tmp_path / "workspace"
    (ws / "brand").mkdir(parents=True, exist_ok=True)
    (ws / "brand" / "lidlbulgaria.json").write_text((tmp_path / "brand" / "lidlbulgaria.json").read_text())
    brands = load_results(tmp_path, "brand")
    assert len(brands) == 1 and brands[0].is_brand and brands[0].recommend_pct == 71


def test_brand_section_in_excel(tmp_path):
    from openpyxl import load_workbook
    from fbreviews.export import summarize, write_excel, write_json
    from fbreviews.models import BrandReport, LocationPage, LocationResult, Review

    brand = LocationResult(location=LocationPage(name="Lidl България", url="https://www.facebook.com/lidlbulgaria"),
                           status="summary_only", recommend_pct=71, review_total=1200, is_brand=True,
                           reviews=[Review(reviewer="A", recommends=True, text="ok")])
    loc = LocationResult(location=LocationPage(name="Lidl Varna", url="https://www.facebook.com/lidlvarna"),
                         status="summary_only", recommend_pct=88, review_total=40)
    rep = BrandReport(brand="Lidl", locations=[loc], brand_sections=[brand])
    rep.summary = summarize(rep)
    assert rep.summary["locations"] == 1 and rep.summary["brand_pages"][0]["recommend_pct"] == 71
    write_excel(rep, tmp_path / "r.xlsx")
    write_json(rep, tmp_path / "r.json")
    wb = load_workbook(tmp_path / "r.xlsx")
    assert wb.sheetnames[0] == "Обобщение" and "Бранд" in wb.sheetnames and "Локации" in wb.sheetnames
    assert wb["Бранд"]["A2"].value == "Lidl България" and wb["Локации"]["A2"].value == "Lidl Varna"
    assert wb["Ревюта"]["A2"].value == "[Бранд] Lidl България"
    data = json.loads((tmp_path / "r.json").read_text())
    assert data["brand_sections"][0]["stats"]["facebook_recommend_pct"] == 71 and len(data["locations"]) == 1


def test_search_cache_and_close(tmp_path):
    m, _ = load_helpers(tmp_path)
    loads = []
    m.fb_open = lambda url: (loads.append(url), {"ok": True, "state": "ok"})[1]

    class H:
        def js(self, expr):
            return [] if "searchResults" in expr else None
    m._h = lambda: H()
    m.fb_add_locations([{"name": "A", "url": "https://www.facebook.com/a"}])
    m.fb_search_pages("Дивака", scrolls=1)
    m.fb_search_pages("Дивака", scrolls=1)            # cached: no second page load
    assert len(loads) == 1
    m.fb_search_pages("Дивака Варна", scrolls=1)
    m.fb_search_pages("Дивака Бургас", scrolls=1)
    m.fb_add_locations([])                           # third search added nothing -> closed
    r = m.fb_search_pages("Дивака Русе", scrolls=1)
    assert r == [] and r.error == "search_closed" and r["error"] == "search_closed" and len(loads) == 3


def test_search_closes_when_no_location_found(tmp_path):
    m, _ = load_helpers(tmp_path)
    loads = []
    m.fb_open = lambda url: (loads.append(url), {"ok": True, "state": "ok"})[1]

    class H:
        def js(self, expr):
            return [] if "searchResults" in expr else None
    m._h = lambda: H()
    for i in range(6):                                # 6 searches, never a location
        assert isinstance(m.fb_search_pages(f"Щастливеца {i}", scrolls=1), list)
    r = m.fb_search_pages("Щастливеца Румъния", scrolls=1)
    assert r == [] and [x for x in r] == [] and r["error"] == "search_closed" and "brand_todo" in r.message and len(loads) == 6


def test_store_without_own_page_and_cache_limit(tmp_path):
    m, _ = load_helpers(tmp_path)
    brand = "https://www.facebook.com/shtastlivecarestaurants"
    m.fb_add_brand_pages([{"name": "Щастливеца", "url": brand, "scope": "global"}])
    revs = {"status": "ok", "reviews": [{"reviewer": "A", "text": "x"}]}
    assert m.fb_save_result({"name": "Щастливеца", "url": brand}, revs)["status"] == "is_brand_page"
    a = m.fb_save_result({"name": "Щастливеца Витоша", "url": brand}, revs)
    b = m.fb_save_result({"name": "Щастливеца Стара Загора", "url": brand}, revs)
    assert a["status"] == b["status"] == "no_own_page" and a["saved"] != b["saved"] and a["reviews"] == 0

    class H:
        def js(self, expr):
            return "https://www.facebook.com/somepage/reviews" if expr == "location.href" else None
    m._h = lambda: H()
    sixty = [{"reviewer": str(i)} for i in range(60)]
    m._write("cache/somepage.json", {"at": m.time.time(), "reviews": sixty, "diag": {"scroll_reason": "reached_max"}})
    r, _ = m._collect({"maxReviews": 20})
    assert len(r) == 20                                   # never more than asked
    m._collect_live = lambda opts, reset=False: ([{"reviewer": "live"}], {})
    r, _ = m._collect({"maxReviews": 100000})
    assert r == [{"reviewer": "live"}]                    # the preflight's 60 do not stand in for "all"


def test_posts_and_comments_helpers(tmp_path):
    m, _ = load_helpers(tmp_path)
    page = "https://www.facebook.com/chainpage"
    m._write("brand/chainpage.json", {"location": {"name": "Chain", "url": page}, "status": "ok", "reviews": []})
    assert [p["url"] for p in m.fb_progress()["posts_todo"]] == [page]
    opened = []
    m.fb_open = lambda url: (opened.append(url), {"ok": True, "state": "ok"})[1]
    posts = [{"permalink": page + "/posts/pfbidA", "date_full": "Сряда, 25 ноември 2026 г. в 12:19", "text": "Ново меню",
              "type": "photo", "photos": 1, "reactions": 10, "comments": 2, "shares": 1},
             {"permalink": page + "/posts/pfbidB", "date_full": "Вторник, 24 ноември 2026 г. в 10:00", "text": "Здравейте",
              "type": "text", "photos": 0, "reactions": 3, "comments": 0, "shares": 0}]

    def run(expr):
        if "stampTarget" in expr:
            return None                                   # the old layout: no post to hover
        if "scrollPosts" in expr:
            return {"count": 2, "done": True, "reason": "no_more"}
        if "collectedPosts" in expr:
            return posts
        if "pageId" in expr:
            return "123"
        if "postComments" in expr:
            return {"comments": [{"author": "Ana", "text": "Колко струва?", "depth": 1},
                                 {"author": "Chain", "text": "10 лв.", "depth": 2, "is_page_reply": True}]}
        return {}
    m._run = run
    assert m.fb_extract_posts(page, name="Chain")["posts"] == 2
    assert m.fb_progress()["posts_todo"] == [] and m.fb_progress()["comments_todo"] == 1
    r = m.fb_extract_comments()
    assert r["done"] and opened[-1] == page + "/posts/pfbidA" and m.fb_progress()["comments_todo"] == 0
    saved = m._read("posts/chainpage.json", {})["posts"]
    assert len(saved[0]["comments_list"]) == 2 and saved[1].get("comments_list") is None


def test_load_posts_and_content_insights(tmp_path):
    import asyncio as aio
    from fbreviews.insights import analyze_posts, build_insights
    run_dir = tmp_path / "chain_20261126-100000"
    ws = run_dir / "workspace"
    (ws / "brand").mkdir(parents=True)
    (ws / "posts").mkdir()
    page = "https://www.facebook.com/chainpage"
    (ws / "brand" / "chainpage.json").write_text(json.dumps({"location": {"name": "Chain", "url": page, "followers": "2 хил."},
                                                            "status": "ok", "reviews": [], "ads": [{"library_id": "1", "text": "Оферта"}]}))
    (ws / "posts" / "chainpage.json").write_text(json.dumps({"url": page, "posts": [
        {"permalink": page + "/posts/pfbidA", "date_full": "Сряда, 25 ноември 2026 г. в 12:19", "text": "Ново меню: опитайте",
         "type": "photo", "photos": 1, "reactions": 10, "comments": 2, "shares": 1,
         "comments_list": [{"author": "Ana", "text": "Колко струва?", "depth": 1},
                           {"author": "Chain", "text": "10 лв.", "depth": 2, "is_page_reply": True}]},
        {"permalink": page + "/posts/pfbidB", "date_full": "Вторник, 24 ноември 2026 г. в 10:00", "text": "-20% тази седмица",
         "type": "text", "reactions": 3, "comments": 0, "shares": 0}]}))
    brand = load_results(run_dir, "brand")
    assert len(brand[0].posts) == 2 and brand[0].ads[0].text == "Оферта"
    aio.run(analyze_posts(brand, llm=None, cache_path=None))
    assert brand[0].posts[0].topic == "product" and brand[0].posts[1].topic == "promo"
    assert brand[0].posts[0].comments_list[0].intent == "question"
    c = build_insights(brand, [], "")["content"][0]
    assert c["posts"] == 2 and c["followers"] == 2000 and c["questions_or_complaints"] == 1 and c["questions_answered"] == 1


def test_content_rounds_start_the_agent(tmp_path, monkeypatch):
    """Regression: the content phase must really call the agent (it once failed with NameError: run_agent)."""
    import asyncio as aio

    import fbreviews.agents as agents
    import fbreviews.pipeline as pl
    run_dir = tmp_path / "chain_20261126-100000"
    ws = run_dir / "workspace"
    (ws / "brand").mkdir(parents=True)
    (ws / "brand" / "chainpage.json").write_text(json.dumps(
        {"location": {"name": "Chain", "url": "https://www.facebook.com/chainpage"}, "status": "ok", "reviews": []}))
    calls = []

    async def fake_agent(*a, **k):
        calls.append(k.get("phase"))
        (ws / "posts").mkdir(exist_ok=True)
        (ws / "posts" / "chainpage.json").write_text(json.dumps({"posts": []}))

    async def no_finalize(*a, **k):
        return None
    monkeypatch.setattr(agents, "run_agent", fake_agent)
    monkeypatch.setattr(pl, "finalize", no_finalize)

    class S:
        max_rounds = 3
    aio.run(pl._content_rounds(run_dir, "Chain", S(), None, None, ws, {}, None, lambda *_: None))
    assert calls == ["content"] and pl.progress_of(run_dir)["posts_todo"] == 0


def test_unfinished_run_is_found(tmp_path):
    from fbreviews.pipeline import unfinished_run
    d = tmp_path / "divaka_20261126-150309"
    (d / "workspace" / "results").mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"rounds": [{}], "brand": "Дивака"}))
    (d / "workspace" / "locations.json").write_text(json.dumps([{"url": "https://www.facebook.com/d1"}]))
    (d / "workspace" / "results" / "d1.json").write_text(json.dumps(
        {"location": {"name": "D1", "url": "https://www.facebook.com/d1"}, "status": "ok", "reviews": []}))
    (d / "report.json").write_text("{}")
    assert unfinished_run(tmp_path, "Дивака") == d            # reviews done, posts missing → finish it
    (d / "meta.json").write_text(json.dumps({"rounds": [{}], "brand": "Дивака", "posts": False}))
    assert unfinished_run(tmp_path, "Дивака") is None         # a run without posts is complete
    (d / "meta.json").write_text(json.dumps({"rounds": [{}], "brand": "Дивака"}))
    (d / "workspace" / "posts").mkdir()
    (d / "workspace" / "posts" / "d1.json").write_text(json.dumps({"posts": [{"permalink": "p", "comments": 0}]}))
    assert unfinished_run(tmp_path, "Дивака") is None         # everything collected
    assert unfinished_run(tmp_path, "Raffy") is None
    # one more location that 3 rounds in a row could not save → not run again (the rounds would only repeat)
    (d / "workspace" / "locations.json").write_text(json.dumps(
        [{"url": "https://www.facebook.com/d1"}, {"url": "https://www.facebook.com/d2"}]))
    assert unfinished_run(tmp_path, "Дивака") == d
    stuck = {"after_done": 1, "after_locations": 2, "notes": "no reviews tab"}
    (d / "meta.json").write_text(json.dumps({"rounds": [{}, stuck, stuck, stuck], "brand": "Дивака"}))
    assert unfinished_run(tmp_path, "Дивака") is None
    down = dict(stuck, notes="ModelUnavailable 503")       # the model was down: worth another run
    (d / "meta.json").write_text(json.dumps({"rounds": [stuck, stuck, down], "brand": "Дивака"}))
    assert unfinished_run(tmp_path, "Дивака") == d


def test_posts_survive_slow_steps(tmp_path, monkeypatch):
    """Regression: a scrollPosts call that times out must not reach the agent; what was read is saved."""
    m, _ = load_helpers(tmp_path)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    m.fb_open = lambda url: {"ok": True, "state": "ok"}
    calls = {"n": 0}

    def run(expr):
        if "scrollPosts" in expr:
            calls["n"] += 1
            if calls["n"] <= 6:
                return {"count": calls["n"] * 10, "done": False}
            raise RuntimeError("Runtime.evaluate timed out")
        if "collectedPosts" in expr:
            return [{"permalink": f"p{i}", "comments": 0} for i in range(50)]
        return None
    m._run = run
    r = m.fb_extract_posts("https://www.facebook.com/bigpage", name="Big")
    assert r["status"] == "ok" and r["posts"] == 50
    assert len(m._read("posts/bigpage.json", {})["posts"]) == 50


def test_page_replies_in_comments_are_recognised(tmp_path):
    """Regression (Raffy): Facebook labels a reply "<author> на коментара на <someone>"; the Page's own replies
    must count as Page replies, and the question they answer as answered."""
    from fbreviews.pipeline import load_posts, same_page
    from fbreviews.insights import content_insights
    from fbreviews.models import LocationPage, LocationResult
    assert same_page("Raffy Bar &  Gelato Mladost", ["Raffy Bar & Gelato Mladost 2"])
    assert not same_page("Raffy Sanchez Abadjiev", ["Raffy Gelato"])
    ws = tmp_path / "workspace"
    (ws / "posts").mkdir(parents=True)
    (ws / "posts" / "raffy.json").write_text(json.dumps({"name": "Raffy Bar & Gelato", "posts": [{
        "permalink": "p1", "comments": 3, "comments_list": [
            {"author": "Иван Иванов", "text": "Работите ли в неделя?", "depth": 1, "is_page_reply": False},
            {"author": "Raffy Bar & Gelato на коментара на Иван Иванов", "text": "Да, до 22 ч.", "depth": 1,
             "is_page_reply": False},
            {"author": "Иван Иванов на отговора на Raffy Bar & Gelato", "text": "Топ фен Благодаря", "depth": 1,
             "is_page_reply": False}]}]}, ensure_ascii=False))
    posts = load_posts(ws, "https://www.facebook.com/raffy", "Raffy Bar & Gelato")
    cl = posts[0].comments_list
    assert [c.author for c in cl] == ["Иван Иванов", "Raffy Bar & Gelato", "Иван Иванов"]
    assert [c.is_page_reply for c in cl] == [False, True, False] and cl[1].reply_to == "Иван Иванов"
    assert [c.depth for c in cl] == [1, 2, 2] and cl[2].text == "Благодаря"
    cl[0].intent = "question"
    res = LocationResult(location=LocationPage(name="Raffy Bar & Gelato", url="https://www.facebook.com/raffy"),
                         status="ok", posts=posts, posts_collected=True)
    ci = content_insights(res)
    assert ci["questions_or_complaints"] == 1 and ci["questions_answered"] == 1, ci


def test_brand_post_shown_on_location_pages_is_read_and_counted_once(tmp_path):
    """Сладкарници Неделя: 24 location Pages show the brand's own posts (same permalink) — the run opened the same
    post up to 16 times and the report counted it under every location."""
    from fbreviews.pipeline import drop_reposts
    m, _ = load_helpers(tmp_path)
    brand = "https://www.facebook.com/nedelya.bg"
    loc1 = "https://www.facebook.com/profile.php?id=100068420884343"
    loc2 = "https://www.facebook.com/profile.php?id=100068774284643"
    shared = {"permalink": brand + "/posts/pfbid027a?__cft__[0]=x", "comments": 3, "reactions": 13, "text": "Торта"}
    own = {"permalink": loc1.replace("profile.php?id=", "") + "/posts/pfbidOWN", "comments": 1, "text": "Само тук"}
    m._write("posts/nedelya-bg.json", {"url": brand, "name": "Сладкарници Неделя", "posts": [dict(shared, permalink=brand + "/posts/pfbid027a")]})
    m._write("posts/100068420884343.json", {"url": loc1, "name": "Неделя (Ботев)", "posts": [dict(shared), dict(own)]})
    m._write("posts/100068774284643.json", {"url": loc2, "name": "Неделя (Сливен)", "posts": [dict(shared)]})
    assert m._comments_todo() == 2
    opened, names = [], []
    m.fb_open = lambda url: (opened.append(url), {"ok": True, "state": "ok"})[1]

    def run(expr):
        if "postComments" in expr:
            names.append(json.loads(expr[expr.index("(") + 1:-1]))
            return {"comments": [{"author": "Ana", "text": "Супер", "depth": 1}]}
        return {}
    m._run = run
    m.time.sleep = lambda s: None
    r = m.fb_extract_comments()
    assert r["done"] and len(opened) == 2 and m._comments_todo() == 0
    assert names[0] == "Сладкарници Неделя"  # the brand (the post's author) reads its post: its replies are its own
    for f in ("nedelya-bg", "100068420884343", "100068774284643"):
        assert m._read(f"posts/{f}.json", {})["posts"][0]["comments_list"] == [{"author": "Ana", "text": "Супер", "depth": 1}]

    from fbreviews.models import LocationPage, LocationResult, Post
    mk = lambda url, posts: LocationResult(location=LocationPage(name=url, url=url), status="ok",
                                           posts=[Post(**p) for p in posts])
    b, l1, l2 = drop_reposts([mk(brand, [dict(shared, permalink=brand + "/posts/pfbid027a")])],
                             [mk(loc1, [shared, own]), mk(loc2, [shared])])
    assert len(b.posts) == 1 and [p.text for p in l1.posts] == ["Само тук"] and l2.posts == []
    assert "друга страница" in l2.notes


def test_brand_reply_under_a_location_post_counts_as_page_reply(tmp_path):
    run_dir = tmp_path / "nedelya_20261127-100000"
    ws = run_dir / "workspace"
    for d in ("brand", "results", "posts"):
        (ws / d).mkdir(parents=True)
    loc = "https://www.facebook.com/profile.php?id=100068420884343"
    (ws / "brand" / "nedelya-bg.json").write_text(json.dumps({"location": {"name": "Сладкарници Неделя", "url": "https://www.facebook.com/nedelya.bg"}, "status": "ok"}))
    (ws / "results" / "100068420884343.json").write_text(json.dumps({"location": {"name": "Сладкарници Неделя (Plovdiv Mall Plaza)", "url": loc}, "status": "ok"}))
    (ws / "posts" / "100068420884343.json").write_text(json.dumps({"url": loc, "posts": [
        {"permalink": "https://www.facebook.com/nedelya.bg/posts/pfbidX", "comments": 2, "text": "Торта",
         "comments_list": [{"author": "Ana", "text": "Има ли без захар?", "depth": 1},
                           {"author": "Сладкарници Неделя на коментара на Ana", "text": "Да!", "depth": 2}]}]}))
    r = load_results(run_dir)
    assert r[0].posts[0].comments_list[1].is_page_reply


def test_comment_marked_author_is_the_page_reply(tmp_path):
    """Сладкарници Неделя: the brand's answer under its post was read under a location Page's name and counted as
    unanswered. Facebook marks the post author's comments "Автор": that is the Page, whatever name we passed."""
    m, _ = load_helpers(tmp_path)
    stub = """
function art(label, text, badge, parent) {
  var a = {getAttribute: function (k) { return k === 'aria-label' ? label : null; }, innerText: text, textContent: text,
           parentElement: {closest: function () { return parent || null; }}};
  var spans = [{textContent: 'Svetla', closest: function () { return a; }}];
  if (badge) spans.push({textContent: badge, closest: function () { return a; }});
  a.querySelectorAll = function () { return spans; };
  return a;
}
var q = art('Коментар от Svetla Mihova преди година', 'Svetla Mihova\\nКак се поръчва торта?', null, null);
var r = art('Отговор от Сладкарници Неделя на коментара на Svetla Mihova преди година',
            'Сладкарници Неделя\\nАвтор\\nSvetla Mihova Здравей, на тел. 070019009', 'Автор', q);
q.querySelectorAll = (function (own) { return function () { return own.concat([{textContent: 'Автор', closest: function () { return r; }}]); }; })(q.querySelectorAll());
var dialog = {querySelector: function () { return q; }, querySelectorAll: function () { return [q, r]; }, innerText: 'Публикацията на Сладкарници Неделя'};
global.window = global; global.innerHeight = 800;
global.location = {href: 'https://www.facebook.com/nedelya.bg/posts/x', pathname: '/nedelya.bg/posts/x', search: ''};
global.document = {title: 't', visibilityState: 'visible', body: {innerText: ''},
  querySelectorAll: function (s) { return s === '[role="dialog"]' ? [dialog] : []; }, querySelector: function () { return null; }};
"""
    src = stub + m._bundle("console.log(JSON.stringify(__fbx.postComments('Сладкарници Неделя (Сливен)')));")
    f = tmp_path / "run.js"
    f.write_text(src)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    c = json.loads(out.stdout.strip().splitlines()[-1])["comments"]
    assert [x["author"] for x in c] == ["Svetla Mihova", "Сладкарници Неделя"]
    assert c[0]["is_page_reply"] is False  # the badge in the nested reply is not the question's
    assert c[1]["is_page_reply"] is True and c[1]["by_post_author"] is True and c[1]["reply_to"] == "Svetla Mihova"
    assert "Автор" not in c[1]["text"]


def test_fb_js_refuses_endless_polling(tmp_path):
    import pytest as _pt
    m, _ = load_helpers(tmp_path)
    m._run = lambda expr: {"posts": 3}
    for _ in range(m.JS_REPEAT_LIMIT):
        assert m.fb_js("JSON.stringify({posts: __fbx.posts().length})") == {"posts": 3}
    with _pt.raises(RuntimeError, match="Stop polling"):
        m.fb_js("JSON.stringify({posts: __fbx.posts().length})")
    assert m.fb_js("__fbx.pageState()") == {"posts": 3}  # another check resets the count


def test_brand_name_with_a_country_limits_the_run_to_that_country():
    from fbreviews.fburl import country_from_brand
    assert country_from_brand("Domino's Pizza България") == "Bulgaria"
    assert country_from_brand("KFC Bulgaria") == "Bulgaria"
    assert country_from_brand("Starbucks България") == "Bulgaria"
    assert country_from_brand("Costa Coffee") is None
    assert country_from_brand("Five Guys") is None
    assert country_from_brand("Kaufland Česko") == "Czech Republic"
    assert country_from_brand("Kaufland Hrvatska") == "Croatia"
    assert country_from_brand("Kaufland Polska") == "Poland"


def test_locations_from_another_country_are_refused(tmp_path):
    m, _ = load_helpers(tmp_path)
    m._CFG["country"] = "Bulgaria"
    assert m.fb_country("538 S. National Ave, Springfield, MO") == "United States"
    r = m.fb_add_locations([
        {"name": "Domino's Pizza (624 Boston Rd, Springfield, MA)", "url": "https://www.facebook.com/BostonRdDominos",
         "address": "624 Boston Rd, Springfield, MA, US"},
        {"name": "Domino's Pizza (538 S. National Ave, Springfield, MO)",
         "url": "https://www.facebook.com/DominosPizzaSpringfieldMO538SNationalAve"},
        {"name": "Domino's Pizza Младост", "url": "https://www.facebook.com/dominos.mladost",
         "address": "бул. Ал. Малинов 51, София, България"},
        {"name": "Domino's Pizza Lozenets", "url": "https://www.facebook.com/dominos.lozenets"},
    ])
    assert r["added"] == 2 and len(r["refused"]) == 2
    assert [l["url"].rsplit("/", 1)[-1] for l in m.fb_locations()] == ["dominos.mladost", "dominos.lozenets"]


def test_uk_and_german_addresses_keep_their_locations(tmp_path):
    """'Five Guys UK': a postcode or a city as the address's last part is not another country, and England /
    Scotland are the United Kingdom — none of these locations may be refused."""
    m, _ = load_helpers(tmp_path)
    assert m.fb_country("12 Oxford St, London W1D 2LT") is None
    assert m.fb_country("Alexanderplatz 1, 10178 Berlin") is None
    assert m.fb_country("Glasgow, Scotland") == m.fb_country("Manchester M1 1AA, England") == "United Kingdom"
    m._CFG["country"] = "United Kingdom"
    r = m.fb_add_locations([
        {"name": "Five Guys Oxford St", "url": "https://www.facebook.com/fg1", "address": "12 Oxford St, London W1D 2LT"},
        {"name": "Five Guys Glasgow", "url": "https://www.facebook.com/fg2", "address": "Buchanan St, Glasgow, Scotland"},
        {"name": "Five Guys Paris", "url": "https://www.facebook.com/fg3", "address": "Champs-Élysées, Paris, France"},
    ])
    assert r["added"] == 2 and len(r["refused"]) == 1


def test_brand_pages_of_another_country_are_refused(tmp_path):
    """'dm България' must not pull in dm Deutschland's Page (a German feed in a Bulgarian report)."""
    m, _ = load_helpers(tmp_path)
    m._CFG["country"] = "Bulgaria"
    r = m.fb_add_brand_pages([
        {"name": "dm drogerie markt Bulgaria", "url": "https://www.facebook.com/dmBulgaria", "scope": "Bulgaria"},
        {"name": "dm-drogerie markt Deutschland (global)", "url": "https://www.facebook.com/dm.Deutschland",
         "scope": "global"},
        {"name": "dm Romania", "url": "https://www.facebook.com/dmRomania", "scope": "România"},
        {"name": "Costa Coffee", "url": "https://www.facebook.com/costacoffee", "scope": "global"},
    ])
    assert r["added"] == 1 and len(r["refused"]) == 3   # the global Page goes too: there is a Bulgarian one
    assert [b["url"].rsplit("/", 1)[-1] for b in m.fb_brand_pages()] == ["dmBulgaria"]
    # KFC: the global Page recorded first is dropped once the country's own Page comes
    m2, _ = load_helpers(tmp_path / "kfc")
    m2._CFG["country"] = "Bulgaria"
    assert m2.fb_add_brand_pages([{"name": "KFC (@KFC)", "url": "https://www.facebook.com/KFC", "scope": "global"}])["added"] == 1
    r = m2.fb_add_brand_pages([{"name": "KFC (@KFC.Bulgaria)", "url": "https://www.facebook.com/KFC.Bulgaria",
                                "scope": "Bulgaria"}])
    assert [b["url"].rsplit("/", 1)[-1] for b in m2.fb_brand_pages()] == ["KFC.Bulgaria"] and r["refused"]
    # Kaufland Polska: the agent extracted the refused global (German) Page anyway; now it is not even opened
    m2.fb_page_summary = lambda page, **k: (_ for _ in ()).throw(AssertionError("a refused Page was opened"))
    for refused_page in ("https://www.facebook.com/KFC", "https://www.facebook.com/dmRomania"):
        mm = m2 if "KFC" in refused_page else m
        mm.fb_page_summary = m2.fb_page_summary
        assert mm.fb_extract_brand(refused_page)["status"] == "other_country"
    assert not list((tmp_path / "kfc").rglob("brand/*.json"))
    m._CFG["country"] = "all"
    assert m.fb_add_brand_pages([{"name": "dm Deutschland", "url": "https://www.facebook.com/dm.Deutschland"}])["added"] == 1


def test_preflight_tries_another_sample_when_one_page_shows_few_reviews(tmp_path):
    m, _ = load_helpers(tmp_path)
    m.fb_add_locations([{"name": "A", "url": "https://www.facebook.com/pageA"},
                        {"name": "B", "url": "https://www.facebook.com/pageB"}])
    opened = []
    m.fb_open = lambda u: opened.append(u) or {"ok": True, "state": "ok"}
    m._collect = lambda opts, reset=False: ([{"text": "x"}], {"url": opened[-1]})
    m.fb_check_reviews = lambda r, d, mx, mode: (
        {"healthy": False, "failed": ["coverage"], "warnings": [], "stats": {}} if "pageA" in d["url"]
        else {"healthy": True, "failed": [], "warnings": [], "stats": {}})
    rep = m.fb_preflight()
    assert rep["healthy"] is True and len(opened) == 2
    # a real breakage (not just a short list) still stops at once
    m.fb_check_reviews = lambda r, d, mx, mode: {"healthy": False, "failed": ["empty_text"], "warnings": [], "stats": {}}
    opened.clear()
    assert m.fb_preflight()["healthy"] is False and len(opened) == 1


def test_progress_says_finish_when_reviews_are_complete_with_no_location_pages(tmp_path):
    m, _ = load_helpers(tmp_path)
    m.fb_add_brand_pages([{"name": "Domino's Pizza Bulgaria", "url": "https://www.facebook.com/DominosBulgaria"}])
    assert "brand" in m.fb_progress()["next"].lower()
    (m._WS / "brand").mkdir(exist_ok=True)
    (m._WS / "brand" / (m.fb_slug("https://www.facebook.com/DominosBulgaria") + ".json")).write_text("{}")
    assert not m.fb_progress()["next"].startswith("DONE")   # search still open: look for locations first
    m._write("search_state.json", {"queries": {}, "idle": 6, "closed": True})
    assert m.fb_progress()["next"].startswith("DONE")


def test_agent_reopening_one_page_again_and_again_is_refused(tmp_path):
    import pytest as _pt
    m, _ = load_helpers(tmp_path)
    m.fb_stopped = lambda: "test"   # fb_open returns early: no browser needed
    agent = {"fb_open": m.fb_open}
    for _ in range(m.OPEN_REPEAT_LIMIT):
        exec("r = fb_open('https://www.facebook.com/DominosBulgaria')", agent)
    with _pt.raises(RuntimeError, match="next"):
        exec("fb_open('https://www.facebook.com/DominosBulgaria')", agent)
    m._OPEN_RECENT.clear()
    for _ in range(10):   # the helpers' own page loads never count
        exec("fb_open('https://www.facebook.com/DominosBulgaria')", m.__dict__)


def test_agent_alternating_two_checks_that_stop_changing_is_refused(tmp_path):
    """KFC: the agent scrolled and counted by hand, alternating two fb_js calls, 70 times with the count stuck at
    174. Each answer repeating on the same page is caught; a new page (fb_open) starts over."""
    import pytest as _pt
    m, _ = load_helpers(tmp_path)
    m._run = lambda expr: {} if "scroll" in expr else 174
    m.fb_stopped = lambda: "test"   # fb_open returns early: no browser needed
    agent = {"fb_js": m.fb_js, "fb_open": m.fb_open}
    loop = 'fb_js("__fbx.scroll({steps:10})"); fb_js("__fbx.accumulate({}).order.length")'
    for _ in range(m.JS_REPEAT_LIMIT):
        exec(loop, agent)
    with _pt.raises(RuntimeError, match="fb_extract_brand"):
        exec(loop, agent)
    exec("fb_open('https://www.facebook.com/KFC.Bulgaria/reviews')", agent)
    exec(loop, agent)   # a new page: allowed again
    for _ in range(20):  # the helpers' own checks never count
        exec('fb_js("__fbx.accumulate({}).order.length")', m.__dict__)


def test_once_reviews_are_done_the_agent_cannot_keep_browsing(tmp_path):
    import pytest as _pt
    m, _ = load_helpers(tmp_path)
    m.fb_add_brand_pages([{"name": "Domino's Pizza Bulgaria", "url": "https://www.facebook.com/DominosBulgaria"}])
    (m._WS / "brand").mkdir(exist_ok=True)
    (m._WS / "brand" / (m.fb_slug("https://www.facebook.com/DominosBulgaria") + ".json")).write_text("{}")
    m._write("search_state.json", {"queries": {}, "idle": 6, "closed": True})
    m._run = lambda expr: 1
    agent = {"fb_open": m.fb_open, "fb_js": m.fb_js}
    with _pt.raises(RuntimeError, match="DONE"):
        exec("fb_open('https://www.facebook.com/DominosBulgaria/about')", agent)
    with _pt.raises(RuntimeError, match="DONE"):
        exec("fb_js('document.body.innerText.length')", agent)


def test_pipeline_sees_reviews_finished_for_a_brand_without_location_pages(tmp_path):
    from fbreviews.pipeline import reviews_finished
    ws = tmp_path
    (ws / "brand_pages.json").write_text(json.dumps([{"name": "D", "url": "https://www.facebook.com/DominosBulgaria"}]))
    (ws / "locations.json").write_text("[]")
    assert not reviews_finished(ws)
    (ws / "brand").mkdir()
    (ws / "brand" / "dominosbulgaria.json").write_text("{}")
    assert not reviews_finished(ws)   # search still open
    (ws / "search_state.json").write_text(json.dumps({"closed": True}))
    assert reviews_finished(ws)


def test_agent_rereading_the_lists_with_nothing_changing_is_refused(tmp_path):
    import pytest as _pt
    m, _ = load_helpers(tmp_path)
    m.fb_add_locations([{"name": "Costa Coffee Larkhall", "url": "https://www.facebook.com/costacoffeelarkhall"}])
    agent = {"fb_locations": m.fb_locations, "fb_progress": m.fb_progress}
    for _ in range(m.IDLE_READ_LIMIT):
        exec("locs = fb_locations()", agent)
    with _pt.raises(RuntimeError, match="extract the next location"):
        exec("locs = fb_locations()", agent)
    # real work (a saved location) resets the count
    (m._WS / "results").mkdir(exist_ok=True)
    (m._WS / "results" / "costacoffeelarkhall.json").write_text("{}")
    exec("p = fb_progress()", agent)
    for _ in range(10):   # the helpers' own reads never count
        exec("fb_locations()", m.__dict__)


def test_a_run_cut_off_while_writing_its_final_report_is_resumed(tmp_path):
    """Everything was collected but the final report (model classification) hung and was stopped: only the interim
    report exists. The queue must resume that run (just the report), not count it done nor start the brand anew."""
    from fbreviews.pipeline import _mark_final, unfinished_run
    d = tmp_path / "divaka_20261126-150309"
    (d / "workspace" / "results").mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"rounds": [{}], "brand": "Дивака", "posts": False}))
    (d / "workspace" / "locations.json").write_text(json.dumps([{"url": "https://www.facebook.com/d1"}]))
    (d / "workspace" / "results" / "d1.json").write_text(json.dumps(
        {"location": {"name": "D1", "url": "https://www.facebook.com/d1"}, "status": "ok", "reviews": []}))
    (d / "report.json").write_text("{}")
    assert unfinished_run(tmp_path, "Дивака") is None        # older runs (no flag) stay as they were
    _mark_final(d, False)                                     # interim report / final report started
    assert unfinished_run(tmp_path, "Дивака") == d
    _mark_final(d, True)                                      # final report written
    assert unfinished_run(tmp_path, "Дивака") is None
    assert json.loads((d / "meta.json").read_text())["brand"] == "Дивака"


def test_store_pages_showing_another_pages_posts_lead_to_the_brands_own_page(tmp_path):
    """Billa България: Facebook search gave a small catalogue page as 'the brand', while every BILLA store Page
    showed facebook.com/BillaBulgaria's posts — the report counted the brand's 800 posts as the stores' own."""
    from fbreviews.models import LocationPage, LocationResult, Post
    from fbreviews.pipeline import adopt_mirror_parents, content_todo, drop_reposts
    m, _ = load_helpers(tmp_path)
    ws = m._WS
    m._CFG["country"] = "Bulgaria"
    m.fb_add_brand_pages([{"name": "Billa Промоции И Каталози", "url": "https://www.facebook.com/billa.bg", "scope": "Bulgaria"}])
    stores = ["https://www.facebook.com/sofia.serdika", "https://www.facebook.com/sofia.dianabad"]
    m.fb_add_locations([{"name": f"BILLA {i}", "url": u} for i, u in enumerate(stores)])
    feed = [{"permalink": f"https://www.facebook.com/BillaBulgaria/posts/pfbid{i}", "text": f"Игра {i}"} for i in range(6)]
    feed.append({"permalink": "https://www.facebook.com/reel/123/", "text": "reel"})
    own = {"permalink": "https://www.facebook.com/sofia.serdika/posts/pfbidOWN", "text": "Само в Сердика"}
    m._write("posts/sofia-serdika.json", {"url": stores[0], "posts": feed + [own]})
    m._write("posts/sofia-dianabad.json", {"url": stores[1], "posts": feed})
    m._write("posts/billa-bg.json", {"url": "https://www.facebook.com/billa.bg", "posts": []})
    for f, u in (("sofia-serdika", stores[0]), ("sofia-dianabad", stores[1])):
        m._write(f"results/{f}.json", {"location": {"name": f, "url": u}, "status": "no_reviews"})
    m._write("brand/billa-bg.json", {"location": {"name": "Billa", "url": "https://www.facebook.com/billa.bg"}, "status": "summary_only"})

    assert adopt_mirror_parents(ws, "Bulgaria", progress=lambda *_: None) == ["https://www.facebook.com/billabulgaria"]
    assert adopt_mirror_parents(ws, "Bulgaria", progress=lambda *_: None) == []   # once
    assert content_todo(ws)["posts_todo"] == 1   # the run is not finished until that Page is collected
    m.PHASE = "content"
    assert "fb_extract_brand" in m._next_step_now()

    # the agent opens it: the real name replaces the handle
    m.fb_page_summary = lambda url, **k: {"state": "ok", "name": "BILLA Bulgaria", "followers": 664000}
    m._run = lambda expr: "555" if "pageId" in expr else {}
    m.LITE = True
    m.fb_extract_brand("https://www.facebook.com/billabulgaria")
    assert [b["name"] for b in m.fb_brand_pages()][-1] == "BILLA Bulgaria"

    # a store's copies of the brand's posts are not the store's own, even before the brand Page is collected
    mk = lambda url, posts: LocationResult(location=LocationPage(name=url, url=url), status="ok",
                                           posts=[Post(**p) for p in posts])
    (l1, l2) = drop_reposts([], [mk(stores[0], feed + [own]), mk(stores[1], feed)])
    assert [p.text for p in l1.posts] == ["Само в Сердика"] and l2.posts == []
    assert "facebook.com/billabulgaria" in l2.notes
    # a store that posts itself keeps its posts
    (l3,) = drop_reposts([], [mk(stores[0], [dict(own, permalink=own["permalink"] + str(i)) for i in range(6)])])
    assert len(l3.posts) == 6


def test_a_store_feed_page_that_is_the_saved_brand_page_is_not_added_twice(tmp_path):
    """Аладин Фуудс: the brand Page saved as profile.php?id=N; its stores show facebook.com/aladinfoods — the same
    Page under its handle. Opening it shows the same page id: no second brand section with the same reviews."""
    m, _ = load_helpers(tmp_path)
    ws = m._WS
    m._write("brand_pages.json", [{"name": "Аладин", "url": "https://www.facebook.com/profile.php?id=100064013650263"},
                                  {"name": "aladinfoods", "url": "https://www.facebook.com/aladinfoods", "found_by": "store_pages"}])
    m.fb_page_summary = lambda url, **k: {"state": "ok", "name": "Аладин Фуудс"}
    m._run = lambda expr: "100064013650263" if "pageId" in expr else {}
    r = m.fb_extract_brand("https://www.facebook.com/aladinfoods")
    assert r["status"] == "duplicate" and len(m.fb_brand_pages()) == 1
    from fbreviews.pipeline import adopt_mirror_parents
    m._write("locations.json", [{"name": "A", "url": "https://www.facebook.com/a1"}])
    m._write("posts/a1.json", {"url": "https://www.facebook.com/a1", "posts": [
        {"permalink": f"https://www.facebook.com/aladinfoods/posts/p{i}"} for i in range(6)]})
    assert adopt_mirror_parents(ws, None, progress=lambda *_: None) == []   # remembered as the same Page


def test_a_page_without_a_reviews_tab_is_not_reported_as_gone(tmp_path):
    """Vapiano Deutschland: the store Pages exist (1.2k followers, posts) but /reviews is 'not available' — they were
    saved as not_found, so their posts were never collected."""
    m, _ = load_helpers(tmp_path)
    m.fb_add_locations([{"name": "Vapiano Stuttgart", "url": "https://www.facebook.com/VapianoStuttgartBolzstrasse"}])
    opened = []
    m.fb_open = lambda u: opened.append(u) or ({"ok": False, "state": "not_found"} if u.endswith("/reviews")
                                               else {"ok": True, "state": "ok"})
    m._run = lambda expr: "123" if "pageId" in expr else {"name": "Vapiano (Bolzstraße 7)", "followers": 1200}
    r = m._extract_reviews("https://www.facebook.com/VapianoStuttgartBolzstrasse", name="Vapiano Stuttgart")
    assert r["status"] == "reviews_disabled" and len(opened) == 2
    assert r["status"] in m.CONTENT_STATUSES   # so its posts are collected
    # a Page that is really gone stays not_found
    m.fb_open = lambda u: {"ok": False, "state": "not_found"}
    assert m._extract_reviews("https://www.facebook.com/gonepage", name="x")["status"] == "not_found"


def test_agent_cannot_go_around_the_guards_with_the_browsers_raw_js(tmp_path):
    """Vapiano: refused 43 times by fb_js, the agent switched to the browser's own h.js and repeated one failing
    check again. Raw js from the agent's cell is guarded too, and after 10 ignored refusals its page reads stop."""
    import sys, types
    fake = types.ModuleType("browser_harness.helpers")
    calls = []
    fake.js = lambda e, *a, **k: calls.append(e) or "same"
    sys.modules["browser_harness.helpers"] = fake
    try:
        m, _ = load_helpers(tmp_path)
        m._done_guard = lambda name: None
        m._next_step_now = lambda: "extract the next location in todo with fb_extract_reviews(url, name=...)"
        cell = compile("def poke(e):\n    return h.js(e)\n", "<cell 7>", "exec")
        ns = {"h": fake}
        exec(cell, ns)
        refused = 0
        for _ in range(30):
            try:
                ns["poke"]("document.title")
            except RuntimeError as e:
                refused += 1
                last = str(e)
        assert refused >= 20 and len(calls) <= 7 + 0   # the browser was hardly touched
        assert "switched off" in last and "fb_extract_reviews" in last
        # the helpers themselves still reach the page
        assert m._js.__module__ and fake.js("x") == "same"   # called from this test (not a cell): passes
        # loading the helpers again (next round) wraps once, not twice
        m2, _ = load_helpers(tmp_path / "r2")
        assert getattr(fake.js, "_fbx_raw", None) is not None and not hasattr(fake.js._fbx_raw, "_fbx_raw")
    finally:
        sys.modules.pop("browser_harness.helpers", None)


def test_a_small_catalogue_page_is_dropped_once_the_stores_show_the_brands_own_page(tmp_path):
    from fbreviews.models import LocationPage, LocationResult
    from fbreviews.pipeline import drop_minor_brand_pages
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "brand_pages.json").write_text(json.dumps([
        {"name": "Billa Промоции И Каталози България", "url": "https://www.facebook.com/billa.bg", "scope": "Bulgaria"},
        {"name": "BILLA Bulgaria", "url": "https://www.facebook.com/billabulgaria", "scope": "Bulgaria",
         "found_by": "store_pages"},
    ]))
    mk = lambda url, f: LocationResult(location=LocationPage(name=url, url=url, country="Bulgaria", followers=f),
                                       status="summary_only", is_brand=True)
    catalogue, own = mk("https://www.facebook.com/billa.bg", "3\xa0хил."), mk("https://www.facebook.com/billabulgaria", "179\xa0хил.")
    assert drop_minor_brand_pages([catalogue, own], ws, progress=lambda *_: None) == [own]
    # a second official Page of a fair size stays
    other = mk("https://www.facebook.com/billaclubbg", "40\xa0хил.")
    assert drop_minor_brand_pages([other, own], ws, progress=lambda *_: None) == [other, own]
    # no Page proven by the stores: nothing is dropped
    (ws / "brand_pages.json").write_text("[]")
    assert drop_minor_brand_pages([catalogue, own], ws, progress=lambda *_: None) == [catalogue, own]


def test_a_brand_page_saved_as_suspect_still_gets_its_posts_and_the_run_can_finish(tmp_path):
    """Аладин Фуудс: the brand Page found from the store feeds was saved with status "suspect" (7 of 2241 reviews
    loaded). The agent's posts_todo skipped that status while the pipeline counted the Page as still to collect, so
    every content round was "posts for 1 page" with nothing to do and the run never finished."""
    from fbreviews.pipeline import content_todo
    m, _ = load_helpers(tmp_path)
    ws = m._WS
    m.fb_add_brand_pages([{"name": "Aladin Foods", "url": "https://www.facebook.com/aladinfoods", "scope": "Bulgaria"},
                          {"name": "Gone", "url": "https://www.facebook.com/gonepage", "scope": "Bulgaria"},
                          {"name": "New", "url": "https://www.facebook.com/newpage", "scope": "Bulgaria"}])
    m._write("brand/aladinfoods.json", {"location": {"name": "Aladin Foods", "url": "https://www.facebook.com/aladinfoods"},
                                        "status": "suspect"})
    m._write("brand/gonepage.json", {"location": {"name": "Gone", "url": "https://www.facebook.com/gonepage"},
                                     "status": "not_found"})
    assert [p["url"] for p in m._posts_todo()] == ["https://www.facebook.com/aladinfoods"]
    assert [b["url"] for b in m.fb_progress()["brand_todo"]] == ["https://www.facebook.com/newpage"]
    # pipeline and agent agree: the suspect Page's posts + the unsaved brand Page; the page that is gone is not work
    assert content_todo(ws)["posts_todo"] == 2
    from fbreviews.pipeline import content_todo_pages
    assert sorted(p["url"] for p in content_todo_pages(ws)) == ["https://www.facebook.com/aladinfoods",
                                                                  "https://www.facebook.com/newpage"]
    m._write("posts/aladinfoods.json", {"url": "https://www.facebook.com/aladinfoods", "posts": []})
    m._write("brand/newpage.json", {"location": {"name": "New", "url": "https://www.facebook.com/newpage"}, "status": "summary_only"})
    m._write("posts/newpage.json", {"url": "https://www.facebook.com/newpage", "posts": []})
    assert content_todo(ws)["posts_todo"] == 0 and m._posts_todo() == []


def test_many_different_page_checks_with_nothing_saved_are_stopped(tmp_path):
    """Five Guys UK: after a cell timeout the agent ran 100+ hand-written fb_js checks on one page, each a bit
    different (so the repeat guards never fired), and saved nothing for over 5 minutes."""
    m, _ = load_helpers(tmp_path)
    m._done_guard = lambda name: None
    m._run = lambda e: "ok"
    m._next_step_now = lambda: "extract the next location in todo with fb_extract_reviews(url, name=...)"
    cell = compile("def poke(i):\n    return fb_js(f'document.title + {i}')\n", "<cell 3>", "exec")
    ns = {"fb_js": m.fb_js}
    exec(cell, ns)
    ran = 0
    for i in range(m.JS_IDLE_LIMIT):
        ns["poke"](i)
        ran += 1
    try:
        ns["poke"](999)
        raise AssertionError("not refused")
    except RuntimeError as e:
        assert "nothing was saved" in str(e) and "fb_extract_reviews" in str(e)
    # real work in between (a location saved) starts the count again
    m._write("results/x.json", {"location": {"url": "https://www.facebook.com/x"}, "status": "ok"})
    assert ns["poke"](1000) == "ok"


def test_a_suspect_brand_page_is_reported_as_partial_not_error(tmp_path):
    from fbreviews.pipeline import load_results
    ws = tmp_path / "workspace"
    (ws / "brand").mkdir(parents=True)
    (ws / "brand" / "aladinfoods.json").write_text(json.dumps({
        "location": {"name": "Aladin Foods", "url": "https://www.facebook.com/aladinfoods"}, "status": "suspect",
        "notes": "only 7 of 2241 reviews loaded; extractor health failed: null_verdict",
        "reviews": [{"reviewer": "A", "text": "ok", "recommends": True}]}))
    (r,) = load_results(tmp_path, "brand")
    assert r.status == "partial" and "health failed" in (r.notes or "")


def test_messenger_chat_previews_are_never_saved_as_reviews(tmp_path):
    m, _ = load_helpers(tmp_path)
    loc = {"name": "Wagamama Wandsworth", "url": "https://www.facebook.com/wagamamawandsworth"}
    res = {"status": "ok", "reviews": [
        {"reviewer": "Ann", "recommends": True, "text": "Great ramen"},
        {"reviewer": None, "recommends": None, "permalink": None, "text": "Съобщението не е възстановено\nEnter, Съобщението е изпратено"},
        {"reviewer": None, "recommends": None, "permalink": None, "text": "Message sent"},
        {"reviewer": None, "recommends": None, "permalink": None, "text": ""},
    ]}
    m.fb_save_result(loc, res)
    saved = json.loads((m._WS / "results" / "wagamamawandsworth.json").read_text())
    assert [r["reviewer"] for r in saved["reviews"]] == ["Ann"]
    assert "Съобщението" not in json.dumps(saved, ensure_ascii=False)


def test_a_post_date_is_never_kept_as_the_page_address():
    from fbreviews.models import LocationPage
    for d in ("Понеделник, 12 декември 2022 г. в 20:33", "Петък, 9 октомври 2026 г. в 2:29",
              "Monday, 12 December 2022 at 20:33", "December 12, 2022 at 8:33 PM"):
        assert LocationPage(name="x", url="https://www.facebook.com/x", address=d).address is None, d
    real = "ул. „Витошка“ 12, София, България"
    assert LocationPage(name="x", url="https://www.facebook.com/x", address=real).address == real
    assert LocationPage(name="x", url="https://www.facebook.com/x", address="1 Sunday Street, London").address


def test_content_rounds_stop_at_once_when_openworks_browser_is_gone(tmp_path, monkeypatch):
    """OpenWork's browser closed mid-run: the rounds failed in a second each and the run ended as '3 rounds without
    progress'. Now it stops after the first round with a line the queue knows: it waits for the browser and resumes."""
    import asyncio as aio

    import fbreviews.agents as agents
    import fbreviews.pipeline as pl
    run_dir = tmp_path / "chain_20261126-100000"
    ws = run_dir / "workspace"
    (ws / "brand").mkdir(parents=True)
    (ws / "brand" / "chainpage.json").write_text(json.dumps(
        {"location": {"name": "Chain", "url": "https://www.facebook.com/chainpage"}, "status": "ok", "reviews": []}))
    calls, said = [], []

    async def fake_agent(*a, **k):
        calls.append(k.get("phase"))

    async def no_finalize(*a, **k):
        return None
    monkeypatch.setattr(agents, "run_agent", fake_agent)
    monkeypatch.setattr(pl, "finalize", no_finalize)
    monkeypatch.setattr(pl, "browser_alive", lambda s, wait=0: False)

    class S:
        max_rounds = 5
        openwork_cdp_url = "http://127.0.0.1:9"
    aio.run(pl._content_rounds(run_dir, "Chain", S(), None, None, ws, {}, None, said.append))
    assert calls == ["content"]
    assert any(pl.BROWSER_GONE in m for m in said)
    q = (Path(__file__).resolve().parents[1] / "scripts" / "queue.sh").read_text()
    assert pl.BROWSER_GONE in q


def test_browser_alive_needs_a_reachable_openwork_tab(monkeypatch):
    import fbreviews.pipeline as pl

    class S:
        openwork_cdp_url = "http://127.0.0.1:9"     # nothing listens there
    assert pl.browser_alive(S(), wait=0) is False

    class Hidden:
        openwork_cdp_url = None                     # not OpenWork: cannot tell, never stop the run
    assert pl.browser_alive(Hidden()) is True


def test_a_store_page_that_only_mirrors_the_brands_posts_is_not_scrolled_to_the_end(tmp_path, monkeypatch):
    """Pret A Manger UK: 245 store Pages each show ~200 posts, 90%+ of them the brand Page's own (same permalinks).
    Scrolling each to the end took ~7 min a Page (26 h for duplicates). Once 40+ are read and 90% of the last 40 are
    already saved under another Page, the store stops; its own posts read so far are kept."""
    m, _ = load_helpers(tmp_path)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    m.fb_open = lambda url: {"ok": True, "state": "ok"}
    brand = [{"permalink": f"https://www.facebook.com/chain/posts/p{i}", "comments": 0} for i in range(300)]
    m._write("posts/chain.json", {"url": "https://www.facebook.com/chain", "posts": brand})
    own = [{"permalink": f"https://www.facebook.com/store1/posts/own{i}", "comments": 0} for i in range(3)]
    calls = {"n": 0}

    def run(expr):
        if "scrollPosts" in expr:
            calls["n"] += 1
            return {"count": min(calls["n"] * 10, 300), "done": calls["n"] >= 30}
        if "collectedPosts" in expr:
            return own + brand[:max(0, calls["n"] * 10 - 3)]
        return None
    m._run = run
    r = m.fb_extract_posts("https://www.facebook.com/store1", name="Store 1")
    saved = m._read("posts/store1.json", {})
    assert calls["n"] < 30 and saved["reason"] == "mirror"
    assert {p["permalink"] for p in own} <= {p["permalink"] for p in saved["posts"]}
    assert r["status"] == "ok"

    # a Page with its own posts (nothing shared) is still read to the end
    calls["n"] = 0
    mine = [{"permalink": f"https://www.facebook.com/store2/posts/x{i}", "comments": 0} for i in range(300)]
    m._run = lambda e: ({"count": min((calls.__setitem__("n", calls["n"] + 1) or calls["n"]) * 10, 300),
                         "done": calls["n"] >= 30} if "scrollPosts" in e else
                        mine[:calls["n"] * 10] if "collectedPosts" in e else None)
    m.fb_extract_posts("https://www.facebook.com/store2", name="Store 2")
    assert calls["n"] == 30 and m._read("posts/store2.json", {})["reason"] != "mirror"


def test_a_throttled_feed_is_not_saved_and_pauses_the_run_like_the_daily_cap(tmp_path, monkeypatch):
    """From 19:43 Facebook stopped loading posts below the first one ('This is taking longer than expected'): every
    Page was saved with 1 post. A throttled feed is now not saved (the Page stays to do), the day's page cap is used
    up so nothing else is opened, and the run says 'Дневният лимит' so the queue sleeps and resumes the brand."""
    m, _ = load_helpers(tmp_path)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    m.fb_open = lambda url: {"ok": True, "state": "ok"}
    said = []
    monkeypatch.setattr(m, "_say", said.append)

    def run(expr):
        if "scrollPosts" in expr:
            return {"count": 1, "done": True, "reason": "throttled"}
        if "collectedPosts" in expr:
            return [{"permalink": "https://www.facebook.com/x/posts/1", "comments": 0}]
        return None
    m._run = run
    r = m.fb_extract_posts("https://www.facebook.com/slowpage", name="Slow")
    assert r["status"] == "cap_reached"
    assert not (tmp_path / "posts" / "slowpage.json").exists()
    assert any("Дневният лимит" in s for s in said)
    assert m._read("pace.json", {})["pages"] >= m.DAILY_PAGE_CAP


def test_the_queue_waits_on_the_daily_cap_instead_of_stopping_for_good():
    # the login/check stop stays first in the queue; the cap must just never be reported as a Facebook stop
    q = (Path(__file__).resolve().parents[1] / "scripts" / "queue.sh").read_text()
    assert q.index("Спрях заради Facebook|") < q.index('grep -qE "Дневният лимит')


def test_a_short_pause_inside_a_run_does_not_make_the_queue_run_the_brand_again():
    # Dec 2026: Costa finished, but a "… спирам рунда" line from a short break made the queue start it from scratch
    import re
    import subprocess
    q = (Path(__file__).resolve().parents[1] / "scripts" / "queue.sh").read_text()
    pat = re.search(r'grep -qE "(Дневният лимит[^"]*)" "\$log"', q).group(1)
    finished = ("   • 01:40:37 ⏸ Дневният лимит / темпо на акаунта: почивка между сесиите — пауза до 09.12 01:50; "
                "спирам рунда\n   ⏸ пауза на акаунта до 01:50 (почивка между сесиите) — изчаквам и продължавам\n"
                "Готово: {'locations': 179}\nEXIT=0\n")
    for log, paused in ((finished, False),
                        ("⏸ Дневният лимит / темпо на акаунта — спирам за днес; продължава с --resume.\n", True),
                        ("⏸ Дневният лимит / ограничение от Facebook — спирам за днес; продължава с --resume.\n", True),
                        ("⏸ Дневният лимит / темпо на акаунта: пауза до 07.12 07:00 (x) — не започвам.\n", True)):
        r = subprocess.run(["grep", "-qE", pat], input=log.encode(), check=False)
        assert (r.returncode == 0) is paused, log
    src = (Path(__file__).resolve().parents[1] / "fbreviews" / "pipeline.py").read_text()
    assert 'if after["stopped"] or sm.get("stop_reason") in ("login_required", "blocked")' in src


def test_the_extractor_knows_a_stuck_feed():
    js = (Path(__file__).resolve().parents[1] / "fbreviews" / "js" / "fb_extract.js").read_text()
    assert "stuck ? 'throttled' : 'no_more'" in js and "taking longer than expected" in js


def test_a_guessed_brand_page_facebook_does_not_show_is_left_out_of_the_report():
    from fbreviews.models import LocationPage, LocationResult, Post
    from fbreviews.pipeline import brand_page_urls, drop_dead_brand_pages
    # PAUL Bakery UK: the agent guessed facebook.com/paulbakeryuk, which shows "This content isn't available"
    dead = LocationResult(location=LocationPage(name="PAUL Bakery UK (URL not verified)",
                                                url="https://www.facebook.com/paulbakeryuk", source="brand_page"),
                          status="summary_only", is_brand=True, posts_collected=True)
    real = LocationResult(location=LocationPage(name="Shake Shack UK", url="https://www.facebook.com/shakeshackUK",
                                                followers="40K"), status="summary_only", is_brand=True)
    quiet = LocationResult(location=LocationPage(name="X", url="https://www.facebook.com/x"), status="summary_only",
                           is_brand=True, posts=[Post(text="hi")], posts_collected=True)
    assert drop_dead_brand_pages([dead, real, quiet], progress=lambda *_: None) == [real, quiet]
    # a note the agent wrote after the URL is not a link
    assert brand_page_urls(["https://www.facebook.com/paulbakeryuk (unverified — page not available)",
                            "https://www.facebook.com/shakeshackUK", "not a url"]) == {
        "https://www.facebook.com/shakeshackUK"}


def test_a_country_page_is_never_measured_against_another_countrys_page(tmp_path):
    from fbreviews.models import LocationPage, LocationResult
    from fbreviews.pipeline import drop_minor_brand_pages
    # Costa Coffee (all countries): the stores showed Costa Coffee UAE (142K, no scope); Costa Coffee Greece (3.8K)
    # is Greece's own Page, not a fan Page of the UAE one
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "brand_pages.json").write_text(json.dumps([
        {"name": "Costa Coffee Greece", "url": "https://www.facebook.com/costagreece", "scope": "Greece"},
        {"name": "Costa Coffee UAE", "url": "https://www.facebook.com/costauae", "scope": None, "found_by": "store_pages"},
    ]))
    uae = LocationResult(location=LocationPage(name="UAE", url="https://www.facebook.com/costauae", followers="142K"),
                         status="summary_only", is_brand=True)
    gr = LocationResult(location=LocationPage(name="GR", url="https://www.facebook.com/costagreece", country="Greece",
                                              followers="3,8\xa0хил."), status="summary_only", is_brand=True)
    assert drop_minor_brand_pages([gr, uae], ws, progress=lambda *_: None) == [gr, uae]


def test_the_post_analysis_cache_is_saved_while_the_model_still_works(tmp_path, monkeypatch):
    import asyncio
    from fbreviews import insights
    from fbreviews.models import LocationPage, LocationResult, Post
    cache = tmp_path / "posts_cache.json"
    seen = []

    async def slow(system, payload, llm):
        seen.append(cache.exists())  # the 2nd batch must find the 1st one already on disk
        return {"items": [{"id": x["id"], "topic": "promo"} for x in payload["items"]]}

    monkeypatch.setattr(insights, "_llm_json", slow)
    monkeypatch.setattr(insights, "CACHE_SAVE_EVERY", 0)
    r = LocationResult(location=LocationPage(name="x", url="https://www.facebook.com/x"), status="ok",
                       posts=[Post(text=f"post {i}") for i in range(3)])
    asyncio.run(insights.analyze_posts([r], llm={"model": "m"}, cache_path=cache, batch_size=1, concurrency=1))
    assert seen[0] is False and seen[-1] is True


def _helpers_with_account(ws: Path, pace_file: Path):
    aw = install_skill(ws, {"max_locations": 3, "pace_min_s": 0, "pace_max_s": 0, "account_pace_file": str(pace_file)})
    import os
    os.environ["BU_STATE_DIR"] = str(ws / ".browser-use")
    spec = importlib.util.spec_from_file_location("agent_helpers_acct", aw / "agent_helpers.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_page_loads_follow_the_account_wide_pace(tmp_path):
    import time
    from fbreviews.skill import account_pace as ap
    pace = tmp_path / "account_pace.json"
    st = ap.new_state(time.time())
    st.update(resume_at=time.time() + 600, resume_reason="почивка между сесиите")
    ap.save(pace, st)
    m = _helpers_with_account(tmp_path / "ws", pace)
    r = m.fb_open("https://www.facebook.com/x")   # no page load: the account is on a break
    assert r["state"] == "cap_reached" and "почивка" in r["reason"]
    st = ap.load(pace, time.time())
    ap.record_signal(st, "checkpoint", time.time())
    ap.save(pace, st)
    r = m.fb_open("https://www.facebook.com/x")   # on hold: the run stops like a Facebook check
    assert r["state"] == "stopped" and (tmp_path / "ws" / "STOP").exists()
    # a signal seen in a run reaches the shared file
    (tmp_path / "ws" / "STOP").unlink()
    ap.save(pace, ap.new_state(time.time()))
    m._account_signal("throttle")
    assert ap.load(pace, time.time())["signals"][-1]["kind"] == "throttle"


def test_a_short_account_pause_is_waited_out_and_a_long_one_ends_the_run(tmp_path):
    import asyncio
    from fbreviews.pipeline import account_gate, pace_pause
    from fbreviews.skill import account_pace as ap
    pace = tmp_path / "account_pace.json"
    from datetime import datetime
    now = [datetime(2026, 12, 14, 10, 0).timestamp()]          # mid-morning: tomorrow's 07:00 is far off
    clock = lambda: now[0]                                     # noqa: E731

    async def sleep(s):
        now[0] += s

    st = ap.new_state(now[0])
    st.update(resume_at=now[0] + 20 * 60, resume_reason="почивка между сесиите", last=now[0])
    ap.save(pace, st)
    lines = []
    assert asyncio.run(pace_pause(pace, lines.append, sleep=sleep, clock=clock)) == "go"
    assert "почивка" in lines[0] and now[0] >= st["resume_at"]
    st = ap.load(pace, now[0])
    ap.record_signal(st, "throttle", now[0])                     # end of the day
    ap.save(pace, st)
    assert asyncio.run(pace_pause(pace, lines.append, sleep=sleep, clock=clock)) == "long"
    st = ap.load(pace, now[0])
    ap.record_signal(st, "login", now[0])
    ap.save(pace, st)
    assert asyncio.run(pace_pause(pace, lines.append, sleep=sleep, clock=clock)) == "hold"
    assert account_gate(pace).startswith("⛔ Спрях заради Facebook")
    assert account_gate(None) is None


def test_the_queue_waits_on_the_account_pace_and_never_ends_on_a_hold():
    q = (Path(__file__).resolve().parents[1] / "scripts" / "queue.sh").read_text()
    assert "00:15" not in q and "fbreviews pace wait" in q
    assert "exit 2" not in q and "fbreviews pace auto" in q   # a Facebook stop waits for a person, it never ends
    assert q.index("wait_pace\n    wait_ready") > 0          # checked before every start
    assert q.index("Спрях заради Facebook|") < q.index('grep -qE "Дневният лимит')


def test_a_short_pause_inside_a_run_does_not_make_the_queue_run_the_brand_again():
    # Dec 2026: Costa finished, but a "… спирам рунда" line from a short break made the queue start it from scratch
    import re
    import subprocess
    q = (Path(__file__).resolve().parents[1] / "scripts" / "queue.sh").read_text()
    pat = re.search(r'grep -qE "(Дневният лимит[^"]*)" "\$log"', q).group(1)
    finished = ("   • 01:40:37 ⏸ Дневният лимит / темпо на акаунта: почивка между сесиите — пауза до 09.12 01:50; "
                "спирам рунда\n   ⏸ пауза на акаунта до 01:50 (почивка между сесиите) — изчаквам и продължавам\n"
                "Готово: {'locations': 179}\nEXIT=0\n")
    for log, paused in ((finished, False),
                        ("⏸ Дневният лимит / темпо на акаунта — спирам за днес; продължава с --resume.\n", True),
                        ("⏸ Дневният лимит / ограничение от Facebook — спирам за днес; продължава с --resume.\n", True),
                        ("⏸ Дневният лимит / темпо на акаунта: пауза до 07.12 07:00 (x) — не започвам.\n", True)):
        r = subprocess.run(["grep", "-qE", pat], input=log.encode(), check=False)
        assert (r.returncode == 0) is paused, log


def test_only_the_last_year_of_posts_is_kept_opened_and_reported(tmp_path):
    from datetime import date
    from fbreviews.models import LocationPage, LocationResult, Post, Review
    from fbreviews.pipeline import apply_window, content_todo, window_since
    assert window_since(date(2026, 12, 7)) == "2025-12-07"
    ws = tmp_path / "workspace"
    (ws / "posts").mkdir(parents=True)
    (ws / "posts" / "x.json").write_text(json.dumps({"url": "https://www.facebook.com/x", "posts": [
        {"permalink": "https://www.facebook.com/x/posts/1", "date_full": "Петък, 9 октомври 2026 г. в 2:29", "comments": 3},
        {"permalink": "https://www.facebook.com/x/posts/2", "date_full": "Friday, April 17, 2015 at 7:27 PM", "comments": 9},
    ]}))
    assert content_todo(ws)["comments_todo"] == 1             # the 2015 post is never opened
    r = LocationResult(location=LocationPage(name="x", url="https://www.facebook.com/x"), status="ok",
                       posts=[Post(date_full="9 октомври 2026 г."), Post(date_full="17 април 2015 г."), Post()],
                       reviews=[Review(date_full="14 април 2023 г."), Review(date_text="3 д."), Review()])
    assert apply_window([r], date(2026, 12, 7)) == 2
    assert [p.date_full for p in r.posts] == ["9 октомври 2026 г.", None]
    assert len(r.reviews) == 2                                 # a recent one and one without a date


def test_the_helpers_drop_posts_older_than_the_cut_off(tmp_path):
    aw = install_skill(tmp_path, {"posts_since": "2025-12-07"})
    import os
    os.environ["BU_STATE_DIR"] = str(tmp_path / ".browser-use")
    spec = importlib.util.spec_from_file_location("agent_helpers_since", aw / "agent_helpers.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m._older_than_since("Friday, April 17, 2015 at 7:27 PM")
    assert not m._older_than_since("Петък, 9 октомври 2026 г. в 2:29")
    assert not m._older_than_since("3 ч.")                    # no full date: kept


def test_the_extractor_reads_the_photos_of_posts_and_comments():
    js = (Path(__file__).resolve().parents[1] / "fbreviews" / "js" / "fb_extract.js").read_text()
    assert "function contentImages(el)" in js and "var images = contentImages(A)" in js and "video[poster]" in js and "images: contentImages(a)" in js


def test_photos_are_described_and_only_the_brand_ones_are_saved(tmp_path, monkeypatch):
    import asyncio
    from fbreviews import media
    from fbreviews.models import LocationPage, LocationResult, Post
    run = tmp_path / "run"
    (run / "workspace" / "posts").mkdir(parents=True)
    logo, food, gone = ("https://scontent.xx.fbcdn.net/v/logo.jpg?oe=1", "https://scontent.xx.fbcdn.net/v/food.jpg?oe=2",
                        "https://scontent.xx.fbcdn.net/v/gone.jpg?oe=3")
    (run / "workspace" / "posts" / "x.json").write_text(json.dumps({"posts": [
        {"permalink": "p1", "images": [logo, food], "comments_list": [{"text": "", "images": [gone]}]}]}))
    answers = {b"LOGO": '{"important": true, "kind": "logo", "description": "ново лого на чаша"}',
               b"FOOD": '{"important": true, "kind": "food", "description": "кафе и кроасан с масло днес"}'}
    fetched = {logo: b"LOGO", food: b"FOOD", gone: None}
    sent = []

    async def chat(messages):
        import base64
        data = base64.b64decode(messages[1]["content"][1]["image_url"]["url"].split(",", 1)[1])
        sent.append(data)
        return answers[b"LOGO" if b"LOGO" in data or data == b"LOGO" else b"FOOD"]

    monkeypatch.setattr(media, "_shrink", lambda d: (d, "image/jpeg"))
    st = asyncio.run(media.describe_new(run, "Costa", {"model": "m", "base_url": "x"}, fetcher=fetched.get, chat=chat))
    assert st == {"described": 2, "saved": 1, "unavailable": 1, "left": 0}
    assert (run / "media" / f"{media.image_key(logo)}.jpg").read_bytes() == b"LOGO"
    assert not (run / "media" / f"{media.image_key(food)}.jpg").exists()   # food is only described
    # nothing is sent twice; a new signature of the same photo is the same photo
    st = asyncio.run(media.describe_new(run, "Costa", {"model": "m", "base_url": "x"}, fetcher=fetched.get, chat=chat))
    assert st["described"] == 0 and len(sent) == 2
    assert media.image_key(logo) == media.image_key(logo.replace("oe=1", "oe=9"))
    r = LocationResult(location=LocationPage(name="x", url="https://www.facebook.com/x"), status="ok",
                       posts=[Post(images=[logo, food])])
    media.attach([r], run)
    assert r.posts[0].images[0]["file"].startswith("media/") and r.posts[0].images[0]["kind"] == "logo"
    assert r.posts[0].images[1]["description"] == "кафе и кроасан с масло" and "file" not in r.posts[0].images[1]


def test_the_country_page_found_from_store_posts_replaces_a_worldwide_brand_page(tmp_path):
    # Kaufland България: the search gave facebook.com/kaufland (worldwide, German); the stores show kaufland.bulgaria
    from fbreviews.pipeline import _content_pages, adopt_mirror_parents
    ws = tmp_path / "ws"
    (ws / "posts").mkdir(parents=True)
    (ws / "brand").mkdir()
    (ws / "brand_pages.json").write_text(json.dumps([{"name": "Kaufland", "url": "https://www.facebook.com/kaufland",
                                                      "scope": "global"}]))
    (ws / "brand" / "kaufland.json").write_text(json.dumps({"status": "summary_only", "location": {
        "name": "Kaufland", "url": "https://www.facebook.com/kaufland"}}))
    locs = [{"name": f"Kaufland {c}", "url": f"https://www.facebook.com/Kaufland{c}"} for c in ("Yambol", "Varna")]
    (ws / "locations.json").write_text(json.dumps(locs))
    for c in ("Yambol", "Varna"):
        (ws / "posts" / f"kaufland{c.lower()}.json").write_text(json.dumps({"url": f"https://www.facebook.com/Kaufland{c}", "posts": [
            {"permalink": f"https://www.facebook.com/kaufland.bulgaria/posts/pfbid0{c}{i}"} for i in range(5)]}))
    assert adopt_mirror_parents(ws, "Bulgaria", progress=lambda *_: None) == ["https://www.facebook.com/kaufland.bulgaria"]
    assert [b["url"] for b in json.loads((ws / "brand_pages.json").read_text())] == ["https://www.facebook.com/kaufland.bulgaria"]
    assert list(_content_pages(ws)) == ["kaufland-bulgaria"]


def test_new_timeline_layout_reads_each_post_s_date_by_resting_the_mouse_on_it(tmp_path, monkeypatch):
    # Dec 2026: posts without role=article; the date / link show only on hover (tooltip + filled-in link)
    m, _ = load_helpers(tmp_path)
    targets = [{"id": "a", "x": 100, "y": 200}, {"id": "b", "x": 100, "y": 600}]
    seen, moves, tip = [], [], {"open": True}

    def run(expr):
        seen.append(expr)
        if expr == '__fbx.stampTarget("post")':
            return targets.pop(0) if targets else None
        if expr == "__fbx.stampTip()":
            was, tip["open"] = tip["open"], False   # the last tooltip closes after one check
            return "Monday, December 7, 2026 at 9:00 AM" if was else ""
        if expr.startswith("__fbx.readStamp("):
            return {"ok": True}
        return None

    class H:
        @staticmethod
        def cdp(method, **kw):
            moves.append((method, kw["x"], kw["y"]))
            tip["open"] = kw["x"] != 2.0   # resting on a stamp opens its tooltip; moving away closes it

    m._run = run
    monkeypatch.setitem(sys.modules, "browser_harness.helpers", H)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    assert m._stamp_posts() == 2
    assert [mv[1:] for mv in moves] == [(100.0, 200.0), (2.0, 2.0), (100.0, 600.0), (2.0, 2.0)]
    i_tip, i_move = seen.index("__fbx.stampTip()"), seen.index('__fbx.readStamp("a", false)')
    assert i_tip < i_move   # waited for the old tooltip to close before reading the first stamp


def test_a_post_scroll_that_lost_the_browser_gets_one_more_try(tmp_path):
    from fbreviews.pipeline import content_todo, posts_done
    (tmp_path / "posts").mkdir()
    (tmp_path / "posts" / "brand.json").write_text(json.dumps({"reason": "errors", "posts": [{"text": "a"}]}))
    (tmp_path / "posts" / "shop.json").write_text(json.dumps({"reason": "no_more", "posts": []}))
    (tmp_path / "posts" / "again.json").write_text(json.dumps({"reason": "errors", "tries": 24, "posts": []}))
    (tmp_path / "posts" / "big.json").write_text(json.dumps({"reason": "segment", "tries": 3, "posts": []}))
    (tmp_path / "posts" / "stuck.json").write_text(json.dumps({"reason": "no_progress", "tries": 3, "posts": []}))
    assert posts_done(tmp_path) == {"shop", "again", "stuck"}   # read on in parts, at most 24


def test_a_second_post_pass_knows_the_first_ones_posts_and_keeps_them(tmp_path):
    m, _ = load_helpers(tmp_path)
    page = "https://www.facebook.com/chainpage"
    m._write("brand/chainpage.json", {"location": {"name": "Chain", "url": page}, "status": "ok", "reviews": []})
    old = [{"permalink": page + "/posts/pfbidOLD", "date_full": "Monday, September 14, 2026 at 10:00 AM",
            "text": "Есенна промоция за цялото семейство", "comments": 3, "comments_list": [{"author": "A", "text": "x"}]},
           {"permalink": page + "/posts/pfbidNEW", "date_full": "Tuesday, December 8, 2026 at 6:58 PM",
            "text": "Коледна реклама с баба и сарми", "comments": 1}]
    m._write("posts/chainpage.json", {"url": page, "posts": old, "reason": "errors"})
    assert [p["url"] for p in m.fb_progress()["posts_todo"]] == [page]
    m.fb_open = lambda url: {"ok": True, "state": "ok"}
    known = []
    fresh = [{"permalink": page + "/posts/pfbidNEW", "date_full": "Tuesday, December 8, 2026 at 6:58 PM",
              "text": "Коледна реклама с баба и сарми", "comments": 4},
             {"permalink": page + "/posts/pfbidOLDER", "date_full": "Friday, May 1, 2026 at 9:00 AM", "text": "Пролет"}]

    def run(expr):
        if "setKnown" in expr:
            known.append(expr)
            return 2
        if "stampTarget" in expr:
            return None
        if "scrollPosts" in expr:
            return {"count": 2, "done": True, "reason": "no_more"}
        if "collectedPosts" in expr:
            return fresh
        return None
    m._run = run
    m.fb_extract_posts(page, name="Chain")
    assert known and "Есенна промоция" in known[0]
    d = m._read("posts/chainpage.json", {})
    assert [p["permalink"].rsplit("/", 1)[1] for p in d["posts"]] == ["pfbidNEW", "pfbidOLD", "pfbidOLDER"]
    assert d["posts"][0]["comments"] == 4 and d["tries"] == 2 and d["reason"] == "no_more"
    assert d["posts"][1]["comments_list"] == [{"author": "A", "text": "x"}]
    assert m.fb_progress()["posts_todo"] == []


def test_a_big_brand_page_is_read_in_parts_jumping_to_the_month_reached(tmp_path):
    m, _ = load_helpers(tmp_path)
    page = "https://www.facebook.com/chainpage"
    m._write("brand/chainpage.json", {"location": {"name": "Chain", "url": page}, "status": "ok", "reviews": []})
    opened, calls = [], []
    m.fb_open = lambda url: (opened.append(url), {"ok": True, "state": "ok"})[1]
    first = [{"permalink": f"{page}/posts/pfbid{i}", "date_full": f"Monday, December {i % 28 + 1}, 2026 at 9:00 AM",
              "text": f"пост номер {i} " * 3} for i in range(m.SEGMENT_POSTS)]
    first[-1]["date_full"] = "Monday, September 14, 2026 at 9:00 AM"
    older = [{"permalink": f"{page}/posts/pfbidOLD", "date_full": "Friday, May 1, 2026 at 9:00 AM", "text": "пролет " * 5}]
    feed = {"posts": first, "end": False}

    def run(expr):
        calls.append(expr)
        if "stampTarget" in expr:
            return None
        if "goToMonth" in expr:          # the next part: the feed now starts at the month reached
            feed.update(posts=older, end=True)
            return {"ok": True}
        if "scrollPosts" in expr:
            return {"count": len(feed["posts"]), "done": feed["end"], "reason": "no_more" if feed["end"] else None}
        if "collectedPosts" in expr:
            return feed["posts"]
        return None
    m._run = run
    m.fb_extract_posts(page, name="Chain")                                  # one call reads both parts
    assert opened == [page, page] and any("goToMonth(2026, 9)" in c for c in calls)
    d = m._read("posts/chainpage.json", {})
    assert d["reason"] == "no_more" and len(d["posts"]) == m.SEGMENT_POSTS + 1 and d["tries"] == 2
    assert m.fb_progress()["posts_todo"] == []


def test_a_big_brand_that_still_makes_progress_is_never_marked_done_after_three_runs():
    # Dec 2026: Kaufland had comments under 375 posts left after 2 runs; a 3rd run would have ended it as "done"
    import re
    import subprocess
    q = (Path(__file__).resolve().parents[1] / "scripts" / "queue.sh").read_text()
    pat = re.search(r'^PROGRESS="([^"]+)"', q, re.M).group(1)
    assert q.index('grep -qE "$PROGRESS"') < q.index('[ $tries -lt 3 ]')
    for log, moved in (("   • 16:12:09 Коментари: пост 70/445 на Kaufland Bulgaria (7 коментара)\n", True),
                       ("   • 21:16:11 ✓ Постове на Kaufland Bulgaria: 1509 (991 с коментари)\n", True),
                       ("Съдържание, рунд 9: постове за 0 страници, коментари под 375 поста…\n"
                        "ERROR    [browser_use.agent.service] ModelConnectionError: Connection error.\n"
                        "   3 рунда без напредък в съдържанието — спирам и правя отчет.\n", False)):
        r = subprocess.run(["grep", "-qE", pat], input=log.encode(), check=False)
        assert (r.returncode == 0) is moved, log


def test_a_sweep_that_times_out_keeps_the_reviews_already_loaded(tmp_path):
    # Dec 2026, McDonald's: "Runtime.evaluate timed out" in __fbx.sweep lost 370 loaded reviews; the Page was read again
    m, _ = load_helpers(tmp_path)
    m._stamp_posts = lambda **k: None
    calls = []

    def run(expr):
        calls.append(expr.split("(")[0])
        if expr.startswith("__fbx.scroll"):
            return {"count": 370, "done": True, "reason": "reached_total"}
        if expr.startswith("__fbx.needsSweep"):
            return {"reviews": 370, "need": 260}
        if expr.startswith("__fbx.sweep"):
            raise RuntimeError("Runtime.evaluate timed out; expression: __fbx.sweep({...})")
        if expr.startswith("__fbx.extract"):
            return {"reviews": [{"reviewer": f"r{i}"} for i in range(370)], "diagnostics": {}}
        return {}
    m._run = run
    reviews, diag = m._collect_live({"maxReviews": 100000})
    assert len(reviews) == 370 and diag["sweep"] == {"stopped": "page_timeout"}
    assert calls.count("__fbx.sweep") == 1

    def broken(expr):   # a real script error is still raised, not hidden
        if expr.startswith("__fbx.sweep"):
            raise RuntimeError("TypeError: x is not a function")
        return run(expr)
    m._run = broken
    with pytest.raises(RuntimeError):
        m._collect_live({"maxReviews": 100000})


def test_a_brand_page_with_a_handful_of_followers_is_not_the_chains_page(tmp_path):
    from fbreviews.models import LocationPage, LocationResult
    from fbreviews.pipeline import _followers, drop_tiny_brand_pages
    # Leon UK: "Leon UK", a Grocery Store Page with 1 follower (a private person's), was taken for LEON's own Page
    tiny = LocationResult(location=LocationPage(name="Leon UK", url="https://www.facebook.com/profile.php?id=615",
                                                followers="1"), status="summary_only", is_brand=True)
    real = LocationResult(location=LocationPage(name="McDonald's", url="https://www.facebook.com/McDonalds",
                                                followers="36,837"), status="summary_only", is_brand=True)
    unknown = LocationResult(location=LocationPage(name="X", url="https://www.facebook.com/x"), status="summary_only",
                             is_brand=True)
    assert drop_tiny_brand_pages([tiny, real, unknown], progress=lambda *_: None) == [real, unknown]
    assert [_followers(x) for x in ("1", "36,837", "1.2K", "456 хил.", "12 345")] == [1, 36837, 1200, 456000, 12345]
    # the agent's side: such a Page is not extracted at all (no review scroll, no posts)
    m, _ = load_helpers(tmp_path)
    m._write("brand_pages.json", [{"name": "Leon UK", "url": "https://www.facebook.com/profile.php?id=615"}])
    m.fb_page_summary = lambda page, **k: {"state": "ok", "name": "Leon UK", "followers": "1"}
    m._extract_reviews = lambda *a, **k: (_ for _ in ()).throw(AssertionError("reviews of a tiny Page were read"))
    r = m.fb_extract_brand("https://www.facebook.com/profile.php?id=615")
    assert r["status"] == "not_brand" and m.fb_brand_pages() == []


def test_a_location_saved_without_a_name_is_not_dropped_from_the_report(tmp_path):
    """Kaufland Polska: after a context compaction the agent called fb_extract_reviews(url) with no name; 38 store
    results with real reviews were saved with name None and the report skipped every one of them."""
    url = "https://www.facebook.com/profile.php?id=100089365435520"
    listed = {"name": "Kaufland Kamienna Góra", "address": "Papieża Jana Pawła II 10B, Kamienna Góra, Poland",
              "url": url}
    # the report side: files already saved that way are read with the name from locations.json
    run_dir = tmp_path / "kaufland-polska_20261214-020544"
    ws = run_dir / "workspace"
    (ws / "results").mkdir(parents=True)
    (ws / "locations.json").write_text(json.dumps([listed]))
    (ws / "results" / "100089365435520.json").write_text(json.dumps(
        {"location": {"url": url, "name": None, "followers": "61"}, "status": "ok",
         "reviews": [{"reviewer": "Ania", "recommends": True, "text": "Super", "date_full": "Monday, December 7, 2026"}]}))
    r = load_results(run_dir)
    assert [(x.location.name, x.location.address, x.location.followers, len(x.reviews)) for x in r] == [
        ("Kaufland Kamienna Góra", listed["address"], "61", 1)]
    # the agent side: such a result is saved with the listed name in the first place
    m, _ = load_helpers(tmp_path / "agent")
    m._write("locations.json", [listed])
    out = m.fb_save_result({"url": url, "name": None}, {"status": "no_reviews", "reviews": []})
    saved = m._read(out["saved"], {})["location"]
    assert saved["name"] == "Kaufland Kamienna Góra" and saved["address"] == listed["address"]


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_an_english_no_reviews_page_is_no_reviews_and_an_unread_ad_library_is_unknown(tmp_path):
    """Dishoom / Kaufland Polska: "No reviews · Be the first to leave one." was 'unknown', not saved, opened again and
    again. And an Ad Library page the parser cannot read is not "0 active ads" (1,188 of 1,188 checks said 0)."""
    m, _ = load_helpers(tmp_path)
    stub = """
var el = {innerText: '', textContent: '', getAttribute: function () { return null; }};
global.window = global; global.innerHeight = 800; global.scrollBy = function () {}; global.scrollTo = function () {};
global.location = {href: 'https://www.facebook.com/x/reviews', pathname: '/x/reviews', search: ''};
global.document = {title: 't', visibilityState: 'visible', body: el,
  querySelectorAll: function () { return []; }, querySelector: function () { return null; }};
function page(t) { el.innerText = t; el.textContent = t; }
var out = {};
page('Dishoom Oxford\\nReviews\\nNo reviews\\nBe the first to leave one.'); out.empty = __fbx.tabState(0);
page('Kaufland\\n86% recommend (15 Reviews)\\nBe the first to leave one.'); out.with_pct = __fbx.tabState(0);
page('Ad Library\\nLoading'); out.ads = __fbx.adsLibrary().total;
page('No ads match your search'); out.no_ads = __fbx.adsLibrary().total;
console.log(JSON.stringify(out));
"""
    f = tmp_path / "run.js"
    f.write_text(stub.split("var out")[0] + m._bundle("") + "var out" + stub.split("var out")[1])
    res = subprocess.run(["node", str(f)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out == {"empty": "no_reviews", "with_pct": "unknown", "ads": None, "no_ads": 0}


def test_fewer_wasted_pages_ads_cache_preflight_and_comment_order(tmp_path, monkeypatch):
    """Store Pages get no Ad Library check; a Page read minutes ago is not opened again; preflight stops after three
    empty checks; the comments of the busiest posts are read first, 1–2-comment posts last."""
    m, _ = load_helpers(tmp_path)
    opened = []
    m.fb_open = lambda url, **k: opened.append(url) or {"ok": True, "state": "ok"}
    m._page_details = lambda *a, **k: (_ for _ in ()).throw(AssertionError("Ad Library opened for a store"))
    page = "https://www.facebook.com/kauflandkamienna"
    rv = [{"reviewer": "Ania", "recommends": True, "text": "Super", "date_full": "Monday, December 7, 2026"}]
    m._write(f"cache/{m.fb_slug(page)}.json", {"at": m.time.time(), "reviews": rv,
                                               "diag": {"scroll_reason": "no_more", "page_id": "42", "review_total": 1}})
    r = m.fb_extract_reviews(page, name="Kaufland Kamienna Góra")
    assert len(r["reviews"]) == 1 and opened == []   # read from the 3-hour cache, the Page is not loaded
    # preflight: three checks with no review on any sample page, then no more page loads
    m._write("locations.json", [{"name": "A", "url": "https://www.facebook.com/a"}])
    m._collect = lambda opts, reset=False: ([], {"tab_state": "no_reviews"})
    for _ in range(3):
        assert m.fb_preflight()["healthy"] is None
    n = len(opened)
    rep = m.fb_preflight()
    assert rep["skipped"] and len(opened) == n
    # comments: most comments first; a 1-comment post with few reactions waits at the end
    m._write("posts/p.json", {"url": page, "name": "Kaufland", "posts": [
        {"permalink": page + "/posts/pfbidWeak", "comments": 1, "reactions": 5},
        {"permalink": page + "/posts/pfbidBig", "comments": 292, "reactions": 40},
        {"permalink": page + "/posts/pfbidLiked", "comments": 1, "reactions": 900},
        {"permalink": page + "/posts/pfbidMid", "comments": 31, "reactions": 3}]})
    m._run = lambda expr: {"comments": []} if "postComments" in expr else {}
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    del opened[:]
    assert m.fb_extract_comments()["done"]
    assert [u.rsplit("/", 1)[-1] for u in opened] == ["pfbidBig", "pfbidMid", "pfbidLiked", "pfbidWeak"]


def test_facebook_buttons_and_follower_counts_are_not_an_address():
    """'Kaufland Česko': search snippets gave '9 followers\\nFollow' and the brand Page 'Messenger,' as the address."""
    from fbreviews.models import LocationPage
    addr = lambda a: LocationPage(name="x", url="https://www.facebook.com/x", address=a).address
    assert addr("9 followers\nFollow") is None
    assert addr("Messenger,") is None
    assert addr("ul. Kwiatowa 3\n1.2K followers") == "ul. Kwiatowa 3"
    assert addr("Hlavní 5, Praha") == "Hlavní 5, Praha"


def test_a_brand_collected_country_by_country_gets_one_combined_report(tmp_path):
    """'Kaufland България', 'Kaufland Polska'… are one brand: output/combined/kaufland/ joins the finished countries,
    leaves out a country still running and other brands, and its brand Page without a country takes its run's."""
    import json as _j
    from openpyxl import load_workbook
    from fbreviews.combine import combine, member, refresh_for

    def run(country_dir, name, brand, country, page, stores, final=True, page_country=None):
        d = tmp_path / country_dir / f"{name}_20261214-000000"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(_j.dumps({"brand": brand, "country": country, "final": final}))
        loc = lambda n, c: {"location": {"name": n, "url": f"https://www.facebook.com/{n}", "country": c},
                            "status": "ok", "reviews": [{"text": "ok", "author": "A", "recommends": True,
                                                         "date": "2026-12-01"}]}
        (d / "report.json").write_text(_j.dumps({
            "brand": brand, "brand_pages": [f"https://www.facebook.com/{page}"],
            "brand_sections": [loc(page, page_country)], "locations": [loc(s, country) for s in stores],
            "summary": {"locations": len(stores), "reviews": len(stores)}, "insights": {"signals": [{"page": brand, "level": "high", "text": "x"}],
                         "business": {"headline": brand}}}))

    run("poland", "kaufland-polska", "Kaufland Polska", "Poland", "kaufland.polska", ["pl1", "pl2"])
    run("germany", "kaufland-deutschland", "Kaufland Deutschland", "Germany", "kaufland", ["de1"])
    run("slovakia", "kaufland-slovensko", "Kaufland Slovensko", "Slovakia", "kaufland.sk", ["sk1"], final=False)
    run("bulgaria", "lidl-balgariya", "Lidl България", "Bulgaria", "lidl", ["bg1"])
    assert member("Kaufland Polska", "Kaufland") and not member("Kaufland", "Kaufland") and \
        not member("Kauflandia", "Kaufland")
    d = combine(tmp_path, "Kaufland")
    r = _j.loads((d / "report.json").read_text())
    assert d == tmp_path / "combined" / "kaufland" and r["brand"] == "Kaufland"
    assert sorted(l["location"]["name"] for l in r["locations"]) == ["de1", "pl1", "pl2"]
    assert {b["location"]["name"]: b["location"]["country"] for b in r["brand_sections"]} == \
        {"kaufland": "Germany", "kaufland.polska": "Poland"}
    assert [c["brand"] for c in r["summary"]["countries"]] == ["Kaufland Deutschland", "Kaufland Polska"]
    assert len(r["insights"]["signals"]) == 2 and "business" not in r["insights"] and (d / "report.html").exists()
    assert load_workbook(d / "report.xlsx").sheetnames[0] == "Държави"
    # Slovensko finishes: the combined report takes it in; a Lidl run touches nothing
    m = tmp_path / "slovakia" / "kaufland-slovensko_20261214-000000" / "meta.json"
    m.write_text(_j.dumps({"brand": "Kaufland Slovensko", "country": "Slovakia", "final": True}))
    assert refresh_for(tmp_path, "Lidl България") == []
    assert refresh_for(tmp_path, "Kaufland Slovensko") == [d]
    assert len(_j.loads((d / "report.json").read_text())["summary"]["countries"]) == 3


def test_the_dashboard_knows_which_country_runs_are_one_brand(tmp_path):
    """The dashboard shows 'Kaufland Polska', 'Kaufland Česko'… as one brand 'Kaufland' (merged in the page): every
    dataset carries its family and country; a name with no country word has none."""
    import json as _j
    from fbreviews.fburl import brand_family
    from fbreviews.html_report import collect_runs, write_index

    assert brand_family("Kaufland Polska") == ("Kaufland", "Poland")
    assert brand_family("Domino's Pizza България") == ("Domino's Pizza", "Bulgaria")
    assert brand_family("Costa Coffee") is None and brand_family("Polska") is None
    for folder, name, brand in (("poland", "kaufland-polska", "Kaufland Polska"),
                                ("international", "costa-coffee", "Costa Coffee")):
        d = tmp_path / folder / f"{name}_20261214-000000"
        d.mkdir(parents=True)
        (d / "report.json").write_text(_j.dumps({"brand": brand, "locations": [
            {"location": {"name": "x", "url": "https://www.facebook.com/x"}, "reviews": [{"text": "ok"}]}]}))
    fam = {s["data"]["brand"]: (s["family"], s["country"]) for s in collect_runs(tmp_path)}
    assert fam == {"Kaufland Polska": ("Kaufland", "Poland"), "Costa Coffee": (None, None)}
    assert "function families(" in write_index(tmp_path).read_text()


def test_saving_a_page_again_from_its_own_file_keeps_the_facebook_total(tmp_path):
    """Kaufland Slovensko: the agent re-saved all 56 results from the saved files (no 'diagnostics'); every Facebook
    review total was lost (the report said 0 of Facebook's) and every note was written twice."""
    m, _ = load_helpers(tmp_path)
    loc = {"url": "https://www.facebook.com/profile.php?id=100089948257915", "name": "Kaufland Malacky"}
    out = m.fb_save_result(loc, {"status": "partial", "reviews": [{"text": "ok"}], "notes": "only 12 of 15",
                                 "diagnostics": {"review_total": 15, "recommend_pct": 40}})
    saved = m._read(out["saved"], {})
    m.fb_save_result(saved["location"], saved)   # the agent's re-save
    again = m._read(out["saved"], {})
    assert (again["review_total"], again["recommend_pct"], again["notes"]) == (15, 40, "only 12 of 15")
