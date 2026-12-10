"""
CI scan — self-contained port of market_condition_scan.py for GitHub Actions.
Downloads price history from yfinance, computes features in-memory,
runs the same analog-matching + edge calculation, and writes:
  data/market_signals.csv
  data/theme_summary.csv
  data/spy_state.json
"""
import json
import os
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).parent))
import regime_measures as rm  # noqa: E402  (rules + card measurements, shared with build/)

warnings.filterwarnings("ignore")

ROOT      = Path(__file__).parent.parent
DATA_DIR  = ROOT / "data"
UNIV_FILE = Path(__file__).parent / "universe_ci.csv"

# ── Parameters (mirror market_condition_scan.py) ──────────────────────────────
MIN_EDGE           = 0.05
STABILITY_VOL_LIMIT = 0.05
SIMILAR_DAY_COUNT  = 30
EXCLUDE_RECENT_DAYS = 30
MIN_OBSERVATIONS   = 5
HORIZONS           = {"5d": 5, "20d": 20, "60d": 60, "120d": 120}
LOOKBACK_YEARS     = 3          # years of price history to download
BATCH_SIZE         = 200        # tickers per yfinance batch
RETRY_DELAY        = 5          # seconds between retries
MIN_PRICE          = 5.0        # LPL compliance: exclude stocks below this price
PRICE_HISTORY_FRAC = 0.90       # fraction of price history that must be above MIN_PRICE

import re as _re
_LEV_RE = _re.compile(
    r'\b[23]x\b'
    r'|direxion'
    r'|ultrapro'
    r'|proshares\s+ultra'
    r'|proshares\s+short'
    r'|microsectors'
    r'|graniteshares'
    r'|t-rex\s+\d'
    r'|\bleveraged\b'
    r'|\binverse\b'
    r'|daily\s+(bull|bear)'
    r'|daily\s+target'
    r'|\bvix\s+(?:short|mid|long)-term\s+futures\b'  # VIX futures ETNs (VXX, VIXM, etc.)
    r'|\bs&p\s+500\s+vix\b',
    _re.IGNORECASE,
)

def _is_leveraged(name) -> bool:
    """Return True if the ticker name indicates a leveraged or inverse product."""
    if not name or not isinstance(name, str) or name != name:  # NaN check
        return False
    return bool(_LEV_RE.search(name))


def _download_batch(tickers: list[str], period: str,
                    include_volume: bool = False):
    """Download OHLCV for a batch.

    Returns Close DataFrame normally; returns (Close, Volume) when
    include_volume=True.
    """
    for attempt in range(3):
        try:
            raw = yf.download(
                tickers,
                period=period,
                auto_adjust=True,
                progress=False,
                threads=True,
            )
            if raw.empty:
                return (pd.DataFrame(), pd.DataFrame()) if include_volume else pd.DataFrame()
            # yfinance returns MultiIndex columns when len(tickers) > 1
            if isinstance(raw.columns, pd.MultiIndex):
                close  = raw["Close"]
                volume = raw["Volume"] if include_volume else None
            else:
                close  = raw[["Close"]].rename(columns={"Close": tickers[0]})
                volume = raw[["Volume"]].rename(columns={"Volume": tickers[0]}) if include_volume else None
            if include_volume:
                return close, volume
            return close
        except Exception as e:
            print(f"  Batch attempt {attempt+1} failed: {e}", flush=True)
            time.sleep(RETRY_DELAY)
    return (pd.DataFrame(), pd.DataFrame()) if include_volume else pd.DataFrame()


def download_prices(tickers: list[str],
                    return_volumes: bool = False):
    """Download close prices for all tickers in batches.

    Returns wide Close DataFrame.  When return_volumes=True, returns
    (prices, volumes) tuple where volumes is a matching wide DataFrame of
    daily traded volume.
    """
    period = f"{LOOKBACK_YEARS}y"
    close_frames  = []
    volume_frames = []
    total = len(tickers)
    for i in range(0, total, BATCH_SIZE):
        batch = tickers[i : i + BATCH_SIZE]
        print(f"  Downloading {i+1}–{min(i+BATCH_SIZE, total)} / {total} ...", flush=True)
        if return_volumes:
            chunk_c, chunk_v = _download_batch(batch, period, include_volume=True)
        else:
            chunk_c = _download_batch(batch, period)
            chunk_v = pd.DataFrame()
        if not chunk_c.empty:
            close_frames.append(chunk_c)
        if return_volumes and not chunk_v.empty:
            volume_frames.append(chunk_v)
    if not close_frames:
        raise RuntimeError("No price data downloaded")
    prices = pd.concat(close_frames, axis=1)
    prices = prices.loc[:, ~prices.columns.duplicated()]
    if return_volumes:
        volumes = pd.concat(volume_frames, axis=1) if volume_frames else pd.DataFrame()
        volumes = volumes.loc[:, ~volumes.columns.duplicated()]
        return prices, volumes
    return prices


def compute_features(prices: pd.DataFrame) -> pd.DataFrame:
    """
    Compute rolling features matching the features table schema:
      return_5, return_20, volatility (20d realized), drawdown (60d)
    Returns long-format DataFrame: ticker, date, return_5, return_20, volatility, drawdown, close
    """
    rows = []
    for ticker in prices.columns:
        s = prices[ticker].dropna()
        if len(s) < 130:
            continue
        ret = s.pct_change()
        r5  = s.pct_change(5)
        r20 = s.pct_change(20)
        vol = ret.rolling(20).std()
        # 60-day drawdown: (price / rolling 60d max) - 1
        roll_max = s.rolling(60, min_periods=1).max()
        dd = s / roll_max - 1

        df_t = pd.DataFrame({
            "ticker":    ticker,
            "date":      s.index,
            "close":     s.values,
            "return_5":  r5.values,
            "return_20": r20.values,
            "volatility":vol.values,
            "drawdown":  dd.values,
        })
        rows.append(df_t.dropna())
    if not rows:
        raise RuntimeError("No features computed")
    return pd.concat(rows, ignore_index=True)


