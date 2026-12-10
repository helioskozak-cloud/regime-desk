"""
brief.py — the Monday brief: one page, read before Monday's open.

Writes docs/brief.html from files regime-desk already publishes in data/:

  week_moves.json   last five sessions, funds + themes, each ranked against
                    its own history (written by scan/week_moves.py in ci_scan)
  spy_state.json    regime inputs and the measured card readings
  cross_asset.json  VIX and the seven risk axes
  scanner.csv       the live stock ranking (top ten, entries and exits)
  econ.json         Treasury curve, 2s10s, HY OAS, monthly macro prints
  bubble_watch.json trailing-twelve-month doubled / halved shares
  earnings.json     universe earnings calendar, this week and next
  releases.json     scheduled BLS / BEA releases
  brief_history.json  this script's own record of the readings, one row per
                    session, so "a week ago" is the published reading that
                    day rather than a reconstruction

Rules this page keeps:
  * No number without a handle: a percentile against the instrument's own
    history, a range, or a verdict.
  * A missing or stale source is said plainly in its own section; nothing is
    filled in.
  * The retired analog-days signal is never read (spy_state's analog_* keys,
    analog_days.json, the conditional "edge" files). Owner, 2026-10-08.
  * Self-contained: no external scripts, no fetch (validator.validate_page).

Usage:
  python build/brief.py               build the page and record today's readings
  python build/brief.py --when-due    record every run; build the page only on
                                      Friday after 16:00 ET through Monday 09:30 ET
                                      (the daily workflow calls this)
  python build/brief.py --seed-git 12 backfill brief_history.json from the last
                                      12 session dates in git history (local)
"""
from __future__ import annotations

import argparse
import csv
import html
import io
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"
sys.path.insert(0, str(ROOT / "scan"))

import regime_measures as rm  # noqa: E402
from week_moves import verdict  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:                       # no tzdata: EST is close enough for gating
    ET = timezone(timedelta(hours=-5))

HISTORY_FILE = "brief_history.json"
HISTORY_KEEP = 120                      # sessions of readings kept
STALE_DAYS = 4                          # a source this many days behind is flagged
LOOKAHEAD_DAYS = 5                      # weekdays after the last close

# Files read, for the Sources table. analog_days.json is deliberately absent.
SOURCES = ["week_moves.json", "spy_state.json", "cross_asset.json", "scanner.csv",
           "econ.json", "bubble_watch.json", "earnings.json", "releases.json",
           HISTORY_FILE]


# ── loading ────────────────────────────────────────────────────────────────

class Inputs:
    """Every source, loaded once. `got[name]` is the parsed content or None,
    `why[name]` the reason when None."""

    def __init__(self, data_dir: Path = DATA, reader=None):
        self.data_dir = Path(data_dir)
        self.reader = reader or (lambda n: (self.data_dir / n).read_text(encoding="utf-8"))
        self.got, self.why = {}, {}
        for name in SOURCES:
            try:
                text = self.reader(name)
            except FileNotFoundError:
                self.got[name], self.why[name] = None, "file not found"
                continue
            except Exception as exc:     # git show on a missing path, etc.
                self.got[name], self.why[name] = None, f"unreadable ({exc})"
                continue
            try:
                self.got[name] = (list(csv.DictReader(io.StringIO(text)))
                                  if name.endswith(".csv") else json.loads(text))
            except Exception as exc:
                self.got[name], self.why[name] = None, f"could not parse ({exc})"

    def __getitem__(self, name):
        return self.got.get(name)

    def gap(self, name) -> str:
        return f"Not available: data/{name} {self.why.get(name, 'missing')}."


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


# ── the readings this page compares week over week ──────────────────────────

def readings(inp: Inputs) -> dict | None:
    """Compact snapshot of regime-desk's own readings, keyed later by session.

    Reads spy_state's measured blocks by name and never its analog_* keys.
    """
    spy = inp["spy_state.json"]
    if not isinstance(spy, dict):
        return None
    m = spy.get("measures") or {}
    state = {k: _num(spy.get(k)) for k in ("ret_5d", "ret_20d", "vol_20d", "drawdown_60d")}
    if any(v is None for v in state.values()):
        return None
    b = m.get("breadth") or {}
    out = {
        "asof": b.get("asof"),
        "regime": rm.classify_regime(state),
        "streak": spy.get("regime_streak"),
        "spy": {k: round(v, 5) for k, v in state.items()},
        "breadth": {"value": _num(b.get("value")), "pct_rank": _num(b.get("pct_rank"))},
    }
    p = m.get("persistence") or {}
    out["persistence"] = {"value": _num(p.get("value")), "label": p.get("label")}
    r = m.get("reversal") or {}
    out["reversal"] = {"value": _num(r.get("value")), "base_rate": _num(r.get("base_rate")),
                       "label": r.get("label")}
    n = m.get("next_regime") or {}
    top = (n.get("rows") or [{}])[0] if n.get("rows") else {}
    out["next_regime"] = {"value": n.get("value"), "share": _num(top.get("share")),
                          "label": n.get("label")}
    ca = inp["cross_asset.json"]
    if isinstance(ca, dict):
        out["risks"] = {x.get("name"): [x.get("level"), _num(x.get("score"))]
                        for x in ca.get("risks") or [] if x.get("name")}
        vix = [s for s in ca.get("signals") or [] if s.get("asset") == "VIX"]
        out["vix"] = _num(vix[0].get("value")) if vix else None
    sc = inp["scanner.csv"]
    if sc:
        rows = sorted((r for r in sc if _num(r.get("composite")) is not None),
                      key=lambda r: -_num(r["composite"]))
        out["scanner_top"] = [r["ticker"] for r in rows[:10]]
    bw = inp["bubble_watch.json"]
    if isinstance(bw, dict) and bw.get("years"):
        ttm = bw["years"][-1].get("ttm") or {}
        out["bubble_ttm"] = {"pct_doubled": _num(ttm.get("pct_doubled")),
                             "pct_halved": _num(ttm.get("pct_halved"))}
    return out


