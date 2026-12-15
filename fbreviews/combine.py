"""One report for a brand collected country by country ("Kaufland България", "Kaufland Polska"… -> "Kaufland").

Each country stays its own run (the queue, resume and the account pace work per country); this only joins their
finished reports into output/combined/<brand>/report.json / .html / .xlsx, offline, without a model or Facebook.
The report's country filter then shows one country or all of them. The folder has no timestamp, so the queue and
the dashboard never take it for a run. It is rebuilt after every finished run of one of its countries.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from .export import summarize, write_excel, write_json
from .fburl import normalize_page_url, slug
from .models import BrandReport, LocationResult

logger = logging.getLogger(__name__)

FOLDER = "combined"
LIST_KEYS = ("pages", "content", "signals")       # per-Page insights: the countries' lists side by side


def member(brand: str, name: str) -> bool:
    """'Kaufland Polska' belongs to 'Kaufland'; 'Kauflandia' and 'Kaufland' itself do not (nothing to combine)."""
    return bool(re.match(rf"{re.escape(name.strip())}\s+\S", (brand or "").strip(), re.I))


def country_runs(out_dir: Path, name: str) -> list[dict]:
    """The latest finished run of each country of the brand: [{brand, run, data}], by brand name."""
    from .html_report import collect_runs

    out, picked = Path(out_dir), []
    for st in collect_runs(out):
        data, run = st["data"], out / st["path"]
        if not member(data.get("brand", ""), name):
            continue
        try:
            final = json.loads((run / "meta.json").read_text()).get("final", True)
        except (OSError, ValueError):
            final = True
        if final:   # a country still running joins when its run is finished
            picked.append({"brand": data["brand"], "run": run, "data": data})
    return sorted(picked, key=lambda p: p["brand"])


def _merge_insights(parts: list[dict]) -> dict:
    parts = [p for p in parts if p]
    if not parts:
        return {}
    out = {k: v for k, v in parts[0].items() if k not in LIST_KEYS and k != "business"}
    for k in LIST_KEYS:
        out[k] = [x for p in parts for x in (p.get(k) or [])]
    methods = sorted({p.get("method") for p in parts if p.get("method")})
    out["method"] = "; ".join(methods)
    return out   # no "business": that summary was written per country by the model


def combine(out_dir: Path, name: str) -> Path | None:
    """Write output/combined/<slug>/report.* for the brand `name` from its countries' runs; None if fewer than 2."""
    runs = country_runs(out_dir, name)
    if len(runs) < 2:
        logger.info("combine %s: %d country run(s), nothing to combine", name, len(runs))
        return None
    brand_sections, locations, pages, seen = [], [], set(), set()
    from .layout import WORLD, run_country

    for r in runs:
        d, home = r["data"], run_country(r["run"])
        for key, into in (("brand_sections", brand_sections), ("locations", locations)):
            for x in d.get(key) or []:
                x = {k: v for k, v in x.items() if k != "stats"}
                url = normalize_page_url((x.get("location") or {}).get("url")) or (x.get("location") or {}).get("url")
                if url in seen:   # the same Page in two countries' runs is counted once
                    continue
                seen.add(url)
                loc = x.get("location") or {}
                if key == "brand_sections" and str(loc.get("country") or "").lower() in WORLD and \
                        str(home or "").lower() not in WORLD:   # the German run's 'Kaufland' Page is Germany's here
                    x["location"] = {**loc, "country": home}
                into.append(LocationResult.model_validate(x))
        pages |= set(d.get("brand_pages") or [])
    report = BrandReport(brand=name.strip(), model=runs[-1]["data"].get("model"), brand_sections=brand_sections,
                         locations=locations, brand_pages=sorted(pages),
                         classification_method="; ".join(sorted({r["data"].get("classification_method") or ""
                                                                 for r in runs} - {""})),
                         insights=_merge_insights([r["data"].get("insights") or {} for r in runs]))
    report.summary = summarize(report)
    report.summary["countries"] = [
        {"brand": r["brand"], "run": r["run"].name, "collected": r["data"].get("generated_at"),
         **{k: (r["data"].get("summary") or {}).get(k) for k in ("locations", "facebook_review_total", "reviews",
                                                                 "recommends", "not_recommends")},
         "posts": sum(len(p.get("posts") or []) for p in (r["data"].get("brand_sections") or [])
                      + (r["data"].get("locations") or []))}
        for r in runs]
    d = Path(out_dir) / FOLDER / slug(name)
    d.mkdir(parents=True, exist_ok=True)
    write_json(report, d / "report.json")
    write_excel(report, d / "report.xlsx")
    _countries_sheet(d / "report.xlsx", report.summary["countries"])
    from .html_report import write_html

    write_html(json.loads((d / "report.json").read_text()), d / "report.html")
    return d


def _countries_sheet(path: Path, rows: list[dict]) -> None:
    """A first sheet 'Държави': one line per country run, so the totals per country are at hand."""
    from openpyxl import load_workbook
    from openpyxl.styles import Font

    wb = load_workbook(path)
    ws = wb.create_sheet("Държави", 0)
    heads = ["Бранд (държава)", "Магазини", "Ревюта във FB (общо)", "Ревюта за последната година", "Препоръчват",
             "Не препоръчват", "Постове", "Пускане", "Отчет от"]
    ws.append(heads)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append([r["brand"], r["locations"], r["facebook_review_total"], r["reviews"], r["recommends"],
                   r["not_recommends"], r["posts"], r["run"], (r["collected"] or "")[:16].replace("T", " ")])
    for col, w in zip("ABCDEFGHI", (28, 10, 14, 14, 12, 12, 10, 34, 18)):
        ws.column_dimensions[col].width = w
    wb.save(path)


def refresh_for(out_dir: Path, brand: str) -> list[Path]:
    """After a run of `brand` is finished: rebuild every combined report it belongs to (that already exists)."""
    made = []
    for f in sorted((Path(out_dir) / FOLDER).glob("*/report.json")):
        try:
            name = json.loads(f.read_text()).get("brand") or ""
        except (OSError, ValueError):
            continue
        if name and member(brand, name):
            d = combine(out_dir, name)
            if d:
                made.append(d)
    return made
