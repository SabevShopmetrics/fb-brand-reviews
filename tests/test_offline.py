import asyncio
import json
from pathlib import Path

from openpyxl import load_workbook

from fbreviews.cdp_bridge import TargetPolicy
from fbreviews.classify import classify_replies, normalize, template_clusters
from fbreviews.export import summarize, write_excel, write_json
from fbreviews.fburl import normalize_page_url, page_slug, reviews_url
from fbreviews.models import BrandReport, LocationPage, LocationResult, Reply, Review
from fbreviews.pipeline import to_reviews


def test_urls():
    assert normalize_page_url("https://m.facebook.com/ZaraSofia/reviews?ref=page") == "https://www.facebook.com/ZaraSofia"
    assert normalize_page_url("facebook.com/profile.php?id=123&sk=about") == "https://www.facebook.com/profile.php?id=123"
    assert normalize_page_url("https://www.facebook.com/search/pages?q=zara") is None
    assert normalize_page_url("https://example.com/zara") is None
    assert reviews_url("https://www.facebook.com/ZaraSofia/") == "https://www.facebook.com/ZaraSofia/reviews"
    assert reviews_url("https://www.facebook.com/profile.php?id=123") == "https://www.facebook.com/profile.php?id=123&sk=reviews"
    assert page_slug("https://www.facebook.com/profile.php?id=123") == "123"


def test_bridge_policy():
    infos = [
        {"targetId": "ui", "type": "page", "url": "file:///Applications/OpenWork.app/x/index.html", "browserContextId": "D"},
        {"targetId": "t1", "type": "page", "url": "https://example.org", "browserContextId": "B"},
        {"targetId": "fb", "type": "page", "url": "https://www.facebook.com/", "browserContextId": "B"},
    ]
    p = TargetPolicy(default_context="D")
    assert [t["targetId"] for t in p.filter_infos(infos)] == ["t1", "fb"]
    assert p.pick_lease(infos, None)["targetId"] == "fb"
    assert p.pick_lease(infos, "example")["targetId"] == "t1"
    p.lease_target, p.protected = "fb", {"t1", "fb"}
    assert not p.may_close("fb") and not p.may_close("t1") and not p.may_close("ui")
    assert p.may_close("new-tab")


def test_template_clusters():
    texts = [normalize(t, [n]) for t, n in [
        ("Thank you Maria for your kind review! We hope to see you again soon at ZARA.", "Maria"),
        ("Thank you Ivan for your kind review! We hope to see you again soon at ZARA.", "Ivan"),
        ("Thank you Petya for your kind review!! We hope to see you again soon at ZARA", "Petya"),
        ("мерси, ще проверим с колегите на касата утре", None),
    ]]
    c = template_clusters(texts)
    assert c[0] == c[1] == c[2] and c[3] != c[0]


def _report() -> BrandReport:
    loc_a = LocationPage(name="Zara Mall Sofia", url="https://www.facebook.com/zaramallsofia", city="София")
    loc_b = LocationPage(name="Zara Plovdiv", url="https://www.facebook.com/zaraplovdiv", city="Пловдив")
    tmpl = "Thank you {n} for your kind review! We truly appreciate your feedback and hope to see you again soon."
    revs_a = [Review(reviewer=n, recommends=True, text="Great store", replies=[Reply(author="Zara Mall Sofia", text=tmpl.format(n=n))])
              for n in ("Maria", "Ivan")]
    revs_a.append(Review(reviewer="Georgi", recommends=False, text="Опашката на касата беше 30 минути, само една каса работеше.",
                         replies=[Reply(author="Zara Mall Sofia", text="Георги, прав сте за касите в събота, говорих с управителя :)"),
                                  Reply(author="Some User", text="и при мен така")]))
    revs_b = [Review(reviewer="Petya", recommends=True, text="", replies=[Reply(author="ZARA Plovdiv", text=tmpl.format(n="Petya"))])]
    return BrandReport(brand="Zara", locations=[
        LocationResult(location=loc_a, status="ok", reviews=revs_a),
        LocationResult(location=loc_b, status="ok", reviews=revs_b),
    ])