def upsert_history(hist: dict | None, r: dict | None, keep: int = HISTORY_KEEP) -> dict:
    hist = hist if isinstance(hist, dict) else {}
    rows = dict(hist.get("readings") or {})
    if r and r.get("asof"):
        rows[r["asof"]] = r
    keys = sorted(rows)[-keep:]
    return {"note": "Monday brief's own record of regime-desk readings, one row per "
                    "session (last write of the day wins). Written by build/brief.py.",
            "readings": {k: rows[k] for k in keys}}


def prior_reading(hist: dict | None, base_date: str | None, tolerance_days: int = 4):
    """The recorded reading at the week's base close, or the nearest one before
    it within `tolerance_days`. None when the record does not reach back."""
    if not base_date or not isinstance(hist, dict):
        return None
    rows = hist.get("readings") or {}
    cands = [d for d in rows if d <= base_date]
    if not cands:
        return None
    d = max(cands)
    if (date.fromisoformat(base_date) - date.fromisoformat(d)).days > tolerance_days:
        return None
    return rows[d]


# ── formatting ─────────────────────────────────────────────────────────────

def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def pct(x, nd=1, sign=True) -> str:
    if x is None:
        return "—"
    return f"{x * 100:+.{nd}f}%" if sign else f"{x * 100:.{nd}f}%"


def ordinal(p) -> str:
    """0.934 -> '93rd'."""
    if p is None:
        return "—"
    n = int(round(p * 100))
    n = min(max(n, 0), 100)
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def tone(x) -> str:
    if x is None:
        return ""
    return "up" if x > 0 else "dn" if x < 0 else ""


def vclass(v: str) -> str:
    return {"extreme": "v4", "very large": "v3", "large": "v2"}.get(v, "v0")


def fmt_day(d: str, with_dow=True) -> str:
    dt = date.fromisoformat(d)
    return dt.strftime("%a %b %-d" if with_dow else "%b %-d") if sys.platform != "win32" \
        else dt.strftime("%a %b %#d" if with_dow else "%b %#d")


def lookahead_days(asof: str, n: int = LOOKAHEAD_DAYS) -> list[str]:
    """The next n weekdays after the last close (exchange holidays not checked)."""
    d, out = date.fromisoformat(asof), []
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            out.append(d.isoformat())
    return out


# ── sections ───────────────────────────────────────────────────────────────

def _card(title: str, body: str, sub: str = "", cls: str = "") -> str:
    return (f'<section class="card {cls}"><h2>{esc(title)}</h2>'
            + (f'<div class="sub">{sub}</div>' if sub else "") + body + "</section>")


def _gap(msg: str) -> str:
    return f'<p class="gap">{esc(msg)}</p>'


def _move_cells(r: dict) -> str:
    v = verdict(r.get("pct_abs"))
    sig = r.get("sigma")
    return (f'<td class="num {tone(r["ret_5d"])}">{pct(r["ret_5d"])}</td>'
            f'<td class="num">{ordinal(r.get("pct_abs"))}</td>'
            f'<td class="num">{"—" if sig is None else f"{sig:+.1f}σ"}</td>'
            f'<td><span class="vb {vclass(v)}">{esc(v)}</span></td>'
            f'<td class="num dim">{pct(r.get("prior_5d"))}</td>')


_MOVE_HEAD = ("<th class=num>5 sessions</th><th class=num title='Where the size of this "
              "move ranks among the same fund's own five-session moves'>size pctile</th>"
              "<th class=num title='Move over the prior year's daily vol, scaled to five "
              "days'>vs vol</th><th>verdict</th><th class=num>week before</th>")


