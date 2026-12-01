"""output/<country>/<brand>_<ts>/ layout, with the old flat output/<brand>_<ts>/ still read."""
import json
import os
import subprocess
import sys
from pathlib import Path

from fbreviews.layout import country_folder, find_runs, output_root
from fbreviews.models import BrandReport
from fbreviews.pipeline import new_run_dir, unfinished_run

ROOT = Path(__file__).resolve().parent.parent


def test_country_folder_names():
    assert country_folder("UK") == "united-kingdom"
    assert country_folder("Bulgaria") == "bulgaria"
    assert country_folder("България") == "bulgaria"
    assert country_folder(None) == country_folder("all") == country_folder("world") == "international"


def test_new_run_under_country_folder(tmp_path):
    d = new_run_dir(tmp_path, "Domino's Pizza", "Bulgaria")
    assert d.parent == tmp_path / "bulgaria" and d.name.startswith("domino-s-pizza_")
    assert (d / "workspace" / "results").is_dir()
    w = new_run_dir(tmp_path, "Zara", None)
    assert w.parent.name == "international"
    (d / "meta.json").write_text(json.dumps({"country": "Bulgaria"}))
    assert output_root(d) == tmp_path and output_root(w) == tmp_path


def _unfinished(d: Path, country=None):
    (d / "workspace" / "results").mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"rounds": [{}], "brand": "Zara", "country": country}))


def test_resume_finds_both_layouts(tmp_path):
    old = tmp_path / "zara_20261101-100000"
    _unfinished(old)
    assert unfinished_run(tmp_path, "Zara") == old            # old flat layout
    assert output_root(old) == tmp_path
    new = tmp_path / "united-kingdom" / "zara_20261102-100000"
    _unfinished(new, "United Kingdom")
    assert unfinished_run(tmp_path, "Zara") == new            # newest wins, new layout
    assert find_runs(tmp_path, "zara_*") == [new, old]
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "x_20261103-100000").mkdir()         # logs folder is never a run
    assert find_runs(tmp_path) == [new, old]


def test_dashboard_lists_both_layouts(tmp_path):
    from fbreviews.html_report import collect_runs, write_index
    from tests.test_offline import _report
    old = tmp_path / "zara_20261101-100000"
    new = tmp_path / "bulgaria" / "lidl_20261102-100000"
    for d, brand in ((old, "Zara"), (new, "Lidl")):
        d.mkdir(parents=True)
        r = _report()
        r.brand = brand
        (d / "report.json").write_text(r.model_dump_json())
        (d / "report.html").write_text("x")
    sets = {s["key"]: s for s in collect_runs(tmp_path)}
    assert set(sets) == {"zara", "lidl"}
    assert sets["lidl"]["path"] == "bulgaria/lidl_20261102-100000"
    assert sets["lidl"]["runs"][0]["href"] == "bulgaria/lidl_20261102-100000/report.html"
    assert sets["zara"]["runs"][0]["href"] == "zara_20261101-100000/report.html"
    html = write_index(tmp_path).read_text()
    assert (tmp_path / "index.html").exists() and "bulgaria/lidl_20261102-100000/report.html" in html


def _migrate(out, *args):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "move_to_country_folders.py"), "--out", str(out), *args],
                          capture_output=True, text=True)


def test_migration_dry_run_apply_and_refuse(tmp_path):
    d = tmp_path / "zara_20261101-100000"
    d.mkdir()
    (d / "meta.json").write_text(json.dumps({"country": "UK"}))
    w = tmp_path / "kfc_20261101-100000"
    w.mkdir()
    (w / "meta.json").write_text(json.dumps({"country": "all"}))
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "current.pid").write_text(str(os.getpid()))   # a live process
    r = _migrate(tmp_path, "--apply")
    assert r.returncode == 2 and "REFUSED" in r.stdout and d.exists()
    (tmp_path / "runs" / "current.pid").write_text("99999999")         # dead
    r = _migrate(tmp_path)
    assert r.returncode == 0 and "would move" in r.stdout and d.exists()
    r = _migrate(tmp_path, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "united-kingdom" / d.name / "meta.json").exists() and not d.exists()
    assert (tmp_path / "international" / w.name).exists()
    assert (tmp_path / "runs" / "current.pid").exists()


