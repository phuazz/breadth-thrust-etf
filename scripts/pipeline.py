"""Dashboard pipeline — inject result JSONs into template.html, write docs/index.html.

Phase 3 dashboard (5 tabs):
  - Monitor   : per-ETF live state cards (today's allocation under MA200 + 50/150)
  - Strategy  : MA200 verdict, per-ETF comparison table, threshold robustness chart
  - ETF Detail: drill-in — breadth time series, equity curve, long episodes table
  - Portfolio : relative-strength portfolio construction (top-K by breadth)
  - Method    : signal definition, data sources, OOS validation, caveats

Inputs (loaded automatically):
  - data/ma200_sweep.json           (per-ETF sweep + monitor + detail blocks)
  - data/portfolio_construction.json (top-K portfolio variants vs benchmarks)

Output:
  - docs/index.html  (GitHub Pages root)

Per CLAUDE.md:
  - White theme, sans-serif, high contrast.
  - template.html stays under 200 KB. Built artefact will be ~1-3 MB
    due to inlined per-ETF equity / breadth series — NEVER re-read it
    into Claude context.

Run:
    python scripts/pipeline.py
"""

from __future__ import annotations

import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from etf_registry import (ETF_REGISTRY, EUROPE_SUPERSECTORS_CANDIDATE, UNIVERSE_COUNTRIES,
                          UNIVERSE_ETFS, UNIVERSE_EUROPE_SECTORS, display_ticker_map)  # noqa: E402
from strategy_freshness import verdict_has_lapsed  # noqa: E402
from price_gap_context import gap_context, market_closure_context  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
TEMPLATE = PROJECT_ROOT / "template.html"
DOCS = PROJECT_ROOT / "docs"
OUT = DOCS / "index.html"


PLACEHOLDER_START = "// __DASHBOARD_DATA_START__"
PLACEHOLDER_END = "// __DASHBOARD_DATA_END__"


def load_ma200() -> dict | None:
    """Load data/ma200_sweep.json. Trims winner_equity_curves to only the
    series the dashboard actually renders (family_b, family_d, buy_and_hold)
    — family_a and family_c equity curves stay in the source JSON for
    reproducibility but are dropped from the inlined dashboard payload to
    keep docs/index.html under ~3 MB.
    """
    path = DATA_DIR / "ma200_sweep.json"
    if not path.exists():
        return None
    blob = json.loads(path.read_text(encoding="utf-8"))
    if "winner_equity_curves" in blob:
        trimmed = {}
        for etf, ws in blob["winner_equity_curves"].items():
            trimmed[etf] = {
                k: v for k, v in ws.items()
                if k in ("family_b", "family_d", "buy_and_hold")
            }
        blob["winner_equity_curves"] = trimmed
    return blob


def load_portfolio() -> dict | None:
    path = DATA_DIR / "portfolio_construction.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_extended_history() -> dict | None:
    path = DATA_DIR / "extended_history.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_topk_robustness() -> dict | None:
    """Load data/topk_robustness.json: rebalance-frequency grid + trade history
    for the top-K rotation headline variant (K=7 weekly Friday)."""
    path = DATA_DIR / "topk_robustness.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_asset_class() -> dict | None:
    """Load data/asset_class_rotation.json: Strategy B (Phase 2) — asset-class
    momentum rotation across 14 broad ETFs (US equity / Intl / EM / RE /
    commodities / bonds)."""
    path = DATA_DIR / "asset_class_rotation.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_thematic() -> dict | None:
    """Load data/thematic_rotation.json: Strategy C (Phase 3) — thematic
    momentum rotation across 16 thematic ETFs (AI / cyber / clean energy /
    biotech / commodity-equity / etc) with signal floor + per-ETF cap."""
    path = DATA_DIR / "thematic_rotation.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_europe() -> dict | None:
    """Load data/europe_rotation.json: Strategy D (Phase 4) — Europe sector
    breadth top-K rotation across 5 Stoxx Europe 600 sector UCITS ETFs
    (EXV1 banks / EXH1 energy / EXV3 tech / EXH3 industrial goods & services,
    traded as EXH4.DE / EXH9 utilities)."""
    path = DATA_DIR / "europe_rotation.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_multi_strategy() -> dict | None:
    """Load data/multi_strategy.json: combinations of Strategy A + Strategy B
    — fixed-weight blends (70/30, 50/50, 30/70) and meta-rotation."""
    path = DATA_DIR / "multi_strategy.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_bootstrap() -> dict | None:
    """Load data/phase7_bootstrap.json: block-bootstrap CIs on per-strategy
    Sharpe and on key paired differentials (deployed vs baseline, etc).
    Block size 60 trading days, 2000 samples."""
    path = DATA_DIR / "phase7_bootstrap.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_right_tail() -> dict | None:
    """Load data/phase8_right_tail.json: Sortino, skewness, rolling 12m
    extremes, regime decomposition, % months as top sleeve. Surfaces the
    optionality-side metrics that Sharpe ratios alone underrate."""
    path = DATA_DIR / "phase8_right_tail.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_live_targets() -> dict | None:
    """The NEXT fill, written by scripts/live_targets.py.

    A FORWARD-LOOKING artefact, and the only one on the page. Everything else
    the dashboard renders is a record of what happened; this is an intention,
    so it carries `executed: False` and a `next_fill` date and the template is
    required to say both. A projection that does not announce itself is
    indistinguishable from a trade log.
    """
    path = DATA_DIR / "live_targets.json"
    if not path.exists():
        return None
    blob = json.loads(path.read_text(encoding="utf-8"))
    return blob if blob.get("lines") else None


def pending_europe_fill(europe, freshness, release):
    """Keep a final instruction visible from venue close until the engine records it."""
    if not release.get("d_ready"):
        return None
    from component_release import europe_identity
    book = release["book"]
    if release["europe_identity"] != europe_identity(book):
        raise ValueError("Europe instruction differs from its sealed identity")
    sleeve = next(s for s in book["sleeves"] if s["sleeve"] == "D")
    fill = sleeve["fill_date"]
    decision = sleeve["decision_session"]
    if (sleeve["status"] != "READY" or decision != release["anchor"]
            or decision != sleeve["decision_session_for_fill"] or decision >= fill):
        return None
    headline = (europe or {}).get("headline", {})
    marks = headline.get("headline_equity_dates") or []
    held = (headline.get("latest_rebalance") or {}).get("date")
    venue = next((r.get("venue_last_session") for r in (freshness or {}).get("strategies", [])
                  if r.get("sleeve") == "D"), None)
    if held and marks and venue and held < fill and marks[-1] < fill <= venue:
        return {"fill": fill, "decision": decision, "weights": sleeve["weights"]}
    return None


def load_component_release() -> dict | None:
    """The verified release for the most recent fill: the book as DECIDED.

    Read by the template's fill-date book (2026-11-25). The engines record a
    rebalance only where the fill session's close is in their price panel, so
    a sleeve whose close arrives late kept showing the previous book after a
    fill the model had already made (sleeve D, fill of 2026-11-23: its record
    moved on 25 November). The release is frozen before the fill and carries
    each sleeve's ranked row and weights, so the page can show the book the
    model holds from the fill date and say that the fill close is not yet
    priced.

    Only the fields the template reads are passed through. An absent or
    unreadable file returns None and the page falls back to the engines'
    records, which is the behaviour before this existed.
    """
    path = DATA_DIR / "component_release.json"
    if not path.exists():
        return None
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    book = blob.get("book") if isinstance(blob, dict) else None
    if not isinstance(book, dict) or not isinstance(book.get("sleeves"), list):
        return None
    keep = ("sleeve", "venue", "status", "decision_session",
            "decision_session_for_fill", "fill_date", "signals", "weights",
            "top_k", "gate", "signal_kind", "native_unconfirmed")
    return {
        "identity": blob.get("identity"),
        "component": blob.get("component"),
        "held_sleeves": list(blob.get("held_sleeves") or []),
        "book": {
            "as_of": book.get("as_of"),
            "computed_at_utc": book.get("computed_at_utc"),
            "targets_final": book.get("targets_final"),
            "next_fill": book.get("next_fill"),
            "sleeves": [{k: s[k] for k in keep if k in s}
                        for s in book["sleeves"] if isinstance(s, dict)],
        },
    }


def load_held_basis() -> dict | None:
    """Which book the Next Fill card's "held" side is (2026-11-01).

    The card printed held -> target with no date, so a held book frozen before
    the 2026-10-26 fill read as the current one and nothing on the page said
    otherwise. Only the dating fields are shipped; the template prints them
    only when the basis anchor matches the targets' as_of.
    """
    path = DATA_DIR / "component_held_basis.json"
    if not path.exists():
        return None
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(blob, dict) or not blob.get("anchor") or not blob.get("model_as_of"):
        return None
    return {k: blob[k] for k in ("anchor", "model_as_of", "held_after_fill") if k in blob}


def load_commentary() -> dict | None:
    """Derived commentary for the next fill and the week, written by
    scripts/build_commentary.py (2026-09-06). Every sentence in it is
    computed from other artefacts; the template renders it only when its
    decision session matches the targets it explains, so a stale file
    cannot narrate this week's moves with last week's numbers."""
    path = DATA_DIR / "commentary.json"
    if not path.exists():
        return None
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return blob if isinstance(blob, dict) and blob.get("next_fill") else None


def load_strategy_freshness() -> dict | None:
    """Per-sleeve data reach, written by scripts/strategy_freshness.py.

    Kept as a READ rather than an in-process call so the dashboard renders
    the same artefact the operator CLI prints and the reduced public page
    shows — three surfaces, one file, no chance of them disagreeing about
    how fresh a sleeve is. A freshness widget that is itself stale would be
    worse than none.

    The mtime guard in main() was documented here as what stops a stale one
    being published, and it does not: it compares this file against the
    breadth panels, so when NEITHER moves — which is precisely the state
    between local refreshes — the two look agreed and it stays silent while
    the verdict inside expires against the clock. `verdict_has_lapsed` is the
    check that reads real time. Withheld rather than rendered stale, and the
    template draws nothing when the key is absent.
    """
    path = DATA_DIR / "strategy_freshness.json"
    if not path.exists():
        return None
    blob = json.loads(path.read_text(encoding="utf-8"))
    if verdict_has_lapsed(blob):
        print(f"  freshness: verdict computed {blob.get('computed_at_utc')} has "
              f"LAPSED — a venue has closed since. Widget withheld; run "
              f"scripts/strategy_freshness.py.", flush=True)
        return None
    return blob