def section_funds(inp: Inputs, group: str, title: str, spy_ret=None) -> str:
    wm = inp["week_moves.json"]
    if not isinstance(wm, dict):
        return _card(title, _gap(inp.gap("week_moves.json")
                                 + " It is written by the daily scan (scan/week_moves.py)."))
    rows = list((wm.get("groups") or {}).get(group) or [])
    if not rows:
        return _card(title, _gap("No funds in this group were in the scan's prices this run."))
    if group == "sector":
        rows.sort(key=lambda r: -r["ret_5d"])
    rel_head = "<th class=num>vs SPY</th>" if spy_ret is not None else ""
    trs = []
    for r in rows:
        rel = (f'<td class="num {tone(r["ret_5d"] - spy_ret)}">'
               f'{(r["ret_5d"] - spy_ret) * 100:+.1f}</td>') if spy_ret is not None else ""
        trs.append(f'<tr><td class="tk">{esc(r["ticker"])}</td><td>{esc(r["label"])}</td>'
                   f'{_move_cells(r)}{rel}</tr>')
    miss = [t for t in wm.get("missing") or []
            if t in {x["ticker"] for x in rows} or True]
    note = ""
    if group == "broad" and miss:
        note = _gap("Not in this run's prices, so not shown: " + ", ".join(miss) + ".")
    return _card(title, f"<table><tr><th>Fund</th><th></th>{_MOVE_HEAD}{rel_head}</tr>"
                 + "".join(trs) + "</table>" + note)


def section_cross(inp: Inputs, now: dict | None, prev: dict | None) -> str:
    body = section_funds(inp, "cross", "Rates, credit, dollar, commodities")
    if now and now.get("vix") is not None:
        was = prev.get("vix") if prev else None
        chg = "" if was is None else f" (a week ago {was:.1f}, {now['vix'] - was:+.1f} pts)"
        vix = (f'<p class="foot">VIX {now["vix"]:.1f}{esc(chg)}. The dashboard reads it '
               "against 18 (calm) and 25 (fear).</p>")
        body = body.replace("</section>", vix + "</section>")
    return body


def section_themes(inp: Inputs, k: int = 7) -> str:
    title = "Themes (equal weight, universe members)"
    wm = inp["week_moves.json"]
    if not isinstance(wm, dict):
        return _card(title, _gap(inp.gap("week_moves.json")))
    th = wm.get("themes") or []
    if not th:
        return _card(title, _gap("No theme had enough priced members to rank this run."))

    def rows(sel):
        return "".join(
            f'<tr><td>{esc(r["theme"])}</td><td class="num dim">{r["up"]}/{r["n"]}</td>'
            f'<td class="num {tone(r["ret_5d"])}">{pct(r["ret_5d"])}</td>'
            f'<td class="num">{ordinal(r.get("pct"))}</td>'
            f'<td><span class="vb {vclass(verdict(r.get("pct_abs")))}">'
            f'{esc(verdict(r.get("pct_abs")))}</span></td></tr>' for r in sel)
    head = ("<tr><th>Theme</th><th class=num title='members up over the five sessions'>"
            "up</th><th class=num>5 sessions</th><th class=num title='signed: 0 = its "
            "worst five sessions in the history, 100 = its best'>pctile</th><th>verdict</th></tr>")
    top, bot = th[:k], list(reversed(th[-k:])) if len(th) > k else []
    body = (f'<h3>Led</h3><table>{head}{rows(top)}</table>'
            + (f'<h3>Lagged</h3><table>{head}{rows(bot)}</table>' if bot else ""))
    return _card(title, body, sub=f"{len(th)} themes ranked; a theme needs at least five "
                 "priced names. Pctile is signed (0 = worst five sessions on record), against the theme's own five-session history.")


def _weekly_change(series: dict):
    """Latest weekly value against the week before, ranked among all weekly changes."""
    h = series.get("history") or {}
    vals = [v for v in (h.get("values") or []) if _num(v) is not None]
    if len(vals) < 30:
        return None
    chg = vals[-1] - vals[-2]
    hist = [abs(b - a) for a, b in zip(vals[:-2], vals[1:-1])]
    rank = (sum(x < abs(chg) for x in hist) + 0.5 * sum(x == abs(chg) for x in hist)) / len(hist)
    return chg, rank, len(hist)


def _curve_change(curve: dict, sid: str, n: int = 5):
    h = curve.get("history") or {}
    vals = (h.get("values") or {}).get(sid) or []
    pairs = [v for v in vals if _num(v) is not None]
    if len(pairs) < 60:
        return None
    chg = pairs[-1] - pairs[-1 - n]
    hist = [abs(pairs[i] - pairs[i - n]) for i in range(n, len(pairs) - 1)]
    rank = (sum(x < abs(chg) for x in hist) + 0.5 * sum(x == abs(chg) for x in hist)) / len(hist)
    return pairs[-1], chg, rank, len(hist)