def test_migration_can_leave_the_running_runs_folder_in_place(tmp_path):
    import json as _j
    import os as _os
    import importlib.util as iu
    from pathlib import Path as P
    spec = iu.spec_from_file_location("mig", P(__file__).resolve().parents[1] / "scripts" / "move_to_country_folders.py")
    mig = iu.module_from_spec(spec); spec.loader.exec_module(mig)
    out = tmp_path / "output"
    for n in ("a-uk_20261201-010101", "b-uk_20261201-020202"):
        (out / n).mkdir(parents=True)
        (out / n / "meta.json").write_text(_j.dumps({"brand": n, "country": "United Kingdom"}))
    (out / "runs").mkdir()
    (out / "runs" / "current.pid").write_text(str(_os.getpid()))   # a live run
    assert mig.main(["--apply", "--out", str(out)]) == 2               # refused without --skip
    assert mig.main(["--apply", "--out", str(out), "--skip", "b-uk_20261201-020202"]) == 0
    assert (out / "b-uk_20261201-020202").exists() and not (out / "a-uk_20261201-010101").exists()


def test_a_run_without_a_country_goes_where_most_of_its_pages_are(tmp_path):
    import json as _j
    from fbreviews.layout import country_folder, run_country
    d = tmp_path / "krivoto_20261127-003230"; d.mkdir()
    (d / "meta.json").write_text(_j.dumps({"brand": "Кривото", "country": None}))
    loc = lambda c: {"location": {"name": "x", "url": "u", "country": c}}
    (d / "report.json").write_text(_j.dumps({"locations": [loc("Bulgaria")] * 4 + [loc("Greece")]}))
    assert country_folder(run_country(d)) == "bulgaria"
    (d / "report.json").write_text(_j.dumps({"locations": [loc("Bulgaria"), loc("Greece")]}))   # no clear majority
    assert country_folder(run_country(d)) == "international"


def _loc(name, country, brand=False):
    from fbreviews.models import LocationPage, LocationResult
    return LocationResult(location=LocationPage(name=name, url=f"https://www.facebook.com/{name}", country=country),
                          status="ok", is_brand=brand)


def test_a_brand_in_several_countries_gets_one_report_per_country(tmp_path):
    import json as _j
    from fbreviews.models import BrandReport
    from fbreviews.pipeline import write_country_reports
    out = tmp_path / "output"
    run = out / "international" / "costa-coffee_20261127-224243"; run.mkdir(parents=True)
    rep = BrandReport(brand="Costa Coffee",
                      brand_sections=[_loc("costa", None, True), _loc("costaindia", "India", True)],
                      locations=[_loc("leeds", "United Kingdom"), _loc("york", "United Kingdom"),
                                 _loc("delhi", "India"), _loc("nowhere", None)])
    made = write_country_reports(rep, run)
    assert sorted(p.parent.parent.name for p in made) == ["india", "united-kingdom"]
    uk = _j.loads((out / "united-kingdom" / "costa-coffee" / "report.json").read_text())
    assert [l["location"]["name"] for l in uk["locations"]] == ["leeds", "york"]
    assert [b["location"]["name"] for b in uk["brand_sections"]] == ["costa"]          # no country = every report
    india = _j.loads((out / "india" / "costa-coffee" / "report.json").read_text())
    assert [b["location"]["name"] for b in india["brand_sections"]] == ["costa", "costaindia"]
    assert (out / "india" / "costa-coffee" / "report.html").exists()
    assert (out / "india" / "costa-coffee" / "report.xlsx").exists()
    from fbreviews.layout import find_runs
    assert find_runs(out) == [run]                       # the country reports are not runs (queue / resume ignore them)


def test_a_one_country_brand_gets_no_extra_reports(tmp_path):
    from fbreviews.models import BrandReport
    from fbreviews.pipeline import write_country_reports
    run = tmp_path / "output" / "united-kingdom" / "wagamama-uk_20261201-015212"; run.mkdir(parents=True)
    rep = BrandReport(brand="Wagamama UK", locations=[_loc("a", "United Kingdom"), _loc("b", None)])
    assert write_country_reports(rep, run) == []


def test_excel_drops_control_characters_instead_of_failing(tmp_path):
    from fbreviews.export import write_excel
    from fbreviews.models import BrandReport, Post
    r = _loc("fornetti", "Romania")
    r = r.model_copy(update={"posts": [Post(text="Hot dog-ul\x0b despre\x01 care")]})
    write_excel(BrandReport(brand="Fornetti", locations=[r]), tmp_path / "r.xlsx")
    assert (tmp_path / "r.xlsx").exists()
