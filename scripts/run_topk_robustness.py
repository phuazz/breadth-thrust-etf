"""Top-K rotation strategy: rebalance-frequency robustness + trade history.

The Test 10 result in run_robustness.py established that the cross-sectional
top-K-by-breadth rotation paradigm is the right deployment paradigm. This
script drills into that strategy specifically:

  1. Rebalance-frequency sensitivity grid: K ∈ {3, 5, 7} × cadence ∈
     {Daily, Weekly Fri, Bi-weekly Fri, Month-end}. Compares Sharpe, max DD,
     total return, annual turnover, n flips.

  2. Trade history: for each rebalance date of the headline variant
     (K=7 weighted-by-breadth, weekly Friday), list the ETFs held and their
     weights. This is the trade explorer table.

  3. Headline equity curve for K=5 and K=7 weekly Friday, including the
     turnover series for the trade-impact chart.

Output: data/topk_robustness.json

Run: python scripts/run_topk_robustness.py
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
OUT_PATH = DATA_DIR / "topk_robustness.json"

sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
sys.stdout.reconfigure(encoding="utf-8")

from run_portfolio import (  # noqa: E402
    build_panels, run_portfolio, top_k_breadth_weight, equal_weight_all_fn,
)
from run_improvements import compute_stats  # noqa: E402
from run_ma200_sweep import MA_PERIOD  # noqa: E402
from backtest import download_spy_close  # noqa: E402
from price_panel_guard import (  # noqa: E402
    assert_attribution_sane, assert_decision_session_present,
    assert_panel_usable,
)
from rebalance_records import latest_rebalance_record  # noqa: E402

# Phase 12 cost calibration: Strategy A trades 14 US sector / broad ETFs
# via SPDR Select Sector proxies (XLE, XLF, XLV, XLI, XLP, XLY, XLU, XLB,
# XLC, XLRE) plus SPY, QQQ, IJR, SOXX. These are extremely liquid —
# typical bid-ask 0.5-3 bps. Realistic blended one-way cost: ~2 bps
# (was uniform 5 — over-conservative for US-sector-grade liquidity).
COST_BPS = 2
COST_FRAC = COST_BPS / 10_000

# Phase 20 (Idea 2, 2026-05-27): sector-RELATIVE breadth for the signal.
# Strategy A previously ranked sectors by ABSOLUTE breadth; in a market-wide
# rally where everything is bullish, that effectively becomes a market-beta
# strategy. The relative signal subtracts the cross-sectional mean at each
# date, so we pick sectors that are GENUINELY leading on a breadth basis,
# not just sectors riding a market-wide tide.
#
# Empirical result vs absolute (deployed gated 4-way blend):
#   Full backtest : Sharpe +0.009, Total +6.6pp, DD +0.1pp (flat)
#   2022 only     : Sharpe +0.24,  Total +2.1pp
#   2022-onwards  : Sharpe +0.05,  Total +5.9pp, DD +0.3pp shallower
#   SPY corr (A)  : 0.926 -> 0.832 (clean diversification gain)
#
# Trade-history display still uses ABSOLUTE breadth so users see
# real "SOXX held at 75% breadth" not "+12% relative". Signal vs display
# are decoupled.
USE_RELATIVE_BREADTH_SIGNAL = True


def _to_signal_panel(breadths_abs: pd.DataFrame) -> pd.DataFrame:
    """Convert the absolute breadth panel into the SIGNAL panel that the
    weight function actually ranks on. With USE_RELATIVE_BREADTH_SIGNAL
    we subtract the cross-sectional mean per date; otherwise return the
    absolute panel unchanged."""
    if not USE_RELATIVE_BREADTH_SIGNAL:
        return breadths_abs
    return breadths_abs.sub(breadths_abs.mean(axis=1, skipna=True), axis=0)


# WS18 (2026-08-22): "Weekly Mon" is the DEPLOYED cell and must be present,
# because main() captures headline_payload by matching HEADLINE_FREQ_NAME
# against this grid. Changing the constant without adding the cell left the
# payload None and every engine died on it — loudly, which was the right
# failure, but the grid is the other half of the same decision.
# "Weekly Fri" is KEPT as a comparison rather than replaced: after a cadence
# move the incumbent is the single most useful row in this table.
REBAL_FREQS = [
    ("Daily",         "D"),
    ("Weekly Mon",    "W-MON"),
    ("Weekly Fri",    "W-FRI"),
    ("Bi-weekly Fri", "2W-FRI"),
    ("Month-end",     "BME"),
]
K_GRID = [3, 5, 7]
HEADLINE_K = 7
HEADLINE_FREQ_NAME = "Weekly Mon"
# WS18 (2026-08-22): the whole book moved to a Monday rebalance so
# every sleeve ranks at rd-1. Under the Friday cadence sleeve D could
# only reach rd-2 - the European data is a session late at every hour
# of the decision window - so the live book could not implement what
# this engine backtests, for 20% of NAV, weekly.
HEADLINE_FREQ = "W-MON"


def _safe(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(f) or math.isinf(f)) else f


def round_series(values, ndigits=4):
    out = []
    for v in values:
        try:
            f = float(v)
            out.append(round(f, ndigits) if not (math.isnan(f) or math.isinf(f)) else None)
        except (TypeError, ValueError):
            out.append(None)
    return out


def turnover_stats(weight_panel: pd.DataFrame, eligible: pd.Timestamp) -> dict:
    """Annual turnover and number of allocation flips."""
    wp = weight_panel.loc[weight_panel.index >= eligible].copy()
    diff = wp.diff().abs().sum(axis=1).fillna(0)
    n_years = (wp.index[-1] - wp.index[0]).days / 365.25
    annual_to = float(diff.sum() / n_years) if n_years > 0 else 0.0
    # Flip = any day where weights change materially
    flips = int((diff > 1e-6).sum())
    return {
        "annual_turnover": annual_to,
        "n_flips": flips,
        "n_years": float(n_years),
    }


def build_trade_history(weight_panel: pd.DataFrame,
                        breadth_panel: pd.DataFrame,
                        eligible: pd.Timestamp,
                        top_n: int | None = None) -> list[dict]:
    """One row per rebalance date with non-zero weight changes.

    Each row: { date, holdings: [(etf, weight, breadth_pct)] }
    The breadth value recorded for each ETF is the value the engine
    actually USED to decide the weight — i.e. the PRIOR trading day's
    breadth — not the breadth at the rebalance date itself. This way the
    displayed share-math (breadth / sum) exactly reproduces the weight
    with no day-shift discrepancy.

    Only emits rows where weights actually changed vs the previous row
    (collapses the daily ffill into actual rebalance events).
    """
    wp = weight_panel.loc[weight_panel.index >= eligible].copy()
    bp = breadth_panel.reindex(wp.index, method="ffill")
    full_idx = list(wp.index)
    out: list[dict] = []
    prev: pd.Series | None = None
    for i, (dt, row) in enumerate(wp.iterrows()):
        if prev is None or not np.allclose(row.values, prev.values, atol=1e-6):
            non_zero = row[row > 1e-6].sort_values(ascending=False)
            # Skip rows with no holdings (pre-signal warm-up period)
            if len(non_zero) == 0:
                prev = row
                continue
            decision_date = full_idx[i - 1] if i > 0 else full_idx[i]
            holdings = []
            for etf, w in non_zero.items():
                b_val = bp.loc[decision_date, etf] if etf in bp.columns else None
                holdings.append({
                    "etf": etf,
                    "weight": round(float(w), 4),
                    "breadth_pct": round(float(b_val) * 100, 1) if b_val == b_val else None,
                })
  # decision_date is the session this rebalance actually RANKED on.
            # All four engines computed it and threw it away, so a
            # rebalance could not say which session decided it. On
            # 2026-08-14 a vendor hole at Thu 13 Aug in the .DE lines
            # moved Strategy D's decision to Wed 12 Aug and flipped
            # EXH3/EXV3 on a 1.3pp margin, invisibly. Recorded now so a
            # stale or divergent decision session is readable, not
            # inferred.
            out.append({
                "date": dt.strftime("%Y-%m-%d"),
                "decision_date": decision_date.strftime("%Y-%m-%d"),
                "holdings": holdings,
            })
            prev = row
    if top_n is not None and len(out) > top_n:
        out = out[-top_n:]
    return out


def main(weekly_orders=None) -> int:
    print("Building panels (closes + ma200 breadth) for all ETFs ...", flush=True)
    closes, breadths, etfs_used = build_panels()
    # Phase 20 (Idea 2): build the SIGNAL panel (relative breadth = sector -
    # cross-sectional mean). The absolute panel is kept for trade-history
    # display. Toggle via USE_RELATIVE_BREADTH_SIGNAL at top of file.
    signal_panel = _to_signal_panel(breadths)
    signal_label = ("relative breadth (cross-sectional)"
                     if USE_RELATIVE_BREADTH_SIGNAL else "absolute breadth")
    print(f"  Signal: {signal_label}")
    print(f"  {len(etfs_used)} ETFs used: {etfs_used}")

    # Eligible start: same logic as run_portfolio
    starts = []
    for etf in etfs_used:
        b = breadths[etf].dropna()
        if len(b):
            starts.append(b.index.min())
    eligible = max(starts)
    eligible = pd.Timestamp(eligible.date()) + pd.Timedelta(days=MA_PERIOD)
    eligible = (closes.index[closes.index >= eligible][0]
                if (closes.index >= eligible).any() else closes.index[MA_PERIOD])
    print(f"  Eligible start: {eligible.date()}")

    # Every member must carry a usable close series across the window the
    # backtest actually runs over. The breadth panel allocates to a member
    # whatever its price column looks like, so a missing column does not stop
    # the sleeve holding it — it just scores every held day at zero. That is
    # the 2026-08-15 SOXX defect, and it costs sleeve A 17 points of total
    # return without a single error being raised.
    assert_panel_usable(closes, "Strategy A closes", window_start=eligible)
    # A session absent from the price index redates the decision (the engine
    # ranks at get_loc(rd) - 1); an unpriced member on a present session only
    # mis-marks a day, because this sleeve ranks on breadth. Trades NYSE.
    assert_decision_session_present(closes, "NYSE", HEADLINE_FREQ, eligible,
                                    "Strategy A closes", hollow_is_fail=False)

    # =====================================================================
    # 1. Rebalance-frequency sensitivity grid
    # =====================================================================
    print("\n=== Rebalance-frequency sensitivity: K × cadence ===")
    grid: dict[str, dict[str, dict]] = {}
    headline_payload: dict | None = None

    for K in K_GRID:
        grid[f"K={K}"] = {}
        print(f"\n  --- K = {K} (top-{K}, weighted by breadth excess) ---")
        for freq_name, freq_code in REBAL_FREQS:
            weight_fn = top_k_breadth_weight(K)
            if weekly_orders and K == HEADLINE_K and freq_name == HEADLINE_FREQ_NAME:
                from postfill_inputs import published_weights
                weight_fn = published_weights(weight_fn, weekly_orders, closes)
            r = run_portfolio(closes, signal_panel, weight_fn,
                              eligible, rebalance_freq=freq_code,
                              cost=COST_FRAC)
            eq_window = r["equity"].loc[r["equity"].index >= eligible]
            eq_window = eq_window / eq_window.iloc[0]
            st = compute_stats(r["equity"], eligible)
            to = turnover_stats(r["weights"], eligible)
            grid[f"K={K}"][freq_name] = {
                "sharpe": _safe(st["sharpe"]),
                "total_return": _safe(st["total_return"]),
                "max_dd": _safe(st["max_dd"]),
                "annual_turnover": _safe(to["annual_turnover"]),
                "n_flips": int(to["n_flips"]),
            }
            print(f"    {freq_name:<14}  Sharpe {st['sharpe']:+.2f}   "
                  f"totRet {st['total_return']*100:+5.0f}%   "
                  f"DD {st['max_dd']*100:>4.1f}%   "
                  f"turnover/yr {to['annual_turnover']:>4.2f}   "
                  f"flips {to['n_flips']:>3d}")

            # Snapshot the headline (K=HEADLINE_K, HEADLINE_FREQ_NAME)
            if K == HEADLINE_K and freq_name == HEADLINE_FREQ_NAME:
                headline_run = r
                # Trade history
                trades = build_trade_history(r["weights"], breadths, eligible)
                # The last rebalance RUN, traded or held (2026-09-03). See
                # rebalance_records.py: trade_history is the change log.
                latest_rebalance = latest_rebalance_record(
                    r["weights"], breadths, r["rebalance_dates"],
                    "breadth_pct", eligible)
                if weekly_orders:
                    from postfill_inputs import confirm_fills
                    confirm_fills(latest_rebalance, weekly_orders, r, closes)
                headline_payload = {
                    "K": K,
                    "rebal_freq": freq_name,
                    "rebal_freq_code": freq_code,
                    "n_etfs": len(etfs_used),
                    "etfs_used": etfs_used,
                    "eligible_start": eligible.strftime("%Y-%m-%d"),
                    "headline_stats": grid[f"K={K}"][freq_name],
                    "headline_equity_dates": [d.strftime("%Y-%m-%d")
                                              for d in eq_window.index],
                    "headline_equity": round_series(eq_window.values),
                    # n_rebalances counted TRADES until 2026-09-03; it is
                    # re-stated below once the rebalance grid is sampled.
                    "n_rebalances": len(trades),
                    "n_trades": len(trades),
                    "trade_history": trades,
                    "latest_rebalance": latest_rebalance,
                }

    # =====================================================================
    # 2. Side panel: K=5 weekly Friday equity (for chart overlay)
    # =====================================================================
    r5 = run_portfolio(closes, signal_panel, top_k_breadth_weight(5),
                       eligible, rebalance_freq="W-FRI", cost=COST_FRAC)
    eq5 = r5["equity"].loc[r5["equity"].index >= eligible]
    eq5 = eq5 / eq5.iloc[0]

    # K=3 for visual comparison
    r3 = run_portfolio(closes, signal_panel, top_k_breadth_weight(3),
                       eligible, rebalance_freq="W-FRI", cost=COST_FRAC)
    eq3 = r3["equity"].loc[r3["equity"].index >= eligible]
    eq3 = eq3 / eq3.iloc[0]

    # =====================================================================
    # 3. Headline portfolio: weight panel, attribution, weekly allocation
    # =====================================================================
    # Use the same run for the published return, attribution and allocation.
    headline_weights = headline_run["weights"].loc[headline_run["weights"].index >= eligible]

    # Per-ETF performance attribution
    # daily_ret_etf = closes.pct_change(); used_weight = yesterday's weight
    # daily contribution per ETF = used_weight * daily_ret_etf
    # sum over the in-window days → P&L contribution. Express also annualised.
    rets = closes.pct_change().fillna(0).loc[headline_weights.index]
    used_w = headline_weights.shift(1).fillna(0)
    daily_contrib = used_w * rets  # DataFrame: per-ETF daily contribution
    total_contrib_per_etf = daily_contrib.sum()  # additive contribution
    total_all = float(total_contrib_per_etf.sum())
    avg_ret_when_held = {}
    for etf in closes.columns:
        if etf not in daily_contrib.columns:
            continue
        # Average daily *ETF* return on days when we held this ETF
        held_mask = used_w[etf] > 1e-6
        n_held = int(held_mask.sum())
        if n_held == 0:
            avg_ret_when_held[etf] = {"days_held": 0, "ann_return_when_held": None}
        else:
            mean_daily = float(rets.loc[held_mask, etf].mean())
            ann_return = (1.0 + mean_daily) ** 252 - 1.0
            avg_ret_when_held[etf] = {
                "days_held": n_held,
                "ann_return_when_held": _safe(ann_return),
            }

    # Per-ETF time-in-portfolio + attribution
    attribution = {}
    for etf in closes.columns:
        if etf not in headline_weights.columns:
            continue
        held_days = int((headline_weights[etf] > 1e-6).sum())
        total_days = len(headline_weights)
        pnl = float(total_contrib_per_etf.get(etf, 0.0))
        attribution[etf] = {
            "days_held": held_days,
            "pct_of_days": round(held_days / total_days * 100, 1) if total_days else 0.0,
            "avg_weight_when_held": (
                round(float(headline_weights[etf][headline_weights[etf] > 1e-6].mean()), 4)
                if held_days else 0.0
            ),
            "ann_return_when_held": avg_ret_when_held[etf].get("ann_return_when_held"),
            "contribution_to_total_return": _safe(pnl),
            "pct_of_total_contribution": (
                round(pnl / total_all * 100, 1) if total_all != 0 else 0.0
            ),
        }

    # Last gate before anything is written. The panel guard above should have
    # caught the cause; this catches the symptom, by any route into a dead
    # return column that the panel guard has not been taught about.
    assert_attribution_sane(attribution, "Strategy A attribution")

    # Weekly allocation snapshot for the stacked-area chart. Sampled at the
    # ACTUAL rebalance grid, not every Friday: under a holiday-aware cadence a
    # decision can land on a Thursday and a dayofweek filter would drop it.
    weekly_idx = headline_run["rebalance_dates"]
    weekly_idx = weekly_idx[weekly_idx >= eligible]
    weekly_w = headline_weights.loc[weekly_idx]
    weekly_w = weekly_w.loc[(weekly_w.sum(axis=1) > 0.5)]  # skip warm-up

    # =====================================================================
    # 4. Benchmarks: SPY buy-and-hold and equal-weight all 11
    # =====================================================================
    print("\n=== Benchmarks ===")
    spy_close = download_spy_close(closes.index.min().strftime("%Y-%m-%d"),
                                    (closes.index.max() + pd.Timedelta(days=5)).strftime("%Y-%m-%d"))
    spy_close = spy_close.reindex(closes.index).ffill()
    spy_window = spy_close.loc[spy_close.index >= eligible]
    spy_eq = (spy_window / spy_window.iloc[0])
    spy_stats = compute_stats(spy_close, eligible)
    print(f"  SPY               Sharpe {spy_stats['sharpe']:+.2f}   "
          f"totRet {spy_stats['total_return']*100:+.0f}%   DD {spy_stats['max_dd']*100:.1f}%")

    ew_run = run_portfolio(closes, breadths, equal_weight_all_fn,
                            eligible, rebalance_freq=HEADLINE_FREQ,
                            cost=COST_FRAC)
    ew_eq = ew_run["equity"].loc[ew_run["equity"].index >= eligible]
    ew_eq = ew_eq / ew_eq.iloc[0]
    ew_stats = compute_stats(ew_run["equity"], eligible)
    print(f"  Equal-weight all   Sharpe {ew_stats['sharpe']:+.2f}   "
          f"totRet {ew_stats['total_return']*100:+.0f}%   DD {ew_stats['max_dd']*100:.1f}%")

    benchmarks = {
        "spy_buy_hold": {
            "label": "SPY buy-and-hold",
            "dates": [d.strftime("%Y-%m-%d") for d in spy_eq.index],
            "equity": round_series(spy_eq.values),
            "sharpe": _safe(spy_stats["sharpe"]),
            "total_return": _safe(spy_stats["total_return"]),
            "max_dd": _safe(spy_stats["max_dd"]),
            "cagr": _safe(spy_stats.get("cagr")),
        },
        # Key name was `equal_weight_11` while the Strategy A universe was
        # 11 sectors (pre-Phase-24). The series itself is computed over
        # whatever `closes` columns exist at the time of the run, so the
        # data is always correct for the current universe. Renamed to
        # `equal_weight_14` to match the current universe; template.html
        # accepts either key for back-compat with older committed JSONs.
        "equal_weight_14": {
            "label": "Equal-weight 14 sector ETFs (no signal)",
            "dates": [d.strftime("%Y-%m-%d") for d in ew_eq.index],
            "equity": round_series(ew_eq.values),
            "sharpe": _safe(ew_stats["sharpe"]),
            "total_return": _safe(ew_stats["total_return"]),
            "max_dd": _safe(ew_stats["max_dd"]),
            "cagr": _safe(ew_stats.get("cagr")),
        },
    }

    # Strategy stats — recompute with cagr included
    strat_stats_full = compute_stats(headline_run["equity"], eligible)
    headline_payload["headline_stats_full"] = {
        "sharpe": _safe(strat_stats_full["sharpe"]),
        "total_return": _safe(strat_stats_full["total_return"]),
        "max_dd": _safe(strat_stats_full["max_dd"]),
        "cagr": _safe(strat_stats_full.get("cagr")),
        "annual_turnover": headline_payload["headline_stats"]["annual_turnover"],
        "n_flips": headline_payload["headline_stats"]["n_flips"],
    }

    # =====================================================================
    # Output payload
    # =====================================================================
    # Phase 10.1 harmonisation (2026-05-25): weekly_allocation,
    # weekly_allocation_dates, and attribution previously lived at the TOP
    # level of this JSON with a 'headline_' prefix (legacy from Phase 1)
    # — but Strategy B/C/D nest the equivalent fields under .headline. The
    # inconsistency caused a Phase 10 bug where the Trade History blend
    # chart couldn't find A's allocation. They are now nested under
    # .headline to match B/C/D. The k3/k5 weekly equity curves stay at
    # top level — they are A-specific K-sensitivity reference series, not
    # "the headline" data, so the asymmetry is intentional there.
    headline_payload["weekly_allocation_dates"] = [
        d.strftime("%Y-%m-%d") for d in weekly_w.index
    ]
    headline_payload["weekly_allocation"] = {
        etf: round_series(weekly_w[etf].values, ndigits=4)
        for etf in weekly_w.columns
    }
    # The count of rebalances is the grid the allocation series samples, not
    # the number of weeks that traded (2026-09-03).
    headline_payload["n_rebalances"] = int(len(weekly_w))
    headline_payload["attribution"] = attribution
    payload = {
        "computed_at_utc": datetime.now(timezone.utc).isoformat(),
        "cost_bps": COST_BPS,  # Phase 12 per-strategy cost calibration
        "rebalance_freq_grid": grid,
        "headline": headline_payload,
        "k5_weekly_dates": [d.strftime("%Y-%m-%d") for d in eq5.index],
        "k5_weekly_equity": round_series(eq5.values),
        "k3_weekly_dates": [d.strftime("%Y-%m-%d") for d in eq3.index],
        "k3_weekly_equity": round_series(eq3.values),
        "benchmarks": benchmarks,
    }

    OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nWrote {OUT_PATH.relative_to(PROJECT_ROOT)}")

    # Headline summary
    print()
    print("=" * 90)
    print(f"TOP-K ROTATION HEADLINE — K={HEADLINE_K}, {HEADLINE_FREQ_NAME} rebalance")
    print("=" * 90)
    h = headline_payload["headline_stats"]
    print(f"  Sharpe          : {h['sharpe']:+.2f}")
    print(f"  Total return    : {h['total_return']*100:+.1f}%")
    print(f"  Max drawdown    : {h['max_dd']*100:.1f}%")
    print(f"  Annual turnover : {h['annual_turnover']:.2f}")
    print(f"  Number of flips : {h['n_flips']}")
    print(f"  Number of rebals: {headline_payload['n_rebalances']}")
    return 0


if __name__ == "__main__":
    from postfill_inputs import deployed_orders
    sys.exit(main(deployed_orders("A", sys.argv[1:])))