def section_rates(inp: Inputs, asof: str | None) -> str:
    title = "Treasuries and credit spreads"
    ec = inp["econ.json"]
    if not isinstance(ec, dict):
        return _card(title, _gap(inp.gap("econ.json")))
    trs = []
    curve = ec.get("curve") or {}
    for sid, lab in (("DGS3MO", "3M bill"), ("DGS2", "2Y"), ("DGS10", "10Y"), ("DGS30", "30Y")):
        c = _curve_change(curve, sid)
        if c is None:
            trs.append(f"<tr><td>{lab}</td><td colspan=4 class=dim>not in econ.json curve</td></tr>")
            continue
        lvl, chg, rank, n = c
        v = verdict(rank)
        trs.append(f'<tr><td>{lab}</td><td class="num">{lvl:.2f}%</td>'
                   f'<td class="num {tone(chg)}">{chg * 100:+.0f} bp</td>'
                   f'<td class="num">{ordinal(rank)}</td>'
                   f'<td><span class="vb {vclass(v)}">{esc(v)}</span></td></tr>')
    series = ec.get("series") or {}
    for sid, lab, unit in (("T10Y2Y", "2s10s", "pp"), ("BAMLH0A0HYM2", "HY OAS", "pp")):
        s = series.get(sid)
        c = _weekly_change(s) if s else None
        if c is None:
            trs.append(f"<tr><td>{lab}</td><td colspan=4 class=dim>not in econ.json</td></tr>")
            continue
        chg, rank, n = c
        v = verdict(rank)
        trs.append(f'<tr><td>{lab} <span class=dim>({esc(s.get("latest_date"))})</span></td>'
                   f'<td class="num">{s["latest"]:.2f}</td>'
                   f'<td class="num {tone(chg)}">{chg * 100:+.0f} bp</td>'
                   f'<td class="num">{ordinal(rank)}</td>'
                   f'<td><span class="vb {vclass(v)}">{esc(v)}</span></td></tr>')
    cdate = curve.get("as_of")
    note = []
    if cdate and asof and (date.fromisoformat(asof) - date.fromisoformat(cdate)).days > 1:
        note.append(f"Curve is FRED's latest, dated {cdate} (FRED posts with a lag).")
    stale = curve.get("stale_tenors") or []
    if stale:
        note.append("Stale tenors: " + ", ".join(map(str, stale)) + ".")
    macro = []
    for sid, fmt in (("CPIAUCSL", "{:.1f}%"), ("UNRATE", "{:.1f}%"), ("PAYEMS", "{:+.0f}k")):
        s = series.get(sid)
        if s and _num(s.get("latest")) is not None:
            d = s.get("latest_date", "")
            macro.append(f'{esc(s.get("label"))} {fmt.format(s["latest"])} '
                         f'<span class=dim>({esc(d[:7])}; 3 mo change {s.get("chg_3m"):+g})</span>')
    body = ("<table><tr><th></th><th class=num>level</th><th class=num>week</th>"
            "<th class=num title='size of the change among its own changes of the same "
            "length'>size pctile</th><th>verdict</th></tr>" + "".join(trs) + "</table>")
    if macro:
        body += '<p class="foot">Latest monthly prints: ' + " · ".join(macro) + "</p>"
    if note:
        body += _gap(" ".join(note))
    return _card(title, body, sub="Curve tenors: change over five observations, ranked "
                 "among ~3 years of the same. 2s10s and HY OAS: weekly change, ranked "
                 "among their own weekly changes.")


def _risk_row(name, now, was):
    lv, sc = now
    pl = was[0] if was else None
    ps = was[1] if was else None
    chg = "" if ps is None or sc is None else f"{sc - ps:+.2f}"
    moved = pl is not None and pl != lv
    return (f'<tr><td>{esc(name)}</td><td>{esc(pl) if pl else "—"}</td>'
            f'<td class="{"hl" if moved else ""}">{esc(lv)}</td>'
            f'<td class="num dim">{"—" if sc is None else f"{sc:.2f}"} {esc(chg)}</td></tr>')


