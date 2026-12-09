"""Photos of the posts and comments: the model looks at every one.

Each photo gets 2-5 words of description (Bulgarian). A photo that says something about the brand itself — its logo
or a rebrand, a new / reopened location or storefront, a menu or price list, a promotion poster, a new product, a
brand event — is also saved next to the report (media/<key>.jpg). Everything else is only described.

The photos are fetched straight from Facebook's image servers (fbcdn) with no cookies: no page load and nothing done
with the account. Their links expire after some days, so the pipeline describes new photos after every content
round. Results are cached by the photo's path (media_cache.json), so no photo is sent to the model twice.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import re
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

KINDS = ("logo", "new_location", "storefront", "menu", "promo", "product", "event", "food", "people", "staff",
         "interior", "other")
IMPORTANT_KINDS = {"logo", "new_location", "storefront", "menu", "promo", "product", "event"}
MAX_SIDE = 768            # the copy sent to the model
FETCH_TIMEOUT = 20
CACHE_FILE, MEDIA_DIR = "media_cache.json", "media"

SYSTEM = """You look at ONE photo from a Facebook post or comment about the brand "{brand}" (for a video or reel: its
cover frame — describe what the video shows). Return only JSON:
{{"important": true|false, "kind": "{kinds}", "description": "2-5 words in Bulgarian"}}
important = true only when the photo says something about the brand itself: its logo or a new look, a new or
reopened location / storefront, a menu or price list, a promotion poster or offer, a new product, a brand event.
Ordinary food or drink shots, people, selfies, memes, stock pictures and screenshots of chats are not important.
description: what is in the photo, 2-5 words, plain Bulgarian (e.g. "нов обект в мол", "лого върху чаша",
"плакат с промоция", "кафе и кроасан"). Never names of private people."""


def image_key(url: str) -> str:
    """One key per photo: the path without the signed query (the same photo comes back with a new signature)."""
    u = urlsplit(str(url or ""))
    return hashlib.sha1(u.path.encode()).hexdigest()[:16]


def _shrink(data: bytes) -> tuple[bytes, str]:
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(data))
        im = im.convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=80)
        return out.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001  (no PIL, or a format it cannot read: send as is)
        return data, "image/jpeg"


def fetch(url: str) -> bytes | None:
    """The photo's bytes from fbcdn, or None (link expired, not a photo, network)."""
    if not re.match(r"^https://[^/]*(fbcdn\.net|fbsbx\.com)/", str(url or "")):
        return None
    try:
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT) as r:
            if not str(r.headers.get("Content-Type", "")).startswith("image/"):
                return None
            return r.read(15 * 1024 * 1024)
    except Exception as e:  # noqa: BLE001
        logger.debug("photo fetch failed: %s", e)
        return None


def _parse(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        d = json.loads(m.group(0) if m else text)
    except (ValueError, TypeError):
        return None
    kind = str(d.get("kind") or "other").strip().lower()
    kind = kind if kind in KINDS else "other"
    words = " ".join(str(d.get("description") or "").split()[:5])
    return {"kind": kind, "important": bool(d.get("important")) and kind in IMPORTANT_KINDS, "description": words}


def collect_urls(ws: Path) -> list[str]:
    """Photo links of every saved post and comment of the run (posts/*.json), newest files first."""
    urls, seen = [], set()
    files = sorted((ws / "posts").glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True) \
        if (ws / "posts").exists() else []
    for f in files:
        try:
            posts = json.loads(f.read_text()).get("posts") or []
        except (OSError, ValueError, AttributeError):
            continue
        for p in posts:
            if not isinstance(p, dict):
                continue
            for u in list(p.get("images") or []) + [u for c in (p.get("comments_list") or []) if isinstance(c, dict)
                                                    for u in (c.get("images") or [])]:
                u = u.get("url") if isinstance(u, dict) else u
                if isinstance(u, str) and u and image_key(u) not in seen:
                    seen.add(image_key(u))
                    urls.append(u)
    return urls


async def describe_new(run_dir: Path, brand: str, llm: dict | None, *, concurrency: int = 3, limit: int | None = None,
                       fetcher=fetch, chat=None, progress=None) -> dict:
    """Describe the photos of the run not described yet. {'described', 'saved', 'unavailable', 'left'}."""
    from .classify import llm_chat
    from .insights import _save_cache_every

    run_dir = Path(run_dir)
    cache_path, media_dir = run_dir / CACHE_FILE, run_dir / MEDIA_DIR
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    except ValueError:
        cache = {}
    todo = [u for u in collect_urls(run_dir / "workspace") if image_key(u) not in cache]
    if limit is not None:
        todo = todo[:limit]
    stats = {"described": 0, "saved": 0, "unavailable": 0, "left": 0}
    if not todo or not llm:
        stats["left"] = len(todo)
        return stats
    if progress:
        progress(f"   снимки: описвам {len(todo)} нови (моделът решава кои са важни за бранда)")
    chat = chat or (lambda messages: llm_chat(llm["base_url"], llm.get("api_key") or "", llm["model"], messages))
    save = _save_cache_every(cache, cache_path)
    sem = asyncio.Semaphore(concurrency)
    system = SYSTEM.format(brand=brand, kinds="|".join(KINDS))

    async def one(url: str) -> None:
        async with sem:
            data = await asyncio.to_thread(fetcher, url)
            k = image_key(url)
            if not data:
                cache[k] = {"unavailable": True}
                stats["unavailable"] += 1
                save()
                return
            small, mime = _shrink(data)
            got = None
            for _ in range(2):
                try:
                    got = _parse(await chat([
                        {"role": "system", "content": system},
                        {"role": "user", "content": [
                            {"type": "text", "text": "The photo:"},
                            {"type": "image_url", "image_url": {
                                "url": f"data:{mime};base64," + base64.b64encode(small).decode()}}]}]))
                    if got:
                        break
                except Exception as e:  # noqa: BLE001
                    logger.warning("photo description failed: %s", e)
            if not got:
                return   # not cached: tried again next time
            if got["important"]:
                media_dir.mkdir(exist_ok=True)
                (media_dir / f"{k}.jpg").write_bytes(data)
                got["file"] = f"{MEDIA_DIR}/{k}.jpg"
                stats["saved"] += 1
            cache[k] = got
            stats["described"] += 1
            save()

    await asyncio.gather(*(one(u) for u in todo))
    save(force=True)
    stats["left"] = sum(1 for u in todo if image_key(u) not in cache)
    if progress:
        progress(f"   снимки: {stats['described']} описани, {stats['saved']} важни запазени, "
                 f"{stats['unavailable']} недостъпни")
    return stats


def attach(results, run_dir: Path) -> None:
    """Put the cached descriptions on the report's posts and comments (url stays; file only for important ones)."""
    try:
        cache = json.loads((Path(run_dir) / CACHE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for r in results:
        for p in r.posts:
            for im in p.images:
                im.update({k: v for k, v in (cache.get(image_key(im.get("url", ""))) or {}).items()})
            for c in p.comments_list or []:
                for im in c.images:
                    im.update({k: v for k, v in (cache.get(image_key(im.get("url", ""))) or {}).items()})