def load_execution_timing() -> dict | None:
    """Load data/execution_timing.json — WS13's execution grid.

    What each fill choice (weekday x open/close) does to the record, the
    Singapore wall-clock time of every venue's open and close, and whether
    each sleeve's rebalance can be crossed at a single moment. Built by
    scripts/run_ws13_execution_grid.py; it is a STUDY output, not a live
    signal, so it does not move week to week and carries its own as_of.
    """
    path = DATA_DIR / "execution_timing.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_risk_overlay() -> dict | None:
    """Load data/risk_overlay.json — Phase 19 breadth regime gate
    diagnostics + gated equity variants. Built by
    scripts/run_risk_overlay.py after multi_strategy.json is built.

    The pipeline merges its ``gated_variants`` into
    window.DATA.multi.strategies (so the existing chart code finds the
    gated key) and its top-level diagnostics into
    window.DATA.multi.regime_gate (for the live regime badge). This
    preserves the user-facing dashboard shape while the architecture
    keeps the overlay as a separate concern from blend construction.
    """
    path = DATA_DIR / "risk_overlay.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_holdings_prices() -> dict | None:
    """Load data/holdings_prices_1y.json — per-ETF 1Y daily close prices
    used by the Monitor tab's holdings click-to-expand mini-chart.
    Built by scripts/export_holdings_prices.py from existing price caches.
    """
    path = DATA_DIR / "holdings_prices_1y.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_combined_book_risk() -> dict | None:
    """Reporting-only combined-book risk view (scripts/combined_book_risk.py).

    Computed by a manual local run, not here. Every build re-validates the
    saved snapshot against the CURRENT files (combined_book_risk.
    validate_snapshot): held book, same-anchor reconciliation inputs, the
    price and FX observations it used through its cutoff, and the calculator
    version. The result is one of current / historical / invalid, and the
    template shows risk figures only for current or (labelled) historical.
    An artefact that cannot be read or validated is shown as invalid, with
    the error printed here; it is never shown as current. Reading and
    validation are one operation (combined_book_risk.read_snapshot): an
    artefact replaced, or a run or recovery begun, while it was being
    validated is re-read or withheld. Nothing reads this back into a
    strategy decision.
    """
    import combined_book_risk as cbr
    path = DATA_DIR / "combined_book_risk.json"
    if not path.exists():
        return None
    try:
        blob, check = cbr.read_snapshot(path, DATA_DIR)
    except cbr.InputError as exc:
        print(f"  WARNING: combined_book_risk.json rejected: {exc}", flush=True)
        return {"display_state": "invalid", "display_reasons": [str(exc)], "display_notes": []}
    if blob is None:
        # Only a stable artefact that meets its own contract is passed on for
        # display (labelled by state); otherwise reasons only.
        print(f"  WARNING: combined_book_risk.json rejected: {check['reasons'][0]}", flush=True)
        return {"display_state": "invalid", "display_reasons": check["reasons"],
                "display_notes": []}
    # The per-observation fingerprint is for validation here, not for display.
    blob.pop("fingerprint", None)
    blob["display_state"] = check["state"]
    blob["display_reasons"] = check["reasons"]
    blob["display_notes"] = check["notes"]
    print(f"  combined_book_risk: snapshot {blob.get('basis', {}).get('anchor')} "
          f"is {check['state']}; risk {blob.get('risk_status')}", flush=True)
    for r in check["reasons"]:
        print(f"    - {r}", flush=True)
    return blob


def load_live_track() -> dict | None:
    """Load data/live_track.json — daily mark-to-market overlay on the
    deployed blend (built by scripts/mark_to_market_live.py).

    Optional: when present, pipeline.py extends the deployed blend
    equity series in-memory so the dashboard's WTD card and Performance
    chart automatically include intra-week NAV points without any
    extra JS. The Friday-anchor full-backtest series in
    risk_overlay.json is unchanged on disk — the extension is a
    dashboard-render concern only.
    """
    path = DATA_DIR / "live_track.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def load_robustness() -> dict | None:
    """Load data/robustness.json into a slim payload for the Risk & Validation
    tab.

    Phase 9 cleanup (2026-05-24): keeps only the fields actually rendered by
    the dashboard:
      - test_10_wf_topk_portfolio  (paradigm comparison + WF K refit segments)
      - test_11 lives in topk_robustness.json, not here
      - test_12 lives in ma200_sweep.json's per-ETF breadth, not here

    Legacy fields kept ONLY because renderRobustnessParadigm reads them to
    compute paradigm-1 and paradigm-2 comparison rows (the strategic case
    for top-K rotation over per-ETF L tuning):
      - test_1_walk_forward_l    (paradigm 1: per-ETF tuned L)
      - test_8_fixed_L            (paradigm 2: fixed L = 60)
      - The wf_dates / wf_equity per-ETF sub-arrays inside test_1 are
        stripped — they were never rendered.

    All other test_N_* legacy fields are dropped from the inlined payload
    (still in the source robustness.json on disk for archival
    reproducibility, but not shipped to the browser).
    """
    path = DATA_DIR / "robustness.json"
    if not path.exists():
        return None
    blob = json.loads(path.read_text(encoding="utf-8"))
    # Strip heavy sub-arrays from test_1 (the only legacy field we keep)
    wf = blob.get("test_1_walk_forward_l", {})
    for etf in wf:
        wf[etf].pop("wf_dates", None)
        wf[etf].pop("wf_equity", None)
    # Drop the non-rendered legacy fields entirely
    legacy_drop = [
        "test_2_borrow_cost",
        "test_3_sub_periods",
        "test_4_bootstrap",
        "test_5_ma_period_csp1",
        "test_5b_ma_period_soxx",
        "test_6_rebalance_freq",
        "test_7_wf_x_cadence",
    ]
    for k in legacy_drop:
        blob.pop(k, None)
    return blob


def assert_series_not_frozen(name: str, dates: list, values: list,
                              trailing_n: int = 20) -> None:
    """Hard-fail the pipeline if the trailing N values of a signal series
    are all identical — the canonical 'frozen breadth' bug condition.

    This is the check that would have caught the Phase 4 silent-freeze
    incident, where ``compute_ma200_breadth`` quietly held the last good
    value for non-US ETFs whose constituents had sparse missing days. A
    perfectly-flat trailing window on what should be a daily-updated
    signal is overwhelmingly evidence of a stuck data path, not a real
    market state — flag and abort.

    Args:
        name: human-readable label for error messages.
        dates: parallel date list (used only in the error string).
        values: numeric series. Non-numeric / None entries are ignored.
        trailing_n: window length. 20 trading days is roughly 4 weeks —
            short enough to catch a fresh freeze, long enough that a
            real low-volatility regime does not falsely trigger.

    Raises:
        RuntimeError: when the last ``trailing_n`` non-NaN values are all
            equal to the same number.
    """
    import math
    if not values or len(values) < trailing_n:
        return
    tail = values[-trailing_n:]
    tail_dates = dates[-trailing_n:] if dates and len(dates) >= trailing_n else []
    # Drop None and NaN — they are legitimately missing, not "frozen".
    clean = [v for v in tail if v is not None
              and not (isinstance(v, float) and math.isnan(v))]
    if len(clean) < trailing_n:
        # Some missing values in the window is fine — only check the
        # remaining ones for repetition. But require at least N/2 real
        # points to make the check meaningful.
        if len(clean) < trailing_n // 2:
            return
    if len(set(clean)) == 1:
        first_dt = tail_dates[0] if tail_dates else "?"
        last_dt = tail_dates[-1] if tail_dates else "?"
        raise RuntimeError(
            f"Pipeline aborted: {name} appears FROZEN — "
            f"all {len(clean)} trailing values equal "
            f"{clean[0]!r} from {first_dt} to {last_dt}. This is the "
            f"Phase 4 stuck-breadth bug condition. Re-run the upstream "
            f"data generator and verify constituent prices are being "
            f"refreshed."
        )