def section_readings(now: dict | None, prev: dict | None, base: str | None) -> str:
    title = "What changed in regime-desk's readings"
    if not now:
        return _card(title, _gap("Not available: spy_state.json is missing or incomplete, "
                                 "so today's readings cannot be read."))
    if not prev:
        sub = (f"No reading recorded for the {fmt_day(base) if base else 'base'} close yet "
               "— the record (data/brief_history.json) starts when this page first ran. "
               "Today's readings are shown alone.")
    else:
        sub = f"A week ago = the reading recorded at the {fmt_day(prev['asof'])} close."
    p = prev or {}

    def row(label, was, cur, handle=""):
        moved = prev is not None and was != cur
        return (f'<tr><td>{label}</td><td>{esc(was) if prev else "—"}</td>'
                f'<td class="{"hl" if moved else ""}">{esc(cur)}</td>'
                f'<td class="dim">{handle}</td></tr>')

    def fpct(x):
        return "—" if x is None else f"{x * 100:.0f}%"
    rows = [row("Regime label", p.get("regime"), now["regime"],
                f'streak {now.get("streak")} session(s)' if now.get("streak") else "")]
    bn, bp = now.get("breadth") or {}, p.get("breadth") or {}
    rows.append(row("Breadth (share above 50-day)", fpct(bp.get("value")) if prev else None,
                    fpct(bn.get("value")),
                    f'{ordinal(bn.get("pct_rank"))} pctile of its own history'
                    if bn.get("pct_rank") is not None else ""))
    pn, pp = now.get("persistence") or {}, p.get("persistence") or {}
    rows.append(row("Persistence (label holds 20 sessions)",
                    fpct(pp.get("value")) if prev else None, fpct(pn.get("value")),
                    f'for {esc(pn.get("label"))}' if pn.get("label") else ""))
    rn, rp = now.get("reversal") or {}, p.get("reversal") or {}
    rows.append(row("Reversal (20 sessions, by label)", fpct(rp.get("value")) if prev else None,
                    fpct(rn.get("value")),
                    f'any-day base rate {fpct(rn.get("base_rate"))}'
                    if rn.get("base_rate") is not None else ""))
    nn, np_ = now.get("next_regime") or {}, p.get("next_regime") or {}
    rows.append(row("Likeliest label in 20 sessions", np_.get("value") if prev else None,
                    nn.get("value"),
                    f'{fpct(nn.get("share"))} of past {esc(nn.get("label"))} spells'
                    if nn.get("share") is not None else ""))
    bt, btp = now.get("bubble_ttm") or {}, p.get("bubble_ttm") or {}
    if bt:
        rows.append(row("S&P 500 members doubled / halved (12 mo)",
                        f'{btp.get("pct_doubled")}% / {btp.get("pct_halved")}%' if btp else None,
                        f'{bt.get("pct_doubled")}% / {bt.get("pct_halved")}%',
                        "Bubble Watch, trailing twelve months"))
    body = ("<table><tr><th>Reading</th><th>A week ago</th><th>Now</th><th></th></tr>"
            + "".join(rows) + "</table>")
    risks = now.get("risks") or {}
    if risks:
        prisks = p.get("risks") or {}
        body += ("<h3>Risk axes</h3><table><tr><th>Axis</th><th>A week ago</th><th>Now</th>"
                 "<th class=num>score, change</th></tr>"
                 + "".join(_risk_row(k, v, prisks.get(k)) for k, v in risks.items())
                 + "</table>")
    top = now.get("scanner_top") or []
    if top:
        ptop = p.get("scanner_top") or []
        if prev and ptop:
            new = [t for t in top if t not in ptop]
            out = [t for t in ptop if t not in top]
            body += (f'<p class="foot">Scanner top ten now: {esc(", ".join(top))}. '
                     f'In since a week ago: {esc(", ".join(new) or "none")}; '
                     f'out: {esc(", ".join(out) or "none")}.</p>')
        else:
            body += f'<p class="foot">Scanner top ten now: {esc(", ".join(top))}.</p>'
    return _card(title, body, sub=esc(sub))


def section_releases(inp: Inputs, ahead: list[str], back: list[str]) -> str:
    title = "Economic releases"
    rl = inp["releases.json"]
    if not isinstance(rl, dict):
        return _card(title, _gap(inp.gap("releases.json")))
    rows = rl.get("releases") or []
    stars = {3: "high", 2: "medium", 1: "low"}

    def tr(r):
        return (f'<tr><td>{fmt_day(r["date"])}</td><td class=num>{esc(r.get("time"))}</td>'
                f'<td>{esc(r.get("name"))}</td><td class=dim>{esc(r.get("agency"))}</td>'
                f'<td><span class="imp i{r.get("importance", 1)}">'
                f'{stars.get(r.get("importance"), "")}</span></td></tr>')
    wk = [r for r in rows if r.get("date") in ahead]
    past = [r for r in rows if back and back[0] < r.get("date", "") <= back[-1]]
    later = [r for r in rows if r.get("date", "") > ahead[-1]][:3]
    body = ""
    if past:
        body += "<h3>Last week</h3><table>" + "".join(tr(r) for r in past) + "</table>"
    body += "<h3>This week</h3>"
    body += ("<table>" + "".join(tr(r) for r in wk) + "</table>") if wk else \
        _gap("None of the tracked BLS/BEA releases falls in these five weekdays.")
    if later:
        body += "<h3>Next after that</h3><table>" + "".join(tr(r) for r in later) + "</table>"
    notes = []
    if rl.get("missing"):
        notes.append("The calendar could not read: " + ", ".join(map(str, rl["missing"])) + ".")
    notes.append("Tracked: the BLS/BEA releases in data/releases.json only; FOMC, Treasury "
                 "auctions and ISM are not in it. Times ET.")
    return _card(title, body + _gap(" ".join(notes)))