def test_classify_and_export(tmp_path: Path):
    report = _report()
    method = asyncio.run(classify_replies(report.locations, "Zara", llm=None))
    assert "template" in method
    a, b = report.locations
    for rv in a.reviews[:2] + b.reviews:
        rp = rv.replies[0]
        assert rp.is_page_reply and rp.reply_type == "generated" and rp.generated_kind == "template"
    human = a.reviews[2].replies[0]
    assert human.is_page_reply and human.reply_type == "manual"
    other = a.reviews[2].replies[1]
    assert not other.is_page_reply and other.reply_type == "not_page_reply"

    report.summary = summarize(report)
    assert report.summary["page_replies"] == 4 and report.summary["generated"] == 3
    write_json(report, tmp_path / "r.json")
    data = json.loads((tmp_path / "r.json").read_text())
    assert [l["location"]["name"] for l in data["locations"]] == ["Zara Mall Sofia", "Zara Plovdiv"]
    assert data["locations"][0]["stats"]["reviews"] == 3
    write_excel(report, tmp_path / "r.xlsx")
    wb = load_workbook(tmp_path / "r.xlsx")
    assert wb.sheetnames == ["Обобщение", "Локации", "Ревюта", "Отговори"]
    assert wb["Отговори"].max_row == 1 + 5


def test_to_reviews_tolerates_agent_output():
    raw = [{"reviewer": "A", "recommends": "yes", "rating": "4", "text": "ok",
            "replies": [{"author": "P", "text": None, "depth": None}, "junk"]}]
    r = to_reviews(raw)[0]
    assert r.recommends is None and r.rating == 4 and r.replies[0].text == "" and r.replies[0].depth == 1


def test_html_report(tmp_path):
    from fbreviews.html_report import write_html
    report = _report()
    asyncio.run(classify_replies(report.locations, "Zara", llm=None))
    report.summary = summarize(report)
    write_json(report, tmp_path / "r.json")
    write_html(json.loads((tmp_path / "r.json").read_text()), tmp_path / "r.html")
    html = (tmp_path / "r.html").read_text()
    assert "Zara Mall Sofia" in html and "<script id=\"data\" type=\"application/json\">" in html
    assert "</script>" not in html.split('type="application/json">', 1)[1].split("</script>", 1)[0]


def test_dashboard_index(tmp_path):
    from fbreviews.html_report import collect_runs, write_index
    report = _report()
    asyncio.run(classify_replies(report.locations, "Zara", llm=None))
    report.summary = summarize(report)
    old, new, empty = (tmp_path / n for n in ("zara_20261101-100000", "zara_20261102-100000", "lidl_20261103-100000"))
    for d in (old, new, empty):
        d.mkdir()
    write_json(report, old / "report.json")
    write_json(report, new / "report.json")
    write_json(BrandReport(brand="Lidl"), empty / "report.json")  # no data: no tab
    sets = collect_runs(tmp_path)
    assert [s["key"] for s in sets] == ["zara"] and sets[0]["run"] == new.name and len(sets[0]["runs"]) == 2
    html = write_index(tmp_path).read_text()
    assert '"mode": "index"' in html and "Zara Mall Sofia" in html


def test_dedupe_pages_same_url():
    from fbreviews.pipeline import dedupe_pages
    url = "https://www.facebook.com/chain"
    rv = [Review(reviewer="A", text="x")]
    brand = [LocationResult(location=LocationPage(name="Chain", url=url), status="ok", reviews=rv, review_total=50)]
    locs = [LocationResult(location=LocationPage(name=n, url=url), status="ok", reviews=rv, review_total=50)
            for n in ("Chain", "Chain Sofia", "Chain Varna")]
    locs.append(LocationResult(location=LocationPage(name="Own", url="https://www.facebook.com/own"), status="ok", reviews=rv))
    out = dedupe_pages(brand, locs)
    assert [l.location.name for l in out] == ["Chain Sofia", "Chain Varna", "Own"]
    assert [l.status for l in out] == ["no_own_page", "no_own_page", "ok"]
    assert out[0].reviews == [] and out[0].review_total is None and out[2].reviews == rv


