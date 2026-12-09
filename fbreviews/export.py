"""Write the brand report: one JSON (grouped by location) + an Excel workbook."""

from __future__ import annotations

from pathlib import Path

from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import BrandReport

HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
STATUS_BG = {"ok": "готово", "partial": "частично", "summary_only": "само публични данни", "no_own_page": "без своя страница", "no_reviews": "няма ревюта",
             "reviews_disabled": "ревютата са изключени", "not_found": "не е намерена", "error": "грешка",
             "login_required": "иска вход", "blocked": "блокирано"}
SUMMARY_BG = [
    ("locations", "Локации"), ("by_status", "Статуси на локациите"),
    ("facebook_review_total", "Ревюта във Facebook (общо, локации)"), ("reviews", "Извлечени ревюта"),
    ("recommends", "Препоръчват"), ("not_recommends", "Не препоръчват"), ("recommend_share", "Препоръчват (%)"),
    ("reviews_with_page_reply", "Ревюта с отговор от страницата"), ("page_replies", "Отговори от страницата"),
    ("generated", "  от тях генерирани (шаблон / AI)"), ("manual", "  от тях ръчни"), ("uncertain", "  от тях неясни"),
    ("other_comments", "Други коментари"), ("reviews_with_comments", "Ревюта с коментари"),
    ("comments_counted", "Коментари (брой по Facebook)"),
    ("reviews_with_hidden_comments", "Ревюта с коментари, които Facebook не показва"),
]
HEADER_FONT = Font(color="FFFFFF", bold=True)
SENT_BG = {"positive": "положително", "neutral": "неутрално", "negative": "негативно"}
POL = {"positive": "+", "negative": "−", "neutral": "·"}


def _aspects(aspects: list[dict]) -> str:
    from .insights import TOPICS

    return ", ".join(f"{TOPICS.get(a.get('topic'), a.get('topic'))} {POL.get(a.get('sentiment'), '')}".strip()
                     for a in aspects or [])


def summarize(report: BrandReport) -> dict:
    total: dict[str, int] = {}
    statuses: dict[str, int] = {}
    for loc in report.locations:
        statuses[loc.status] = statuses.get(loc.status, 0) + 1
        for k, v in loc.stats().items():
            if k == "facebook_recommend_pct":
                continue
            total[k] = total.get(k, 0) + (v or 0)
    out = {"locations": len(report.locations), "by_status": statuses, **total}
    if report.brand_sections:
        out["brand_pages"] = [
            {"name": b.location.name, "url": b.location.url, "status": b.status, "recommend_pct": b.recommend_pct,
             "review_total": b.review_total, "reviews_extracted": len(b.reviews),
             "page_replies": b.stats()["page_replies"]}
            for b in report.brand_sections
        ]
    return out


def write_json(report: BrandReport, path: Path) -> None:
    data = report.model_dump(mode="json")
    for loc, res in zip(data["locations"], report.locations):
        loc["stats"] = res.stats()
    for b, res in zip(data.get("brand_sections", []), report.brand_sections):
        b["stats"] = res.stats()
    import json

    # atomic: the dashboard, built by another process meanwhile, never reads half a file (and drops the brand —
    # Costa Coffee went missing from index.html while its report was being rewritten)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)