def section_earnings(inp: Inputs, ahead: list[str], back: list[str]) -> str:
    title = "Earnings in the universe"
    er = inp["earnings.json"]
    if not isinstance(er, dict):
        return _card(title, _gap(inp.gap("earnings.json")), cls="wide")
    rows = er.get("earnings") or []
    when = {"pre": "before open", "post": "after close"}
    wk = sorted((r for r in rows if r.get("date") in ahead),
                key=lambda r: (r["date"], -(_num(r.get("mcap")) or 0)))
    trs = []
    for r in wk:
        mc = _num(r.get("mcap"))
        eps = _num(r.get("eps"))
        trs.append(
            f'<tr><td>{fmt_day(r["date"])}</td><td class="tk">{esc(r.get("ticker"))}</td>'
            f'<td>{esc(r.get("name"))}</td><td class=dim>{esc(r.get("sector") if r.get("sector") not in (None, "", "nan") and r.get("sector") == r.get("sector") else "—")}</td>'
            f'<td>{esc(when.get(r.get("time"), "time not given"))}</td>'
            f'<td class=num>{"—" if eps is None else f"{eps:.2f}"}</td>'
            f'<td class="num dim">{esc(r.get("n_est") or "—")}</td>'
            f'<td class=num>{"—" if mc is None else f"{mc / 1e9:,.1f}"}</td>'
            f'<td class=dim>{esc(r.get("quarter"))}</td></tr>')
    notes = []
    end = er.get("end")
    if end and ahead[-1] > end:
        notes.append(f"The calendar file runs only through {end}; days after that are not covered.")
    if er.get("days_failed"):
        notes.append("Days the calendar could not read: " + ", ".join(er["days_failed"]) + ".")
    if er.get("as_of"):
        notes.append(f"Calendar read {er['as_of']}; dates move, confirm before acting on one.")
    done = sorted((r for r in rows if back and back[0] < r.get("date", "") <= back[-1]),
                  key=lambda r: -(_num(r.get("mcap")) or 0))
    if done:
        notes.append(f"Reported over the last five sessions: {len(done)} universe names, "
                     "largest " + ", ".join(r["ticker"] for r in done[:8])
                     + ". The calendar carries no results, so no beat/miss is shown.")
    head = ("<tr><th>Day</th><th>Ticker</th><th>Company</th><th>Sector</th><th>When</th>"
            "<th class=num>Cons. EPS</th><th class=num title='analysts in the consensus'># analysts</th><th class=num>Mkt cap $B</th>"
            "<th>Quarter</th></tr>")
    body = (f"<table>{head}{''.join(trs)}</table>" if trs else
            _gap("No universe names on the calendar for these five weekdays."))
    return _card(title, body + _gap(" ".join(notes)), cls="wide",
                 sub=f"{len(wk)} universe names report {fmt_day(ahead[0], False)} – "
                     f"{fmt_day(ahead[-1], False)}, largest first each day.")


def summary_lines(inp: Inputs, now, prev, ahead) -> list[str]:
    """The top of the page: facts with their handles, no forecasts."""
    out = []
    wm = inp["week_moves.json"]
    g = (wm or {}).get("groups") or {}
    spy = next((r for r in g.get("broad") or [] if r["ticker"] == "SPY"), None)
    if spy:
        v = verdict(spy.get("pct_abs"))
        out.append(f'S&amp;P 500 (SPY) <b class="{tone(spy["ret_5d"])}">{pct(spy["ret_5d"])}</b> '
                   f"over five sessions: a {esc(v)} move, {ordinal(spy.get('pct_abs'))} "
                   f"percentile by size and {ordinal(spy.get('pct'))} percentile signed (1st = worst five sessions on record), against its own "
                   f"five-session moves since {esc(wm.get('history_from'))}.")
    sec = sorted(g.get("sector") or [], key=lambda r: -r["ret_5d"])
    if len(sec) >= 2:
        a, z = sec[0], sec[-1]
        out.append(f"Led by {esc(a['label'])} ({a['ticker']} {pct(a['ret_5d'])}, "
                   f"{ordinal(a.get('pct'))} signed); lagged by {esc(z['label'])} "
                   f"({z['ticker']} {pct(z['ret_5d'])}, {ordinal(z.get('pct'))} signed).")
    big = [r for k in ("broad", "sector", "cross") for r in g.get(k) or []
           if (r.get("pct_abs") or 0) >= 0.95]
    if big:
        out.append(f"{len(big)} of {sum(len(g.get(k) or []) for k in g)} tracked funds moved "
                   "in their own top 5% by size: "
                   + ", ".join(f"{r['ticker']} {pct(r['ret_5d'])}" for r in big[:8]) + ".")
    if now:
        if prev and prev.get("regime") != now["regime"]:
            out.append(f"Regime label changed: {esc(prev['regime'])} → <b>{esc(now['regime'])}</b>.")
        elif prev:
            out.append(f"Regime label unchanged at <b>{esc(now['regime'])}</b>.")
        else:
            out.append(f"Regime label now <b>{esc(now['regime'])}</b> (no recorded reading "
                       "a week back to compare).")
    er = inp["earnings.json"]
    if isinstance(er, dict):
        wk = sorted((r for r in er.get("earnings") or [] if r.get("date") in ahead),
                    key=lambda r: -(_num(r.get("mcap")) or 0))
        if wk:
            out.append(f"Ahead: {len(wk)} universe names report, largest "
                       + ", ".join(f"{r['ticker']} ({fmt_day(r['date'])[:3]})" for r in wk[:4]) + ".")
    rl = inp["releases.json"]
    if isinstance(rl, dict):
        rel = [r for r in rl.get("releases") or [] if r.get("date") in ahead]
        if rel:
            out.append("Scheduled: " + ", ".join(
                f"{esc(r['name'])} {fmt_day(r['date'])[:3]} {esc(r.get('time'))}" for r in rel) + " ET.")
    return out


