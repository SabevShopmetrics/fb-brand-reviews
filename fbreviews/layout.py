"""Where brand runs live under output/.

New layout: output/<country>/<brand-slug>_<timestamp>/   (country = readable slug, e.g. united-kingdom; the whole
world or unknown -> international). Old flat layout output/<brand-slug>_<timestamp>/ is still read everywhere, so
runs started before the change keep working. The dashboard stays at output/index.html.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .fburl import country_from_brand, slug

RUN_NAME = re.compile(r"^(?P<slug>.+)_(?P<ts>\d{8}-\d{6})$")
WORLD = ("", "all", "world", "всички", "international", "none")


def country_folder(country: str | None) -> str:
    """'UK' / 'United Kingdom' -> 'united-kingdom'; None / 'all' -> 'international'."""
    c = str(country or "").strip()
    if c.lower() in WORLD:
        return "international"
    return slug(country_from_brand(c) or c)


def run_country(run_dir: Path) -> str | None:
    """The run's country: meta.json, else (no country set) the country of most of its saved Pages (>= 60%)."""
    try:
        c = json.loads((Path(run_dir) / "meta.json").read_text()).get("country")
    except (OSError, ValueError):
        c = None
    if str(c or "").strip().lower() not in WORLD:
        return c
    try:
        r = json.loads((Path(run_dir) / "report.json").read_text())
    except (OSError, ValueError):
        return c
    seen = [((x.get("location") or {}).get("country") or "").strip()
            for x in (r.get("brand_sections") or []) + (r.get("locations") or []) if isinstance(x, dict)]
    seen = [x for x in seen if x]
    if seen:
        top = max(set(seen), key=seen.count)
        if seen.count(top) >= 0.6 * len(seen):
            return top
    return c


def output_root(run_dir: Path) -> Path:
    """output/ for a run folder of either layout."""
    p = Path(run_dir).parent
    if p.name == country_folder(run_country(run_dir)) or p.name == "international":
        return p.parent
    return p


def find_runs(out_dir: Path, pattern: str = "*") -> list[Path]:
    """Run folders matching '<pattern>' (e.g. 'zara_*') in both layouts, newest name first."""
    out = Path(out_dir)
    found = [d for d in (*out.glob(pattern), *out.glob(f"*/{pattern}"))
             if d.is_dir() and RUN_NAME.match(d.name) and d.parent.name != "runs"]
    return sorted(set(found), key=lambda d: d.name, reverse=True)