def test_insights_without_model(tmp_path):
    from fbreviews.insights import analyze_reviews, build_insights
    revs = [Review(reviewer="A", recommends=False, text="Чакахме 50 минути, сервитьорът беше груб.", date_full="1 ноември 2026 г.",
                   replies=[Reply(author="Zara Mall Sofia", text="Съжаляваме!", is_page_reply=True, date_text="3 д.")]),
            Review(reviewer="B", recommends=True, text="Много вкусна храна, страхотна атмосфера!", date_full="2 ноември 2026 г."),
            Review(reviewer="C", recommends=False, text="Студена храна и бавно обслужване.", date_full="3 ноември 2026 г.")]
    loc = LocationResult(location=LocationPage(name="Zara Mall Sofia", url="https://www.facebook.com/z"), status="ok",
                         reviews=revs, scraped_at="2026-11-10T10:00:00+00:00")
    method = asyncio.run(analyze_reviews([loc], llm=None, cache_path=tmp_path / "c.json"))
    assert "no model" in method and (tmp_path / "c.json").exists()
    assert [r.sentiment for r in revs] == ["negative", "positive", "negative"]
    assert {"wait", "staff"} <= {a["topic"] for a in revs[0].aspects}
    ins = build_insights([], [loc], method)
    p = ins["pages"][0]
    assert p["negative"] == 2 and p["negative_reply_rate"] == 50 and p["negative_unanswered"] == 1
    assert p["reply_delay_days"] is not None and "food" in p["topics_positive"]


def test_excel_with_structured_actions(tmp_path):
    report = _report()
    asyncio.run(classify_replies(report.locations, "Zara", llm=None))
    report.summary = summarize(report)
    page = {"name": "Zara Mall Sofia", "is_brand": False, "reviews": 3, "positive": 2, "neutral": 0, "negative": 1, "top_positive": [],
            "top_negative": [], "reply_rate": 50, "negative_reply_rate": 0, "negative_unanswered": 1, "template_share": 0, "reply_delay_days": None}
    report.insights = {"pages": [page], "business": {"headline": "h", "findings": [{"title": "t", "text": "x", "tone": "bad"}],
                                                 "actions": [{"text": "Отговорете", "priority": "high", "because": "t"}, "низ"]}}
    write_excel(report, tmp_path / "r.xlsx")
    rows = [[c.value for c in r] for r in load_workbook(tmp_path / "r.xlsx")["Изводи"].iter_rows(min_row=2)]
    assert ["Следваща стъпка (спешно)", "Отговорете", "t"] in rows and ["Следваща стъпка", "низ", None] in rows


def test_a_model_server_that_never_answers_does_not_hang_the_report():
    """The report's model calls (reply judge, insights) must give up when the server goes silent."""
    import asyncio
    import socket
    import threading
    import time

    from fbreviews import classify, insights

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    held = []
    threading.Thread(target=lambda: [held.append(srv.accept()) for _ in range(16)], daemon=True).start()
    url = f"http://127.0.0.1:{srv.getsockname()[1]}/v1"
    old = classify.LLM_TIMEOUT
    classify.LLM_TIMEOUT = 1
    try:
        t = time.monotonic()
        assert asyncio.run(classify.llm_judge([{"id": 1}], base_url=url, api_key="", model="m")) == {}
        assert asyncio.run(insights._llm_json("s", {}, {"base_url": url, "model": "m"})) == {}
        assert time.monotonic() - t < 60
    finally:
        classify.LLM_TIMEOUT = old
        srv.close()


