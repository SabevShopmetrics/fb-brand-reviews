"""Command line.

  python -m fbreviews check                       # OpenWork browser + our model reachable?
  python -m fbreviews scrape "Zara"               # all locations (up to --max-locations)
  python -m fbreviews scrape "Zara" --resume output/international/zara_20261124-150000
  python -m fbreviews finalize output/zara_...    # re-run classification + report only
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from .config import Settings


def cmd_check(s: Settings, quiet: bool = False, lite: bool = False, hidden: bool = False) -> int:
    ok = True
    if lite and hidden:
        print("Лек режим, невидим браузър без профил във Facebook (OpenWork не е нужен)")
    else:
        print(f"OpenWork CDP: {s.openwork_cdp_url or 'НЕ Е НАМЕРЕН'}")
    if lite and hidden:
        pass
    elif s.openwork_cdp_url:
        from .cdp_bridge import BridgeThread

        try:
            with BridgeThread(s.openwork_cdp_url, s.openwork_tab_match) as b:
                url = (b.lease_info or {}).get("url", "")
                print(f"  ✓ мостът работи; агентът ще ползва таба: {url}")
                if lite:
                    print("  лек режим: Facebook профил не е нужен (ако сте логнати там, пак работи)")
                else:
                    from .cdp_bridge import facebook_logged_in

                    li = facebook_logged_in(s.openwork_cdp_url, (b.lease_info or {}).get("targetId"))
                    if li is True:
                        print("  ✓ Facebook е логнат: пълен режим (ревюта и отговори)")
                    elif li is False:
                        print("  ! Facebook не е логнат: ще мине автоматично на лек режим (публичните данни)")
        except Exception as e:
            ok = False
            print(f"  ✗ {e}")
    else:
        ok = False
    print(f"Модел: {s.llm_model or '—'} @ {s.llm_base_url or '—'}")
    if missing := s.missing_llm():
        ok = False
        print(f"  ✗ липсва в .env: {', '.join(missing)}")
    else:
        import time
        from openai import OpenAI

        client = OpenAI(base_url=s.llm_base_url, api_key=s.llm_api_key or "not-needed")
        for attempt in range(3):
            try:
                r = client.chat.completions.create(
                    model=s.llm_model, messages=[{"role": "user", "content": "Reply with: ok"}], max_tokens=5
                )
                print(f"  ✓ моделът отговаря: {(r.choices[0].message.content or '').strip()[:40]!r}")
                break
            except Exception as e:
                if attempt == 2:
                    ok = False
                    print(f"  ✗ моделът не отговаря: {e}")
                else:
                    time.sleep(5 * (attempt + 1))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fbreviews", description="Facebook ревюта и отговори по локации на бранд")
    p.add_argument("--env", help="път до .env (по подразбиране ./.env)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="проверка на OpenWork браузъра и модела")

    sc = sub.add_parser("scrape", help="намери локациите и извлечи ревютата")
    sc.add_argument("brand", nargs="?", help='бранд / магазин, напр. "Zara" (без него програмата пита)')
    sc.add_argument("--max-locations", type=int, default=0, help="0 (по подразбиране) = всички локации")
    sc.add_argument("--max-reviews", type=int, default=0, help="0 (по подразбиране) = всички ревюта на локация")
    sc.add_argument("--out", type=Path, default=Path("output"))
    sc.add_argument("--resume", type=Path, help="продължи прекъснато изпълнение (папка в output/)")
    sc.add_argument("--locations-file", type=Path, help="JSON списък с локации [{name,url}] — без търсене")
    sc.add_argument("--hint", help="подсказка за агента при търсенето, напр. 'официалната страница е ZARA'")
    sc.add_argument("--no-llm-classifier", action="store_true", help="само евристики при класификацията")
    sc.add_argument("--no-posts", action="store_true", help="без постовете и коментарите под тях (само ревюта)")
    sc.add_argument("--lite", action="store_true",
                    help="лек режим: само публичните данни на страниците (%% препоръка, брой ревюта, адрес); "
                         "във вградения браузър на OpenWork, профил не е нужен")
    sc.add_argument("--country", help='държава (по подразбиране COUNTRY от .env или Bulgaria; "all" = всички)')
    sc.add_argument("--hidden", action="store_true",
                    help="с --lite: невидим отделен браузър без профил, вместо вградения на OpenWork")

    fn = sub.add_parser("finalize", help="само класификация + отчет за готова папка")
    fn.add_argument("run_dir", type=Path)
    fn.add_argument("--brand")
    fn.add_argument("--no-llm-classifier", action="store_true")

    rt = sub.add_parser("resume-target", help="недовършено скорошно пускане за бранда (папка) или нищо")
    rt.add_argument("brand")
    rt.add_argument("--out", type=Path, default=Path("output"))

    lt = sub.add_parser("latest", help="последното пускане с данни за бранд (или всички): папка, отчет, дата")
    lt.add_argument("brand", nargs="?")
    lt.add_argument("--out", type=Path, default=Path("output"))

    db = sub.add_parser("dashboard", help="output/index.html — всички извлечени брандове с табове")
    db.add_argument("--out", type=Path, default=Path("output"))

    cb = sub.add_parser("combine", help='един отчет за бранд, събиран по държави ("Kaufland" = Kaufland България, Polska…)')
    cb.add_argument("name", help='общото име, напр. "Kaufland"')
    cb.add_argument("--out", type=Path, default=Path("output"))

    pc = sub.add_parser("pace", help="темпото на акаунта: show | wait | release [--now] | hold <kind> | level <name>")
    pc.add_argument("action", nargs="?", default="show", choices=("show", "wait", "release", "hold", "auto", "level"))
    pc.add_argument("kind", nargs="?", default="restricted", help="за hold: restricted | login | checkpoint; за level: warmup1 | warmup2 | warmup3 | fast | max")
    pc.add_argument("--now", action="store_true", help="release без 24-те часа почивка")
    pc.add_argument("--out", type=Path, default=Path("output"))

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = Settings.load(a.env)

    if a.cmd == "check":
        return cmd_check(s)

    if a.cmd == "pace":
        import time as _time

        from .skill import account_pace as ap

        path, now = a.out / ap.FILE_NAME, _time.time()
        st = ap.load(path, now)
        if a.action == "wait":   # for the queue: seconds until a page load may run, -1 while on hold
            w = ap.wait_seconds(st, now)
            print(-1 if w is None else w)
            return 0
        if a.action == "auto":   # the queue, while on hold: release once Facebook is logged in again
            from .cdp_bridge import facebook_logged_in
            import json as _json
            import urllib.request as _u

            logged = False
            try:
                tabs = _json.load(_u.urlopen(s.openwork_cdp_url.rstrip("/") + "/json", timeout=5))
                fb = [t for t in tabs if t.get("type") == "page" and "facebook.com" in (t.get("url") or "")]
                logged = bool(fb) and facebook_logged_in(s.openwork_cdp_url, fb[0].get("id")) is True
            except Exception:  # noqa: BLE001
                logged = False
            if ap.auto_release(st, now, logged):
                ap.save(path, st)
        elif a.action == "release":
            ap.release(st, now, rest=not a.now)
            ap.save(path, st)
        elif a.action == "hold":
            ap.record_signal(st, a.kind, now)
            ap.save(path, st)
        elif a.action == "level":
            ap.set_level(st, a.kind, now)
            ap.save(path, st)
        print(ap.describe(st, now))
        return 0

    if a.cmd == "resume-target":
        from .pipeline import unfinished_run

        d = unfinished_run(a.out, a.brand)
        if d:
            print(d)
        return 0 if d else 3

    if a.cmd == "latest":
        from .fburl import slug as _slug
        from .html_report import collect_runs

        rows = []
        for st in collect_runs(a.out):
            d = st["data"]
            if a.brand and _slug(a.brand) not in (st["key"], _slug(d.get("brand", ""))) and \
                    a.brand.lower() not in (d.get("brand") or "").lower():
                continue
            run = (a.out / st["path"]).resolve()
            pages = (d.get("brand_sections") or []) + (d.get("locations") or [])
            rows.append({"brand": d.get("brand"), "updated": d.get("generated_at"), "run": str(run),
                         "report_json": str(run / "report.json"), "report_html": str(run / "report.html"),
                         "locations": len(d.get("locations") or []), "brand_pages": len(d.get("brand_sections") or []),
                         "reviews": sum(len(p.get("reviews") or []) for p in pages),
                         "posts": sum(len(p.get("posts") or []) for p in pages)})
        print(json.dumps(rows, ensure_ascii=False, indent=1) if rows else "NO_DATA")
        return 0 if rows else 3

    if a.cmd == "combine":
        from .combine import combine, country_runs

        d = combine(a.out, a.name)
        if not d:
            print(f"Няма поне две завършени държави за „{a.name}“.", file=sys.stderr)
            return 3
        for r in country_runs(a.out, a.name):
            print(f"  + {r['brand']}  ({r['run'].name})")
        print(f"Общ отчет: {(d / 'report.html').resolve()}\nExcel: {(d / 'report.xlsx').resolve()}")
        return 0

    if a.cmd == "dashboard":
        from .html_report import write_index

        print(f"Табло: {write_index(a.out).resolve()}")
        return 0

    from . import pipeline
    from .layout import output_root

    if a.cmd == "scrape":
        if not a.brand and not a.resume:
            a.brand = input("Бранд / магазин (напр. Zara): ").strip()
        if not a.brand and a.resume:
            meta_f = a.resume / "meta.json"
            a.brand = json.loads(meta_f.read_text()).get("brand") if meta_f.exists() else None
        if not a.brand:
            print("Няма бранд.", file=sys.stderr)
            return 2
        if cmd_check(s, quiet=True, lite=a.lite, hidden=a.hidden) != 0:
            print("Проверката не мина — вижте горе какво липсва.", file=sys.stderr)
            return 1
        run_dir = asyncio.run(pipeline.run(
            a.brand, s, out_dir=a.out, resume=a.resume, max_locations=a.max_locations, max_reviews=a.max_reviews,
            locations_file=a.locations_file, hint=a.hint, use_llm_classifier=not a.no_llm_classifier, lite=a.lite, hidden=a.hidden, country=a.country, posts=not a.no_posts,
        ))
        print(f"\nОтчет: {run_dir / 'report.json'}\nExcel: {run_dir / 'report.xlsx'}\nHTML:  {run_dir / 'report.html'}"
              f"\nТабло: {output_root(run_dir) / 'index.html'}  (всички брандове досега, с табове)")
        return 0

    if a.cmd == "finalize":
        meta_f = a.run_dir / "meta.json"
        brand = a.brand or (json.loads(meta_f.read_text()).get("brand") if meta_f.exists() else None)
        if not brand:
            print("Подайте --brand", file=sys.stderr)
            return 2
        report = asyncio.run(pipeline.finalize(a.run_dir, brand, s, use_llm=not a.no_llm_classifier))
        print(json.dumps(report.summary, ensure_ascii=False, indent=2))
        print(f"Табло (всички брандове): {(output_root(a.run_dir) / 'index.html').resolve()}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