def section_sources(inp: Inputs, asof: str | None) -> str:
    rows = []
    for name in SOURCES:
        d = inp[name]
        if d is None:
            rows.append(f'<tr><td class=tk>{name}</td><td class="dn">missing</td>'
                        f'<td class=dim>{esc(inp.why.get(name))}</td></tr>')
            continue
        stamp = None
        if isinstance(d, dict):
            stamp = d.get("as_of") or ((d.get("measures") or {}).get("breadth") or {}).get("asof")
        state, cls = "ok", ""
        if stamp and asof:
            try:
                lag = (date.fromisoformat(asof) - date.fromisoformat(stamp[:10])).days
                if lag >= STALE_DAYS:
                    state, cls = f"{lag} days behind", "dn"
            except ValueError:
                pass
        rows.append(f'<tr><td class=tk>{name}</td><td class="{cls}">{state}</td>'
                    f'<td class=dim>{esc(stamp or "no date stamp")}</td></tr>')
    return _card("Sources", "<table>" + "".join(rows) + "</table>"
                 + _gap("All figures come from regime-desk's own published data/ files. "
                        "The retired analog-days signal is not read. Facts, not "
                        "recommendations."))


# ── page ───────────────────────────────────────────────────────────────────

CSS = """
:root{--bg:#0a0c10;--surface:#11141a;--panel:#161a21;--border:rgba(255,255,255,.09);
--ink:#eef1f5;--ink2:#b8bfca;--ink3:#8a93a1;--blue:#6aa8ff;--green:#3fb950;--red:#f85149;--amber:#e3b341}
*{box-sizing:border-box;margin:0}
body{background:var(--bg);color:var(--ink);font:13.5px/1.5 'Geist',system-ui,-apple-system,"Segoe UI",sans-serif;
font-variant-numeric:tabular-nums;padding:22px max(18px,calc((100% - 1760px)/2));}
a{color:var(--blue);text-decoration:none}
header{display:flex;align-items:baseline;gap:18px;flex-wrap:wrap;margin-bottom:14px}
h1{font-size:22px;font-weight:650}
.meta{color:var(--ink3);font-size:12px}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;align-items:start}
@media(max-width:1180px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:760px){.grid{grid-template-columns:1fr}}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:14px 16px;min-width:0}
.card.wide{grid-column:1/-1}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.1em;color:var(--ink3);font-weight:600;margin-bottom:6px}
h3{font-size:11.5px;color:var(--ink2);font-weight:600;margin:10px 0 4px}
.sub{color:var(--ink3);font-size:11.5px;margin-bottom:8px}
table{width:100%;border-collapse:collapse}
th{color:var(--ink3);font-weight:500;font-size:11px;text-align:left;padding:3px 6px;border-bottom:1px solid var(--border)}
td{padding:3px 6px;border-top:1px solid rgba(255,255,255,.04);vertical-align:top}
.num{text-align:right;white-space:nowrap}
.tk{font-weight:600;white-space:nowrap}
.dim{color:var(--ink3)}
.up{color:var(--green)}.dn{color:var(--red)}
.hl{color:var(--amber);font-weight:600}
.vb{font-size:11px;padding:1px 7px;border-radius:999px;border:1px solid var(--border);color:var(--ink3);white-space:nowrap}
.vb.v2{color:var(--ink);border-color:rgba(255,255,255,.25)}
.vb.v3{color:var(--amber);border-color:rgba(227,179,65,.5)}
.vb.v4{color:#fff;background:rgba(248,81,73,.25);border-color:rgba(248,81,73,.6)}
.imp{font-size:11px;color:var(--ink3)}.imp.i3{color:var(--amber)}
.gap{color:var(--ink3);font-size:11.5px;margin-top:8px}
.foot{color:var(--ink2);font-size:12px;margin-top:8px}
.lede{list-style:none;padding:0}
.lede li{padding:4px 0 4px 14px;position:relative;font-size:14px}
.lede li:before{content:"";position:absolute;left:0;top:12px;width:6px;height:6px;border-radius:50%;background:var(--blue)}
footer{color:var(--ink3);font-size:11px;margin-top:18px}
"""


def render(inp: Inputs, hist: dict | None, now_utc: datetime | None = None) -> str:
    now_utc = now_utc or datetime.now(timezone.utc)
    wm = inp["week_moves.json"] if isinstance(inp["week_moves.json"], dict) else {}
    cur = readings(inp)
    asof = wm.get("as_of") or (cur or {}).get("asof") or now_utc.astimezone(ET).date().isoformat()
    sessions = wm.get("sessions") or []
    base = sessions[0] if sessions else None
    back = sessions
    prev = prior_reading(hist, base)
    ahead = lookahead_days(asof)
    mon = date.fromisoformat(asof) - timedelta(days=date.fromisoformat(asof).weekday())
    spy = next((r for r in (wm.get("groups") or {}).get("broad") or []
                if r["ticker"] == "SPY"), None)
    lede = summary_lines(inp, cur, prev, ahead)
    back_txt = (f"{fmt_day(base, False)} close → {fmt_day(asof, False)} close"
                if base else "last five sessions (no session list)")
    gen = now_utc.astimezone(ET).strftime("%a %b %d, %I:%M %p ET").replace(" 0", " ")
    cards = [
        _card("The week in brief",
              ('<ul class="lede">' + "".join(f"<li>{x}</li>" for x in lede) + "</ul>")
              if lede else _gap("Nothing to summarise: the look-back sources are missing."),
              cls="wide"),
        section_funds(inp, "broad", "Indexes"),
        section_funds(inp, "sector", "Sectors (SPDRs and industry funds)",
                      spy_ret=spy["ret_5d"] if spy else None),
        section_themes(inp),
        section_cross(inp, cur, prev),
        section_rates(inp, asof),
        section_readings(cur, prev, base),
        section_releases(inp, ahead, back),
        section_sources(inp, asof),
        section_earnings(inp, ahead, back),
    ]
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>Monday brief — week of {fmt_day(mon.isoformat(), False)} — Regime Desk</title>
<style>{CSS}</style>
</head>
<body>
<header>
  <h1>Monday brief · week of {fmt_day(mon.isoformat(), False)}, {mon.year}</h1>
  <span class="meta">Looking back: {esc(back_txt)} · Looking ahead: {fmt_day(ahead[0])} – {fmt_day(ahead[-1])}</span>
  <span class="meta">Built {esc(gen)} · <a href="index.html">← Regime Desk</a></span>
