"""English next to the original for the reviews (and the replies under them) — by the model, after collection.

No Facebook activity: Facebook's own "See translation" would be one more click and request per review. Only the
reviews are translated (not posts or post comments). Cache: translations_cache.json in the run folder, keyed by the
text itself, so a text is translated once and a rerun costs nothing.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

CACHE_FILE = "translations_cache.json"
SYSTEM = (
    "You translate Facebook reviews of a business and the replies under them into English. Input: JSON "
    '{"items": [{"id", "text"}]}. Return JSON {"items": [{"id", "en"}]} with one item per input id. Translate '
    "faithfully: keep the meaning, tone, names, numbers and emoji; add nothing, explain nothing, do not correct the "
    "writer. Text written in Latin letters for another language (Bulgarian 'shliokavica' etc.) is translated too. If "
    "a text is already English, return it unchanged.")


def _key(text: str) -> str:
    return hashlib.sha1(text.strip().encode("utf-8")).hexdigest()[:20]


def _plain_english(text: str) -> bool:
    """Obviously English already (ASCII letters and common English words): no need to ask the model."""
    t = text.strip()
    if not t or re.search(r"[^\x00-\x7f’‘“”–—…€£]", t):
        return False
    words = re.findall(r"[a-z']+", t.lower())
    common = {"the", "and", "is", "was", "very", "good", "great", "food", "service", "staff", "place", "not", "but",
              "with", "for", "this", "they", "we", "it", "to", "of", "my", "you", "are", "have", "had", "best"}
    return len(words) >= 3 and sum(w in common for w in words) / len(words) >= 0.2


async def _batch(items: list[dict], *, base_url: str, api_key: str, model: str) -> dict[int, str]:
    from .classify import _parse_json, llm_chat

    msg = json.dumps({"items": items}, ensure_ascii=False)
    for attempt in range(3):
        try:
            data = _parse_json(await llm_chat(base_url, api_key, model, [
                {"role": "system", "content": SYSTEM}, {"role": "user", "content": msg}]))
            return {int(x["id"]): str(x["en"]).strip() for x in data.get("items", [])
                    if isinstance(x, dict) and "id" in x and x.get("en")}
        except Exception as e:  # malformed JSON, transient server error
            logger.warning("translation batch failed (attempt %d): %s", attempt + 1, e)
            await asyncio.sleep(2 * (attempt + 1))
    return {}


async def translate_reviews(results, *, llm: dict | None, cache_path: Path | None = None, batch_size: int = 25,
                            concurrency: int = 4) -> dict:
    """Set text_en on every review and every reply under a review that has text. Returns counts."""
    from .insights import _save_cache_every

    cache: dict[str, str] = {}
    if cache_path and cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except ValueError:
            cache = {}
    items = [x for res in results for rv in res.reviews for x in [rv, *rv.replies] if (x.text or "").strip()]
    todo: dict[str, str] = {}
    for x in items:
        k = _key(x.text)
        if k in cache or k in todo:
            continue
        if _plain_english(x.text):
            cache[k] = x.text.strip()
        elif llm:
            todo[k] = x.text.strip()
    if todo and llm:
        sem = asyncio.Semaphore(concurrency)
        save = _save_cache_every(cache, cache_path)
        pairs = list(todo.items())

        async def run(chunk):
            async with sem:
                got = await _batch([{"id": i, "text": t[:2000]} for i, (_, t) in enumerate(chunk)], **llm)
            for i, (k, _) in enumerate(chunk):
                if i in got:
                    cache[k] = got[i]
            save()

        await asyncio.gather(*(run(pairs[j:j + batch_size]) for j in range(0, len(pairs), batch_size)))
    done = 0
    for x in items:
        en = cache.get(_key(x.text))
        x.text_en = en
        done += en is not None
    if cache_path:
        cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return {"texts": len(items), "translated": done, "left": len(items) - done}