def test_dashboard_menu_reaches_every_brand_when_there_are_many():
    """28 brands overflowed one tab strip. Now: 'Всички брандове' (the page to choose a brand, with search and
    sorting) and a dropdown with a search box listing every brand A–Z; search matches Latin and Cyrillic."""
    from pathlib import Path
    t = (Path(__file__).resolve().parents[1] / "fbreviews" / "report_template.html").read_text(encoding="utf-8")
    for needle in ('id="allTab"', 'id="ddBtn"', 'id="ddQ"', 'id="ddList"', 'id="ovQ"', 'id="ovSort"', "const fold"):
        assert needle in t, needle
    assert 'id="tabs"' not in t and ".ddi.act" not in t   # .act is the numbered action list's class


def test_every_dashboard_card_and_number_explains_itself_on_hover():
    """Each chart/list card has an explanation (HELP_CARD), each tile label too (HELP_TILE) — so anyone reading the
    report can hover a card or a number and see what it shows."""
    import re
    from pathlib import Path
    t = (Path(__file__).resolve().parents[1] / "fbreviews" / "report_template.html").read_text(encoding="utf-8")
    help_card = t[t.index("const HELP_CARD"):t.index("const HELP_TH")]
    body = t[t.index('<main class="wrap" id="brandview">'):t.index('<section data-s="data"')]
    for cid in re.findall(r'<div (?:class="[^"]*" )?id="(ch\w+|ov\w+|heat|cStats|cByLoc|cQuotes|unList|qList|mostCom|postTop|adList)"', body):
        if cid in ("chRepType", "chComTone"):   # the second chart of a card whose explanation covers both
            continue
        assert f"{cid}:" in help_card, cid
    help_tile = t[t.index("const HELP_TILE"):t.index("const HELP_OV")]
    blocks = [t[i:t.index("]);", i)] for i in [m.end() for m in re.finditer(r"tileHtml\(\[", t)]]
    labels = [l for b in blocks for l in re.findall(r"\[\s*'([^']+)',", b)]
    assert len(labels) >= 20
    for label in labels:
        assert f"'{label}'" in help_tile, label


def test_every_business_finding_shows_a_number():
    """KFC: 'Храната е и силна, и слаба тема' came without a number. A numberless finding is asked for its number
    once; one the data cannot back is dropped."""
    import asyncio
    from fbreviews import insights

    calls = []

    async def fake(system, payload, llm):
        calls.append(payload)
        if "findings" in payload:   # the repair call: a number for the first, none for the second
            return {"findings": [{"title": "Храната е и силна, и слаба тема", "metric": "55",
                                  "metric_label": "оплаквания за храната", "text": "55 ревюта се оплакват от храната."}]}
        return {"headline": "h", "actions": [{"text": "a"}], "findings": [
            {"title": "Ниски препоръки", "metric": "34%", "metric_label": "препоръки", "text": "34%."},
            {"title": "Храната е и силна, и слаба тема", "metric": None, "text": "храната е водеща тема"},
            {"title": "Общо впечатление", "metric": "смесено", "text": "смесено"}]}

    old = insights._llm_json
    insights._llm_json = fake
    try:
        out = asyncio.run(insights.business_summary({"brand": "KFC", "insights": {"pages": [
            {"name": "KFC", "topics_positive": {"food": 40}, "topics_negative": {"food": 55}}]}},
            llm={"base_url": "x", "model": "m"}, cache_path=None))
    finally:
        insights._llm_json = old
    assert [f["metric"] for f in out["findings"]] == ["34%", "55"]
    assert out["findings"][1]["text"].startswith("55")
    assert calls[0]["reviews_by_page"][0]["topics_negative"] == {"food": 55}   # the model gets the counts