def assert_source_panel_fresh_vs_today(
    panel_path: Path,
    today: date,
    max_lag_trading_days: int = 5,
) -> None:
    """Hard-fail when a source breadth panel's ``end_date`` lags today by
    more than ``max_lag_trading_days`` trading days.

    Counterpart to ``assert_derived_not_stale_vs_source``: that function
    only catches the case "I refreshed sources but forgot to regenerate
    derived". This one catches the case the 2026-03-27 -> 2026-06-18
    incident actually was: the SOURCE panel itself stopped advancing
    while the daily-mark-to-market workflow kept extending downstream
    artefacts. Nothing in the chain anchored to ``today`` until now.

    The Phase 28 ``assert_derived_not_stale_vs_source`` check compares
    derived vs source mtimes only; both files can drift together if
    nothing is comparing either to real time. This is what allowed the
    breadth panel to publish a confident regime headline for 11 weeks
    while the actual market reading had silently triggered a de-risk.

    Args:
        panel_path: source JSON whose ``end_date`` is the freshness anchor
            (typically ``data/breadth_csp1.json`` — the panel feeding the
            Phase 19 regime gate).
        today: the build's reference date. Pass ``date.today()`` from
            ``main()``.
        max_lag_trading_days: budget. Default 5 = one full trading week,
            matching ``regime_publish.DEFAULT_BUDGET_TRADING_DAYS``.

    Raises:
        RuntimeError: when the lag exceeds the budget. Message names
            ``refresh_all.py`` as the fix. CI fails the build before
            publish; local dev can override with ``ALLOW_STALE_REGIME=1``
            (checked at the call site).
    """
    if not panel_path.exists():
        return  # Missing-source warning handled elsewhere.
    try:
        blob = json.loads(panel_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError(
            f"Pipeline aborted: could not read {panel_path.name} for "
            f"freshness check: {e}"
        )
    end_iso = blob.get("end_date")
    if not end_iso:
        raise RuntimeError(
            f"Pipeline aborted: {panel_path.name} has no end_date — the "
            "regime publish freshness gate cannot verify the panel. "
            "Re-run scripts/compute_breadth.py for this ETF."
        )
    import numpy as _np
    end_date_obj = date.fromisoformat(end_iso)
    if today <= end_date_obj:
        return
    lag = int(_np.busday_count(end_iso, today.isoformat()))
    if lag > max_lag_trading_days:
        raise RuntimeError(
            f"Pipeline aborted: {panel_path.name} end_date={end_iso} is "
            f"{lag} trading days behind today ({today.isoformat()}). "
            f"Budget is {max_lag_trading_days} trading days. The Phase 19 "
            "regime gate that drives the de-risk decision reads this "
            "panel — publishing a regime headline off a stale panel is "
            "the failure mode the 2026-03-27 -> 2026-06-18 incident "
            "exposed. Run `python scripts/refresh_all.py` (or set "
            "ALLOW_STALE_REGIME=1 for a one-off local dev rebuild)."
        )


def assert_derived_not_stale_vs_source(
    derived: Path, sources: list[Path], max_lag_days: int = 7,
) -> None:
    """Hard-fail when a derived JSON's file mtime trails its sources'
    mtimes by more than ``max_lag_days``.

    Guards against the silent-staleness class that the Live Signal
    chart issue (2026-06-17) exposed: ``ma200_sweep.json``,
    ``phase7_bootstrap.json``, ``phase8_right_tail.json``, and
    ``portfolio_construction.json`` all aggregate or derive from the
    strategy outputs (``multi_strategy.json``, ``breadth_*.json``,
    etc.) but pipeline.py does not regenerate them itself. When the
    user re-ran the strategy engines without also re-running these
    derivations, the dashboard rendered the new strategy lines next
    to old bootstrap CIs / old correlation matrix / old breadth
    sweep — silently mixing data vintages.

    The mtime check is sufficient because the bug is "I refreshed
    sources but forgot to regenerate derived" — in that case the
    derived file's mtime literally predates the source's. We do NOT
    check JSON ``computed_at_utc`` because not every script writes
    one and we want a single uniform check.

    Args:
        derived: path to the aggregated/derived JSON that the
            dashboard renders.
        sources: list of source JSON paths the derived file should
            reflect. Newest source mtime is the reference.
        max_lag_days: tolerance window. Default 7 days — enough for
            a normal weekly cycle (Saturday refresh) where the
            derivation runs hours after sources, but tight enough
            that a missed weekly catches at the next pipeline build.

    Raises:
        RuntimeError: when ``derived`` is older than the newest
            source by more than ``max_lag_days``. Message names the
            fix command (``python scripts/refresh_all.py``).
    """
    if not derived.exists():
        return  # missing file is a separate problem; not our concern here
    existing_sources = [s for s in sources if s.exists()]
    if not existing_sources:
        return
    src_mtime = max(s.stat().st_mtime for s in existing_sources)
    der_mtime = derived.stat().st_mtime
    lag_seconds = src_mtime - der_mtime
    lag_days = lag_seconds / 86400.0
    if lag_days > max_lag_days:
        newest = max(existing_sources, key=lambda s: s.stat().st_mtime).name
        raise RuntimeError(
            f"Pipeline aborted: {derived.name} is {lag_days:.1f} days older "
            f"than its source {newest}. The dashboard would render new "
            f"strategy outputs next to a stale aggregation — silent "
            f"data-vintage mixing. Run `python scripts/refresh_all.py` "
            f"(or just the matching `scripts/run_*.py`) to regenerate."
        )


def assert_no_conflict_markers(path: Path) -> None:
    """Hard-fail if a built artefact contains unresolved git merge
    conflict markers.

    Guards against the dashboard-corruption regression seen on
    2026-05-30 where a ``git stash pop`` after the bot's auto-rebuild
    left ``<<<<<<<`` / ``>>>>>>>`` lines inside docs/index.html. The
    JS payload became a syntax error, init() never ran, the watchdog
    never fired, and the whole dashboard hung on 'Loading…'.

    Checked once per write: docs/index.html, docs/factsheet_meta.json,
    docs/factsheet_latest.pdf header (PDFs do not normally contain
    these strings but we check anyway — costs nothing).

    Only flags markers at the START of a line, which is the true
    conflict-marker convention. A literal ``<<<<<<<`` string inside
    a quoted JS literal would be flagged too only if it began a line —
    in practice that does not happen.
    """
    MARKERS = ("<<<<<<<", ">>>>>>>")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return  # binary file or unreadable — skip
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in MARKERS:
            if line.startswith(m):
                raise RuntimeError(
                    f"Pipeline aborted: {path.name} contains an "
                    f"unresolved git merge conflict marker at line "
                    f"{lineno}: {line[:80]!r}. The output would be a "
                    "parse error in the browser. Resolve the conflict "
                    "in source (template.html or the upstream JSON) "
                    "and rebuild."
                )


def assert_built_at_valid(ts: str | None) -> None:
    """Hard-fail the pipeline if the 'Last updated:' timestamp is empty
    or malformed.

    This guards against the silent-empty-timestamp bug surfaced in the
    review: prior to this assertion an upstream change that wiped the
    ``built_at`` field would have published a dashboard with a blank
    'Last updated:' footer and no build-time error. The check uses the
    ``datetime`` library (not string parsing) per the date-handling rule
    in CLAUDE.md, and is exercised by ``tests/test_built_at_assertion.py``
    including month- and year-boundary cases.

    Format invariant: 'YYYY-MM-DD HH:MM UTC' (matches the formatter at
    line ~374). If you change one, change the other and update the test.
    """
    fmt = "%Y-%m-%d %H:%M UTC"
    if ts is None or not ts.strip():
        raise RuntimeError(
            "Pipeline aborted: built_at timestamp is empty. "
            "The 'Last updated:' span in docs/index.html would render "
            "blank — fix the upstream timestamp generation before "
            "publishing."
        )
    try:
        parsed = datetime.strptime(ts, fmt)
    except ValueError as exc:
        raise RuntimeError(
            f"Pipeline aborted: built_at value {ts!r} does not match "
            f"required format {fmt!r}. This will break the dashboard "
            "footer date display."
        ) from exc
    # Sanity-check the timestamp is within +/- 24h of now. Anything
    # outside that window suggests a date-library bug (timezone confusion
    # or month-indexing error) rather than a legitimate value.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    drift_seconds = abs((now - parsed).total_seconds())
    if drift_seconds > 24 * 3600:
        raise RuntimeError(
            f"Pipeline aborted: built_at {ts!r} is "
            f"{drift_seconds/3600:.1f}h off current UTC "
            f"({now.strftime(fmt)}). Likely a date-library bug — "
            "verify month indexing (JS 0-indexed vs Python 1-indexed) "
            "and timezone handling at the call site."
        )


# ============================================================================
# Data Health monitor (Phase 28.1)
# ============================================================================
# Surfaces every monitored data feed's freshness in one place — a Data Health
# tab + persistent header badge — so the user can see at a glance whether the
# signals on the screen reflect today's market or last month's. The pipeline
# computes the report at build time and injects it under window.DATA.data_health;
# the dashboard renders it without further work.
#
# The existing per-sleeve "data as of" prefixes (Phase 2.3) and constituent
# staleness warnings (Phase 26.1) cover sub-cases of this; this report unifies
# them and ADDS coverage for the derived JSONs (ma200_sweep, phase7_bootstrap,
# phase8_right_tail, portfolio_construction) that the silent-staleness bug of
# 2026-06-17 was hiding inside.

# ---------------------------------------------------------------------------
# Observation-date contract (2026-09-10)
# ---------------------------------------------------------------------------
# Every monitored feed MUST name the field(s) that carry its market
# OBSERVATION date, via the ``obs`` key below. A feed with no ``obs`` is
# reported broken rather than guessed at.
#
# This replaces the original ``_last_data_date_from`` deep-walk, which took
# the maximum YYYY-MM-DD string found anywhere in the blob. That conflated
# four distinct kinds of date and produced a health table that measured the
# fetch clock rather than the market. Measured on the 2026-09-09 23:24 UTC
# build, all 88 rows reported a non-observation date:
#
#   * fetch timestamps  — ``computed_at_utc``. 58 rows reported the build
#     date itself; the 28 Europe rows reported Sunday 2026-09-06, the day
#     that batch was computed, while their true basis was Friday 2026-09-04.
#   * forward period labels — ``ma200_sweep`` resamples breadth weekly to
#     Friday buckets, so the current partial week carries the NEXT Friday's
#     label (2026-09-11) over a Tuesday 2026-09-08 observation.
#   * monthly period-end labels — ``phase8_right_tail.common_monthly_window``
#     ends 2026-09-30, the calendar end of the month in progress.
#   * scheduled decision dates — ``headline.latest_rebalance`` and the fill
#     dates beside it name a future session, not an observed one.
#
# Because a feed's freshest real date was never the maximum, every row
# classified OK and the badge read "88 OK" over a panel five days behind.
#
# Selector grammar (deliberately narrow — no free walking):
#   ``a.b``   dict key
#   ``*``     every value of a dict / every element of a list
#   ``-1``    list index (negatives allowed)
# Only a string of EXACTLY ten characters that parses as an ISO date is
# accepted, so a ``...T07:32:04+00:00`` timestamp can never be selected even
# if a selector is later pointed at one by mistake.

DATA_HEALTH_CHECKS: list[dict] = [
    # Live / daily-update feeds — narrow tolerance
    {"key": "live_track", "file": "live_track.json", "group": "live",
     "label": "Live mark-to-market (intra-week NAV splice)",
     "warn": 3, "stale": 7,
     # The observation is the latest session the deployed series reaches.
     # live_dates (the intra-week splice of real marks) used to be the only
     # selector, and after a local refresh re-anchors on the latest completed
     # session the splice is legitimately EMPTY: from 2026-09-26 to 2026-10-01
     # every such build published this row as broken ("field renamed or no
     # longer written") and the whole badge as STALE over current data. The
     # writer now emits deployed_series_end, the later of anchor_date and the
     # last live point, which is the effective end check_capture_integrity
     # already judges. anchor_date itself stays off the selector list (the
     # blocklist in tests/test_data_health_observation_dates.py); live_dates.*
     # is kept so a file written before 2026-10-01 still resolves while it
     # has live points.
     "obs": ["live_dates.*", "deployed_series_end"],
     "fix": "GitHub Actions daily_live_track or `python scripts/mark_to_market_live.py`"},
    {"key": "holdings_prices", "file": "holdings_prices_1y.json", "group": "live",
     "label": "Holdings 1Y price series (for click-expand mini-charts)",
     "warn": 3, "stale": 7,
     "obs": ["prices.*.dates.*"],
     "fix": "`python scripts/export_holdings_prices.py`"},
    # Strategy-engine outputs — weekly cadence. headline_equity_dates is the
    # realised equity curve; latest_rebalance beside it is a SCHEDULED
    # decision date and is deliberately not selected.
    {"key": "topk", "file": "topk_robustness.json", "group": "strategy",
     "label": "Strategy A — US Sector Rotation (top-K)",
     "warn": 8, "stale": 14,
     "obs": ["headline.headline_equity_dates.*"],
     "fix": "`python scripts/run_topk_robustness.py`"},
    {"key": "asset_class", "file": "asset_class_rotation.json", "group": "strategy",
     "label": "Strategy B — Asset Class Rotation",
     "warn": 8, "stale": 14,
     "obs": ["headline.headline_equity_dates.*"],
     "fix": "`python scripts/run_asset_class_rotation.py`"},
    {"key": "thematic", "file": "thematic_rotation.json", "group": "strategy",
     "label": "Strategy C — Thematic Rotation",
     "warn": 8, "stale": 14,
     "obs": ["headline.headline_equity_dates.*"],
     "fix": "`python scripts/run_thematic_rotation.py`"},
    {"key": "europe", "file": "europe_rotation.json", "group": "strategy",
     "label": "Strategy D — Europe Sector Rotation",
     "warn": 8, "stale": 14,
     "obs": ["headline.headline_equity_dates.*"],
     "fix": "`python scripts/run_europe_rotation.py`"},
    {"key": "multi", "file": "multi_strategy.json", "group": "strategy",
     "label": "Multi-strategy blend (deployed 4-way)",
     "warn": 8, "stale": 14,
     "obs": ["common_end"],
     "fix": "`python scripts/run_multi_strategy.py`"},
    {"key": "risk_overlay", "file": "risk_overlay.json", "group": "strategy",
     "label": "Risk Overlay (regime gate + EM tilt)",
     "warn": 8, "stale": 14,
     # panel_end_date is the last observed bar behind the gate. current_state_since
     # is a state-transition label and events[].date are historical switches.
     "obs": ["panel_end_date", "gate_feed_last_bar"],
     "fix": "`python scripts/run_risk_overlay.py`"},
    # Aggregated derivations — the silent-staleness offenders
    {"key": "ma200_sweep", "file": "ma200_sweep.json", "group": "derived",
     "label": "MA200 sweep (feeds Live Signal breadth chart)",
     "warn": 8, "stale": 14,
     # monitor.*.as_of is the observed bar behind each panel's live reading.
     # per_etf_detail.*.breadth_dates is a weekly-resampled FRIDAY LABEL series
     # whose final entry is the forward Friday of the week in progress.
     "obs": ["monitor.*.as_of"],
     "fix": "`python scripts/run_ma200_sweep.py`"},
    {"key": "phase7_bootstrap", "file": "phase7_bootstrap.json", "group": "derived",
     "label": "Bootstrap CIs on Sharpe (Phase 7)",
     "warn": 8, "stale": 14,
     "obs": ["per_strategy.*.date_range.-1"],
     "fix": "`python scripts/run_phase7_bootstrap.py`"},
    {"key": "phase8_right_tail", "file": "phase8_right_tail.json", "group": "derived",
     "label": "Right-tail / regime metrics + sleeve correlations (Phase 8)",
     "warn": 8, "stale": 14,
     # per_strategy.*.date_range is the daily observation span.
     # common_monthly_window ends at a CALENDAR MONTH END (2026-09-30 on a
     # 2026-09-09 build) and regime_decomposition.*.end are fixed historical
     # episode bounds — neither is an observation.
     "obs": ["per_strategy.*.date_range.-1"],
     "fix": "`python scripts/run_phase8_right_tail.py`"},
    {"key": "portfolio_construction", "file": "portfolio_construction.json", "group": "derived",
     "label": "Portfolio variants comparison table",
     "warn": 8, "stale": 14,
     "obs": ["results.*.dates.*"],
     "fix": "`python scripts/run_portfolio.py`"},
]
# Per-ETF breadth panels and constituent rosters are added dynamically by
# _compute_data_health below so the registry stays compact.

# Breadth panels: end_date is the last bar actually priced into the panel.
# tail_cap.venue_last_completed / tail_verification.* record what the VENUE
# had available and what the vendor probe saw — diagnostics about the gap,
# not the panel's own basis. Selecting them would report a panel as current
# precisely when it had failed to ingest the newest session.
BREADTH_OBS_SELECTORS = ["end_date"]
# Rosters: end_friday is the last weekly snapshot boundary actually written.
# fetched_at_utc is the fetch clock.
CONSTITUENTS_OBS_SELECTORS = ["end_friday"]


def _iso_observation_date(value: object) -> str | None:
    """Return ``value`` as a YYYY-MM-DD string, or None.

    Accepts ONLY an exactly-ten-character ISO date. A datetime stamp
    (``2026-09-09T07:32:04+00:00``) is rejected rather than truncated, so a
    fetch clock cannot become a "Last Data" date even via a mis-aimed
    selector. This is the structural half of the guard; naming the right
    field in ``obs`` is the other half.
    """
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def _select_dates(blob: object, selector: str) -> list[str]:
    """Collect every ISO date reachable from ``blob`` along ``selector``.

    Grammar is documented above DATA_HEALTH_CHECKS. Unresolvable segments
    yield nothing rather than raising — a renamed field surfaces as a broken
    row in _process, which is the signal we want.
    """
    nodes: list[object] = [blob]
    for seg in selector.split("."):
        nxt: list[object] = []
        for node in nodes:
            if seg == "*":
                if isinstance(node, dict):
                    nxt.extend(node.values())
                elif isinstance(node, list):
                    nxt.extend(node)
                continue
            if isinstance(node, dict):
                if seg in node:
                    nxt.append(node[seg])
                continue
            if isinstance(node, list):
                try:
                    idx = int(seg)
                except ValueError:
                    continue
                if -len(node) <= idx < len(node):
                    nxt.append(node[idx])
        nodes = nxt
        if not nodes:
            return []
    out = []
    for node in nodes:
        iso = _iso_observation_date(node)
        if iso is not None:
            out.append(iso)
    return out


def _observation_date_from(blob: object, selectors: list[str]) -> str | None:
    """Latest observation date across ``selectors``, or None if none resolve."""
    found: list[str] = []
    for sel in selectors:
        found.extend(_select_dates(blob, sel))
    return max(found) if found else None


def _classify(days_old: int | None, warn: int, stale: int) -> str:
    """Bucket a feed by age in days.

    A NEGATIVE days_old is broken, never ok: a feed cannot have observed a
    session that has not happened. _process catches the future case first and
    with a better note; this is the backstop that stops any other caller
    deriving OK from a future date, which is what the badge did until
    2026-09-10.
    """
    if days_old is None: return "unknown"
    if days_old < 0: return "broken"
    if days_old >= stale: return "stale"
    if days_old >= warn: return "warn"
    return "ok"


def _health_scope(check: dict) -> str:
    key, group = check["key"], check["group"]
    if key == "live_track":
        return "nav"
    if group in ("breadth", "constituents"):
        etf = key.partition("_")[2].upper()
        if etf in UNIVERSE_ETFS or etf in UNIVERSE_EUROPE_SECTORS:
            return "strategy"
        if etf in EUROPE_SUPERSECTORS_CANDIDATE:
            return "candidate"
        if etf in UNIVERSE_COUNTRIES:
            return "country"
    if group == "strategy":
        return "strategy"
    if group == "derived" or key == "holdings_prices":
        return "analytics"
    return "review"


def _compute_data_health(today: date) -> dict:
    """Build the centralised data health report. Walks every monitored
    file, computes status, returns a dict suitable for
    window.DATA.data_health. Never raises — a single file read failure
    becomes a 'broken' row, not a pipeline abort."""
    import os as _os
    from datetime import datetime as _dt
    rows: list[dict] = []

    def _process(check: dict) -> None:
        fp = DATA_DIR / check["file"]
        row = {
            "key": check["key"],
            "file": check["file"],
            "label": check["label"],
            "group": check["group"],
            "scope": _health_scope(check),
            "fix": check.get("fix", ""),
            "thresholds": {"warn": check["warn"], "stale": check["stale"]},
        }
        if not fp.exists():
            row["status"] = "broken"
            row["last_data_date"] = None
            row["days_old"] = None
            row["mtime"] = None
            row["note"] = "file missing"
            rows.append(row)
            return
        try:
            blob = json.loads(fp.read_text(encoding="utf-8"))
        except Exception as e:
            row["status"] = "broken"
            row["last_data_date"] = None
            row["days_old"] = None
            row["mtime"] = None
            row["note"] = f"unreadable: {e}"
            rows.append(row)
            return
        mtime_ts = _os.path.getmtime(fp)
        mtime_iso = _dt.utcfromtimestamp(mtime_ts).strftime("%Y-%m-%dT%H:%M:%SZ")
        row["mtime"] = mtime_iso

        selectors = check.get("obs") or []
        if not selectors:
            # Fail closed. A feed added without naming its observation field
            # must not inherit a guess — that is how the 88-OK badge happened.
            row["status"] = "broken"
            row["last_data_date"] = None
            row["days_old"] = None
            row["note"] = "no observation-date selector declared for this feed"
            rows.append(row)
            return
        last = _observation_date_from(blob, selectors)
        if last is None:
            # Selector declared but nothing resolved: the field was renamed or
            # the writer stopped emitting it. Previously this fell back to file
            # mtime, which reports the fetch clock as freshness — a green row
            # over a feed whose contents nobody checked.
            row["status"] = "broken"
            row["last_data_date"] = None
            row["days_old"] = None
            row["note"] = (
                "observation date not found at " + ", ".join(selectors)
                + " — field renamed or no longer written"
            )
            rows.append(row)
            return

        days = (today - date.fromisoformat(last)).days
        row["last_data_date"] = last
        row["days_old"] = days
        note = ""
        if days < 0:
            # A feed cannot observe a session that has not happened. Either a
            # period label leaked into the observation field or the writer
            # forward-stamped a row.
            if check.get("allow_future"):
                status = "warn"
                note = (
                    f"forward-dated {abs(days)}d beyond the {today.isoformat()} "
                    f"build; allowed for this feed ({check.get('allow_future')})"
                )
            else:
                status = "broken"
                note = (
                    f"observation date {last} is {abs(days)}d AFTER the "
                    f"{today.isoformat()} build — a period label or scheduled "
                    f"date has leaked into the observation field"
                )
        else:
            status = _classify(days, check["warn"], check["stale"])
            if date.fromisoformat(last).weekday() >= 5:
                # Secondary tripwire. Every feed here is priced off an exchange
                # session, so a Saturday/Sunday observation date means a compute
                # clock got selected again. Warn rather than break: a venue
                # calendar could legitimately differ, and the reader should see
                # the date and judge.
                status = "warn" if status == "ok" else status
                note = (
                    f"{last} is a "
                    f"{date.fromisoformat(last).strftime('%A')} — not an "
                    f"exchange session; check the selector points at an "
                    f"observation field"
                )
        row["status"] = status
        # Cadence tolerances cannot excuse a shortfall measured by the writer.
        # This is independent of whether the next decision session is due yet.
        cap = blob.get("tail_cap") if check["group"] == "breadth" else None
        capture = blob.get("current_capture") if check["group"] == "breadth" else None
        if cap or (capture and capture.get("panel_current") is False):
            if row["status"] == "ok":
                row["status"] = "warn"
            note = (f"Price capture incomplete: panel through {last}; "
                    f"required at capture {(capture or {}).get('required_price_session') or (cap or {}).get('venue_last_completed')}. "
                    "Review sleeve readiness before using this signal.")
        if capture:
            absent = capture.get("no_price_history") or []
            behind = capture.get("behind_required_session") or {}
            if absent or behind:
                if row["status"] == "ok":
                    row["status"] = "warn"
                gaps = [f"{ticker}: no history" for ticker in absent]
                gaps.extend(f"{ticker}: {end}" for ticker, end in sorted(behind.items()))
                detail = (f"Active-member price gaps at {capture.get('required_price_session')}: "
                          + "; ".join(gaps) + ". Registered breadth coverage rules are unchanged.")
                note = f"{note} {detail}" if note else detail
                row["price_gaps"] = gap_context(check["key"], absent, behind)
                row["capture_session"] = capture.get("required_price_session")
                closure = market_closure_context(check["key"], row["capture_session"], row["price_gaps"])
                if closure:
                    row["market_closure"] = closure
                context = " ".join(g["detail"] for g in row["price_gaps"] if g.get("detail"))
                if context:
                    note += " " + context
        if check["group"] == "constituents":
            endpoint = (blob.get("endpoint_health") or {}).get("status")
            stale = (blob.get("staleness") or {}).get("status")
            if endpoint == "unavailable" or stale in ("warning", "critical", "no_real_fetches"):
                if stale in ("critical", "no_real_fetches"):
                    row["status"] = "broken"
                elif row["status"] == "ok":
                    row["status"] = "warn"
                note = f"Roster capture: endpoint={endpoint}, staleness={stale}."
        if note:
            row["note"] = note
        rows.append(row)

    # Registered explicit checks
    for c in DATA_HEALTH_CHECKS:
        _process(c)

    # Per-ETF threshold overrides for known-blocked endpoints. SOXX is the
    # only Strategy A member sourced from iShares US (Akamai-blocked from
    # CI and increasingly from residential IPs as of 2026-06); roster
    # carry-forward + EDGAR fallback keep it operational for up to ~60
    # days. Without an override SOXX would chronically register as
    # warn/stale and dilute the signal value of the badge.
    THRESHOLD_OVERRIDES = {
        "breadth_soxx": {"warn": 21, "stale": 60},
        "constituents_soxx": {"warn": 30, "stale": 90},
    }

    # Per-ETF breadth panels — single group, weekly cadence
    for fp in sorted(DATA_DIR.glob("breadth_*.json")):
        etf = fp.stem.replace("breadth_", "").upper()
        key = f"breadth_{etf.lower()}"
        warn = THRESHOLD_OVERRIDES.get(key, {}).get("warn", 8)
        stale = THRESHOLD_OVERRIDES.get(key, {}).get("stale", 14)
        _process({
            "key": key,
            "file": fp.name, "group": "breadth",
            "label": f"Breadth panel — {etf}",
            "warn": warn, "stale": stale,
            "obs": BREADTH_OBS_SELECTORS,
            "fix": f"`python scripts/compute_breadth.py --etf {etf}`",
        })

    # Per-ETF constituent rosters
    for fp in sorted(DATA_DIR.glob("constituents_*.json")):
        etf = fp.stem.replace("constituents_", "").upper()
        key = f"constituents_{etf.lower()}"
        warn = THRESHOLD_OVERRIDES.get(key, {}).get("warn", 14)
        stale = THRESHOLD_OVERRIDES.get(key, {}).get("stale", 60)
        _process({
            "key": key,
            "file": fp.name, "group": "constituents",
            "label": f"Constituent roster — {etf}",
            "warn": warn, "stale": stale,
            "obs": CONSTITUENTS_OBS_SELECTORS,
            "fix": f"`python scripts/fetch_constituents.py --etf {etf}`",
        })

    counts = {"ok": 0, "warn": 0, "stale": 0, "broken": 0, "unknown": 0}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    if counts["broken"] or counts["stale"]:
        overall = "stale"
    elif counts["warn"]:
        overall = "warn"
    else:
        overall = "ok"
    return {
        "computed_at_iso": _dt.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "today": today.isoformat(),
        "overall_status": overall,
        "counts": counts,
        "rows": rows,
    }


def _btc_repair_for_live_decision(live_targets: dict | None,
                                  ledger_path: Path | None = None,
                                  *, now_utc: datetime | None = None) -> dict | None:
    """Expose provenance only for the verified C decision date on this build.

    The ledger does not establish readiness. The live-targets gate must have
    declared C READY on the same completed decision session first.
    """
    sleeves = [s for s in (live_targets or {}).get("sleeves", [])
               if isinstance(s, dict) and s.get("sleeve") == "C"]
    if len(sleeves) != 1 or sleeves[0].get("status") != "READY":
        return None
    sleeve = sleeves[0]
    day = sleeve.get("decision_session")
    if not day or day != sleeve.get("last_completed_session"):
        return None
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        return None
    path = ledger_path if ledger_path is not None else DATA_DIR / "price_gap_repairs.jsonl"
    try:
        session_day = date.fromisoformat(day)
        if session_day >= now.astimezone(timezone.utc).date():
            return None
        with path.open(encoding="utf-8") as fh:
            entries = [json.loads(line) for line in fh if line.strip()]
        if not all(isinstance(e, dict) for e in entries):
            return None
        matched = [e for e in entries
                   if e.get("cache") == "thematic" and e.get("ticker") == "BTC-USD"
                   and e.get("date") == day]
        if len(matched) != 1:
            return None
        repair = matched[0]
        previous = float(repair["prev_value"])
        value = float(repair["value"])
        movement = float(repair["implied_return"])
        applied_at = datetime.fromisoformat(repair["applied_at_utc"])
        if applied_at.tzinfo is None:
            return None
        applied_utc = applied_at.astimezone(timezone.utc)
        if (repair.get("source") != "binance:BTCUSDT"
                or repair.get("method") != "return_splice"
                or not date.fromisoformat(repair["prev_date"]) < session_day
                or applied_utc.date() <= session_day
                or applied_utc > now.astimezone(timezone.utc) + timedelta(minutes=5)
                or not all(math.isfinite(v) for v in (previous, value, movement))
                or previous <= 0 or value <= 0
                or not math.isclose(value, previous * (1 + movement), rel_tol=1e-9)):
            return None
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None
    return {"date": day, "source": "Binance BTCUSDT",
            "method": "recorded return splice"}


def inject(template_text: str, data: dict) -> str:
    payload_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    replacement = (
        f"{PLACEHOLDER_START}\n"
        f"const DASHBOARD_DATA_INLINE = {payload_json};\n"
        f"{PLACEHOLDER_END}"
    )
    start_idx = template_text.find(PLACEHOLDER_START)
    end_idx = template_text.find(PLACEHOLDER_END)
    if start_idx == -1 or end_idx == -1:
        raise RuntimeError(
            f"Could not find placeholder markers in {TEMPLATE}. "
            f"Expected '{PLACEHOLDER_START}' and '{PLACEHOLDER_END}'."
        )
    return (
        template_text[:start_idx]
        + replacement
        + template_text[end_idx + len(PLACEHOLDER_END) :]
    )


def stale_cache_fails_capture(stale_etfs, component: str | None = None) -> bool:
    """Whether a stale-cache refusal should fail a --strict-capture run.

    Only a deployed panel INSIDE the component being refreshed counts. A core
    run does not refresh the Europe caches, so on 2026-09-26 the Saturday core
    pass failed because five deployed Europe panels had aged four sessions over
    a Thursday and Friday with no refresh, and nothing core could do would have
    cleared it. The Europe run that follows judges its own panels. An empty
    list means the refusal named nothing, which still fails, since the scope
    cannot be established.
    """
    import os
    from component_scope import select_panels
    from refresh_all import ETFS_ALL
    if component is None:
        component = os.environ.get("BTE_COMPONENT_REFRESH") or "all"
    if not stale_etfs:
        return True
    return bool(set(stale_etfs) & set(select_panels(ETFS_ALL, component)))


def build_data_tab():
    capture_failed = False
    # Data tab payload — built here rather than inlined between the
    # __DASHBOARD_DATA_*__ markers because index.html is already ~7.3MB and
    # this ~1.2MB payload serves a tab most visits never open. Built in the
    # SAME run as the page so the two cannot drift: the Data tab always
    # describes the panels this dashboard was built from.
    print(f"\nBuilding Data tab payload ...")
    try:
        import build_data_audit
        # Per-panel weekly series for the Data tab's expandable charts.
        # Separate files under docs/panel/ so opening one panel does not
        # pull the other 37; weekly rather than daily to keep the committed
        # footprint at ~2.2MB instead of ~9.2MB.
        import build_panel_series
    except Exception as exc:
        print(f"  WARN: data audit build unavailable (non-fatal): {exc}",
              file=sys.stderr)
        capture_failed = True
    else:
        # Run the two independently. They read the same price caches, so a
        # stale cache stops BOTH — but each must still get its own attempt,
        # or one refusing to publish would silently suppress the other.
        stale: list[str] = []
        for label, fn in (("data audit", build_data_audit.write),
                          ("panel series", build_panel_series.write_all)):
            try:
                fn()
            except build_panel_series.StalePriceCacheError as exc:
                stale.append(str(exc))
                if stale_cache_fails_capture(exc.etfs):
                    capture_failed = True
            except Exception as exc:
                print(f"  WARN: {label} build failed (non-fatal): {exc}",
                      file=sys.stderr)
                capture_failed = True
        if stale:
            # Distinct from a crash: the build worked and deliberately
            # declined to publish. A banner rather than a one-liner because
            # what it protects looks perfectly healthy when wrong — a
            # correct date label sitting over a days-old price.
            print("\n" + "!" * 72, file=sys.stderr)
            print("  STALE PRICE CACHE — Data tab outputs NOT rewritten",
                  file=sys.stderr)
            for message in stale:
                print(f"  {message}", file=sys.stderr)
            print("!" * 72 + "\n", file=sys.stderr)

    return capture_failed


def verify_daily_capture(identity):
    """Keep weekly constituent charts intact while checking daily overlay inputs."""
    from datetime import date
    import pandas as pd
    import postfill_inputs
    from refresh_all import ETFS_ALL, latest_completed_friday
    from build_panel_series import check_price_frame_freshness, _current_roster, last_completed_session

    _, release = postfill_inputs.prepare(PROJECT_ROOT, ETFS_ALL, latest_completed_friday(date.today()))
    if release["identity"] != identity or not postfill_inputs.DAILY_BREADTH:
        raise ValueError("Unverified daily capture scope")
    postfill_inputs.verify_fills(PROJECT_ROOT, release)
    from datetime import datetime, timezone
    expected = last_completed_session(datetime.now(timezone.utc))
    for ticker in postfill_inputs.DAILY_BREADTH:
        prices = pd.read_parquet(PROJECT_ROOT / "data" / f"prices_cache_{ticker.lower()}.parquet")
        if prices.empty or prices.index.max().date() != expected:
            raise ValueError(f"{ticker}: missing daily breadth close for {expected}")
        check_price_frame_freshness(ticker, prices, expected, _current_roster(ticker))
    for path in [DOCS / "data_audit.json", *(DOCS / "panel" / f"{t}.json" for t in ETFS_ALL)]:
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing weekly Data tab file {path.name}")
    import subprocess
    subprocess.run(["git", "diff", "--exit-code", "--quiet", "HEAD", "--",
                    "docs/data_audit.json", "docs/panel"], cwd=PROJECT_ROOT, check=True, timeout=30)
    print(f"Post-fill valuation through {expected}. Weekly Data tab files retained at their published dates.")


def main(dashboard_only: bool = False, strict_capture: bool = False, weekly_release=None) -> int:
    # Freshness guard: every derived JSON the dashboard renders live must
    # not lag its sources by more than a week. Catches the silent-
    # staleness class that surfaced on 2026-06-17 (Live Signal chart
    # frozen at May 15 because ma200_sweep.json had not been regenerated
    # after the breadth_*.json sources refreshed). See
    # assert_derived_not_stale_vs_source docstring for the full story.
    breadth_sources = sorted((DATA_DIR).glob("breadth_*.json"))
    multi = DATA_DIR / "multi_strategy.json"
    assert_derived_not_stale_vs_source(
        DATA_DIR / "ma200_sweep.json", breadth_sources, max_lag_days=7,
    )
    assert_derived_not_stale_vs_source(
        DATA_DIR / "phase7_bootstrap.json", [multi], max_lag_days=7,
    )
    assert_derived_not_stale_vs_source(
        DATA_DIR / "phase8_right_tail.json", [multi], max_lag_days=7,
    )
    assert_derived_not_stale_vs_source(
        DATA_DIR / "portfolio_construction.json", [multi], max_lag_days=7,
    )
    # ONE day, not seven. The others are analytics that tolerate a week; this
    # one's entire content is "how fresh is the data", so a stale copy makes a
    # confident false claim rather than an out-of-date chart. refresh_all runs
    # it immediately before the page builds, so 1 day is generous even for a
    # long refresh that straddles midnight.
    assert_derived_not_stale_vs_source(
        DATA_DIR / "strategy_freshness.json", breadth_sources, max_lag_days=1,
    )
    # ONE day, same reasoning as freshness and for a sharper reason: a stale
    # target book shows LAST week's intended trade under this week's heading.
    # That is worse than a stale chart, because a reader could act on it.
    assert_derived_not_stale_vs_source(
        DATA_DIR / "live_targets.json", breadth_sources, max_lag_days=1,
    )

    # Phase 28.5 P3 — source-panel freshness anchor. The Phase 28 derived-
    # vs-source mtime check above only catches "derived forgot to refresh
    # after source moved"; it does NOT catch "source itself stopped
    # advancing" — exactly the 2026-03-27 -> 2026-06-18 incident. This
    # check anchors the breadth_csp1 panel (the one feeding the Phase 19
    # regime gate that decides de-risk) to today's date. ALLOW_STALE_REGIME
    # is the local-dev escape hatch; CI never sets it.
    import os as _os
    if not _os.environ.get("ALLOW_STALE_REGIME"):
        assert_source_panel_fresh_vs_today(
            DATA_DIR / "breadth_csp1.json",
            today=date.today(),
            max_lag_trading_days=5,
        )

    print("Loading MA200 sweep ...", flush=True)
    ma200 = load_ma200()
    if ma200:
        n_etfs = len(ma200.get("monitor", {}))
        print(f"  {n_etfs} ETFs in monitor block")
        in_long = sum(1 for c in ma200.get("monitor", {}).values() if c.get("in_long_state"))
        print(f"  {in_long}/{n_etfs} ETFs currently in LONG-leveraged state")
    else:
        print("  WARNING: no ma200_sweep.json found")

    print("Loading portfolio construction ...", flush=True)
    portfolio = load_portfolio()
    if portfolio:
        print(f"  {len(portfolio.get('results', {}))} portfolio variants")
    else:
        print("  WARNING: no portfolio_construction.json found")

    print("Loading robustness ...", flush=True)
    robustness = load_robustness()
    if robustness:
        wf = robustness.get("test_1_walk_forward_l", {})
        print(f"  walk-forward L for {len(wf)} ETFs")

    # Phase 9 cleanup: extended_history.json was the input to Robustness
    # Test 9 (per-ETF L-threshold 2000-2026 backtest), which is legacy.
    # The renderer was removed in Phase 9 so we no longer inline the data.
    # The file remains on disk for archival reproducibility.
    extended = None

    print("Loading top-K rotation robustness ...", flush=True)
    topk = load_topk_robustness()
    if topk:
        h = topk.get("headline", {})
        print(f"  top-K rotation: K={h.get('K')} {h.get('rebal_freq')}, "
              f"{h.get('n_rebalances')} rebalances ({h.get('n_trades', '?')} trades), "
              f"Sharpe {h.get('headline_stats', {}).get('sharpe', 0):+.2f}")

    print("Loading asset-class rotation (Strategy B) ...", flush=True)
    asset_class = load_asset_class()
    if asset_class:
        h = asset_class.get("headline", {})
        print(f"  asset-class: K={h.get('K')} {h.get('rebal_freq')}, "
              f"{h.get('n_rebalances')} rebalances ({h.get('n_trades', '?')} trades), "
              f"Sharpe {h.get('headline_stats', {}).get('sharpe', 0):+.2f}")

    print("Loading thematic rotation (Strategy C) ...", flush=True)
    thematic = load_thematic()
    if thematic:
        h = thematic.get("headline", {})
        print(f"  thematic: K={h.get('K')} {h.get('rebal_freq')}, "
              f"{h.get('n_rebalances')} rebalances ({h.get('n_trades', '?')} trades), "
              f"Sharpe {h.get('headline_stats', {}).get('sharpe', 0):+.2f}")

    print("Loading Europe sector rotation (Strategy D) ...", flush=True)
    europe = load_europe()
    if europe:
        h = europe.get("headline", {})
        print(f"  europe: K={h.get('K')} {h.get('rebal_freq')}, "
              f"{h.get('n_rebalances')} rebalances ({h.get('n_trades', '?')} trades), "
              f"Sharpe {h.get('headline_stats', {}).get('sharpe', 0):+.2f}")

    print("Loading multi-strategy combinations (A+B[+C][+D]) ...", flush=True)
    multi = load_multi_strategy()
    if multi:
        strats = multi.get("strategies", {})
        print(f"  multi-strategy: {len(strats)} variants on common window "
              f"{multi.get('common_start')} -> {multi.get('common_end')}")

    print("Loading bootstrap CIs (Phase 7) ...", flush=True)
    bootstrap = load_bootstrap()
    if bootstrap:
        ps = bootstrap.get("per_strategy", {})
        ds = bootstrap.get("differentials", {})
        print(f"  bootstrap: {len(ps)} per-strategy + {len(ds)} paired diffs "
              f"({bootstrap.get('n_bootstrap_samples', 0)} samples, "
              f"block size {bootstrap.get('block_size_days', 0)}d)")

    print("Loading next-fill targets ...", flush=True)
    live_targets = load_live_targets()
    if live_targets:
        nf = (live_targets.get("next_fill") or {}).get("date")
        holds = [s["sleeve"] for s in live_targets["sleeves"]
                 if s["status"] != "READY"]
        print(f"  next fill {nf}: {len(live_targets['lines'])} lines, "
              f"turnover {live_targets['one_way_turnover']*100:.2f}% of NAV"
              + (f", HOLD: {', '.join(holds)}" if holds else ""))

    print("Loading per-strategy data freshness ...", flush=True)
    strategy_freshness = load_strategy_freshness()
    if strategy_freshness:
        beh = [r["sleeve"] for r in strategy_freshness["strategies"]
               if r["status"] == "behind"]
        print(f"  freshness: {len(strategy_freshness['strategies'])} sleeves, "
              f"{'all current' if not beh else 'behind: ' + ', '.join(beh)}")

    print("Loading execution-timing grid (WS13) ...", flush=True)
    execution_timing = load_execution_timing()
    if execution_timing:
        sl = execution_timing.get("sleeves", [])
        split = [s["sleeve"] for s in sl if not s.get("crosses_at_one_moment")]
        print(f"  execution timing: {len(sl)} sleeves x "
              f"{len(execution_timing.get('days', []))} weekday grids, "
              f"as of {execution_timing.get('as_of')}"
              + (f"; SPLIT-VENUE sleeves: {', '.join(split)}" if split else ""))

    print("Loading right-tail / regime metrics (Phase 8) ...", flush=True)
    right_tail = load_right_tail()
    if right_tail:
        ps = right_tail.get("per_strategy", {})
        rd = right_tail.get("regime_decomposition", {})
        ts = right_tail.get("top_sleeve_by_month", {})
        print(f"  right-tail: {len(ps)} per-strategy, {len(rd)} regimes, "
              f"{len(ts)} top-sleeve buckets")

    # Phase 28.5 — regime publish freshness verdict, computed once and
    # injected into window.DATA so every dashboard chart that touches the
    # regime state can branch on it without re-implementing the rule.
    # Importing here keeps pipeline import-time light when the helper is
    # absent (older clones); the import is cheap when present.
    from regime_publish import regime_publish_status  # noqa: E402

    print("Loading risk overlay (Phase 19 regime gate) ...", flush=True)
    risk_overlay = load_risk_overlay()
    regime_publish: dict | None = None
    if risk_overlay:
        # Merge the gated variant(s) into the multi-strategy strategies
        # dict so the existing chart-rendering code finds them. Merge
        # the top-level diagnostics into multi.regime_gate for the
        # live regime badge in the hero strip.
        if multi and "strategies" in multi:
            for k, v in (risk_overlay.get("gated_variants") or {}).items():
                multi["strategies"][k] = v
            multi["regime_gate"] = {
                **(risk_overlay.get("gate_parameters") or {}),
                "current_state": risk_overlay.get("current_state"),
                "current_state_since": risk_overlay.get("current_state_since"),
                "current_breadth": risk_overlay.get("current_breadth"),
                "n_switches": risk_overlay.get("n_switches"),
                "days_risk_off": risk_overlay.get("days_risk_off"),
                "pct_days_risk_off": risk_overlay.get("pct_days_risk_off"),
            }
        print(f"  risk_overlay: {len(risk_overlay.get('gated_variants', {}))} "
              f"gated variant(s), current={risk_overlay.get('current_state')} "
              f"since {risk_overlay.get('current_state_since')}")

        # Phase 28.5 — regime publish status. Prefer the panel_end_date
        # field that run_risk_overlay.py now emits (the source-of-truth
        # provenance); fall back to reading breadth_csp1.json directly
        # for older artefacts that pre-date the emission.
        # Since 2026-10-11 current_breadth comes from the feed that decided
        # the state, and current_breadth_as_of dates it; judge staleness by
        # that date so the level and its date share one feed.
        panel_end_iso = (risk_overlay.get("current_breadth_as_of")
                         or risk_overlay.get("panel_end_date"))
        if not panel_end_iso:
            try:
                bp = json.loads(
                    (DATA_DIR / "breadth_csp1.json").read_text(encoding="utf-8")
                )
                panel_end_iso = bp.get("end_date")
            except Exception:
                panel_end_iso = None
        cur_breadth = risk_overlay.get("current_breadth")
        gp = risk_overlay.get("gate_parameters") or {}
        if panel_end_iso and cur_breadth is not None:
            try:
                status = regime_publish_status(
                    panel_end_date=date.fromisoformat(panel_end_iso),
                    current_breadth=cur_breadth,
                    off_threshold=gp.get("off_threshold", 0.20),
                    on_threshold=gp.get("on_threshold", 0.50),
                    today=date.today(),
                )
                regime_publish = {
                    **status.as_dict(),
                    "current_state": risk_overlay.get("current_state"),
                    "current_state_since": risk_overlay.get("current_state_since"),
                    "current_breadth": cur_breadth,
                    "historical_revision": risk_overlay.get("historical_revision", []),
                }
                if status.status == "stale":
                    print(f"  REGIME PUBLISH STALE — {status.message}")
                elif status.status == "near":
                    print(f"  REGIME PUBLISH NEAR THRESHOLD — {status.message}")
                else:
                    print(f"  regime publish OK — panel {panel_end_iso}, "
                           f"{status.lag_trading_days} trading day(s) lag")
            except Exception as e:
                print(f"  WARN: could not compute regime publish status: {e}")
        else:
            print("  WARN: regime publish status NOT computed — missing "
                   "panel_end_date or current_breadth")
    else:
        print("  WARNING: data/risk_overlay.json missing — run "
              "scripts/run_risk_overlay.py after run_multi_strategy.py to "
              "enable the Phase 19 breadth regime gate")

    print("Loading live mark-to-market overlay ...", flush=True)
    live_track = load_live_track()
    if live_track:
        n = len(live_track.get("live_dates") or [])
        print(f"  live_track: anchor {live_track.get('anchor_date')} + "
              f"{n} intra-week point(s)")
    else:
        print("  live_track absent — dashboard will show Friday-anchor series only")

    print("Loading holdings 1Y prices ...", flush=True)
    holdings_prices = load_holdings_prices()
    if holdings_prices:
        n = len(holdings_prices.get("prices", {}))
        print(f"  holdings_prices: {n} tickers (built by "
              f"scripts/export_holdings_prices.py)")
    else:
        print("  WARNING: data/holdings_prices_1y.json missing — "
              "run scripts/export_holdings_prices.py to enable the "
              "holdings click-to-expand mini-chart")

    # Use the date library for the build timestamp — never string-concat.
    # CLAUDE.md date-handling rule: "Always use a date library."
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    assert_built_at_valid(built_at)

    # ------------------------------------------------------------------
    # Phase 2.3 — staleness guard on every deployed signal series.
    # If any sleeve's equity curve (the most-aggregated daily signal we
    # publish) is flat for the trailing 20 trading days, abort the
    # publish. This catches the Phase 4 frozen-breadth regression mode
    # and any future stuck-pipeline incident before the dashboard goes
    # out with a silently dead signal.
    # ------------------------------------------------------------------
    def _check_sleeve_equity(label: str, blob: dict | None) -> None:
        if not blob:
            return
        hl = blob.get("headline", {}) or {}
        dates = hl.get("headline_equity_dates") or []
        equity = hl.get("headline_equity") or []
        if dates and equity:
            assert_series_not_frozen(f"{label} headline equity",
                                       dates, equity)

    _check_sleeve_equity("Strategy A (topk_robustness)", topk)
    _check_sleeve_equity("Strategy B (asset_class_rotation)", asset_class)
    _check_sleeve_equity("Strategy C (thematic_rotation)", thematic)
    _check_sleeve_equity("Strategy D (europe_rotation)", europe)

    # The deployed blend itself — last-line check before publish.
    if multi and multi.get("strategies"):
        for key in ("blend_35_35_10_20_gated_eem_tilted",
                     "blend_35_35_10_20_gated", "blend_35_35_10_20"):
            s = multi["strategies"].get(key)
            if s and s.get("dates") and s.get("equity"):
                assert_series_not_frozen(f"deployed blend ({key})",
                                           s["dates"], s["equity"])
                break

    # ------------------------------------------------------------------
    # Live mark-to-market extension — splice the daily intra-week NAV
    # points into the deployed blend equity series so the dashboard's
    # WTD card, hero stats, and Performance chart show data through the
    # latest weekday close rather than stopping on Friday.
    #
    # This is a strictly forward-only extension from the live_track
    # anchor (which must match the Friday-anchored series' last date).
    # If the anchor disagrees, we skip the extension and surface a
    # warning rather than blend mismatched series.
    # ------------------------------------------------------------------
    if live_track and multi and multi.get("strategies"):
        # --- Splice the deployed-blend extension --------------------
        live_dates = live_track.get("live_dates") or []
        live_equity = live_track.get("live_equity") or []
        anchor_date = live_track.get("anchor_date")
        if live_dates and len(live_dates) == len(live_equity):
            key = live_track.get("deployed_key",
                                   "blend_35_35_10_20_gated_eem_tilted")
            target = multi["strategies"].get(key)
            if target and target.get("dates"):
                if target["dates"][-1] != anchor_date:
                    print(f"  WARN: live_track anchor {anchor_date} does not "
                          f"match deployed blend last date "
                          f"{target['dates'][-1]} — skipping extension")
                else:
                    target["dates"] = list(target["dates"]) + list(live_dates)
                    target["equity"] = list(target["equity"]) + list(live_equity)
                    if multi.get("common_end") and live_dates[-1] > multi["common_end"]:
                        multi["common_end"] = live_dates[-1]
                    print(f"  spliced {len(live_dates)} live-track point(s) "
                          f"into {key}; series now ends {live_dates[-1]}")

        # --- Splice the per-sleeve extensions so the Performance chart
        # sleeve lines (A/B/C/D) reach the same end-date as the
        # deployed-blend line. Mismatched anchors are skipped per-sleeve
        # rather than failing the whole splice.
        sleeve_ext = live_track.get("sleeve_extensions") or {}
        for ms_key, ext in sleeve_ext.items():
            target = multi["strategies"].get(ms_key)
            if not (target and target.get("dates") and ext.get("dates")):
                continue
            if target["dates"][-1] != ext.get("anchor_date"):
                print(f"  WARN: live sleeve anchor mismatch for {ms_key} "
                      f"(target {target['dates'][-1]} vs live "
                      f"{ext.get('anchor_date')}) — skipping")
                continue
            target["dates"] = list(target["dates"]) + list(ext["dates"])
            target["equity"] = list(target["equity"]) + list(ext["equity"])
            print(f"  spliced {len(ext['dates'])} live point(s) into "
                  f"{ms_key}; series now ends {ext['dates'][-1]}")

    # Per-panel 'data as of' dates extracted from the sleeve JSONs.
    # The dashboard JS reads window.DATA.signals_asof to render a
    # 'Signals as of YYYY-MM-DD' badge under each strategy panel.
    def _last_date(blob: dict | None) -> str | None:
        if not blob:
            return None
        hl = blob.get("headline", {}) or {}
        dates = hl.get("headline_equity_dates") or []
        return dates[-1] if dates else None

    signals_asof = {
        "a": _last_date(topk),
        "b": _last_date(asset_class),
        "c": _last_date(thematic),
        "d": _last_date(europe),
        "blend": multi.get("common_end") if multi else None,
        "overlay": (risk_overlay or {}).get("current_state_since"),
    }
    print(f"\nSignals as-of: {signals_asof}")

    # Phase 26.1 — data-integrity scan, extended Phase 26.4 (2026-06-01)
    # to handle LEGACY constituent files that were generated before the
    # `staleness` block existed. The scan now:
    #   1. Uses the staleness block when present (the normal path).
    #   2. Falls back to computing staleness from `end_friday` + today
    #      when the block is missing, applying the global default
    #      thresholds (14d warn / 30d critical). This catches files
    #      that haven't been re-fetched since Phase 26.1 added the
    #      block — without this fallback, the alarm framework is
    #      blind to anything generated by an older fetcher run.
    # Both paths feed into window.DATA.data_integrity for the dashboard
    # banner. Critical status STILL aborts publish via SystemExit.
    from datetime import date as _date
    today = _date.today()
    GLOBAL_WARN = 14
    GLOBAL_CRITICAL = 30
    data_integrity = []
    for path in sorted(DATA_DIR.glob("constituents_*.json")):
        try:
            blob = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        etf_label = blob.get(
            "etf", path.stem.replace("constituents_", "").upper(),
        )
        s = blob.get("staleness")
        if s:
            status = s.get("status")
            if status in (None, "fresh"):
                continue
            data_integrity.append({
                "etf": etf_label,
                "status": status,
                "days_since_last_real_fetch": s.get("days_since_last_real_fetch"),
                "last_real_fetch_date": s.get("last_real_fetch_date"),
                "warn_threshold_days": s.get("warn_threshold_days"),
                "critical_threshold_days": s.get("critical_threshold_days"),
                "source": "staleness_block",
            })
            continue
        # Legacy-file fallback: derive staleness from end_friday.
        end_friday = blob.get("end_friday")
        if not end_friday:
            continue
        try:
            ef_date = _date.fromisoformat(end_friday)
        except ValueError:
            continue
        days = (today - ef_date).days
        if days > GLOBAL_CRITICAL:
            status = "critical"
        elif days > GLOBAL_WARN:
            status = "warning"
        else:
            continue  # fresh — do not list
        data_integrity.append({
            "etf": etf_label,
            "status": status,
            "days_since_last_real_fetch": days,
            "last_real_fetch_date": end_friday,
            "warn_threshold_days": GLOBAL_WARN,
            "critical_threshold_days": GLOBAL_CRITICAL,
            "source": "derived_from_end_friday",
        })
    if data_integrity:
        bar = "-" * 60
        print(f"\n{bar}\nData integrity — non-fresh constituent rosters:")
        for d in data_integrity:
            print(f"  [{d['status'].upper()}] {d['etf']}: "
                  f"{d['days_since_last_real_fetch']} days since last "
                  f"real fetch (last good {d['last_real_fetch_date']})")
        print(bar)
        critical = [d for d in data_integrity if d["status"] == "critical"]
        if critical:
            etfs = ", ".join(c["etf"] for c in critical)
            raise SystemExit(
                f"PUBLISH ABORTED: {len(critical)} roster(s) exceed the "
                f"{critical[0]['critical_threshold_days']}-day critical "
                f"staleness threshold ({etfs}). See "
                f"DATA_INTEGRITY_POLICY.md for remediation."
            )

    # Phase 28.1 — centralised data health for the new Data Health tab
    # + persistent header badge. Computed AFTER every other load so the
    # report reflects what was actually published.
    data_health = _compute_data_health(date.today())
    data_health["btc_repair_for_live_decision"] = _btc_repair_for_live_decision(
        live_targets)
    print(f"\nData health: overall={data_health['overall_status']}  "
           f"OK={data_health['counts']['ok']}  "
           f"WARN={data_health['counts']['warn']}  "
           f"STALE={data_health['counts']['stale']}  "
           f"BROKEN={data_health['counts']['broken']}")

    # Phase 28.5 — fail the build loudly on a stale regime panel (FM-1
    # primary defense, complementing the renderers' STALE banner). The
    # 2026-03-27 -> 2026-06-18 incident published a confident regime
    # headline for 11 weeks because no step in the chain refused to
    # publish on stale breadth. This abort is overridable via the
    # ALLOW_STALE_REGIME env var for local dev — never set this in CI.
    import os as _os
    if (regime_publish
            and regime_publish.get("status") == "stale"
            and not _os.environ.get("ALLOW_STALE_REGIME")):
        raise RuntimeError(
            "Pipeline aborted: the regime publish status is STALE. "
            f"{regime_publish.get('message','')} "
            "Run `python scripts/refresh_all.py` (or set "
            "ALLOW_STALE_REGIME=1 for a one-off local dev rebuild)."
        )

    data = {
        "built_at": built_at,
        "signals_asof": signals_asof,
        # Registry-derived traded symbol per panel, for EVERY sleeve.
        #
        # The dashboard previously resolved a row's traded ticker from
        # ma200.monitor, which only carries the 14 Strategy A members. For
        # any other sleeve it fell back to the panel key, so the Europe rows
        # asked for prices under "EXV1" when the series is keyed "EXV1.DE"
        # and silently rendered no chart. Worse for EXH3, whose panel key is
        # not its traded symbol at all — it trades as EXH4.DE.
        #
        # This is the same defect class the Europe symbol contract exists to
        # prevent: a surface deriving the traded symbol itself rather than
        # reading the registry. Emitting the map means the dashboard reads
        # it like everything else.
        "trading_proxies": {
            etf: (cfg.get("yfinance_trading_proxy") or etf)
            for etf, cfg in ETF_REGISTRY.items()
        },
        # Registry-derived ticker to PRINT per panel — a different question
        # from trading_proxies above, which answers "what do I fetch prices
        # under". The two diverge in both directions: sleeve A prices IUFS off
        # XLF but holds IUFS, so the label must stay IUFS; sleeve D's EXH3 is
        # an internal panel id for a fund that trades as EXH4.DE, so the label
        # must become EXH4. Resolved by etf_registry.display_ticker so the
        # dashboard, the factsheet, the weekly email and the portfolio page
        # all print the same answer.
        "display_tickers": display_ticker_map(),
        "data_integrity": data_integrity,
        "data_health": data_health,
        "regime_publish": regime_publish,
        "live_track": live_track,
        "ma200": ma200,
        "portfolio": portfolio,
        "robustness": robustness,
        "extended": extended,
        "topk": topk,
        "asset_class": asset_class,
        "thematic": thematic,
        "europe": europe,
        "multi": multi,
        "bootstrap": bootstrap,
        "right_tail": right_tail,
        "holdings_prices": holdings_prices,
        "risk_overlay": risk_overlay,
        "execution_timing": execution_timing,
        "strategy_freshness": strategy_freshness,
        "live_targets": live_targets,
        "held_basis": load_held_basis(),
        "component_release": load_component_release(),
        "pending_europe_fill": pending_europe_fill(europe, strategy_freshness,
            json.loads((DATA_DIR / "component_release.json").read_text(encoding="utf-8"))
            if (DATA_DIR / "component_release.json").is_file() else {}),
        "combined_book_risk": load_combined_book_risk(),
        "commentary": load_commentary(),
    }

    # ----- Rewrite the prose fallback literals from the data (2026-09-02) -----
    #
    # The <span data-fig="..."> literals are what a reader sees with no
    # JavaScript, and they were maintained BY HAND. Every refresh that moved a
    # bound figure therefore failed test_figure_bindings, which failed pytest,
    # which made refresh_all report a failed step, which made scheduled_refresh
    # refuse to commit — so an unattended refresh could rebuild everything,
    # pass every integrity guard, and still push nothing. That is one of the
    # two reasons the scheduled pair last pushed on 2026-08-01.
    #
    # Done HERE, immediately before the template is read, so the fallback and
    # the injected value come from one load of one dataset and cannot disagree.
    #
    # Every change is printed. Rewriting from data means a wrong datum now
    # reaches the prose without anyone typing it, so the visibility a human
    # editor used to provide has to be replaced by a loud log rather than
    # dropped. The test still guards the result.
    import figure_bindings  # noqa: PLC0415
    figure_bindings.sync()

    template_text = TEMPLATE.read_text(encoding="utf-8")
    print(f"\nTemplate size: {len(template_text):,} bytes")
    # Guard against publishing a corrupted template that already has
    # conflict markers — caught at READ time, before injection.
    assert_no_conflict_markers(TEMPLATE)
    built = inject(template_text, data)
    DOCS.mkdir(parents=True, exist_ok=True)
    OUT.write_text(built, encoding="utf-8")
    size_kb = len(built) / 1024
    print(f"Wrote {OUT.relative_to(PROJECT_ROOT)}  ({len(built):,} bytes, {size_kb:.1f} KB)")
    # Guard against publishing the actual built output with markers.
    # This is the post-2026-05-30 hotfix backstop.
    assert_no_conflict_markers(OUT)

    if dashboard_only:
        return 0
    capture_failed = False

    if weekly_release is not None:
        if not strict_capture:
            raise ValueError("Post-fill valuation requires strict capture")
        verify_daily_capture(weekly_release)
    else:
        capture_failed = build_data_tab()

    # B28 — Auto-generate the monthly factsheet PDF from the same data
    # the dashboard uses. Soft-fail if matplotlib is unavailable so a
    # broken factsheet build does not break the dashboard pipeline.
    print(f"\nBuilding factsheet PDF ...")
    try:
        import build_factsheet
        build_factsheet.build(DOCS / "factsheet_latest.pdf")
    except Exception as exc:
        print(f"  WARN: factsheet build failed (non-fatal): {exc}",
              file=sys.stderr)
    return 1 if strict_capture and capture_failed else 0


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard-only", action="store_true",
                        help="Rebuild HTML from existing artefacts; do not fetch Data tab prices or build PDF.")
    parser.add_argument("--strict-capture", action="store_true",
                        help="Fail a local refresh when deployed Data tab inputs could not be rebuilt.")
    parser.add_argument("--weekly-release", help="Recheck the sealed post-fill book and retain weekly charts.")
    args = parser.parse_args()
    if args.weekly_release is not None and (not args.strict_capture or args.dashboard_only):
        parser.error("--weekly-release requires --strict-capture and a full valuation")
    sys.exit(main(dashboard_only=args.dashboard_only, strict_capture=args.strict_capture,
                  weekly_release=args.weekly_release))
