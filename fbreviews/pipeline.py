"""Brand → one agent with the Facebook skill → classification → one report.

Run folder (resumable):
  output/<country>/<brand>_<timestamp>/   (older runs: output/<brand>_<timestamp>/)
    workspace/                  the agent's working dir
      locations.json            locations the agent found
      results/<slug>.json       one finished location each (reviews + replies + status)
      pace.json, STOP           pacing state / safety stop
    meta.json                   brand, settings, round summaries
    report.json                 the single answer: all locations, each with its reviews and replies
    report.xlsx
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
from datetime import datetime
from pathlib import Path

from .layout import country_folder, find_runs, output_root
from .skill import account_pace
from .cdp_bridge import BridgeThread, facebook_logged_in
from .classify import classify_replies
from .config import Settings
from .export import summarize, write_excel, write_json
from .fburl import (country_from_brand, mirror_parent, normalize_page_url, page_handle, page_slug as fburl_slug,
                    post_author, post_key, slug)
from .models import Ad, BrandReport, LocationPage, LocationResult, Post, PostComment, Reply, Review

logger = logging.getLogger("fbreviews.pipeline")
TRANSIENT = ("503", "502", "504", "429", "ModelUnavailable", "Service Unavailable", "overloaded", "rate limit",
             "timed out", "Connection reset")
STOP_STATES = ("login_required", "blocked", "cap_reached")
UNLIMITED = 100000  # "all": no cap on locations or reviews


def new_run_dir(out_dir: Path, brand: str, country: str | None = None) -> Path:
    """output/<country>/<brand-slug>_<timestamp>/ (country: the run's scope; whole world -> international)."""
    d = Path(out_dir) / country_folder(country) / f"{slug(brand)}_{datetime.now():%Y%m%d-%H%M%S}"
    (d / "workspace" / "results").mkdir(parents=True, exist_ok=True)
    return d


def to_reviews(raw: list) -> list[Review]:
    out = []
    for r in raw:
        if not isinstance(r, dict):
            continue
        replies = [
            Reply(author=c.get("author"), text=str(c.get("text") or ""), date_text=c.get("date_text"),
                  permalink=c.get("permalink"), depth=int(c.get("depth") or 1), truncated=bool(c.get("truncated")))
            for c in (r.get("replies") or []) if isinstance(c, dict)
        ]
        rec, rating, cc = r.get("recommends"), r.get("rating"), r.get("comment_count")
        out.append(Review(
            reviewer=r.get("reviewer"),
            recommends=rec if isinstance(rec, bool) else None,
            rating=int(rating) if isinstance(rating, (int, float)) or (isinstance(rating, str) and rating.isdigit()) else None,
            text=re.sub(r"\s*(Вижте по-малко|Виж по-малко|See less)\s*$", "", r.get("text") or "", flags=re.I) or r.get("text"),
            date_text=r.get("date_text"), permalink=r.get("permalink"),
            comment_count=int(cc) if isinstance(cc, (int, float)) else None,
            date_full=r.get("date_full"),
            tags=[str(t) for t in (r.get("tags") or []) if t][:30],
            reactions=int(r["reactions"]) if isinstance(r.get("reactions"), (int, float)) else None,
            photos=int(r.get("photos") or 0) if isinstance(r.get("photos"), (int, float)) else 0,
            replies_unavailable=bool(r.get("replies_unavailable")),
            replies=replies,
        ))
    return out


STATUSES = {"ok", "partial", "summary_only", "no_own_page", "no_reviews", "reviews_disabled", "login_required", "blocked", "not_found", "error"}


def promote_partials(ws: Path) -> None:
    """results/_partial_<slug>.json (reviews read, run stopped before saving) → results/<slug>.json, status partial."""
    try:
        locs = {}
        for l in json.loads((ws / "locations.json").read_text()):
            from .fburl import page_slug
            locs[page_slug(l.get("url", ""))] = l
    except (OSError, ValueError):
        locs = {}
    for f in (ws / "results").glob("_partial_*.json"):
        sl = f.stem[len("_partial_"):]
        final = ws / "results" / f"{sl}.json"
        if final.exists():
            f.unlink()
            continue
        try:
            reviews = json.loads(f.read_text())
        except ValueError:
            continue
        loc = locs.get(sl, {"name": sl, "url": sl})
        final.write_text(json.dumps({"location": loc, "status": "partial", "reviews": reviews,
                                     "notes": "run stopped before this location was finished; reply threads not read"},
                                    ensure_ascii=False, indent=1))
        f.unlink()


def load_results(run_dir: Path, folder: str = "results") -> list[LocationResult]:
    """Agent result files → LocationResult, in the order of locations.json (folder "brand": the brand's own Pages)."""
    ws = run_dir / "workspace"
    order, listed = {}, {}
    try:
        for i, l in enumerate(json.loads((ws / "locations.json").read_text())):
            order[normalize_page_url(l.get("url", "")) or l.get("url")] = i
            listed[normalize_page_url(l.get("url", "")) or l.get("url")] = l
    except (OSError, ValueError):
        pass
    if folder == "results":
        promote_partials(ws)
    # a reply by the brand Page under a location's post is the business answering too
    brand_names = []
    for f in sorted((ws / "brand").glob("*.json")) if folder == "results" and (ws / "brand").exists() else []:
        try:
            brand_names.append((json.loads(f.read_text()).get("location") or {}).get("name"))
        except (OSError, ValueError, AttributeError):
            pass
    out = []
    for f in sorted((ws / folder).glob("*.json")) if (ws / folder).exists() else []:
        if f.stem.startswith("_"):
            continue
        try:
            d = json.loads(f.read_text())
            loc = d.get("location") or {}
            # Kaufland Polska: 38 results saved with name None (fb_extract_reviews(url) with no name) were dropped
            known = listed.get(normalize_page_url(loc.get("url", "")) or loc.get("url")) or {}
            loc = {k: v for k, v in {**known, **{k: v for k, v in loc.items() if v not in (None, "")}}.items()
                   if k in LocationPage.model_fields and v not in (None, "")}
            loc.setdefault("name", loc.get("url") or f.stem)
            status = d.get("status") if d.get("status") in STATUSES else "error"
            if d.get("status") == "suspect":  # a brand Page whose reviews looked misread: what was read is partial
                fb = d.get("fallback_status")
                status = fb if fb in STATUSES else ("partial" if d.get("reviews") else "summary_only")
            rt, rp = d.get("review_total"), d.get("recommend_pct")
            out.append(LocationResult(location=LocationPage(**loc), status=status, reviews_url=d.get("reviews_url"),
                                      review_total=int(rt) if isinstance(rt, (int, float)) else None,
                                      recommend_pct=int(rp) if isinstance(rp, (int, float)) else None,
                                      reviews=to_reviews(d.get("reviews") or []), notes=str(d.get("notes") or ""),
                                      is_brand=folder == "brand", posts=load_posts(ws, loc.get("url", ""), loc.get("name"), brand_names),
                                      posts_collected=(ws / "posts" / f"{fburl_slug(loc.get('url', ''))}.json").exists(),
                                      ads=[Ad(**{k: v for k, v in a.items() if k in Ad.model_fields})
                                           for a in d.get("ads") or [] if isinstance(a, dict)]))
        except Exception as e:
            logger.warning("skipping %s: %s", f.name, e)
    out.sort(key=lambda r: order.get(r.location.url, 10**9))
    return out


_REPLY_TO = re.compile(r"\s+(?:на коментара на|на отговора на|в отговор на)\s+(.+)$|\s+to\s+(.+?)['’]s\s+(?:comment|reply)\b.*$",
                       re.I)


def _norm_name(s: str | None) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def same_page(author: str | None, names) -> bool:
    """A comment author is the Page itself: the same name, or one is the other plus a short suffix
    ("Raffy Bar & Gelato Mladost" for the Page "Raffy Bar & Gelato Mladost 2")."""
    a = _norm_name(author)
    if len(a) < 4:
        return False
    for n in names:
        n = _norm_name(n)
        if not n:
            continue
        if a == n:
            return True
        short, long_ = sorted((a, n), key=len)
        if len(short) >= 8 and long_.startswith(short + " ") and len(long_) - len(short) <= 12:
            return True
    return False


def clean_comment(c: dict, names) -> dict:
    """Facebook labels a reply "Отговор от <author> на коментара на <someone>": split the two, then tell the
    Page's own replies by name (older files kept the whole label as the author)."""
    c = dict(c)
    m = _REPLY_TO.search(str(c.get("author") or ""))
    if m:
        c["reply_to"] = (m.group(1) or m.group(2) or "").strip() or c.get("reply_to")
        c["author"] = str(c["author"])[:m.start()].strip()
        c["depth"] = 2
    c["is_page_reply"] = bool(c.get("is_page_reply") or c.get("by_post_author")) or same_page(c.get("author"), names)
    # badges Facebook puts before the text ("Топ фен", "Top fan") are not the comment
    c["text"] = re.sub(r"^(?:(?:топ фен|най-активен фен|top fan|нов участник|new member)\s*)+", "", str(c.get("text") or ""),
                       flags=re.I).strip()
    return c


def load_posts(ws: Path, url: str, name: str | None = None, extra_names=()) -> list[Post]:
    """posts/<slug>.json of one Page (Phase 3 / 4) → Post list; [] when the Page has none yet."""
    f = ws / "posts" / f"{fburl_slug(url)}.json" if url else None
    if not f or not f.exists():
        return []
    try:
        data = json.loads(f.read_text())
        raw = data.get("posts") or []
    except (OSError, ValueError, AttributeError):
        return []
    names = [n for n in (name, data.get("name"), *extra_names) if n]
    out = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        cl = p.get("comments_list")
        comments = None if cl is None else [
            PostComment(**{k: v for k, v in clean_comment(c, names).items() if k in PostComment.model_fields})
            for c in cl if isinstance(c, dict)]
        fields = {k: v for k, v in p.items() if k in Post.model_fields and k != "comments_list"}
        for k in ("comments", "shares", "photos"):
            fields[k] = int(fields.get(k) or 0)
        out.append(Post(**fields, comments_list=comments))
    return out


def _mark_final(run_dir: Path, final: bool) -> None:
    """meta["final"]: the full end-of-run report was written. An interim report (or a final one cut off) is not."""
    f = Path(run_dir) / "meta.json"
    try:
        meta = json.loads(f.read_text())
    except (OSError, ValueError):
        return
    if meta.get("final") != final:
        meta["final"] = final
        f.write_text(json.dumps(meta, ensure_ascii=False, indent=2))


def unfinished_run(out_dir: Path, brand: str, max_age_days: float = 7) -> Path | None:
    """The brand's latest run if it is recent and not finished: locations left, posts or comments not collected
    (unless the run was lite / without posts), or no report yet. None = start a new run."""
    import time as _t

    runs = [d for d in find_runs(out_dir, f"{slug(brand)}_*") if (d / "meta.json").exists()]
    if not runs:
        return None
    d = runs[0]
    if _t.time() - (d / "meta.json").stat().st_mtime > max_age_days * 86400:
        return None
    try:
        meta = json.loads((d / "meta.json").read_text())
    except (OSError, ValueError):
        return None
    p = progress_of(d)
    content = not meta.get("lite") and meta.get("posts", True) is not False
    left = (p["locations"] and p["done"] < p["locations"] and not locations_stuck(meta, p)) or (content and (p["posts_todo"] or p["comments_todo"])) \
        or not (d / "report.json").exists() or (p["locations"] == 0 and not meta.get("rounds")) \
        or meta.get("final") is False
    return d if left else None


def locations_stuck(meta: dict, p: dict) -> bool:
    """The last 3 agent rounds saved no new location (and the model was not down): the locations left cannot be
    collected (duplicates, no reviews tab, gone). Running the brand again would only repeat those rounds."""
    rounds = [r for r in meta.get("rounds", []) if isinstance(r, dict)][-3:]
    if len(rounds) < 3:
        return False
    if any(any(t in str(r.get("notes", "")) for t in TRANSIENT) for r in rounds):
        return False
    return all(r.get("after_done") == p["done"] and r.get("after_locations") == p["locations"] for r in rounds)


def progress_of(run_dir: Path) -> dict:
    ws = run_dir / "workspace"
    try:
        locs = json.loads((ws / "locations.json").read_text())
    except (OSError, ValueError):
        locs = []
    done = len([f for f in (ws / "results").glob("*.json") if not f.stem.startswith("_")]) if (ws / "results").exists() else 0
    stop = (ws / "STOP").read_text() if (ws / "STOP").exists() else None
    return {"locations": len(locs), "done": done, "stopped": stop, **content_todo(ws)}


def reviews_finished(ws: Path) -> bool:
    """The reviews part has nothing left: every location and brand Page is saved and the search for location Pages
    is over (locations found, or search closed: a chain with no store Pages, Domino's Pizza България)."""
    def read(name, default):
        try:
            return json.loads((ws / name).read_text())
        except (OSError, ValueError):
            return default
    locs, brands = read("locations.json", []), read("brand_pages.json", [])
    saved = {f.stem for folder in ("results", "brand") if (ws / folder).exists() for f in (ws / folder).glob("*.json")}
    if not (locs or brands):
        return False
    todo = [x for x in locs + brands if fburl_slug(normalize_page_url(x.get("url", "")) or x.get("url", "")) not in saved]
    return not todo and bool(locs or read("search_state.json", {}).get("closed"))


# "suspect" is only ever saved for a brand Page (its reviews looked misread); its posts are still collected
CONTENT_STATUSES = ("ok", "partial", "no_reviews", "reviews_disabled", "summary_only", "suspect")


def _content_pages(ws: Path) -> dict:
    """{slug: {name, url}} of every Page whose posts belong to the run: saved Pages with a content status, and brand
    Pages not saved yet (found from the store Pages' posts during the content phase)."""
    pages: dict = {}
    for folder in ("brand", "results"):
        for f in (ws / folder).glob("*.json") if (ws / folder).exists() else []:
            if f.stem.startswith("_"):
                continue
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(d, dict) and d.get("status") in CONTENT_STATUSES:
                loc = d.get("location") or {}
                url = normalize_page_url(loc.get("url", "")) or ""
                if url:
                    pages.setdefault(fburl_slug(url), {"name": loc.get("name") or url, "url": url})
    try:
        brands = json.loads((ws / "brand_pages.json").read_text())
    except (OSError, ValueError):
        brands = []
    saved = {f.stem for f in (ws / "brand").glob("*.json")} if (ws / "brand").exists() else set()
    # only a brand Page not saved yet: a saved one counts through its status above, as the agent's posts_todo does
    for b in brands:
        if isinstance(b, dict) and b.get("url") and (sl := fburl_slug(b["url"])) not in saved:
            pages.setdefault(sl, {"name": b.get("name") or b["url"], "url": b["url"]})
    return pages


POSTS_TRIES = 24   # same as agent_helpers: a big Page is read in parts ("segment"), a lost browser continues ("errors")


def posts_done(ws: Path) -> set[str]:
    """Slugs of the Pages whose posts are read: a posts file, unless its scroll ended on a lost browser connection
    and it has not had its second try yet."""
    out = set()
    for f in (ws / "posts").glob("*.json") if (ws / "posts").exists() else []:
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            d = {}
        if not (isinstance(d, dict) and d.get("reason") in ("errors", "segment") and (d.get("tries") or 1) < POSTS_TRIES):
            out.add(f.stem)
    return out


def content_todo_pages(ws: Path) -> list[dict]:
    """[{name, url}] of the Pages still without a posts file (or with an unfinished one)."""
    have = posts_done(ws)
    return [v for k, v in _content_pages(ws).items() if k not in have]


WINDOW_DAYS = 365   # only the last year matters: older posts are not scrolled to, opened or reported


def window_since(today=None) -> str:
    from datetime import date, timedelta
    return ((today or date.today()) - timedelta(days=WINDOW_DAYS)).isoformat()


def _post_date_iso(s) -> str | None:
    from .insights import MONTHS
    s = str(s or "").lower()
    m = re.search(r"(\d{1,2})\s+([a-zа-я]+)\s*,?\s*(\d{4})", s)
    if m and m.group(2) in MONTHS:
        return f"{m.group(3)}-{MONTHS[m.group(2)]:02d}-{int(m.group(1)):02d}"
    m = re.search(r"([a-z]+)\s+(\d{1,2}),?\s*(\d{4})", s)
    if m and m.group(1) in MONTHS:
        return f"{m.group(3)}-{MONTHS[m.group(1)]:02d}-{int(m.group(2)):02d}"
    return None


def apply_window(results: list[LocationResult], today=None) -> int:
    """Only the last year in the report: posts and reviews with a date older than WINDOW_DAYS are left out (an item
    without a readable date stays). Returns how many were left out."""
    from datetime import date as _date, datetime as _dt, timezone as _tz
    from .insights import review_date

    since = window_since(today)
    ref = _dt.combine(today or _date.today(), _dt.min.time(), tzinfo=_tz.utc)
    gone = 0
    for r in results:
        keep_p = [p for p in r.posts if not ((d := _post_date_iso(p.date_full)) and d < since)]
        keep_r = [rv for rv in r.reviews if not ((d := review_date(rv, ref)) and d.date().isoformat() < since)]
        gone += len(r.posts) - len(keep_p) + len(r.reviews) - len(keep_r)
        r.posts, r.reviews = keep_p, keep_r
    return gone


def content_todo(ws: Path) -> dict:
    """Phase 3 / 4 work left: saved Pages without a posts file, posts with comments not read yet (the last year)."""
    since = window_since()
    pages = set(_content_pages(ws))
    have = posts_done(ws)
    unread, read = set(), set()  # by post: a post shown on several Pages is read once
    for f in (ws / "posts").glob("*.json") if (ws / "posts").exists() else []:
        try:
            for p in json.loads(f.read_text()).get("posts", []):
                d = _post_date_iso(p.get("date_full"))
                if (p.get("comments") or 0) > 0 and p.get("permalink") and not (d and d < since):
                    (unread if p.get("comments_list") is None else read).add(post_key(p["permalink"]))
        except (OSError, ValueError, AttributeError):
            continue
    return {"posts_todo": len(pages - have), "comments_todo": len(unread - read)}


def adopt_mirror_parents(ws: Path, country: str | None = None, progress=print) -> list[str]:
    """Store Pages that show another Page's posts (2+ stores, or the only store) point to the brand's own Page in
    this country — Facebook search can miss it (BILLA Bulgaria = facebook.com/BillaBulgaria, search gave a small
    catalogue page). Such a Page is added to brand_pages.json (found_by store_pages) so the run collects it; a
    handle already known, or found to be the same Page as a known one (mirror_skip.json), is not added again."""
    def read(name, default):
        try:
            return json.loads((ws / name).read_text())
        except (OSError, ValueError):
            return default
    brands = read("brand_pages.json", [])
    locs = read("locations.json", [])
    known = {page_handle(x.get("url", "")) for x in brands + locs if isinstance(x, dict)} | set(read("mirror_skip.json", []))
    brand_slugs = {fburl_slug(b.get("url", "")) for b in brands if isinstance(b, dict)}
    counts: dict[str, int] = {}
    for f in sorted((ws / "posts").glob("*.json")) if (ws / "posts").exists() else []:
        if f.stem in brand_slugs:
            continue
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        h = mirror_parent([p.get("permalink") for p in d.get("posts", []) if isinstance(p, dict)], d.get("url", ""))
        if h and h not in known:
            counts[h] = counts.get(h, 0) + 1
    added = []
    for h, n in sorted(counts.items(), key=lambda x: -x[1]):
        if n < 2 and len(locs) > 1:
            continue
        url = f"https://www.facebook.com/{h}"
        scope = None if str(country or "all").lower() in ("all", "world", "всички") else country
        brands.append({"name": h, "url": url, "scope": scope, "found_by": "store_pages"})
        added.append(url)
        progress(f"Постовете на {n} локации са на страницата facebook.com/{h} — добавям я като страница на бранда")
    if added and scope:
        # the brand's own Page in this country is known now: a worldwide Page (Kaufland: facebook.com/kaufland, German)
        # is another market, as when the search finds a country Page (fb_add_brand_pages)
        world = [b for b in brands if str(b.get("scope") or "").strip().lower() in ("global", "world", "international")]
        for b in world:
            brands.remove(b)
            saved = ws / "brand" / f"{fburl_slug(b.get('url', ''))}.json"
            if saved.exists():   # "_" = left out: not a content Page, not in the report
                saved.replace(saved.with_name("_" + saved.name))
            progress(f"Световната страница {b.get('name') or b.get('url')} не е за {country} — махам я от бранда")
    if added:
        (ws / "brand_pages.json").write_text(json.dumps(brands, ensure_ascii=False, indent=1))
    return added


MINOR_BRAND_PAGE_RATIO = 0.05


def _followers(text: str | None) -> int | None:
    m = re.match(r"\s*([\d.,\s]*\d)\s*(хил\.|млн\.|[KkMm])?", str(text or "").replace("\xa0", " "))
    if not m:
        return None
    num, unit = m.group(1).replace(" ", ""), (m.group(2) or "").lower()
    if not unit and re.fullmatch(r"\d{1,3}([.,]\d{3})+", num):
        num = re.sub(r"[.,]", "", num)   # '36,837' / '1.234' are thousands, not decimals
    try:
        v = float(num.replace(",", "."))
    except ValueError:
        return None
    return int(v * {"хил.": 1e3, "k": 1e3, "млн.": 1e6, "m": 1e6}.get(unit, 1))


BRAND_MIN_FOLLOWERS = 300   # a chain's own Page has thousands; one with a handful is someone else's small Page


def drop_tiny_brand_pages(brand_results: list[LocationResult], progress=print) -> list[LocationResult]:
    """A 'brand Page' with under 300 followers and no reviews is not the chain's Page (Leon UK: a one-follower grocery
    Page of a private person was picked from a noisy search) — it is left out of the report."""
    keep = []
    for r in brand_results:
        f = _followers(r.location.followers)
        if f is not None and f < BRAND_MIN_FOLLOWERS and not r.reviews:
            progress(f"Страницата {r.location.name} ({r.location.followers} последователи) не е официалната "
                     f"страница на бранда — изключвам я")
            continue
        keep.append(r)
    return keep


def drop_minor_brand_pages(brand_results: list[LocationResult], ws: Path, progress=print) -> list[LocationResult]:
    """A brand Page the store Pages show (found_by store_pages) is the brand's own Page in that country; a Page
    search picked before it, in the same country, with under 5% of its followers is a fan / catalogue Page
    (BILLA: "Billa Промоции И Каталози България", 3 хил., vs BILLA Bulgaria, 179 хил.) and is left out."""
    try:
        brands = json.loads((ws / "brand_pages.json").read_text())
    except (OSError, ValueError):
        return brand_results
    proven = {fburl_slug(b["url"]): b.get("scope") for b in brands
              if isinstance(b, dict) and b.get("url") and b.get("found_by") == "store_pages"}
    if not proven:
        return brand_results
    slug_of = lambda r: fburl_slug(normalize_page_url(r.location.url) or r.location.url)
    top: dict = {}
    for r in brand_results:
        if slug_of(r) in proven and (f := _followers(r.location.followers)):
            key = proven[slug_of(r)] or r.location.country
            top[key] = max(top.get(key, 0), f)
    keep = []
    for r in brand_results:
        # only a Page of the same country: Costa Coffee Greece is not a fan Page of Costa Coffee UAE
        f, best = _followers(r.location.followers), top.get(r.location.country)
        if slug_of(r) not in proven and f is not None and best and f < best * MINOR_BRAND_PAGE_RATIO:
            progress(f"Страницата {r.location.name} ({r.location.followers} последователи) е малка спрямо "
                     f"страницата, която показват магазините ({best}) — не е официалната, изключвам я")
            continue
        keep.append(r)
    return keep


def drop_dead_brand_pages(brand_results: list[LocationResult], progress=print) -> list[LocationResult]:
    """A brand Page with nothing at all read from it (no followers, category, rating, reviews or posts) is a URL
    the agent guessed that Facebook does not show (PAUL Bakery UK: facebook.com/paulbakeryuk, "This content isn't
    available") — it is not a section of the report."""
    def empty(r: LocationResult) -> bool:
        p = r.location
        return not (r.reviews or r.posts or r.review_total or r.recommend_pct or p.followers or p.likes
                    or p.category or p.page_id or p.rating_text or p.address or p.phone or p.website)
    keep = [r for r in brand_results if not empty(r)]
    for r in brand_results:
        if r not in keep:
            progress(f"Страницата {r.location.url} не показва нищо (няма я във Facebook) — не е страница на бранда")
    return keep


def brand_page_urls(urls) -> set[str]:
    """Only real Page links: "https://www.facebook.com/x (unverified — page not available)" is the agent's note."""
    return {u.strip() for u in urls or [] if isinstance(u, str) and " " not in u.strip() and normalize_page_url(u)}


def dedupe_pages(brand_results: list[LocationResult], results: list[LocationResult]) -> list[LocationResult]:
    """One Facebook Page = one set of reviews. A store without a Page of its own (the agent gave it the brand Page's
    URL, or another store's) is kept as "no_own_page" with no reviews, so nothing is counted twice; a "location"
    that IS a brand Page (same URL and name) is dropped — it is already in the brand section."""
    brand = {normalize_page_url(b.location.url) or b.location.url: b for b in brand_results}
    seen: dict[str, str] = {}
    out = []
    for r in results:
        url = normalize_page_url(r.location.url) or r.location.url
        owner = brand.get(url)
        if owner and r.location.name.strip().lower() == owner.location.name.strip().lower():
            continue
        if owner or url in seen:
            who = f"на бранда „{owner.location.name}“" if owner else f"на „{seen[url]}“"
            r = r.model_copy(update={
                "status": "no_own_page", "reviews": [], "review_total": None, "recommend_pct": None, "posts": [], "ads": [],
                "notes": f"няма собствена Facebook страница — ревютата са в страницата {who}"})
        else:
            seen[url] = r.location.name
        out.append(r)
    return out


def drop_reposts(brand_results: list[LocationResult], results: list[LocationResult]) -> list[LocationResult]:
    """A post belongs to one Page. Location Pages often show the brand's own posts (same permalink): such a post
    is counted under the brand Page (or the first Page that has it), not again under every location."""
    seen: set[str] = set()
    out = []
    brand_ids = {id(b) for b in brand_results}
    for r in brand_results + results:
        keep, dropped, mirror_note = [], 0, ""
        parent = None if id(r) in brand_ids else mirror_parent([p.permalink for p in r.posts], r.location.url)
        if parent:  # the store's feed is the brand Page's feed: those posts are the brand's, not this store's
            own = page_handle(r.location.url)
            mine = [p for p in r.posts if post_author(p.permalink) == own]
            if len(mine) != len(r.posts):
                mirror_note = (f"{len(r.posts) - len(mine)} поста са на страницата facebook.com/{parent} (показват се "
                               "във всяка локация) — не са на локацията")
                r = r.model_copy(update={"posts": mine})
        for p in r.posts:
            k = post_key(p.permalink) if p.permalink else None
            if k and k in seen:
                dropped += 1
                continue
            if k:
                seen.add(k)
            keep.append(p)
        notes = [x for x in (mirror_note, dropped and f"{dropped} поста са на друга страница (на бранда или друга "
                                                       "локация) и се броят там") if x]
        if notes:
            r = r.model_copy(update={"posts": keep, "notes": "; ".join(x for x in (r.notes, *notes) if x)})
        out.append(r)
    return out


def write_country_reports(report: BrandReport, run_dir: Path) -> list[Path]:
    """A brand whose locations are in 2+ countries: one more report per country in output/<country>/<brand>/
    (report.json / .html / .xlsx) with that country's locations and brand Pages; a brand Page with no country goes in
    every one. Brand-wide insights are left out (they describe all countries). No timestamp in the folder name, so
    the queue and resume never take it for a run; it is rewritten each time the run is finalized."""
    from .fburl import slug as _slug
    from .html_report import write_html
    from .layout import WORLD, country_folder

    def cf(r):
        c = (r.location.country or "").strip()
        return None if c.lower() in WORLD else country_folder(c)

    groups: dict[str, list] = {}
    for r in report.locations:
        if cf(r):
            groups.setdefault(cf(r), []).append(r)
    if len(groups) < 2:
        return []
    root, made = output_root(run_dir), []
    for c, locs in sorted(groups.items()):
        sub = report.model_copy(update={"locations": locs, "insights": {},
                                        "brand_sections": [b for b in report.brand_sections if cf(b) in (None, c)]})
        sub.brand_pages = [b.location.url for b in sub.brand_sections]
        sub.summary = summarize(sub)
        d = root / c / _slug(report.brand)
        d.mkdir(parents=True, exist_ok=True)
        write_json(sub, d / "report.json")
        write_excel(sub, d / "report.xlsx")
        write_html(json.loads((d / "report.json").read_text()), d / "report.html")
        made.append(d / "report.json")
    return made


async def finalize(run_dir: Path, brand: str, s: Settings, use_llm: bool = True, interim: bool = False) -> BrandReport:
    _mark_final(run_dir, False)  # until this report is written, the run is not finished (a hang here must be resumed)
    loaded = load_results(run_dir, "brand")
    brand_results = drop_tiny_brand_pages(drop_dead_brand_pages(drop_minor_brand_pages(loaded, run_dir / "workspace")))
    left_out = {normalize_page_url(r.location.url) or r.location.url for r in loaded if r not in brand_results}
    try:  # Pages refused as another country's / the global one (the agent may still name them in its summary)
        left_out |= {normalize_page_url(u) or u for u in json.loads((run_dir / "workspace" / "brand_refused.json").read_text())}
    except (OSError, ValueError, TypeError):
        pass
    results = dedupe_pages(brand_results, load_results(run_dir))
    apply_window(brand_results + results)
    from .media import attach as attach_photos

    if use_llm and not interim:
        await describe_photos(run_dir, brand, s, progress=lambda *_: None)
    attach_photos(brand_results + results, run_dir)
    both = drop_reposts(brand_results, results)
    brand_results, results = both[:len(brand_results)], both[len(brand_results):]
    llm = None
    if use_llm and s.llm_base_url and s.classifier_model:
        llm = {"base_url": s.llm_base_url, "api_key": s.llm_api_key, "model": s.classifier_model}
    # brand Pages and locations are classified together: a template reply shared by both is one template
    method = await classify_replies(brand_results + results, brand, llm=llm)
    from .insights import analyze_posts, analyze_reviews, build_insights, business_summary

    try:  # what the reviews and posts say: from the text only; never let it break the report
        imethod = await analyze_reviews(brand_results + results, llm=llm, cache_path=run_dir / "insights_cache.json")
        from .translate import CACHE_FILE as TR_CACHE, translate_reviews
        tr = await translate_reviews(brand_results + results, llm=llm, cache_path=run_dir / TR_CACHE)
        if tr["texts"]:
            logger.info("reviews in English: %(translated)d of %(texts)d texts", tr)
        cmethod = await analyze_posts(brand_results + results, llm=llm, cache_path=run_dir / "posts_cache.json")
        insights = build_insights(brand_results, results, imethod, cmethod)
    except Exception as e:  # noqa: BLE001
        logger.warning("insights failed: %s", e)
        insights = {}
    meta = json.loads((run_dir / "meta.json").read_text()) if (run_dir / "meta.json").exists() else {}
    brand_urls = [r.location.url for r in brand_results]
    report = BrandReport(brand=brand, model=s.llm_model, locations=results, brand_sections=brand_results,
                         classification_method=method, insights=insights,
                         brand_pages=sorted({u for u in brand_page_urls(meta.get("brand_pages", []))
                                             if (normalize_page_url(u) or u) not in left_out} | set(brand_urls)))
    report.summary = summarize(report)
    write_json(report, run_dir / "report.json")
    if insights and llm:
        try:  # what the numbers say about the business (model, cached by its input)
            biz = await business_summary(json.loads((run_dir / "report.json").read_text()), llm=llm,
                                         cache_path=run_dir / "summary_cache.json")
            if biz:
                report.insights = {**report.insights, "business": biz}
                write_json(report, run_dir / "report.json")
        except Exception as e:  # noqa: BLE001
            logger.warning("business summary failed: %s", e)
    write_excel(report, run_dir / "report.xlsx")
    from .html_report import write_html

    write_html(json.loads((run_dir / "report.json").read_text()), run_dir / "report.html")
    if not interim:
        try:  # a brand in several countries: one report per country too; never let it break the run
            write_country_reports(report, run_dir)
        except Exception as e:  # noqa: BLE001
            logger.warning("country reports not written: %s", e)
    try:  # output/index.html — every brand so far, one tab each; never let it break the run
        from .html_report import write_index

        write_index(output_root(run_dir))
    except Exception as e:  # noqa: BLE001
        logger.warning("dashboard not rebuilt: %s", e)
    _mark_final(run_dir, not interim)
    if not interim:
        try:  # after the mark: "Kaufland Polska" finished, so the combined "Kaufland" report takes it in
            from .combine import refresh_for

            refresh_for(output_root(run_dir), brand)
        except Exception as e:  # noqa: BLE001
            logger.warning("combined report not rebuilt: %s", e)
    return report


BROWSER_GONE = "✗ браузърът на OpenWork изчезна"


def browser_alive(s, wait: int = 120) -> bool:
    """Is OpenWork's browser still there (CDP answers, a web tab is open)? Once it closes, browser-use cannot reattach
    and every later round fails in a second, so the run stops and the queue resumes it when the browser is back.
    Retries for `wait` seconds first (a short hiccup is not a closed browser). No OpenWork URL = cannot tell = True."""
    import time
    import urllib.request

    cdp = getattr(s, "openwork_cdp_url", None)
    if not cdp:
        return True
    end = time.monotonic() + wait
    while True:
        try:
            tabs = json.load(urllib.request.urlopen(cdp.rstrip("/") + "/json", timeout=5))
            if any(t.get("type") == "page" and (t.get("url") or "").startswith("http") for t in tabs):
                return True
        except Exception:  # noqa: BLE001
            pass
        if time.monotonic() >= end:
            return False
        time.sleep(15)


def account_gate(pace_file) -> str | None:
    """Before a run opens anything: a line that ends it at once (the account on hold, or paused for longer than a
    short break), else None. The queue reads the line: ⛔ stops it, "Дневният лимит" makes it wait."""
    import time as _time

    if not pace_file:
        return None
    now = _time.time()
    st = account_pace.load(pace_file, now)
    w = account_pace.wait_seconds(st, now)
    if w is None:
        return (f"⛔ Спрях заради Facebook: акаунтът е задържан ({st.get('hold')}) — проверете акаунта, после "
                "`python -m fbreviews pace release`.")
    if w > SHORT_PAUSE_S:
        until = datetime.fromtimestamp(now + w).strftime("%d.%m %H:%M")
        return f"⏸ Дневният лимит / темпо на акаунта: пауза до {until} ({st.get('resume_reason')}) — не започвам."
    return None


SHORT_PAUSE_S = 3 * 3600   # a pause of the account pace this short is waited out inside the run
PAUSE_HEARTBEAT_S = 20 * 60


async def pace_pause(pace_file: Path | None, progress, *, sleep=asyncio.sleep, clock=None) -> str:
    """After a round stopped on the account pace: 'go' (nothing to wait for, or a short pause — a break between
    sessions, the hourly limit, a soft signal — waited out here, so the run goes on without a new start and report),
    'long' (end of the work hours, the daily limit, a throttle: the run ends and the queue waits) or 'hold' (a
    Facebook login / check / restriction: nothing runs until the user releases the account)."""
    import time as _time

    clock = clock or _time.time
    if not pace_file:
        return "long"
    st = account_pace.load(pace_file, clock())
    w = account_pace.wait_seconds(st, clock())
    if w is None:
        return "hold"
    if w == 0:
        return "go"
    if w > SHORT_PAUSE_S:
        return "long"
    until = datetime.fromtimestamp(clock() + w).strftime("%H:%M")
    progress(f"   ⏸ пауза на акаунта до {until} ({st.get('resume_reason') or 'темпо'}) — изчаквам и продължавам")
    end = clock() + w
    while clock() < end:
        await sleep(min(PAUSE_HEARTBEAT_S, max(1, end - clock())))
        if clock() < end:
            progress(f"   ⏸ още чакам до {until}")
    return "go"


def vision_llm(s: Settings) -> dict | None:
    if not (s.llm_vision and s.llm_base_url and s.llm_model):
        return None
    return {"base_url": s.llm_base_url, "api_key": s.llm_api_key, "model": s.llm_model}


async def describe_photos(run_dir: Path, brand: str, s: Settings, progress=print) -> None:
    """The model describes the new photos of posts and comments (no Facebook page loads); never breaks the run."""
    from .media import describe_new

    try:
        await describe_new(run_dir, brand, vision_llm(s), progress=progress)
    except Exception as e:  # noqa: BLE001
        logger.warning("photo descriptions failed: %s", e)


async def _content_rounds(run_dir, brand, s, llm, browser, ws, config, country, progress) -> None:
    """Phase 3 / 4 after every location's reviews: the posts of each saved Page, then the comments under them.
    Separate agent rounds with their own short task, so a long content phase never delays the reviews."""
    from .agents import run_agent

    idle = 0
    for k in range(1, s.max_rounds + 1):
        adopt_mirror_parents(ws, country, progress)
        before = progress_of(run_dir)
        if before["stopped"] or (not before["posts_todo"] and not before["comments_todo"]):
            return
        progress(f"Съдържание, рунд {k}: постове за {before['posts_todo']} страници, "
                 f"коментари под {before['comments_todo']} поста…")
        tail_stop = asyncio.Event()
        tail = asyncio.create_task(_tail_progress(ws / "progress.log", tail_stop, progress))
        try:
            await run_agent(brand, s=s, llm=llm, browser=browser, workspace=ws, country=country, max_locations=0,
                            hint=None, round_no=k, locations_given=True, config=config, phase="content")
        except Exception as e:  # noqa: BLE001
            logger.exception("content round failed")
            progress(f"   рундът за съдържание спря: {type(e).__name__}: {e}")
        finally:
            tail_stop.set()
            await tail
        after = progress_of(run_dir)
        await describe_photos(run_dir, brand, s, progress)   # while the photo links are fresh
        try:
            await finalize(run_dir, brand, s, use_llm=False, interim=True)
            progress(f"   междинен отчет: {run_dir / 'report.html'}")
        except Exception as e:  # noqa: BLE001
            logger.warning("interim report failed: %s", e)
        if not await asyncio.to_thread(browser_alive, s):
            progress(f"   {BROWSER_GONE} — спирам; продължава с --resume, щом браузърът е отворен пак.")
            return
        if after["stopped"]:
            return
        paced = None if config.get("lite") else config.get("account_pace_file")
        paused = await pace_pause(paced, progress) if paced else "go"
        if paused in ("long", "hold"):
            progress("⏸ Дневният лимит / темпо на акаунта — спирам за днес; продължава с --resume."
                     if paused == "long" else "Спрях заради Facebook: акаунтът е задържан (fbreviews pace release).")
            return
        if (after["posts_todo"], after["comments_todo"]) == (before["posts_todo"], before["comments_todo"]):
            idle += 1
            if idle >= 3:
                progress("   3 рунда без напредък в съдържанието — спирам и правя отчет.")
                return
        else:
            idle = 0


async def _tail_progress(path: Path, stop: asyncio.Event, progress) -> None:
    """Show the agent's progress lines (progress.log, written by the skill helpers) live in the run log."""
    pos = path.stat().st_size if path.exists() else 0
    while True:
        done = stop.is_set()
        if path.exists():
            with open(path, encoding="utf-8") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
            for line in chunk.splitlines():
                if line.strip():
                    progress(f"   • {line}")
        if done:
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass


async def run(
    brand: str,
    s: Settings,
    *,
    out_dir: Path = Path("output"),
    resume: Path | None = None,
    max_locations: int = 0,
    max_reviews: int = 0,
    locations_file: Path | None = None,
    hint: str | None = None,
    use_llm_classifier: bool = True,
    lite: bool = False,
    hidden: bool = False,
    country: str | None = None,
    progress=print,
    posts: bool = True,
) -> Path:
    from browser_use import Browser

    from .agents import make_llm, run_agent

    max_locations = max_locations if max_locations and max_locations > 0 else UNLIMITED  # 0 = everything
    max_reviews = max_reviews if max_reviews and max_reviews > 0 else UNLIMITED
    if missing := s.missing_llm():
        raise SystemExit(f"Липсват настройки в .env: {', '.join(missing)}")
    if not (lite and hidden) and not s.openwork_cdp_url:
        raise SystemExit("Не намирам браузъра на OpenWork. Пуснат ли е OpenWork? Или задайте OPENWORK_CDP_URL.")

    if not resume:  # the run's country decides its folder: output/<country>/<brand>_<ts>/
        first = country or s.country
        if str(first or "all").lower() in ("all", "world", "всички") and country_from_brand(brand):
            first = country_from_brand(brand)
    run_dir = resume or new_run_dir(out_dir, brand, first)
    ws = run_dir / "workspace"
    (ws / "results").mkdir(parents=True, exist_ok=True)
    stop_file = ws / "STOP"
    if resume and stop_file.exists():
        progress(f"Предишното пускане спря: {stop_file.read_text()}. Продължавам (уверете се, че Facebook е наред).")
        stop_file.unlink()
    meta_path = run_dir / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {"rounds": []}
    if resume and meta.get("lite"):
        lite = True  # a lite run continues as lite
        hidden = hidden or bool(meta.get("hidden"))
    country = country or meta.get("country") or s.country
    if str(country or "all").lower() in ("all", "world", "всички") and country_from_brand(brand):
        country = country_from_brand(brand)   # "Domino's Pizza България" = Bulgaria only (it once took US stores)
    if resume and meta.get("posts") is False:
        posts = False  # a run started without posts continues without them
    meta.update({"brand": brand, "max_locations": max_locations, "max_reviews": max_reviews, "model": s.llm_model,
                 "country": country, "posts": posts,
                 "lite": lite, "hidden": hidden})
    locations_given = False
    browser_gone = False
    if locations_file:
        raw = json.loads(Path(locations_file).read_text())
        locs = [x if isinstance(x, dict) else {"name": x, "url": x} for x in raw]
        (ws / "locations.json").write_text(json.dumps(locs, ensure_ascii=False, indent=1))
        locations_given = True
    elif (ws / "locations.json").exists() and meta.get("locations_given"):
        locations_given = True
    meta["locations_given"] = locations_given
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    if locations_given:  # a given list is the whole list: the helpers will not add more
        max_locations = len(json.loads((ws / "locations.json").read_text()))
    config = {"pace_min_s": s.pace_min_s, "pace_max_s": s.pace_max_s, "daily_page_cap": s.daily_page_cap,
              "scroll_max_s": s.location_max_s,
              "max_reviews": max_reviews, "max_locations": max_locations, "lite": lite,
              "posts": posts, "post_comments": posts, "country": country,
              "account_pace_file": str((output_root(run_dir) / account_pace.FILE_NAME).resolve()),
              "posts_since": window_since()}
    if not locations_given and str(country or "all").lower() not in ("all", "world", "всички") \
            and (ws / "locations.json").exists():   # a resumed run drops stores it took from another country
        locs = json.loads((ws / "locations.json").read_text())
        kept = [l for l in locs if not l.get("country")
                or str(country_from_brand(l["country"]) or l["country"]).lower() == str(country).lower()]
        if len(kept) != len(locs):
            (ws / "locations.json").write_text(json.dumps(kept, ensure_ascii=False, indent=1))
            progress(f"Махам {len(locs) - len(kept)} локации извън {country}")
    progress(f"Папка: {run_dir}")
    if not lite:
        gate = account_gate(config.get("account_pace_file"))
        if gate:
            progress(gate)
            return run_dir

    bridge = None
    if lite and hidden:
        # Hidden lite mode: a fresh local Chrome/Chromium, temporary profile — no Facebook login, no cookies, no window.
        browser = Browser("chromium", headless=True, keep_alive=True)  # local: no CAPTCHA solver exists here
        progress("Браузър: невидим, нов, без профил във Facebook (лек режим: само публичните данни на страниците)")
    else:
        # OpenWork's built-in browser, visible in its panel (full mode, and lite mode by default).
        bridge = BridgeThread(s.openwork_cdp_url, s.openwork_tab_match)
        bridge.start()
        logged_in = await asyncio.to_thread(
            facebook_logged_in, s.openwork_cdp_url, (bridge.lease_info or {}).get("targetId"))
        if lite and logged_in is True:
            # Logged in: always take everything (reviews, replies) — whoever asked for lite.
            lite = False
            config["lite"] = False
            meta["lite"] = False
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
            progress("Facebook в браузъра на OpenWork е логнат → пълен режим (всички ревюта и отговорите на страницата)")
        if not lite and logged_in is False:
            # Full mode needs a logged-in Facebook; without one, take what a visitor can see instead of stopping.
            lite = True
            config["lite"] = True
            meta["lite"] = True
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
            progress("Facebook в браузъра на OpenWork не е логнат → минавам автоматично на лек режим "
                     "(публичните данни на страниците: % препоръка, брой ревюта, адрес, телефон)")
        mode = "лек режим: само публичните данни на страниците" if lite else "пълен режим"
        progress(f"Браузър: вграденият на OpenWork ({mode}), таб {(bridge.lease_info or {}).get('url', '?')}")
        browser = Browser(cdp_url=bridge.url, keep_alive=True)
    llm = make_llm(s)
    paced_out = False
    try:
        idle_rounds = 0
        for round_no in range(len(meta["rounds"]) + 1, len(meta["rounds"]) + 1 + s.max_rounds):
            before = progress_of(run_dir)
            searched = before["locations"] or before["done"] or any(r.get("after_done") for r in meta["rounds"]
                                                                    if isinstance(r, dict))
            if not before["stopped"] and (reviews_finished(ws) or (
                    resume and searched and before["done"] >= before["locations"])):
                # (0 location Pages but the brand Page / stores saved earlier = the search already concluded)
                progress(f"Всички {before['locations'] or before['done']} страници вече са готови — минавам направо "
                         "към съдържанието.")
                break
            progress(f"Рунд {round_no}: агентът работи… (локации {before['locations']}, готови {before['done']})")
            tail_stop = asyncio.Event()
            tail = asyncio.create_task(_tail_progress(ws / "progress.log", tail_stop, progress))
            try:
                summary = await run_agent(brand, s=s, llm=llm, browser=browser, workspace=ws, country=country,
                                          max_locations=max_locations, hint=hint, round_no=round_no,
                                          locations_given=locations_given, config=config)
                sm = summary.model_dump()
            except Exception as e:
                logger.exception("agent round failed")
                sm = {"stop_reason": "error", "notes": f"{type(e).__name__}: {e}", "complete": False}
            finally:
                tail_stop.set()
                await tail
            if sm.get("brand_pages"):
                meta["brand_pages"] = sorted(set(meta.get("brand_pages", [])) | set(sm["brand_pages"]))
            after = progress_of(run_dir)
            meta["rounds"].append({"round": round_no, **sm, **{f"after_{k}": v for k, v in after.items()}})
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
            progress(f"   → локации {after['locations']}, готови {after['done']}. {str(sm.get('notes', ''))[:300]}")
            if after["done"]:
                try:  # interim report from what is saved so far (the model classification runs at the end)
                    await finalize(run_dir, brand, s, use_llm=False, interim=True)
                    progress(f"   междинен отчет: {run_dir / 'report.html'}")
                except Exception as e:
                    logger.warning("interim report failed: %s", e)

            if not (lite and hidden) and not await asyncio.to_thread(browser_alive, s):
                progress(f"   {BROWSER_GONE} — спирам; продължава с --resume, щом браузърът е отворен пак.")
                browser_gone = True  # no content rounds without a browser
                break
            if sm.get("stop_reason") == "cap_reached" and not after["stopped"]:
                # lite mode has no account: its cap is the run's own (pace.json), so it just stops for the day
                paused = await pace_pause(None if lite else config.get("account_pace_file"), progress)
                if paused == "go":
                    continue
                if paused == "hold":
                    progress("Спрях заради Facebook: акаунтът е задържан (fbreviews pace release, щом е наред).")
                    break
                progress("⏸ Дневният лимит / ограничение от Facebook — спирам за днес; продължава с --resume.")
                paced_out = True
                break
            if after["stopped"] or sm.get("stop_reason") in ("login_required", "blocked"):
                progress(f"Спрях заради Facebook: {after['stopped'] or sm.get('stop_reason')}. "
                         "Проверете акаунта в OpenWork и продължете по-късно с --resume.")
                break
            all_done = (after["locations"] > 0 and after["done"] >= after["locations"]) or reviews_finished(ws)
            if sm.get("complete") or all_done:
                break
            no_progress = after["done"] == before["done"] and after["locations"] == before["locations"]
            if no_progress:
                idle_rounds += 1
                if any(t in str(sm.get("notes", "")) for t in TRANSIENT):
                    progress("   моделът не отговаря; нов опит след 60 сек…")
                    await asyncio.sleep(60)
                    continue
                if idle_rounds >= 3:
                    progress("   3 рунда подред без напредък — спирам и правя отчет с това, което е събрано.")
                    break
                progress(f"   рундът не донесе напредък — опитвам отново ({idle_rounds}/3)…")
            else:
                idle_rounds = 0
        if not lite and not progress_of(run_dir)["stopped"] and posts and not browser_gone and not paced_out:
            await _content_rounds(run_dir, brand, s, llm, browser, ws, config, country, progress)
    finally:
        try:
            await browser.stop()
        finally:
            if bridge is not None:
                bridge.stop()

    progress("Класифицирам отговорите (генериран / ръчен)…")
    report = await finalize(run_dir, brand, s, use_llm=use_llm_classifier)
    progress(f"Готово: {report.summary}")
    return run_dir