def test_reviews_and_their_replies_get_english_next_to_the_original(tmp_path, monkeypatch):
    import asyncio
    from fbreviews import translate
    from fbreviews.models import LocationPage, LocationResult, Reply, Review
    calls = []

    async def fake_batch(items, **llm):
        calls.append([x["text"] for x in items])
        return {x["id"]: "EN: " + x["text"] for x in items}

    monkeypatch.setattr(translate, "_batch", fake_batch)
    rv = Review(text="Обслужването е отвратително", replies=[Reply(text="Благодарим за мнението!")])
    same = Review(text="Обслужването е отвратително")            # the same text: translated once
    english = Review(text="Great food and very friendly staff")    # plainly English: no model call
    res = LocationResult(location=LocationPage(name="A", url="https://www.facebook.com/a"), status="ok",
                         reviews=[rv, same, english, Review(text=None)])
    llm = {"base_url": "x", "api_key": "y", "model": "m"}
    out = asyncio.run(translate.translate_reviews([res], llm=llm, cache_path=tmp_path / "tr.json"))
    assert rv.text == "Обслужването е отвратително" and rv.text_en == "EN: Обслужването е отвратително"
    assert rv.replies[0].text_en == "EN: Благодарим за мнението!" and same.text_en == rv.text_en
    assert english.text_en == english.text and out == {"texts": 4, "translated": 4, "left": 0}
    assert sorted(calls[0]) == ["Благодарим за мнението!", "Обслужването е отвратително"]
    calls.clear()
    asyncio.run(translate.translate_reviews([res], llm=llm, cache_path=tmp_path / "tr.json"))
    assert calls == []                                             # cached: a rerun costs nothing


def test_dashboard_orders_brands_by_when_data_was_collected_not_by_report_rebuild(tmp_path):
    import os
    from fbreviews.html_report import collect_runs
    for slug, ts, mtime, generated in [("old-data", "20261101-010101", 1_000_000_000, "2026-12-09T15:00:00+00:00"),
                                       ("new-data", "20261102-010101", 1_700_000_000, "2026-12-01T10:00:00+00:00")]:
        run = tmp_path / "bulgaria" / f"{slug}_{ts}"
        (run / "workspace" / "results").mkdir(parents=True)
        f = run / "workspace" / "results" / "a.json"
        f.write_text("{}")
        os.utime(f, (mtime, mtime))
        (run / "report.json").write_text(json.dumps({"brand": slug, "generated_at": generated, "locations": [
            {"location": {"name": "A", "url": "https://www.facebook.com/a"}, "reviews": [{"text": "x"}]}]}))
    sets = collect_runs(tmp_path)
    assert [s["key"] for s in sets] == ["new-data", "old-data"]   # the rebuilt-today report does not jump ahead
    assert sets[0]["collected_at"].startswith("2023-11-14")


def test_excel_lists_every_described_photo_and_video_cover_important_first(tmp_path):
    from fbreviews.models import Post, PostComment
    reel = Post(type="reel", text="Коледна реклама", permalink="https://www.facebook.com/reel/1",
                images=[{"url": "https://scontent.x/poster.jpg", "description": "семейство на трапеза", "kind": "promo",
                         "important": True, "file": "media/a.jpg"}],
                comments_list=[PostComment(author="X", text="супер", images=[
                    {"url": "https://scontent.x/c.jpg", "description": "чаша кафе", "kind": "food"}])])
    photo = Post(type="photo", text="Нов обект", images=[{"url": "https://scontent.x/p.jpg", "description": "лого"},
                                                         {"url": "https://scontent.x/q.jpg"}])   # not described: left out
    res = LocationResult(location=LocationPage(name="Kaufland", url="https://www.facebook.com/k"), status="ok",
                         posts=[photo, reel])
    write_excel(BrandReport(brand="Kaufland", locations=[res]), tmp_path / "r.xlsx")
    ws = load_workbook(tmp_path / "r.xlsx")["Снимки и видеа"]
    rows = [[c.value for c in r] for r in ws.iter_rows(min_row=2) if r[0].value]
    rows = [r for r in rows if r[6]]
    assert [(r[2], r[3], r[5], r[6]) for r in rows] == [("видео (корица)", "пост", "да", "семейство на трапеза"),
                                                        ("снимка", "пост", "не", "лого"),
                                                        ("снимка", "коментар", "не", "чаша кафе")]