</header>
<div class="grid">
{''.join(cards)}
</div>
<footer>Size percentiles rank a move's magnitude among the same instrument's own moves of the
same length over the scan's price history (about three years); "vs vol" divides it by the prior
year's daily volatility scaled to five sessions. Verdicts: quiet below the 40th, typical to the
80th, large to the 95th, very large to the 99th, extreme above. Look-ahead is five weekdays;
exchange holidays are not checked. Facts, not recommendations — not investment advice.</footer>
</body>
</html>
"""


# ── when to build, and the git backfill ─────────────────────────────────────

def is_due(now_utc: datetime) -> bool:
    """Friday after 16:00 ET through Monday 09:30 ET: the week is closed and
    Monday's session has not started, so the page describes a whole week."""
    t = now_utc.astimezone(ET)
    wd, hm = t.weekday(), t.hour * 60 + t.minute
    return (wd == 4 and hm >= 16 * 60) or wd in (5, 6) or (wd == 0 and hm < 9 * 60 + 30)


def _git(*args) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8").stdout


def seed_from_git(n: int, ref: str = "HEAD") -> dict:
    """Backfill the readings record from the last commit of each of the last n
    session dates that touched data/spy_state.json. Local use: CI clones are
    shallow. Readings are what was published that day, not recomputed."""
    log = _git("log", ref, "--format=%H", "--", "data/spy_state.json").split()
    hist = _load_history(DATA)
    seen = set(hist.get("readings") or {})
    for sha in log:
        def reader(name, sha=sha):
            if name == HISTORY_FILE:
                raise FileNotFoundError(name)
            return _git("show", f"{sha}:data/{name}")
        r = readings(Inputs(reader=reader))
        if not r or not r.get("asof") or r["asof"] in seen:
            continue
        seen.add(r["asof"])
        hist = upsert_history(hist, r)
        if len(seen) >= n:
            break
    return hist


def self_contained_problems(page: str) -> list[str]:
    """The brief is not index.html, so validator.validate (which demands
    window.SNAPSHOT and the dashboard views) does not apply; this keeps the
    same self-contained guarantees: no script src, no fetch/XHR, no
    cross-origin URL in an attribute or CSS url()."""
    import re
    out = []
    if re.search(r'<script[^>]+src\s*=', page, re.I):
        out.append("external <script src>")
    if re.search(r'fetch\s*\(|XMLHttpRequest', page):
        out.append("fetch( or XMLHttpRequest")
    if re.search(r'''(?:src|srcset)\s*=\s*["'](?:https?:)?//''', page, re.I):
        out.append("cross-origin src")
    if re.search(r'''url\(\s*["']?(?:https?:)?//''', page, re.I):
        out.append("cross-origin CSS url()")
    if len(page) < 2000:
        out.append(f"page too small ({len(page)} bytes)")
    return out


def _load_history(data_dir: Path) -> dict:
    try:
        return json.loads((Path(data_dir) / HISTORY_FILE).read_text(encoding="utf-8"))
    except Exception:
        return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--when-due", action="store_true")
    ap.add_argument("--seed-git", type=int, default=0)
    ap.add_argument("--out", default=str(DOCS / "brief.html"))
    a = ap.parse_args(argv)

    if a.seed_git:
        hist = seed_from_git(a.seed_git)
        (DATA / HISTORY_FILE).write_text(json.dumps(hist, indent=1), encoding="utf-8")
        print(f"brief: seeded {len(hist['readings'])} readings from git")

    inp = Inputs(DATA)
    hist = upsert_history(inp[HISTORY_FILE], readings(inp))
    (DATA / HISTORY_FILE).write_text(json.dumps(hist, indent=1), encoding="utf-8")
    now = datetime.now(timezone.utc)
    out = Path(a.out)
    if a.when_due and not is_due(now) and out.exists():
        print("brief: readings recorded; page not due (Fri 16:00 ET – Mon 09:30 ET)")
        return 0
    page = render(inp, hist, now)
    problems = self_contained_problems(page)
    if problems:
        print("brief: page failed the self-contained check: " + "; ".join(problems))
        return 1
    out.write_text(page, encoding="utf-8")
    gaps = [n for n in SOURCES if inp[n] is None]
    print(f"brief: wrote {out.name} ({len(page):,} bytes); missing sources: {gaps or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
