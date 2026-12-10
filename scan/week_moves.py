"""
week_moves.py — the last five sessions, each move sized against its own history.

Feeds the Monday brief (build/brief.py). Written by ci_scan.py from the price
frame it has already downloaded, so it costs no extra download, and published
as data/week_moves.json like every other artifact here.

For every index / sector / cross-asset fund in the universe, and for every
theme (equal-weight over its universe members), it records:

  ret_5d     the move over the last five sessions (close to close)
  pct_abs    where |ret_5d| ranks among the same instrument's own five-session
             moves over the downloaded history (three years in CI), 0..1
  pct        where the signed move ranks (0 = worst five sessions on record)
  sigma      ret_5d over the year-before-the-week daily vol scaled to five days
  prior_5d   the five sessions before those, for week-over-week context

A move is never shown bare: the brief prints the percentile as its handle.

No look-ahead and no analog days: every figure is the instrument's own past.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

WINDOW = 5
MIN_HISTORY = 250          # sessions of five-day moves needed to rank a move
MIN_THEME_NAMES = 5        # a theme thinner than this is not ranked
DAILY_CLIP = 0.5           # a single-day |return| above this is a bad print

# Display groups. Every ticker here is in scan/universe_ci.csv (checked
# 2026-12-10); one that is missing from a run's prices is listed as missing,
# never filled.
GROUPS = {
    "broad": [
        ("SPY", "S&P 500"), ("RSP", "S&P 500 equal weight"), ("QQQ", "Nasdaq-100"),
        ("DIA", "Dow"), ("IWM", "Russell 2000"),
    ],
    "sector": [
        ("XLK", "Technology"), ("XLC", "Communication Services"),
        ("XLY", "Consumer Discretionary"), ("XLP", "Consumer Staples"),
        ("XLF", "Financials"), ("XLV", "Health Care"), ("XLI", "Industrials"),
        ("XLE", "Energy"), ("XLB", "Materials"), ("XLU", "Utilities"),
        ("XLRE", "Real Estate"), ("SMH", "Semiconductors"),
        ("KRE", "Regional banks"), ("XBI", "Biotech (equal weight)"),
        ("ITB", "Homebuilders"),
    ],
    "cross": [
        ("TLT", "20+ yr Treasuries"), ("IEF", "7-10 yr Treasuries"),
        ("LQD", "IG corporates"), ("HYG", "High yield"), ("GLD", "Gold"),
        ("USO", "Crude oil"), ("UUP", "US dollar"), ("EFA", "Developed ex-US"),
        ("EEM", "Emerging markets"),
    ],
}


def _rank(hist: pd.Series, x: float) -> float:
    """Share of hist below x, ties counted half (mid-rank percentile)."""
    h = hist.to_numpy()
    return float(((h < x).sum() + 0.5 * (h == x).sum()) / len(h))


def size_move(close: pd.Series, window: int = WINDOW) -> dict | None:
    """One instrument's last `window`-session move against its own history.

    Returns None when there is not enough history to rank the move honestly.
    """
    s = close.dropna()
    s = s[s > 0]
    if len(s) < MIN_HISTORY + 2 * window + 1:
        return None
    r = s.pct_change(window)
    cur = float(r.iloc[-1])
    # Ranked against every earlier five-session move, the current one excluded.
    hist = r.iloc[:-1].dropna()
    if len(hist) < MIN_HISTORY or not math.isfinite(cur):
        return None
    daily = s.pct_change().dropna()
    base = daily.iloc[-(252 + window):-window]       # the year before the week
    vol = float(base.std()) if len(base) > 20 else float("nan")
    sigma = cur / (vol * math.sqrt(window)) if vol and math.isfinite(vol) else None
    prior = r.iloc[-1 - window]
    return {
        "ret_5d": round(cur, 5),
        "pct": round(_rank(hist, cur), 4),
        "pct_abs": round(_rank(hist.abs(), abs(cur)), 4),
        "sigma": round(sigma, 2) if sigma is not None and math.isfinite(sigma) else None,
        "prior_5d": round(float(prior), 5) if pd.notna(prior) else None,
        "n_hist": int(len(hist)),
        "close": round(float(s.iloc[-1]), 4),
    }


def theme_index(prices: pd.DataFrame, members: list[str]) -> tuple[pd.Series, int]:
    """Equal-weight daily-rebalanced index of `members` (base 1.0).

    Daily returns beyond +/-50% are dropped as bad prints rather than allowed
    to swing a thin theme. Returns (index, members priced on the last day).
    """
    cols = [c for c in members if c in prices.columns]
    if not cols:
        return pd.Series(dtype=float), 0
    rets = prices[cols].pct_change(fill_method=None)
    rets = rets.where(rets.abs() <= DAILY_CLIP)
    ew = rets.mean(axis=1, skipna=True).dropna()
    idx = (1 + ew).cumprod()
    n_last = int(prices[cols].iloc[-1].notna().sum())
    return idx, n_last


def build(prices: pd.DataFrame, universe: pd.DataFrame | None = None,
          now: datetime | None = None) -> dict:
    """The week_moves.json payload from a wide close frame (dates x tickers)."""
    prices = prices.sort_index()
    idx = pd.to_datetime(prices.index)
    sessions = [d.strftime("%Y-%m-%d") for d in idx[-(WINDOW + 1):]]
    out = {
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "as_of": sessions[-1] if sessions else None,
        "window": WINDOW,
        # The base close and the five sessions after it.
        "sessions": sessions,
        "history_from": idx[0].strftime("%Y-%m-%d") if len(idx) else None,
        "groups": {},
        "missing": [],
    }
    for group, items in GROUPS.items():
        rows = []
        for tk, label in items:
            m = size_move(prices[tk]) if tk in prices.columns else None
            if m is None:
                out["missing"].append(tk)
                continue
            rows.append({"ticker": tk, "label": label, **m})
        out["groups"][group] = rows

    themes = []
    if universe is not None and len(universe) and "sector" in universe.columns:
        u = universe.dropna(subset=["sector"])
        etfs = {tk for items in GROUPS.values() for tk, _ in items}
        for sector, grp in u.groupby("sector"):
            members = [t for t in grp["ticker"].astype(str) if t not in etfs]
            ix, n_last = theme_index(prices, members)
            if n_last < MIN_THEME_NAMES or ix.empty:
                continue
            m = size_move(ix)
            if m is None:
                continue
            m.pop("close", None)
            # Breadth inside the theme over the same five sessions.
            cols = [c for c in members if c in prices.columns]
            r5 = prices[cols].iloc[-1] / prices[cols].iloc[-1 - WINDOW] - 1
            r5 = r5.dropna()
            themes.append({"theme": str(sector), "n": int(len(r5)),
                           "up": int((r5 > 0).sum()), **m})
    themes.sort(key=lambda r: r["ret_5d"], reverse=True)
    out["themes"] = themes
    return out


def verdict(pct_abs: float | None) -> str:
    """Words for a move's size against its own history (|move| percentile)."""
    if pct_abs is None:
        return "unranked"
    if pct_abs >= 0.99:
        return "extreme"
    if pct_abs >= 0.95:
        return "very large"
    if pct_abs >= 0.80:
        return "large"
    if pct_abs >= 0.40:
        return "typical"
    return "quiet"


if __name__ == "__main__":     # local preview: python scan/week_moves.py prices.pkl
    import json
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    p = pd.read_pickle(sys.argv[1])
    u = pd.read_csv(Path(__file__).parent / "universe_ci.csv")
    u["ticker"] = u["ticker"].str.upper().str.strip()
    payload = build(p, u)
    (root / "data" / "week_moves.json").write_text(json.dumps(payload, indent=1))
    print(payload["as_of"], len(payload["themes"]), "themes; missing:", payload["missing"])
