"""Monday brief: week_moves sizing and build/brief.py rendering. Fixtures only, no network."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scan"))
sys.path.insert(0, str(ROOT / "build"))

import week_moves as wm  # noqa: E402
import brief  # noqa: E402


def _prices(n=600, seed=1, extra_drop=None):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-02", periods=n)
    cols = {}
    for t in ["SPY", "XLK", "TLT", "A", "B", "C", "D", "E", "F"]:
        r = rng.normal(0.0004, 0.01, n)
        if extra_drop and t in extra_drop:
            r[-5:] = extra_drop[t]
        cols[t] = 100 * np.cumprod(1 + r)
    return pd.DataFrame(cols, index=idx)


def test_size_move_extreme_drop_ranks_at_bottom():
    p = _prices(extra_drop={"SPY": -0.03})
    m = wm.size_move(p["SPY"])
    assert m["ret_5d"] < -0.10
    assert m["pct"] < 0.02 and m["pct_abs"] > 0.98
    assert wm.verdict(m["pct_abs"]) in ("very large", "extreme")
    assert m["sigma"] < -2


def test_size_move_short_history_is_unranked_not_filled():
    assert wm.size_move(_prices(n=100)["SPY"]) is None


def test_verdict_bands():
    assert wm.verdict(None) == "unranked"
    assert [wm.verdict(x) for x in (0.1, 0.5, 0.85, 0.96, 0.995)] == \
        ["quiet", "typical", "large", "very large", "extreme"]


def test_theme_index_drops_bad_prints():
    p = _prices()
    p.iloc[-1, p.columns.get_loc("A")] *= 5          # +400% print
    ix, n = wm.theme_index(p, ["A", "B", "C"])
    assert n == 3 and np.isfinite(ix).all()


def test_build_lists_missing_funds_and_thin_themes_unranked():
    p = _prices()
    u = pd.DataFrame({"ticker": list("ABCDEF") + ["XLK"],
                      "sector": ["Tech"] * 6 + ["Tech"],
                      "name": "x", "industry": "y"})
    out = wm.build(p, u)
    assert "XLF" in out["missing"]               # not in the frame: listed, not invented
    assert [r["ticker"] for r in out["groups"]["broad"]] == ["SPY"]
    assert len(out["themes"]) == 1 and out["themes"][0]["n"] == 6
    thin = wm.build(p, u.iloc[:3])
    assert thin["themes"] == []
    assert len(out["sessions"]) == 6


def _fixture_dir(tmp_path):
    p = _prices(extra_drop={"SPY": -0.01})
    u = pd.DataFrame({"ticker": list("ABCDEF"), "sector": "Tech",
                      "name": "x", "industry": "y"})
    (tmp_path / "week_moves.json").write_text(json.dumps(wm.build(p, u)))
    # A poisoned analog file and key must never surface.
    (tmp_path / "analog_days.json").write_text(json.dumps({"analog_edge": "ANALOGSENTINEL"}))
    return tmp_path


def test_render_with_only_week_moves_says_what_is_missing(tmp_path):
    d = _fixture_dir(tmp_path)
    inp = brief.Inputs(d)
    page = brief.render(inp, {}, datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc))
    assert "Monday brief" in page
    assert "Not available: data/econ.json" in page
    assert "ANALOGSENTINEL" not in page
    assert brief.self_contained_problems(page) == []
    assert "nan<" not in page


def test_render_with_nothing_at_all_still_builds(tmp_path):
    page = brief.render(brief.Inputs(tmp_path), {}, datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc))
    assert "Not available" in page and brief.self_contained_problems(page) == []


def test_analog_files_not_in_sources():
    assert not [s for s in brief.SOURCES if "analog" in s or "edge" in s]


def test_self_contained_check_catches_externals():
    bad = "<script src='https://x/y.js'></script>" + "x" * 2500
    assert brief.self_contained_problems(bad)
    assert brief.self_contained_problems("<p>fetch(1)</p>" + "x" * 2500)
    assert brief.self_contained_problems("<style>a{background:url(//cdn/x.png)}</style>" + "x" * 2500)


def test_is_due_window():
    ET = brief.ET
    f = lambda y, m, d, h, mi: datetime(y, m, d, h, mi, tzinfo=ET).astimezone(timezone.utc)
    assert brief.is_due(f(2026, 12, 11, 17, 0))        # Fri after 16:00
    assert brief.is_due(f(2026, 12, 12, 12, 0))        # Sat
    assert brief.is_due(f(2026, 12, 14, 9, 0))         # Mon before 09:30
    assert not brief.is_due(f(2026, 12, 14, 10, 0))    # Mon after open
    assert not brief.is_due(f(2026, 12, 9, 12, 0))     # Wed


def test_history_upsert_and_prior_reading():
    h = brief.upsert_history({}, {"asof": "2026-12-03", "regime": "A"})
    h = brief.upsert_history(h, {"asof": "2026-12-10", "regime": "B"})
    h = brief.upsert_history(h, {"asof": "2026-12-10", "regime": "B2"})   # same day replaces
    assert len(h["readings"]) == 2
    got = brief.prior_reading(h, "2026-12-03")
    assert got is not None
