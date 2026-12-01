"""Move old flat runs output/<brand>_<ts>/ into output/<country>/<brand>_<ts>/.

Dry run by default (prints what it would move); --apply moves. Refuses while a scrape is running
(output/runs/current.pid points to a live process), unless --skip names the folder that run uses. Never touches output/runs/, queue.txt or index.html.
Run it when the queue is idle, then `python -m fbreviews dashboard` to rebuild output/index.html links.
    .venv/bin/python scripts/move_to_country_folders.py [--apply] [--out output]
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fbreviews.layout import RUN_NAME, country_folder, run_country  # noqa: E402


def running(out: Path) -> int | None:
    try:
        pid = int((out / "runs" / "current.pid").read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def plan(out: Path) -> list[tuple[Path, Path]]:
    moves = []
    for d in sorted(out.iterdir()):
        if d.is_dir() and d.name != "runs" and RUN_NAME.match(d.name) and (d / "meta.json").exists():
            moves.append((d, out / country_folder(run_country(d)) / d.name))
    return moves


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="really move (default: only show)")
    ap.add_argument("--out", type=Path, default=Path("output"))
    ap.add_argument("--skip", action="append", default=[], metavar="DIR",
                    help="leave this run folder where it is (the one being scraped); allows moving the rest while a run goes")
    a = ap.parse_args(argv)
    skip = {Path(x).name for x in a.skip}
    if (pid := running(a.out)) and not skip:
        print(f"REFUSED: a run is going (pid {pid}, {a.out}/runs/current.pid). Try again when the queue is idle.")
        return 2
    moves = [m for m in plan(a.out) if m[0].name not in skip]
    for src, dst in moves:
        if dst.exists():
            print(f"skip (exists): {src} -> {dst}")
            continue
        print(f"{'move' if a.apply else 'would move'}: {src} -> {dst}")
        if a.apply:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
    if not moves:
        print("nothing to move")
    elif not a.apply:
        print("dry run — add --apply to move")
    return 0


if __name__ == "__main__":
    sys.exit(main())