def run_scan(df: pd.DataFrame, sectors_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Identical logic to market_condition_scan.py.
    df: long-format features + close
    sectors_df: ticker, sector, industry, name
    Returns (market_signals, theme_summary)
    """
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values(["ticker", "date"])

    spy = df[df["ticker"] == "SPY"].copy().sort_values("date")
    if len(spy) < 150:
        raise RuntimeError("Not enough SPY history")

    today = spy.iloc[-1]
    current_vector = today[["return_5", "return_20", "volatility", "drawdown"]].values.astype(float)
    print(f"\nSPY state: ret5={today.return_5:.4f} ret20={today.return_20:.4f} "
          f"vol={today.volatility:.4f} dd={today.drawdown:.4f}", flush=True)

    # Z-score normalise each feature across SPY history so all four dimensions
    # contribute equally regardless of their raw scale, then take the closest
    # SIMILAR_DAY_COUNT past sessions. Lives in regime_measures.analog_days so the
    # Regime card's Reversal figure is measured on exactly these days; the code
    # moved verbatim and tests/test_regime_rules.py pins it against the original.
    similar_days = rm.analog_days(spy, SIMILAR_DAY_COUNT, EXCLUDE_RECENT_DAYS)
    similar_dates = set(similar_days["date"])
    print(f"Found {len(similar_dates)} analog dates", flush=True)

    # Forward returns
    for label, days in HORIZONS.items():
        df[f"future_return_{label}"] = (
            df.groupby("ticker")["close"].shift(-days) / df["close"] - 1
        )

    # Volatility filter
    vol_by_ticker  = df.groupby("ticker")["volatility"].median()
    stable_tickers = set(vol_by_ticker[vol_by_ticker < STABILITY_VOL_LIMIT].index)

    # Price filter (LPL compliance): current price > $5 AND ≥90% of history > $5
    current_prices = df.groupby("ticker")["close"].last()
    frac_above     = df.groupby("ticker")["close"].apply(lambda s: (s > MIN_PRICE).mean())
    price_ok = set(
        current_prices[
            (current_prices > MIN_PRICE) &
            (frac_above.reindex(current_prices.index, fill_value=0) >= PRICE_HISTORY_FRAC)
        ].index
    )
    eligible = stable_tickers & price_ok
    print(f"  Eligible tickers after vol+price filter: {len(eligible)} "
          f"(removed {len(stable_tickers) - len(eligible)} below-$5)", flush=True)

    filtered = df[df["date"].isin(similar_dates)].copy()
    filtered = filtered[filtered["ticker"].isin(eligible)]

    all_signals = []
    all_themes  = []

    # SPY rows carry the same future_return_{label} columns; used below to align
    # SPY's forward return to each analog date for the Hit(alpha) column.
    spy_rows = df[df["ticker"] == "SPY"]

    # Episode ids for the (shared) analog dates: adjacent analog days are the
    # same regime spell with near-identical forward windows, so runs within ~14
    # calendar days collapse into one episode for the de-clustered hit trio.
    EPISODE_GAP_CAL = 14
    _sorted_analog = sorted(similar_dates)
    ep_map, _eid = {}, 0
    for _i, _d in enumerate(_sorted_analog):
        if _i and (_d - _sorted_analog[_i - 1]).days > EPISODE_GAP_CAL:
            _eid += 1
        ep_map[_d] = _eid

    for label in HORIZONS:
        future_col = f"future_return_{label}"
        hf = filtered.dropna(subset=[future_col]).copy()
        counts = hf.groupby("ticker")[future_col].count()
        valid  = counts[counts >= MIN_OBSERVATIONS].index
        hf = hf[hf["ticker"].isin(valid)]

        baseline    = df.dropna(subset=[future_col]).groupby("ticker")[future_col].median()
        conditional = hf.groupby("ticker")[future_col].median()
        edge        = (conditional - baseline).dropna()

        # SPY's forward return at this horizon, keyed by date, so each analog
        # observation can be compared to SPY over the SAME window (Hit alpha).
        spy_fr_by_date = spy_rows.set_index("date")[future_col]
        hf["_spy_fr"]  = hf["date"].map(spy_fr_by_date)

        # Empirical distribution per ticker from the analog returns, plus the
        # Hit trio (edge/alpha/self) over the same analog-day sample. Additive
        # only — edge, hit_rate, selection and every existing column are
        # unchanged; hit_alpha/hit_self are two new columns appended alongside.
        dist_records = []
        for tkr, grp in hf.groupby("ticker"):
            g = grp[future_col].dropna()
            base_med = baseline.get(tkr)
            _has_base = base_med is not None and not pd.isna(base_med)
            hit_self = float((g > base_med).mean()) if _has_base else np.nan
            pair = grp[[future_col, "_spy_fr"]].dropna()
            hit_alpha = (float((pair[future_col] > pair["_spy_fr"]).mean())
                         if len(pair) else np.nan)
            # De-clustered hit trio: collapse the ticker's analog rows into
            # episodes (shared ep_map), represent each by its median outcome,
            # and take the hit over episodes. n_episodes is the independent-ish
            # sample size next to the raw n_obs.
            gg = grp.dropna(subset=[future_col]).copy()
            gg["_ep"] = gg["date"].map(ep_map)
            ep_fr = gg.groupby("_ep")[future_col].median()
            n_ep = int(len(ep_fr))
            hit_dc = float((ep_fr.values > 0).mean()) if n_ep else np.nan
            hit_self_dc = float((ep_fr.values > base_med).mean()) if (n_ep and _has_base) else np.nan
            gpa = gg.dropna(subset=["_spy_fr"])
            if len(gpa):
                ep_al = (gpa[future_col] - gpa["_spy_fr"]).groupby(gpa["_ep"]).median()
                hit_alpha_dc = float((ep_al.values > 0).mean()) if len(ep_al) else np.nan
            else:
                hit_alpha_dc = np.nan
            dist_records.append({
                "ticker":       tkr,
                "p10":          float(g.quantile(0.10)),
                "p25":          float(g.quantile(0.25)),
                "p50":          float(g.quantile(0.50)),
                "p75":          float(g.quantile(0.75)),
                "p90":          float(g.quantile(0.90)),
                "hit_rate":     float((g > 0).mean()),
                "hit_alpha":    round(hit_alpha, 3) if not pd.isna(hit_alpha) else np.nan,
                "hit_self":     round(hit_self, 3) if not pd.isna(hit_self) else np.nan,
                "hit_rate_dc":  round(hit_dc, 3) if not pd.isna(hit_dc) else np.nan,
                "hit_alpha_dc": round(hit_alpha_dc, 3) if not pd.isna(hit_alpha_dc) else np.nan,
                "hit_self_dc":  round(hit_self_dc, 3) if not pd.isna(hit_self_dc) else np.nan,
                "n_obs":        int(len(g)),
                "n_episodes":   n_ep,
            })
        dist_stats = pd.DataFrame(dist_records)

        results = edge.sort_values(ascending=False).reset_index()
        results.columns = ["ticker", "edge"]
        results["horizon"] = label
        results = results.merge(dist_stats, on="ticker", how="left")

        if not results.empty:
            pct_cut = results["edge"].quantile(0.95)
            strong  = results[(results["edge"] >= pct_cut) & (results["edge"] >= MIN_EDGE)].copy()
        else:
            strong = pd.DataFrame(columns=["ticker", "edge", "horizon",
                                            "p10", "p25", "p50", "p75", "p90",
                                            "hit_rate", "hit_alpha", "hit_self",
                                            "hit_rate_dc", "hit_alpha_dc", "hit_self_dc",
                                            "n_obs", "n_episodes"])

        strong = strong.merge(sectors_df[["ticker","sector","industry","name"]], on="ticker", how="left")
        strong["sector"] = strong["sector"].fillna("Unknown")
        all_signals.append(strong)

        if not strong.empty:
            theme = (
                strong.groupby("sector")
                .agg(count=("ticker","count"), avg_edge=("edge","mean"), max_edge=("edge","max"))
                .reset_index()
            )
            theme["horizon"] = label
            all_themes.append(theme)
        print(f"  {label}: {len(strong)} signals", flush=True)

    market_signals = pd.concat(all_signals, ignore_index=True) if all_signals else pd.DataFrame()
    theme_summary  = pd.concat(all_themes,  ignore_index=True) if all_themes  else pd.DataFrame()

    if not market_signals.empty:
        market_signals = market_signals.sort_values(["horizon","edge"], ascending=[True,False])
    if not theme_summary.empty:
        theme_summary = theme_summary.sort_values(["horizon","avg_edge"], ascending=[True,False])

    # Compute beta vs SPY from full price history in df
    if not market_signals.empty:
        spy_ret = (
            df[df["ticker"] == "SPY"].sort_values("date")
            .set_index("date")["close"].pct_change().dropna()
        )
        spy_var = spy_ret.var()
        if spy_var > 0:
            betas = {}
            for tkr in market_signals["ticker"].unique():
                tkr_ret = (
                    df[df["ticker"] == tkr].sort_values("date")
                    .set_index("date")["close"].pct_change().dropna()
                )
                common = tkr_ret.index.intersection(spy_ret.index)
                if len(common) >= 60:
                    t = tkr_ret.loc[common]
                    s = spy_ret.loc[common]
                    betas[tkr] = round(float(np.cov(t.values, s.values)[0, 1] / spy_var), 2)
            market_signals = market_signals.copy()
            market_signals["beta"] = market_signals["ticker"].map(betas)

    return market_signals, theme_summary


# ── Cross-asset tickers ───────────────────────────────────────────────────────
CROSS_ASSET = {
    "TLT":  ("10Y+ Treasuries",  "rates"),
    "HYG":  ("High-Yield Credit","credit"),
    "GLD":  ("Gold",             "safe_haven"),
    "UUP":  ("USD Index",        "dollar"),
    "USO":  ("Crude Oil",        "commodities"),
    "^VIX": ("VIX",              "volatility"),
    "SMH":  ("Semiconductors",   "risk_on"),
    "IWM":  ("Russell 2000",     "risk_on"),
    "CPER": ("Copper",           "growth"),
    "TIP":  ("TIPS / Breakevens","inflation"),
    "QQQ":  ("Nasdaq 100",       "growth"),
    "XLF":  ("Financials",       "risk_on"),
}


def _ret(s: pd.Series, n: int) -> float:
    s = s.dropna()
    if len(s) < n + 1:
        return 0.0
    return float(s.iloc[-1] / s.iloc[-1 - n] - 1)


def _signal_from_ret(ret: float, asset_type: str) -> str:
    """Map a return to bullish/bearish/neutral given the asset's directionality."""
    # For safe-haven / defensive assets, positive return = risk-off = bearish for equities
    defensive = {"rates", "safe_haven", "volatility"}
    if asset_type in defensive:
        if ret > 0.02:   return "bearish"
        if ret < -0.02:  return "bullish"
        return "neutral"
    if ret > 0.02:   return "bullish"
    if ret < -0.02:  return "bearish"
    return "neutral"


def compute_cross_asset(spy_state: dict) -> dict:
    """
    Download ~12 cross-asset tickers, compute recent returns,
    derive signal readings and 7 risk axes.
    Returns dict with 'signals' and 'risks' lists.
    """
    print("Downloading cross-asset tickers ...", flush=True)
    # SPY RIDES ALONG BUT IS NOT A CROSS-ASSET SIGNAL. The complacency axis is a
    # function of SPY's own return and realised vol, and the 30/90-day ranges
    # below need those AS SERIES rather than as today's two scalars. The signal
    # loop iterates CROSS_ASSET, so adding SPY to the download adds a column and
    # not a row.
    tickers = list(CROSS_ASSET.keys())
    prices_raw = _download_batch(tickers + ["SPY"], "1y")
    if prices_raw.empty:
        return {"signals": [], "risks": []}

    signals = []

    # SPY signals from spy_state
    signals.append({
        "name": "SPY 5-Day Return",
        "asset": "SPY",
        "value": f"{spy_state['ret_5d']*100:+.1f}%",
        "signal": "bullish" if spy_state["ret_5d"] > 0.005 else ("bearish" if spy_state["ret_5d"] < -0.005 else "neutral"),
        "context": "Short-term price momentum"
    })
    signals.append({
        "name": "SPY 20-Day Return",
        "asset": "SPY",
        "value": f"{spy_state['ret_20d']*100:+.1f}%",
        "signal": "bullish" if spy_state["ret_20d"] > 0.02 else ("bearish" if spy_state["ret_20d"] < -0.02 else "neutral"),
        "context": "Medium-term trend strength"
    })

    asset_data = {}
    for ticker, (label, atype) in CROSS_ASSET.items():
        col = ticker if ticker in prices_raw.columns else None
        if col is None:
            continue
        s = prices_raw[col].dropna()
        if len(s) < 25:
            continue
        r5  = _ret(s, 5)
        r20 = _ret(s, 20)
        asset_data[ticker] = {"s": s, "r5": r5, "r20": r20, "label": label, "atype": atype}

        if ticker == "^VIX":
            vix_val = float(s.iloc[-1])
            sig = "elevated" if vix_val > 25 else ("moderate" if vix_val > 18 else "bullish")
            signals.append({
                "name": "VIX Level",
                "asset": "VIX",
                "value": f"{vix_val:.1f}",
                "signal": sig,
                "context": "Below 18 = calm; 18–25 = caution; above 25 = fear"
            })
        else:
            sig = _signal_from_ret(r20, atype)
            context_map = {
                "TLT":  f"20d ret {r20*100:+.1f}% — {'bond rally = risk-off' if r20>0.02 else ('sell-off = rising rates' if r20<-0.02 else 'range-bound rates')}",
                "HYG":  f"20d ret {r20*100:+.1f}% — {'spread compression' if r20>0.01 else ('spread widening = credit stress' if r20<-0.01 else 'stable credit')}",
                "GLD":  f"20d ret {r20*100:+.1f}% — {'safe-haven bid / real rates falling' if r20>0.02 else 'no safe-haven premium'}",
                "UUP":  f"20d ret {r20*100:+.1f}% — {'dollar strength headwind for EM/commodities' if r20>0.01 else ('dollar weakness = risk-on' if r20<-0.01 else 'dollar neutral')}",
                "USO":  f"20d ret {r20*100:+.1f}% — {'energy bid; watch inflation pass-through' if r20>0.03 else ('demand concerns' if r20<-0.03 else 'stable oil')}",
                "SMH":  f"20d ret {r20*100:+.1f}% — {'semis leading; AI demand intact' if r20>0.02 else ('semi weakness; growth concerns' if r20<-0.02 else 'semis in line')}",
                "IWM":  f"20d ret {r20*100:+.1f}% — {'small-cap breadth expanding' if r20>0.02 else ('small caps lagging; risk-off rotation' if r20<-0.02 else 'mixed breadth')}",
                "CPER": f"20d ret {r20*100:+.1f}% — {'copper bid = growth optimism' if r20>0.02 else ('copper weak = growth concerns' if r20<-0.02 else 'copper flat')}",
                "TIP":  f"20d ret {r20*100:+.1f}% — {'breakevens rising = inflation re-pricing' if r20>0.01 else 'inflation expectations contained'}",
                "QQQ":  f"20d ret {r20*100:+.1f}% — {'growth leadership intact' if r20>0.02 else ('growth selling; value rotation' if r20<-0.02 else 'growth neutral')}",
                "XLF":  f"20d ret {r20*100:+.1f}% — {'financials leading; curve steepening favourable' if r20>0.02 else 'financials lagging'}",
            }
            signals.append({
                "name": label,
                "asset": ticker,
                "value": f"{r20*100:+.1f}% (20d)",
                "signal": sig,
                "context": context_map.get(ticker, f"20d return {r20*100:+.1f}%")
            })

    # ── Risk axes derived from cross-asset readings ───────────────────────────
    vix_val   = float(asset_data["^VIX"]["s"].iloc[-1]) if "^VIX" in asset_data else 18.0
    tlt_r20   = asset_data["TLT"]["r20"]  if "TLT"  in asset_data else 0.0
    hyg_r20   = asset_data["HYG"]["r20"]  if "HYG"  in asset_data else 0.0
    uup_r20   = asset_data["UUP"]["r20"]  if "UUP"  in asset_data else 0.0
    gld_r20   = asset_data["GLD"]["r20"]  if "GLD"  in asset_data else 0.0
    cper_r20  = asset_data["CPER"]["r20"] if "CPER" in asset_data else 0.0
    tip_r20   = asset_data["TIP"]["r20"]  if "TIP"  in asset_data else 0.0
    spy_vol   = spy_state["vol_20d"]
    spy_r20   = spy_state["ret_20d"]

    # Named, because the explainer solves for exactly these and a second copy
    # would let the panel promise a colour change the meter does not make.
    TH_MODERATE, TH_ELEVATED = 0.45, 0.65

    def _level(score):
        if score >= TH_ELEVATED: return "elevated"
        if score >= TH_MODERATE: return "moderate"
        return "low"

    iwm_r20 = asset_data["IWM"]["r20"] if "IWM" in asset_data else 0.0

    # ── EVERY AXIS AS A SERIES, NOT A SCALAR ─────────────────────────────────
    #
    # Owner, 2026-09-11: "an actual meter for the metric and a 30 and 90 day
    # range for each metric."
    #
    # A score of 0.21 tells you nothing until you know whether 0.21 is the
    # quiet end of where this axis has been living or the top of its range. The
    # formulas below are the SAME formulas the headline scores use, evaluated
    # against the price history that was downloaded anyway - so the range is
    # derived from today's data rather than accumulated over three months of
    # waiting, and it can never drift away from the number it brackets.
    #
    # Written once, as functions of a series, and then applied to the last
    # value for "now". Two copies of a formula is how the bar ends up bracketing
    # a number it did not compute.
    def _clip(x):
        """Clamp to 0-1, for a Series or a bare number.

        The same axis lambdas are applied to both a price history and today's
        single reading, so this has to accept either. A scalar-only or
        Series-only clip would force two copies of every formula.
        """
        try:
            return x.clip(lower=0.0, upper=1.0)
        except (AttributeError, TypeError):
            return min(1.0, max(0.0, float(x)))

    def _r20(ticker):
        """20-session return series for a ticker, or None if it did not download."""
        if ticker not in asset_data:
            return None
        s_ = asset_data[ticker]["s"]
        return s_ / s_.shift(20) - 1.0

    _vix_s  = asset_data["^VIX"]["s"] if "^VIX" in asset_data else None
    _hyg_s  = _r20("HYG")
    _tlt_s  = _r20("TLT")
    _cper_s = _r20("CPER")
    _iwm_s  = _r20("IWM")
    _tip_s  = _r20("TIP")
    _uup_s  = _r20("UUP")

    _spy_px = prices_raw["SPY"].dropna() if "SPY" in prices_raw.columns else None
    if _spy_px is not None and len(_spy_px) > 25:
        _spy_r20_s = _spy_px / _spy_px.shift(20) - 1.0
        _spy_vol_s = _spy_px.pct_change().rolling(20).std()
    else:
        _spy_r20_s = _spy_vol_s = None

    def _complacency(r20_s, vol_s):
        bonus = ((0.015 - vol_s.clip(upper=0.015)) / 0.015).clip(lower=0.0) * 0.3
        return _clip(r20_s * 4 + bonus)

    # name -> series of that axis's score, or None when the input is missing.
    # MISSING IS None, NEVER A FLAT LINE. A range drawn from an absent input
    # would read as "this axis has not moved in three months", which is the
    # opposite of "we could not measure it".
    # ── ONE FORMULA PER AXIS, WRITTEN ONCE ──────────────────────────────────
    #
    # Each axis is a straight line from ONE reading to a 0-1 score, before
    # clipping. Keeping the unclipped form named means three things can be
    # derived from it instead of restated:
    #
    #   the SERIES  -> today's score and its 30/90-day range,
    #   the SCALAR  -> the fallback when a series did not download,
    #   the INVERSE -> the reading that would put this axis exactly on the
    #                  moderate or elevated threshold.
    #
    # That last one is the point of the explainer panel. "Volatility Regime: 20"
    # says nothing on its own; "VIX is 17.6, and it would take 24.6 to reach
    # amber" is the same fact with a handle on it. Writing that threshold as a
    # constant would be a second copy of the formula, and the first thing to go
    # stale the day a divisor changes.
    AXIS_RAW = {
        "Volatility Regime":    lambda vix:    (vix - 12) / 28,
        "Credit Stress":        lambda hyg:    0.5 - hyg * 10,
        "Rate Re-pricing":      lambda tlt:    0.5 - tlt * 8,
        "Growth Slowdown":      lambda cp_iwm: 0.5 - cp_iwm * 3,
        "Inflation Re-pricing": lambda tip:    0.3 + tip * 8,
        "Dollar Headwind":      lambda uup:    0.4 + uup * 8,
    }

    def _axis(name, x):
        return _clip(AXIS_RAW[name](x))

    score_series = {
        "Volatility Regime":   _axis("Volatility Regime", _vix_s) if _vix_s is not None else None,
        "Credit Stress":       _axis("Credit Stress", _hyg_s) if _hyg_s is not None else None,
        "Rate Re-pricing":     _axis("Rate Re-pricing", _tlt_s) if _tlt_s is not None else None,
        "Growth Slowdown":     (_axis("Growth Slowdown", _cper_s + _iwm_s)
                                if _cper_s is not None and _iwm_s is not None else None),
        "Inflation Re-pricing": _axis("Inflation Re-pricing", _tip_s) if _tip_s is not None else None,
        "Dollar Headwind":     _axis("Dollar Headwind", _uup_s) if _uup_s is not None else None,
        "Complacency Risk":    (_complacency(_spy_r20_s, _spy_vol_s)
                                if _spy_r20_s is not None else None),
    }

    def _ranges(name):
        """{'range30':…, 'range90':…, 'n':…} for an axis, or {} if not measurable."""
        s_ = score_series.get(name)
        if s_ is None:
            return {}
        s_ = s_.dropna()
        if len(s_) < 25:
            # Fewer than five weeks is not a range, it is a rumour.
            return {}
        w30, w90 = s_.tail(30), s_.tail(90)
        return {
            "range30": {"lo": round(float(w30.min()), 3), "hi": round(float(w30.max()), 3)},
            "range90": {"lo": round(float(w90.min()), 3), "hi": round(float(w90.max()), 3)},
            "n90": int(len(w90)),
        }

    # ── THE EXPLAINER: WHAT FED THIS, AND WHAT WOULD MOVE IT ────────────────
    #
    # Owner, 2026-09-14: "this has just become a screen of numbers and I don't
    # know what they all mean." The missing link is not the definition of VIX —
    # it is that nothing on screen connects a VIX of 17.6 to a score of 20.
    #
    # So each axis carries the reading it was computed from, the rule in one
    # sentence, and the two levels that reading would have to reach to change
    # the axis's colour. The thresholds are SOLVED from the axis's own function,
    # never written down: two probes define the line, because every axis is
    # linear before clipping.
    AXIS_INPUT = {
        "Volatility Regime":    ("VIX", "level"),
        "Credit Stress":        ("HYG 20-day return", "pct"),
        "Rate Re-pricing":      ("TLT 20-day return", "pct"),
        "Growth Slowdown":      ("Copper + Russell 2000, 20-day returns added", "pct"),
        "Inflation Re-pricing": ("TIP 20-day return", "pct"),
        "Dollar Headwind":      ("UUP 20-day return", "pct"),
        "Complacency Risk":     ("SPY 20-day return", "pct"),
    }

    def _fmt_input(kind, x):
        if x is None:
            return None
        return f"{x:.1f}" if kind == "level" else f"{x * 100:+.1f}%"

    def _solve(raw, target):
        """The input that puts `raw` exactly on `target`. Linear, so two probes."""
        y0, y1 = float(raw(0.0)), float(raw(1.0))
        slope = y1 - y0
        if abs(slope) < 1e-12:
            return None
        return (target - y0) / slope

    def _explain(name, value):
        """What fed this axis, and what the feed would have to do to move it."""
        label, kind = AXIS_INPUT.get(name, (None, None))
        if label is None:
            return {}
        if name == "Complacency Risk":
            # Two inputs, and the vol half is a bonus that is flat once vol is
            # below 1.5%/day. Inverting on SPY's return with today's vol held
            # fixed is the honest reduction, and it is said so on screen rather
            # than presented as the whole rule.
            raw = lambda r20: r20 * 4 + _vol_suppress
        else:
            raw = AXIS_RAW[name]
        mod, elev = _solve(raw, TH_MODERATE), _solve(raw, TH_ELEVATED)
        # Which way is bad? Derived, not asserted: probe the function.
        rising = float(raw(1.0)) > float(raw(0.0))
        return {
            "input_label": label,
            "input_value": _fmt_input(kind, value),
            "moderate_at": _fmt_input(kind, mod),
            "elevated_at": _fmt_input(kind, elev),
            "input_rises": rising,
            "note": ("Held at today's realised volatility; the vol half of this "
                     "axis adds up to 30 points on its own when SPY is moving "
                     "less than 1.5% a day.") if name == "Complacency Risk" else None,
        }

    # Today's readings, taken from the same series wherever one exists, so the
    # headline and the bar around it cannot disagree.
    def _now(name, fallback):
        s_ = score_series.get(name)
        if s_ is None:
            return fallback
        s_ = s_.dropna()
        return round(float(s_.iloc[-1]), 2) if len(s_) else fallback

    vol_score         = _now("Volatility Regime", min(1.0, max(0.0, (vix_val - 12) / 28)))
    credit_score      = _now("Credit Stress", min(1.0, max(0.0, 0.5 - hyg_r20 * 10)))
    rate_score        = _now("Rate Re-pricing", min(1.0, max(0.0, 0.5 - tlt_r20 * 8)))
    growth_score      = _now("Growth Slowdown", min(1.0, max(0.0, 0.5 - (cper_r20 + iwm_r20) * 3)))
    infl_score        = _now("Inflation Re-pricing", min(1.0, max(0.0, 0.3 + tip_r20 * 8)))
    dollar_score      = _now("Dollar Headwind", min(1.0, max(0.0, 0.4 + uup_r20 * 8)))
    _vol_suppress     = max(0.0, (0.015 - min(0.015, spy_vol)) / 0.015) * 0.3
    complacency_score = _now("Complacency Risk",
                             min(1.0, max(0.0, spy_r20 * 4 + _vol_suppress)))

    # Each axis carries its live reading and the condition that would invalidate
    # it. What the axis MEASURES is caption copy and lives with the view, in
    # docs/index.html (AX_MEASURES) — add an axis here, add its caption there,
    # or the tooltip falls back to this description.
    risks = [
        {
            "name": "Volatility Regime",
            "level": _level(vol_score),
            "score": round(vol_score, 2),
            "description": f"VIX at {vix_val:.1f}. {'Elevated fear; tails wider than normal.' if vol_score>0.5 else 'Calm regime; vol suppression in force.'}",
            "invalidation": "VIX mean-reverts below 18 and holds for 5 sessions",
            "explain": _explain("Volatility Regime", vix_val),
            **_ranges("Volatility Regime"),
        },
        {
            "name": "Credit Stress",
            "level": _level(credit_score),
            "score": round(credit_score, 2),
            "description": f"HYG 20d {hyg_r20*100:+.1f}%. {'Spread widening signals funding stress.' if credit_score>0.5 else 'Credit broadly constructive; no systemic signal.'}",
            "invalidation": "HYG recovers to 20d positive return",
            "explain": _explain("Credit Stress", hyg_r20),
            **_ranges("Credit Stress"),
        },
        {
            "name": "Rate Re-pricing",
            "level": _level(rate_score),
            "score": round(rate_score, 2),
            "description": f"TLT 20d {tlt_r20*100:+.1f}%. {'Bond sell-off = rates rising; duration assets under pressure.' if rate_score>0.5 else 'Rates stable to falling; supportive for equities.'}",
            "invalidation": "TLT stabilises or rallies; 10Y yield falls below recent range",
            "explain": _explain("Rate Re-pricing", tlt_r20),
            **_ranges("Rate Re-pricing"),
        },
        {
            "name": "Growth Slowdown",
            "level": _level(growth_score),
            "score": round(growth_score, 2),
            "description": f"Copper 20d {cper_r20*100:+.1f}%, IWM {iwm_r20*100:+.1f}%. {'Cyclical indicators softening.' if growth_score>0.5 else 'Cyclicals constructive; growth fears not confirmed.'}",
            "invalidation": "Copper and IWM both sustain positive 20d momentum",
            "explain": _explain("Growth Slowdown", cper_r20 + iwm_r20),
            **_ranges("Growth Slowdown"),
        },
        {
            "name": "Inflation Re-pricing",
            "level": _level(infl_score),
            "score": round(infl_score, 2),
            "description": f"TIPS 20d {tip_r20*100:+.1f}%. {'Breakevens rising; inflation expectations not anchored.' if infl_score>0.5 else 'Inflation expectations contained; Fed credibility intact.'}",
            "invalidation": "TIPS underperform nominal treasuries; breakevens fall",
            "explain": _explain("Inflation Re-pricing", tip_r20),
            **_ranges("Inflation Re-pricing"),
        },
        {
            "name": "Dollar Headwind",
            "level": _level(dollar_score),
            "score": round(dollar_score, 2),
            "description": f"UUP 20d {uup_r20*100:+.1f}%. {'Strong dollar compresses EM earnings and commodity prices.' if dollar_score>0.5 else 'Dollar neutral to weak; no FX drag on multinationals.'}",
            "invalidation": "DXY loses 20d momentum; UUP 20d return goes negative",
            "explain": _explain("Dollar Headwind", uup_r20),
            **_ranges("Dollar Headwind"),
        },
        {
            "name": "Complacency Risk",
            "level": _level(complacency_score),
            "score": round(complacency_score, 2),
            "description": f"SPY {spy_r20*100:+.1f}% / 20d with vol {spy_vol*100:.2f}%/day. {'Extended rally with suppressed vol — historically precedes sharp corrections.' if complacency_score>0.5 else 'Risk/return balance reasonable; no excess complacency signal.'}",
            "invalidation": "Vol expands above 1.2%/day or SPY 20d return pulls back below +3%",
            "explain": _explain("Complacency Risk", spy_r20),
            **_ranges("Complacency Risk"),
        },
    ]

    print(f"Cross-asset: {len(signals)} signals, {len(risks)} risk axes", flush=True)
    return {"signals": signals, "risks": risks}


def update_signal_memory(market_signals: pd.DataFrame, prices: pd.DataFrame) -> None:
    """
    Append today's signals to signal_log.csv, resolve past outcomes using
    the fresh price data already in memory, and write stock_scores.csv.
    """
    log_path      = DATA_DIR / "signal_log.csv"
    outcomes_path = DATA_DIR / "signal_outcomes.csv"
    scores_path   = DATA_DIR / "stock_scores.csv"

    run_date = prices.index[-1].strftime("%Y-%m-%d")
    print(f"\nUpdating signal memory for {run_date} ...", flush=True)

    # --- 1. Append today's signals ---
    if not market_signals.empty:
        keep = ["ticker", "horizon", "edge", "sector"]
        for _c in ("p10", "p90"):
            if _c in market_signals.columns:
                keep.append(_c)
        today_rows = market_signals[keep].copy()
        today_rows["run_date"] = run_date
        today_rows = today_rows.rename(columns={"edge": "predicted_edge"})
        ordered = ["run_date", "ticker", "horizon", "predicted_edge", "sector"]
        for _c in ("p10", "p90"):
            if _c in today_rows.columns:
                ordered.append(_c)
        today_rows = today_rows[ordered]
    else:
        today_rows = pd.DataFrame(columns=["run_date", "ticker", "horizon", "predicted_edge", "sector", "p10", "p90"])

    if log_path.exists():
        existing = pd.read_csv(log_path)
        existing = existing[existing["run_date"] != run_date]  # idempotent re-run
        signal_log = pd.concat([existing, today_rows], ignore_index=True)
    else:
        signal_log = today_rows.copy()

    signal_log.to_csv(log_path, index=False)
    print(f"  Log: {len(signal_log)} total rows, {len(today_rows)} added today", flush=True)

    # --- 2. Resolve outcomes from the in-memory price data ---
    HORIZON_DAYS = {"5d": 5, "20d": 20, "60d": 60, "120d": 120}
    records = []

    for _, sig in signal_log.iterrows():
        ticker  = sig["ticker"]
        horizon = sig["horizon"]
        h_days  = HORIZON_DAYS.get(horizon)
        if h_days is None or ticker not in prices.columns:
            continue

        ticker_series = prices[ticker].dropna()
        ticker_dates  = ticker_series.index
        run_dt        = pd.Timestamp(sig["run_date"])

        entry_pool = ticker_dates[ticker_dates >= run_dt]
        if len(entry_pool) == 0:
            continue
        entry_date = entry_pool[0]
        entry_pos  = int(ticker_dates.searchsorted(entry_date))
        exit_pos   = entry_pos + h_days
        if exit_pos >= len(ticker_dates):
            continue  # horizon hasn't elapsed yet

        entry_price = float(ticker_series.iloc[entry_pos])
        exit_price  = float(ticker_series.iloc[exit_pos])
        if entry_price == 0:
            continue

        actual_return = exit_price / entry_price - 1
        records.append({
            "run_date":       sig["run_date"],
            "ticker":         ticker,
            "horizon":        horizon,
            "predicted_edge": round(float(sig["predicted_edge"]), 6),
            "actual_return":  round(actual_return, 6),
            "regime_alpha":   round(actual_return - float(sig["predicted_edge"]), 6),
        })

    if records:
        outcomes_df = pd.DataFrame(records)
        outcomes_df.to_csv(outcomes_path, index=False)
        print(f"  Outcomes: {len(outcomes_df)} resolved", flush=True)
    else:
        outcomes_df = pd.DataFrame()
        print("  Outcomes: none resolved yet (log too new)", flush=True)

    # --- 3. Stock scores (90-day lookback) ---
    cutoff     = (pd.Timestamp(run_date) - pd.Timedelta(days=90)).strftime("%Y-%m-%d")
    recent_log = signal_log[signal_log["run_date"] >= cutoff]

    persistence = (
        recent_log.groupby("ticker")["run_date"]
        .nunique()
        .rename("persistence")
        .reset_index()
    )

    if not outcomes_df.empty:
        recent_out        = outcomes_df[outcomes_df["run_date"] >= cutoff].copy()
        recent_out["hit"] = (recent_out["actual_return"] >= recent_out["predicted_edge"]).astype(float)
        accuracy = (
            recent_out.groupby("ticker")
            .agg(
                avg_regime_alpha=("regime_alpha",  "mean"),
                resolved_signals=("regime_alpha",  "count"),
                hit_rate        =("hit",            "mean"),
            )
            .reset_index()
        )
        scores = persistence.merge(accuracy, on="ticker", how="left")
    else:
        scores = persistence.copy()
        scores["avg_regime_alpha"] = None
        scores["resolved_signals"] = 0
        scores["hit_rate"]         = None

    scores = scores.sort_values("persistence", ascending=False)
    scores.to_csv(scores_path, index=False)
    print(f"  Stock scores: {len(scores)} tickers scored", flush=True)


def main():
    DATA_DIR.mkdir(exist_ok=True)

    print("Loading universe ...", flush=True)
    sectors_df = pd.read_csv(UNIV_FILE)
    sectors_df["ticker"] = sectors_df["ticker"].str.upper().str.strip()
    before = len(sectors_df)
    sectors_df = sectors_df[~sectors_df["name"].apply(_is_leveraged)].reset_index(drop=True)
    print(f"  Excluded {before - len(sectors_df)} leveraged/inverse tickers", flush=True)
    tickers = sectors_df["ticker"].tolist()
    if "SPY" not in tickers:
        tickers.insert(0, "SPY")

    print(f"Downloading prices for {len(tickers)} tickers ({LOOKBACK_YEARS}y) ...", flush=True)
    prices, volumes = download_prices(tickers, return_volumes=True)
    print(f"Downloaded {len(prices.columns)} tickers, {len(prices)} trading days", flush=True)

    print("Computing features ...", flush=True)
    df = compute_features(prices)
    print(f"Features shape: {df.shape}", flush=True)

    print("Running scan ...", flush=True)
    market_signals, theme_summary = run_scan(df, sectors_df)

    # ── B4: WHAT EVERY NAME IS DOING NOW ────────────────────────────────────
    #
    # Published as its own file, alongside the conditional signals rather than
    # mixed into them. They answer different questions and the walk-forward
    # test (scan/validate.py) says so plainly: over 2021-2025 the conditional
    # rule lost to a random draw at two of three horizons, while the scanner
    # composite was positive at all three. Blending them was WORSE than the
    # scanner alone at 60 days, so nothing here blends.
    #
    # PAPA consumes this to run its V5 books. Never fatal: a scan that produced
    # signals must still publish them if the scanner cannot be built.
    try:
        import scanner as _scan
        _out = _scan.table(prices, volumes)
        if _out.empty:
            print("WARNING: scanner scored nothing — not written", flush=True)
        else:
            _out.reset_index().to_csv(DATA_DIR / "scanner.csv", index=False)
            print(f"Scanner: scored {len(_out)} of {len(prices.columns)} tickers "
                  f"(top: {', '.join(_out.index[:5])})", flush=True)
    except Exception as exc:
        print(f"WARNING: scanner failed — {exc}", flush=True)

    # Save outputs
    market_signals.to_csv(DATA_DIR / "market_signals.csv", index=False)
    theme_summary.to_csv(DATA_DIR / "theme_summary.csv",  index=False)

    # Save recent price data (last 7 closes + day change) for tooltip sparklines
    price_data = {}
    signal_tickers = set(market_signals["ticker"].tolist()) if not market_signals.empty else set()
    for tk in signal_tickers:
        if tk not in prices.columns:
            continue
        s = prices[tk].dropna()
        if len(s) < 2:
            continue
        closes = [round(float(v), 2) for v in s.values[-7:]]
        prev, curr = closes[-2], closes[-1]
        price_data[tk] = {
            "price": curr,
            "prev_close": prev,
            "change_pct": round((curr - prev) / prev, 4),
            "week_closes": closes,
        }
    (DATA_DIR / "price_data.json").write_text(json.dumps(price_data))
    print(f"Saved price data for {len(price_data)} tickers", flush=True)

    # The Monday brief's look-back (build/brief.py): the last five sessions for
    # the index, sector and cross-asset funds and every theme, each ranked
    # against its own history in this same frame. Never fatal.
    try:
        import week_moves as _wm
        _wk = _wm.build(prices, sectors_df)
        (DATA_DIR / "week_moves.json").write_text(json.dumps(_wk, indent=1))
        print(f"Week moves: {sum(len(v) for v in _wk['groups'].values())} funds, "
              f"{len(_wk['themes'])} themes, missing {_wk['missing'] or 'none'}", flush=True)
    except Exception as exc:
        print(f"WARNING: week moves failed — {exc}", flush=True)

    # Enrichment: avg_volume (3-month) from volume data + market_cap from yfinance
    enrichment = {}
    for tk in signal_tickers:
        if tk in volumes.columns:
            s = volumes[tk].dropna()
            if len(s) > 0:
                avg_vol = float(s.tail(63).mean())
                if avg_vol > 0:
                    enrichment[tk] = {"avg_volume": int(avg_vol)}
    print(f"Computing market caps for {len(signal_tickers)} signal tickers ...", flush=True)
    for tk in list(signal_tickers):
        try:
            mc = yf.Ticker(tk).fast_info.market_cap
            if mc:
                if tk not in enrichment:
                    enrichment[tk] = {}
                enrichment[tk]["market_cap"] = int(mc)
        except Exception:
            pass
    (DATA_DIR / "enrichment.json").write_text(json.dumps(enrichment))
    print(f"Saved enrichment data for {len(enrichment)} tickers", flush=True)

    # Save SPY state + 20-day history for sparklines and regime streak
    spy_df = df[df["ticker"] == "SPY"].sort_values("date")
    spy_row = spy_df.iloc[-1]
    spy_state = {
        "ret_5d":       round(float(spy_row["return_5"]),  5),
        "ret_20d":      round(float(spy_row["return_20"]), 5),
        "vol_20d":      round(float(spy_row["volatility"]),5),
        "drawdown_60d": round(float(spy_row["drawdown"]),  5),
    }
    history_rows = spy_df.dropna(subset=["return_5","return_20","volatility","drawdown"]).tail(20)
    spy_state["history"] = [
        {
            "ret_5d":       round(float(r["return_5"]),  5),
            "ret_20d":      round(float(r["return_20"]), 5),
            "vol_20d":      round(float(r["volatility"]),5),
            "drawdown_60d": round(float(r["drawdown"]),  5),
        }
        for _, r in history_rows.iterrows()
    ]

    # ── the Regime card's measurements ──────────────────────────────────────
    # Owner, 2026-09-14: "build breadth and persistence", and rebuild Reversal
    # Risk as a measured number. All three need years of data that exist only
    # here, so they are computed here and the builder only displays them. Each
    # is isolated: one failing must not cost the scan its other outputs, and a
    # failure publishes as not-measured with the reason, never as a default.
    spy_hist = spy_df.dropna(subset=["return_5", "return_20", "volatility", "drawdown"]) \
                     .reset_index(drop=True)
    labels = rm.label_history(spy_hist)
    spy_state["regime_streak"] = rm.regime_streak(labels)
    measures = {}
    _bs = None
    try:
        _bs = rm.breadth_series(prices)
        measures["breadth"] = rm.summarize_breadth(_bs)
    except Exception as exc:
        measures["breadth"] = {"value": None, "reason": f"failed: {exc}"}
    # The LONG SPY history (2026-10-01): Persistence and Where It Goes Next
    # count past spells of today's regime, and three years hold only a handful
    # of the rarer ones. One extra download, SPY only, back to its 1993 launch.
    # If it fails, both fall back to the three years above and say so.
    long_labels, long_dates, long_note = labels, spy_hist["date"], "3-year history (long SPY pull failed)"
    long_frame = spy_hist
    try:
        _ls = _download_batch(["SPY"], "max")
        _lf = compute_features(_ls)
        _lf = _lf[_lf["ticker"] == "SPY"].sort_values("date").reset_index(drop=True)
        if len(_lf) > len(spy_hist):
            long_labels, long_dates = rm.label_history(_lf), _lf["date"]
            long_frame = _lf
            long_note = None
    except Exception as exc:
        long_note = f"3-year history (long SPY pull failed: {exc})"
    try:
        measures["persistence"] = rm.persistence(long_labels)
    except Exception as exc:
        measures["persistence"] = {"value": None, "reason": f"failed: {exc}"}
    try:
        _mframe = _lf if long_note is None else spy_hist
        measures["momentum_scale"] = rm.momentum_scale(_mframe)
        if long_note:
            measures["momentum_scale"]["note"] = long_note
    except Exception as exc:
        measures["momentum_scale"] = {"value": None, "reason": f"failed: {exc}"}
    try:
        measures["next_regime"] = rm.next_regime(long_labels, long_dates)
        if long_note:
            measures["next_regime"]["note"] = long_note
    except Exception as exc:
        measures["next_regime"] = {"value": None, "reason": f"failed: {exc}"}
    try:
        analogs = rm.analog_days(spy_hist, SIMILAR_DAY_COUNT, EXCLUDE_RECENT_DAYS)
    except Exception as exc:
        analogs = None
    # REVERSAL BY LABEL, NOT BY ANALOG DAY (owner, 2026-10-08). The analog
    # version lost the pre-registered test (scan/analog_spy_study.py): it did
    # not beat the any-day rate, and it made the label's own forecast worse.
    try:
        measures["reversal"] = rm.label_reversal(long_frame, long_labels)
        if long_note:
            measures["reversal"]["note"] = long_note
    except Exception as exc:
        measures["reversal"] = {"value": None, "reason": f"failed: {exc}"}
    try:
        measures["analog_next"] = (rm.analog_next_regime(spy_hist, labels, analogs)
                                   if analogs is not None and len(analogs)
                                   else {"value": None, "reason": "no analog days"})
    except Exception as exc:
        measures["analog_next"] = {"value": None, "reason": f"failed: {exc}"}
    # The Analog panel's five rows: the real closest episodes (2026-10-07),
    # replacing the builder's hardcoded illustrative list.
    try:
        if analogs is not None and len(analogs):
            _bshare = None
            if _bs is not None:
                _ok = _bs[_bs["n"] >= rm.BREADTH_MIN_NAMES]["share"]
                _bshare = pd.Series(_ok.values, index=pd.to_datetime(_ok.index))
            spy_state["analog_matches"] = rm.analog_matches(spy_hist, labels, analogs, _bshare)
    except Exception as exc:
        print(f"[scan] analog matches failed: {exc}")
    # Today's analog days, for finvisible's book-level stress test. Written only
    # when they were computed; a stale file from yesterday is removed rather than
    # left to describe a different day (its as_of would say so, but a reader
    # that skips the date should find nothing, not the wrong days).
    _analog_path = DATA_DIR / "analog_days.json"
    if analogs is not None and len(analogs):
        _analog_path.write_text(json.dumps(
            rm.analog_days_payload(analogs, spy_hist["date"].iloc[-1]), indent=2))
    elif _analog_path.exists():
        _analog_path.unlink()
    # SPY's own forward returns from those days — the Analysis tab's
    # distribution tile. Kept out of `measures` (it is not a Regime-card tile).
    try:
        spy_state["analog_forward"] = (rm.analog_forward(spy_hist, analogs)
                                       if analogs is not None and len(analogs)
                                       else {"value": None, "reason": "no analog days"})
    except Exception as exc:
        spy_state["analog_forward"] = {"value": None, "reason": f"failed: {exc}"}
    spy_state["measures"] = measures
    for k, m in measures.items():
        print(f"  {k}: {m.get('value')} {m.get('reason', '')}", flush=True)

    (DATA_DIR / "spy_state.json").write_text(json.dumps(spy_state, indent=2))

    # Cross-asset signals + risk axes
    cross_asset = compute_cross_asset(spy_state)
    (DATA_DIR / "cross_asset.json").write_text(json.dumps(cross_asset, indent=2))

    print(f"\nSaved {len(market_signals)} signals, {len(theme_summary)} theme rows", flush=True)
    print(f"SPY state: {spy_state}", flush=True)

    # Historical memory — must come after prices is available
    try:
        update_signal_memory(market_signals, prices)
    except Exception as exc:
        print(f"WARNING: signal memory update failed — {exc}", flush=True)

    # ── THE ENGINE GRADES ITSELF ────────────────────────────────────────────
    #
    # Written AFTER update_signal_memory so today's newly resolved outcomes are
    # already in the log. Owner, 2026-09-16: the posted edge overstates realized
    # return by roughly 3.5x and loses to SPY about 70% of the time, and nothing
    # on the dashboard said so. Now the dashboard says so, from the engine's own
    # record, and every consumer gets the ratio attached to the number.
    #
    # Never fatal: a scan that produced signals must still publish them if the
    # scorecard cannot be built.
    try:
        import signal_calibration as _sigcal
        _rows = []
        _outcomes = DATA_DIR / "signal_outcomes.csv"
        if _outcomes.exists():
            _df = pd.read_csv(_outcomes)
            _rows = _df.to_dict("records")
        _sheet = _sigcal.scorecard(_rows)
        (DATA_DIR / "signal_calibration.json").write_text(json.dumps(_sheet, indent=2))
        _hz = _sheet.get("horizons", {})
        print(f"Calibration: {_sheet['resolved']} resolved, "
              f"{len(_hz)} horizon(s) measured, "
              f"beat rate {(_sheet.get('beat_rate') or 0) * 100:.1f}%", flush=True)
        for _h, _c in sorted(_hz.items()):
            print(f"  {_h:>5}: posted {_c['predicted_mean'] * 100:6.2f}% -> "
                  f"realized {_c['realized_mean'] * 100:6.2f}% (x{_c['ratio']:.2f}), "
                  f"n={_c['n']}", flush=True)
    except Exception as exc:
        print(f"WARNING: signal calibration failed — {exc}", flush=True)

    # Paper portfolios — MOVED TO PAPA on 2026-07-29.
    #
    # The books now live in the private PAPA repo, which runs this same engine
    # against the feed published above (see PAPA/scan/daily_run.py). This step
    # is disabled rather than deleted so the history of why is legible.
    #
    # Do not re-enable it. data/portfolio.json is frozen at its 2026-07-29
    # state and PAPA holds the live copy; two writers on two repos would
    # diverge on the first day they disagree, and there would be no way to
    # tell afterwards which book was the real one.
    #
    # from portfolio_manager import update_portfolios
    # update_portfolios(market_signals, prices)
    print("Paper portfolios: moved to PAPA 2026-07-29 — not updated here.",
          flush=True)


if __name__ == "__main__":
    main()