def _sheet(wb: Workbook, title: str, headers: list[str], rows: list[list], widths: list[int]) -> None:
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in ws[1]:
        c.fill, c.font = HEADER_FILL, HEADER_FONT
    for r in rows:  # a control character in scraped text (e.g. a vertical tab) makes openpyxl refuse the whole file
        ws.append([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v for v in r])
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=isinstance(c.value, str) and len(c.value) > 40, vertical="top")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def write_excel(report: BrandReport, path: Path) -> None:
    wb = Workbook()
    wb.remove(wb.active)
    yn = {True: "да", False: "не", None: ""}

    def page_rows(items):
        out = []
        for loc in items:
            st = loc.stats()
            l = loc.location
            out.append([l.name, l.country, l.category, l.city, l.address, l.phone, l.website, l.email, l.followers, l.url,
                        STATUS_BG.get(loc.status, loc.status), loc.recommend_pct, loc.review_total, st["reviews"],
                        st["recommends"], st["not_recommends"], st["reviews_with_comments"], st["comments_counted"],
                        st["reviews_with_page_reply"], st["page_replies"], st["generated"], st["manual"], st["uncertain"],
                        l.likes, yn[l.verified], l.response_badge, l.hours, l.instagram, ", ".join(l.socials or []),
                        l.created, "; ".join(l.name_changes or []), yn[l.ads_running], l.admin_countries,
                        loc.notes])
        return out

    PAGE_HEADERS = ["Страница", "Държава", "Категория", "Град", "Адрес", "Телефон", "Сайт", "Имейл", "Последователи", "Facebook",
                    "Статус", "% препоръка (FB)", "Ревюта във FB (общо)", "Извлечени ревюта", "Препоръчват",
                    "Не препоръчват", "Ревюта с коментари", "Коментари (брой по FB)", "Ревюта с отговор от страницата",
                    "Отговори от страницата", "Генерирани", "Ръчни", "Неясни", "Харесвания", "Синя отметка",
                    "Отговаря на съобщения", "Работно време", "Instagram", "Други мрежи", "Създадена",
                    "Смени на името", "Пуска реклами", "Управлявана от (държава)", "Бележки"]
    PAGE_WIDTHS = [36, 14, 18, 12, 30, 14, 18, 22, 12, 40, 16, 11, 12, 11, 11, 11, 12, 12, 14, 12, 11, 8, 8,
                   11, 9, 24, 18, 30, 40, 16, 40, 10, 20, 40]
    if report.brand_sections:
        _sheet(wb, "Бранд", PAGE_HEADERS, page_rows(report.brand_sections), PAGE_WIDTHS)

    def label(loc):
        return f"[Бранд] {loc.location.name}" if loc.is_brand else loc.location.name

    every = list(report.brand_sections) + list(report.locations)

    _sheet(wb, "Локации", PAGE_HEADERS, page_rows(report.locations), PAGE_WIDTHS)

    rows = []
    for loc in every:
        for i, rv in enumerate(loc.reviews, 1):
            page = [r for r in rv.replies if r.is_page_reply]
            first = page[0] if page else None
            rows.append([label(loc), i, rv.reviewer, yn[rv.recommends], rv.rating, rv.text, rv.text_en or "", rv.date_full or rv.date_text,
                         SENT_BG.get(rv.sentiment, ""), _aspects(rv.aspects), rv.summary or "",
                         rv.permalink, rv.comment_count, len(rv.replies),
                         "да" if rv.replies_unavailable else "", first.text if first else "",
                         first.reply_type if first else "", first.confidence if first else None])
    _sheet(wb, "Ревюта",
           ["Страница", "№", "Автор", "Препоръчва", "Оценка", "Текст", "Текст (English)", "Дата", "Тон", "Теми", "Накратко", "Линк",
            "Коментари (по FB)", "Извлечени отговори", "Коментарите са скрити от Facebook", "Отговор от страницата",
            "Тип отговор", "Увереност"],
           rows, [28, 5, 22, 11, 8, 60, 60, 16, 11, 30, 40, 40, 10, 10, 12, 60, 13, 10])

    ins = report.insights or {}
    if ins.get("pages"):
        topics = ins.get("topics") or {}
        names = lambda ks: ", ".join(topics.get(k, k) for k in ks)  # noqa: E731
        rows = [[("[Бранд] " if p["is_brand"] else "") + p["name"], p["reviews"], p["positive"], p["neutral"],
                 p["negative"], names(p["top_positive"]), names(p["top_negative"]), p["reply_rate"],
                 p["negative_reply_rate"], p["negative_unanswered"], p["template_share"], p["reply_delay_days"]]
                for p in ins["pages"]]
        _sheet(wb, "Теми и отговаряне",
               ["Страница", "Ревюта", "Положителни", "Неутрални", "Негативни", "Хвалят (топ теми)",
                "Оплакват се от (топ теми)", "% с отговор", "% отговорени негативни", "Негативни без отговор",
                "% шаблонни отговори", "Отговор след (дни, прибл.)"],
               rows, [34, 9, 11, 10, 10, 30, 30, 10, 12, 12, 12, 12])
        content = ins.get("content") or []
        if any(c.get("posts") for c in content):
            pt = ins.get("post_topics") or {}
            _sheet(wb, "Съдържание",
                   ["Страница", "Последователи", "Постове", "Постове/седмица (90 дни)", "Последен пост",
                    "Средна ангажираност на пост", "Ангажираност на 1000 последователи", "По вид",
                    "По тема", "Прочетени коментари", "Въпроси/оплаквания", "От тях с отговор", "Активни реклами"],
                   [[("[Бранд] " if c["is_brand"] else "") + c["name"], c.get("followers"), c["posts"],
                     c.get("posts_per_week_90d"), c.get("last_post"), c.get("avg_engagement"),
                     c.get("engagement_per_1k_followers"),
                     ", ".join(f"{k}: {v['posts']}" for k, v in (c.get("by_type") or {}).items()),
                     ", ".join(f"{pt.get(k, k)}: {v['posts']}" for k, v in (c.get("by_topic") or {}).items()),
                     c.get("comments_read"), c.get("questions_or_complaints"), c.get("questions_answered"),
                     c.get("ads_active")] for c in content],
                   [34, 12, 9, 12, 12, 12, 12, 30, 40, 11, 11, 11, 10])
        biz = ins.get("business") or {}
        if biz.get("findings"):
            rows = [["Основен извод", biz.get("headline") or "", ""]]
            rows += [[f.get("title"), f.get("text"), {"good": "добро", "bad": "лошо"}.get(f.get("tone"), "")]
                     for f in biz["findings"]]
            rows += [["Следваща стъпка" + (" (спешно)" if isinstance(a, dict) and a.get("priority") == "high" else ""),
                      a.get("text", "") if isinstance(a, dict) else str(a),
                      (a.get("because") or "") if isinstance(a, dict) else ""] for a in biz.get("actions") or []]
            _sheet(wb, "Изводи", ["Какво", "Защо / числата", "Оценка"], rows, [34, 100, 10])
        _sheet(wb, "Сигнали", ["Страница", "Важност", "Какво"],
               [[s["page"], {"high": "висока", "medium": "средна"}.get(s["level"], s["level"]), s["text"]]
                for s in ins.get("signals", [])] or [["—", "", "Няма сигнали"]], [34, 10, 80])

    rows = []
    for loc in every:
        for i, rv in enumerate(loc.reviews, 1):
            for rp in rv.replies:
                rows.append([label(loc), i, rv.reviewer, (rv.text or "")[:300], rp.author,
                             yn[rp.is_page_reply], rp.depth, rp.text, rp.text_en or "", rp.date_text, rp.reply_type, rp.generated_kind,
                             rp.confidence, "; ".join(rp.signals), rp.llm_reason])
    _sheet(wb, "Отговори",
           ["Страница", "Ревю №", "Автор на ревюто", "Ревю (откъс)", "Автор на отговора", "От страницата", "Ниво",
            "Отговор", "Отговор (English)", "Дата", "Тип", "Вид генериране", "Увереност", "Сигнали", "Обяснение от модела"],
           rows, [28, 7, 20, 45, 22, 11, 6, 60, 60, 12, 13, 13, 10, 45, 40])

    rows = []
    for loc in every:
        for i, p in enumerate(loc.posts, 1):
            rows.append([label(loc), i, p.date_full, p.type, p.topic, p.text, p.photos, p.reactions, p.comments,
                         p.shares, p.views, None if p.comments_list is None else len(p.comments_list), p.permalink])
    if rows:
        _sheet(wb, "Постове", ["Страница", "№", "Дата", "Вид", "Тема", "Текст", "Снимки", "Реакции", "Коментари",
                               "Споделяния", "Гледания", "Прочетени коментари", "Линк"],
               rows, [28, 5, 22, 9, 14, 70, 7, 9, 9, 9, 9, 10, 40])
    rows = []
    for loc in every:
        for i, p in enumerate(loc.posts, 1):
            for c in p.comments_list or []:
                rows.append([label(loc), i, (p.text or "")[:120], c.author, c.text, c.date_text, c.depth,
                             yn[c.is_page_reply], c.intent, c.sentiment])
    if rows:
        _sheet(wb, "Коментари", ["Страница", "Пост №", "Пост (откъс)", "Автор", "Коментар", "Дата", "Ниво",
                                 "От страницата", "Намерение", "Тон"], rows, [28, 7, 40, 22, 60, 12, 6, 10, 12, 11])
    # every photo / video cover the model described: the brand-important ones first, then newest first
    kinds = {"logo": "лого", "new_location": "нов обект", "storefront": "фасада / обект", "menu": "меню / цени",
             "promo": "промоция", "product": "продукт", "event": "събитие", "food": "храна / напитки", "people": "хора",
             "staff": "персонал", "interior": "интериор", "other": "друго"}
    rows = []
    for loc in every:
        for p in loc.posts:
            for n, im in enumerate(p.images):
                if im.get("description"):
                    media = "видео (корица)" if p.type in ("reel", "video") and n == 0 else "снимка"
                    rows.append([label(loc), p.date_full, media, "пост", kinds.get(im.get("kind"), im.get("kind")),
                                 yn[bool(im.get("important"))], im["description"], (p.text or "")[:200],
                                 im.get("file") or "", p.permalink])
            for c in p.comments_list or []:
                for im in c.images:
                    if im.get("description"):
                        rows.append([label(loc), c.date_text, "снимка", "коментар", kinds.get(im.get("kind"), im.get("kind")),
                                     yn[bool(im.get("important"))], im["description"], (c.text or "")[:200],
                                     im.get("file") or "", p.permalink])
    if rows:
        rows.sort(key=lambda r: r[5] != yn[True])   # stable: within each group the post order (newest first) stays
        _sheet(wb, "Снимки и видеа", ["Страница", "Дата", "Вид", "От", "Категория", "Важна за бранда", "Описание",
                                      "Текст на поста / коментара", "Запазен файл", "Линк"],
               rows, [28, 22, 14, 10, 16, 10, 40, 60, 30, 40])
    rows = [[label(loc), a.started, a.status, a.creatives, a.advertiser, a.text, a.cta, a.link, a.library_id]
            for loc in every for a in loc.ads]
    if rows:
        _sheet(wb, "Реклами", ["Страница", "Стартирана", "Състояние", "Криейтиви", "Рекламодател", "Текст", "Бутон",
                               "Сайт", "ID в библиотеката"], rows, [28, 12, 10, 9, 22, 80, 16, 16, 18])

    s = dict(report.summary)
    rec, nrec = s.get("recommends") or 0, s.get("not_recommends") or 0
    s["recommend_share"] = f"{round(100 * rec / (rec + nrec))}%" if rec + nrec else "—"
    s["by_status"] = ", ".join(f"{STATUS_BG.get(k, k)}: {v}" for k, v in (s.get("by_status") or {}).items()) or "—"
    method = report.classification_method or ""
    if method.startswith("no page replies"):
        method = "няма отговори от страницата за класифициране"
    else:
        method = method.replace("template clusters", "шаблонни клъстери").replace("style heuristics", "стилови сигнали") \
                       .replace("model judge", "модел")
    try:
        from datetime import datetime
        generated = datetime.fromisoformat(report.generated_at).astimezone().strftime("%d.%m.%Y %H:%M")
    except ValueError:
        generated = report.generated_at
    rows = [["Бранд", report.brand], ["Генерирано", generated], ["Модел", report.model or "—"],
            ["Класификация на отговорите", method]]
    for b in s.get("brand_pages", []):
        bits = [f"{b['recommend_pct']}% препоръка, {b['review_total']} ревюта" if b.get("recommend_pct") is not None
                else "без препоръки/ревюта на страницата"]
        if b.get("reviews_extracted"):
            bits.append(f"{b['reviews_extracted']} извлечени, {b['page_replies']} отговора от страницата")
        rows.append([f"Страница на бранда: {b['name']}", "; ".join(bits)])
    for key, label in SUMMARY_BG:
        if key in s:
            v = s[key]
            rows.append([label, "—" if v is None else v])
    _sheet(wb, "Обобщение", ["Показател", "Стойност"], rows, [44, 80])
    wb.move_sheet("Обобщение", offset=-(len(wb.sheetnames) - 1))
    wb.save(path)
