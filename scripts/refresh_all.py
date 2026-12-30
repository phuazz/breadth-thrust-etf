"""Full local refresh orchestrator — the canonical "weekly refresh" sequence.

Runs the complete dependency chain in the right order:

    1. Per-ETF refresh (38 ETFs = 24 deployed + 14 Europe supersector
       candidates): fetch_constituents + compute_breadth
       (per-constituent price parquets live in data/prices_cache_*.parquet,
        gitignored, so this step is local-only — CI cannot run it.)

       The 14 candidates joined on 2026-08-08. They were previously
       refreshed nowhere, so their price caches existed only on whichever
       machine last captured them by hand; everywhere else their panels
       rebuilt as "skipped — no price cache" and silently kept whatever
       was committed. Including them costs real time on a cold cache
       (full history per constituent, not the incremental top-up the
       deployed 24 get) and is the reason this step now dominates the run.
       They are REFRESHED but not DEPLOYED — see ETFS_ALL vs ETFS_REFRESH.

    1b. Roster refusal gate (2026-09-22): check_refresh_guard's G8, run
       against the rosters on disk BEFORE anything calculates on them. A
       refused roster is one the issuer published and the fetcher declined
       (unrecognised venue above the bound), and until 2026-09-22 it was
       written under the same label as a public holiday and exited 0. The
       fetcher now fails on it; this gate is what catches the state when no
       fetch ran in this process — --skip-soxx-fetch, a cache-served re-run,
       or a manual invocation whose exit code nobody kept. Same pure function
       as step 7, one definition.

    2. Aggregated breadth: run_ma200_sweep
       (produces ma200_sweep.json, which feeds the Live Signal chart
        and several Method-tab tables. Easy to forget — the original
        ma200_sweep silent-staleness bug was a missed manual step here.)

    2b. Engine price caches: export_holdings_prices --refresh-caches-only
       (repairs data/{ticker}_ohlc_cache.parquet for every sleeve A and D
        proxy. It MUST precede step 3: on 2026-08-15 Strategy A ran at
        16:17 against a broken SOXX series that this repaired at 16:36,
        publishing sleeve A at 0.76 / 11.2% / +130% against committed
        0.93 / 16.9% / +238% and dragging the blend from 1.24 / +15.0% to
        1.20 / +13.0%. Only the CACHE half moved; the panel export at
        step 6 reads the sleeve JSONs the engines write and stays there.)

    3. Strategy engines: topk, asset_class, thematic, europe
       (Strategy A/B/C/D headline equity, walk-forward stats, allocations.)

    4. Blend + overlay: multi_strategy, risk_overlay
       (combines sleeves into the deployed 35/35/10/20 + gate + EM tilt.)

    5. Aggregated diagnostics: phase7_bootstrap, phase8_right_tail,
       portfolio_construction
       (these are the three pipeline.py loads that pipeline.py does
        NOT regenerate itself — same silent-staleness class as #2.)

    6. Live / dashboard: mark_to_market_live, export_holdings_prices,
       pipeline (builds docs/index.html + factsheet PDF)

    7. Verification (guard layer, 2026-08-08; widened 2026-08-15 and
       2026-09-02): the integrity checks run against the state steps 1-6
       just wrote, BEFORE the operator commits — so a silently-wrong step
       is caught while the previous committed state is still intact.
       check_capture_integrity (strict b,c — matching the weekly
       factsheet CI semantics, because the push this refresh produces IS
       the factsheet trigger), check_pair_integrity, check_refresh_guard
       (cross-panel coherence vs the committed baseline),
       check_engine_price_panels (each sleeve priced off a series that
       can support a backtest), check_coverage_depth (every US panel
       still carries the delisted-name history of the filed basis, and
       this tree's caches still carry the backfills), then
       check_freshness_headroom (informational; exits 0 by design). All
       but the last fail the run; a failed run prints in the summary and
       the operator must not commit/push the refreshed state. Then
       pytest last.

The scheduled weekend wrapper runs --component core, commits it, then runs
--component europe independently. Core does not rerun the Europe engine;
Europe does not rerun A/B/C. Both retain the shared accounting guards.
The CI weekly_factsheet workflow sends the sealed component snapshot and
does not rebuild any engine or replace the saved instructions.

Usage:
    python scripts/refresh_all.py            # full refresh
    python scripts/refresh_all.py --skip-soxx-fetch
                                              # skip the slow iShares-US
                                              # fetch (Akamai-blocked,
                                              # always carry-forward)
    python scripts/refresh_all.py --no-tests # skip pytest at the end

Each step prints its own wall-clock timing. Failures are recorded but the
script continues — final summary lists any failed steps so the user can
re-run them individually.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(Path(__file__).resolve().parent))
from etf_registry import EUROPE_SUPERSECTORS_CANDIDATE  # noqa: E402
from fetch_constituents import latest_completed_friday  # noqa: E402

ETFS_NON_SOXX = [
    "CSP1", "CNDX",
    "IUES", "IUFS", "IUIT", "IUHC", "IUIS",
    "IUCS", "IUCD", "IUUS", "IUMS", "IUCM", "IUSP",
    "EXV1", "EXH1", "EXV3", "EXH3", "EXH9",
    "IJPN", "NDIA", "ICHN", "ITWN", "IDP6",
]

# The DEPLOYED set. Not merely a refresh list: check_refresh_guard.py
# imports this as its single source of truth for which panels must share
# an end_friday, and its scope note turns on the 14 candidates being
# outside it. Adding a candidate here would silently put it under those
# alignment checks. Refresh scope is ETFS_REFRESH below — change that.
ETFS_ALL = ["SOXX", *ETFS_NON_SOXX]

# What step 1 actually walks (2026-08-08). The 14 Europe supersector
# candidates were previously refreshed nowhere, so their price caches
# only ever existed on whichever machine last captured them by hand —
# every other machine rebuilt their panels as "skipped, no price cache"
# and silently kept whatever was committed.
#
# They are refreshed but NOT deployed, which is why this is a separate
# name. Candidates are captured for screening; they are not held to the
# shared end_friday, and check_refresh_guard still reads ETFS_ALL.
ETFS_CANDIDATES = list(EUROPE_SUPERSECTORS_CANDIDATE)
ETFS_REFRESH = [*ETFS_ALL, *ETFS_CANDIDATES]

# Pause between ETFs in step 1, to keep the price vendor's rate limiter from
# emptying (2026-08-08).
#
# WHAT HAPPENED. The first 38-ETF run lost EXV5, EXV6, EXV7 and EXV8 in a
# row to YFRateLimitError. Nothing was damaged — compute_breadth now stops
# before writing, so the panels kept their committed contents — but four
# panels went unrefreshed and needed re-running by hand. The scope change
# from 24 to 38 ETFs is what pushed the request volume over the line.
#
# WHY 15 SECONDS. It has to be large enough to matter against a limiter
# measured in requests-per-window and small enough not to dominate a run
# that is otherwise ~25-40 minutes. Measured on the 2026-08-08 run: 37 of
# 38 gaps paused, adding ~9.3 minutes to 36 minutes of step time.
#
# That is the real cost and it is close to the ceiling, not well under it —
# an earlier version of this comment claimed the typical cost would be much
# lower because cache-warm steps would skip. That was wrong on measurement
# (see THROTTLE_SKIP_UNDER_S). The pacing is worth the 9 minutes: the run it
# replaced lost four panels and needed manual repair.
#
# WHAT IT DOES NOT FIX. This paces BETWEEN ETFs; it cannot help WITHIN one.
# A cold-cache panel downloads full history for hundreds of constituents in
# a single step and can exhaust the limiter on its own — ICHN alone carries
# 576 names. If that becomes the failure mode, the answer is retry-with-
# backoff inside the download, not a longer pause out here.
THROTTLE_DEFAULT_S = 15

# Hard ceiling on ANY single step (2026-09-02). Calibrated against measured
# healthy runs rather than guessed: across the 2026-08-08 38-ETF run the
# slowest compute_breadth was 10.7s with a 17.1s median, and the whole
# 38-panel step comes in around 50 minutes on a warm cache. 20 minutes leaves
# two orders of magnitude of headroom over any healthy step while still
# catching the pathological case — the 13.3-hour SOXX step of 2026-09-01
# would have died at 20 minutes with 37 panels still to run, instead of
# consuming the night and reaching none of them.
STEP_TIMEOUT_S = 20 * 60

# The regression suite gets its own ceiling (2026-11-15). STEP_TIMEOUT_S was
# calibrated for vendor fetches, where a step past 20 minutes is throttled and
# will not finish usefully. pytest makes no network calls; past 20 minutes it
# is slow, not stuck. On 2026-11-15 three weekend runs in a row passed
# live_targets and the release preflight and were then killed at 1200s with
# the suite 86% done and nothing failing: the suite ran 489s by hand, but
# about 1,390s under Task Scheduler at priority 7 (below-normal CPU, low I/O
# and memory priority). The tasks now run at priority 4; this ceiling is the
# second line, so a suite that has grown (3,512 tests in October, 4,670 now)
# or a loaded machine costs a warning rather than a weekend.
PYTEST_TIMEOUT_S = 40 * 60

# Warn when the suite uses this share of its ceiling, so the drift is seen
# in the summary and in logs/pytest_durations.jsonl before it fails a run.
PYTEST_WARN_FRACTION = 0.7
PYTEST_DURATIONS_LOG = REPO_ROOT / "logs" / "pytest_durations.jsonl"

# Skip the pause after a step this fast, on the theory that it did no
# fetching worth pacing.
#
# MEASURED: IT DOES NOT FIRE, AND SHOULD NOT. Across the 38-ETF run on
# 2026-08-08 the fastest compute_breadth was 10.7s (median 17.1s), so
# nothing fell under 10s — and "Downloading N tickers from yfinance"
# appeared 38 times out of 38. Every step issues a top-up request to bring
# its cache to the latest session, so there is no cache-warm-and-silent
# state for this to detect. Skipping would have been wrong, not merely
# unused.
#
# Kept as a guard rather than deleted: it costs nothing, and it becomes
# live the moment compute_breadth gains a genuine no-fetch path (a
# same-session re-run, or an explicit offline mode). Anyone tuning it should
# know it is currently unreachable, which is why that is written here
# instead of being rediscovered from a timing histogram.
THROTTLE_SKIP_UNDER_S = 10.0


def run_step(label: str, cmd: list[str], cwd: Path = REPO_ROOT,
             timeout_s: float | None = STEP_TIMEOUT_S) -> tuple[bool, float]:
    """Run a subprocess, stream output, return (ok, elapsed_seconds).

    BOUNDED (2026-09-02). Nothing used to cap a single step, and on
    2026-09-01 SOXX's compute_breadth ran for 13.3 HOURS: yfinance's rate
    limiter throttled the run, every ticker then waited out its own timeout,
    and the deadline inside compute_breadth bounds the batched download but
    not the per-ticker resolution behind it. That run held the automation
    clone dirty across two scheduled fires and never reached the engines it
    existed to re-anchor.

    A step that has not finished in STEP_TIMEOUT_S is not going to finish
    usefully. Killing it lets the remaining steps run and lets the summary
    NAME what was lost, which is strictly better than a run whose end nobody
    can see. The panel keeps its committed contents either way --
    compute_breadth writes nothing when it stops short.
    """
    print(f"\n{'='*72}\n{label}\n{'='*72}", flush=True)
    t0 = time.perf_counter()
    try:
        result = subprocess.run(cmd, cwd=cwd, check=False, timeout=timeout_s)
        ok = (result.returncode == 0)
    except subprocess.TimeoutExpired:
        print(f"  TIMEOUT after {timeout_s:.0f}s — step killed, run continues",
              flush=True)
        ok = False
    except Exception as e:
        print(f"  EXCEPTION: {e}", flush=True)
        ok = False
    elapsed = time.perf_counter() - t0
    status = "OK" if ok else "FAILED"
    print(f"  [{status}] {elapsed:6.1f}s", flush=True)
    return ok, elapsed


def pytest_timing_note(elapsed: float, ok: bool,
                       timeout_s: float = PYTEST_TIMEOUT_S,
                       warn_fraction: float = PYTEST_WARN_FRACTION) -> str | None:
    """The summary line for a suite close to, or past, its ceiling; None when
    there is headroom."""
    share = elapsed / timeout_s
    if not ok and elapsed >= timeout_s:
        return (f"pytest hit its {timeout_s:.0f}s ceiling ({elapsed:.0f}s). Check the "
                "task priority and machine load before raising PYTEST_TIMEOUT_S.")
    if share >= warn_fraction:
        return (f"WARNING: pytest took {elapsed:.0f}s, {share:.0%} of its "
                f"{timeout_s:.0f}s ceiling. Check the task priority and machine load, "
                "or trim the suite, before it fails a run.")
    return None


def record_pytest_duration(elapsed: float, ok: bool, path: Path = PYTEST_DURATIONS_LOG,
                           timeout_s: float = PYTEST_TIMEOUT_S) -> None:
    """Append one row per suite run. Observability only: a failure to write
    is reported and never changes the run's outcome."""
    import json
    from datetime import datetime, timezone
    row = {"schema": 1,
           "recorded_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "seconds": round(elapsed, 1), "ok": bool(ok), "timeout_s": timeout_s}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError as exc:
        print(f"  (pytest duration not recorded: {exc})", flush=True)


def _check_refusals_on_disk(panels: list[str]) -> list[str]:
    """Run check_refresh_guard's G8 over the rosters currently on disk.

    Returns the step labels to record as failures, printing each verdict. The
    verdict logic itself is imported rather than restated: one definition of
    "this roster was refused", checked in both places, is the only way the
    pre-calculation gate and the pre-commit gate cannot drift apart.

    A panel whose payload is unreadable is NOT silently treated as clean —
    that is the state this gate exists to distrust — so it is reported and
    left to the step-7 G0 check to name precisely.
    """
    import json

    from check_refresh_guard import (
        FAIL,
        RefusalStateError,
        check_roster_refusals,
        read_roster_refusals,
    )

    refusals: dict[str, list[dict]] = {}
    errors: dict[str, str] = {}
    unreadable: list[str] = []
    for etf in panels:
        path = REPO_ROOT / "data" / f"constituents_{etf.lower()}.json"
        try:
            blob = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            unreadable.append(f"{etf} ({exc.__class__.__name__})")
            continue
        try:
            refusals[etf] = read_roster_refusals(blob)
        except RefusalStateError as exc:
            # Present but unreadable refusal state fails, exactly as an
            # unresolved refusal does. Reading it as clean is the defect.
            errors[etf] = str(exc)

    out: list[str] = []
    print(f"\n{'='*72}\nroster refusal gate ({', '.join(panels)})\n{'='*72}",
          flush=True)
    for r in check_roster_refusals(refusals, errors):
        print(f"  {r['status']:<4} {r['check']}: {r['evidence']}", flush=True)
        if r["status"] == FAIL:
            out.append(r["check"])
    if unreadable:
        print(f"  FAIL roster payload unreadable: {', '.join(unreadable)}",
              flush=True)
        out.append("roster payload unreadable")
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--component", choices=("all", "core", "europe"), default="all",
                   help="Independent capture scope; default retains the full legacy refresh.")
    p.add_argument("--capture-only", action="store_true",
                   help="Europe data collection only: no engines, release, page or email.")
    p.add_argument("--post-fill", action="store_true",
                   help="Verify and reuse the committed weekly rosters and rebalance targets. "
                        "Refresh price panels and run all publication checks.")
    p.add_argument("--skip-soxx-fetch", action="store_true",
                    help="Skip fetch_constituents.py --etf SOXX. Largely "
                         "obsolete since Phase 27 (2026-08-07): SOXX is "
                         "served by the product-data API via "
                         "targetSite=ishares-us, so it no longer depends on "
                         "the Akamai-blocked iShares US route and fetches "
                         "as fast as any other ETF.")
    p.add_argument("--deployed-only", action="store_true",
                   help="Limit the refresh to the 24 deployed panels. Use --post-fill "
                        "to reuse the verified weekly selection and update traded prices.")
    p.add_argument("--no-tests", action="store_true",
                    help="Skip the final pytest run.")
    p.add_argument("--price-source", choices=("yfinance", "norgate", "auto"),
                   default=None,
                   help="Price source for sleeves B and C and the A/D "
                        "proxies (sets BTE_PRICE_SOURCE for every step). "
                        "'norgate' FAILS the engines when the feed is "
                        "unreachable rather than falling back; 'auto' falls "
                        "back and records it. Default: whatever "
                        "BTE_PRICE_SOURCE already says, else yfinance. "
                        "Adopted for the scheduled runs on 2026-09-03 "
                        "(WS19c).")
    p.add_argument("--throttle", type=float, default=THROTTLE_DEFAULT_S,
                    metavar="SECONDS",
                    help=f"Pause between ETFs in step 1 so the price "
                         f"vendor's rate limiter can refill (default "
                         f"{THROTTLE_DEFAULT_S:g}s). Skipped after a step "
                         f"that finished in under "
                         f"{THROTTLE_SKIP_UNDER_S:g}s, which means it was "
                         f"served from cache. Pass 0 to disable — only "
                         f"sensible on a fully warm cache.")
    args = p.parse_args()
    # Python's date months are 1-indexed. Freeze the roster target before
    # the multi-hour run: local midnight must not make late panels and the
    # final guard judge a newer Friday than the panels captured at its start.
    target_friday = latest_completed_friday(date.today())
    print(f"settled roster target for this run: {target_friday}", flush=True)
    if args.post_fill and (not args.deployed_only or args.component != "all"
                           or args.skip_soxx_fetch or args.no_tests or args.capture_only):
        p.error("--post-fill requires --deployed-only, all sleeves and full checks")
    if args.capture_only and args.component != "europe":
        p.error("--capture-only requires --component europe")
    if args.component != "all" and args.no_tests:
        p.error("component publication requires the regression tests; --no-tests is not permitted")
    if args.component != "all" and not args.capture_only:
        from component_basis import prepare
        from datetime import datetime, timezone
        from nyse_sessions import week_final_anchor
        os.environ["BTE_COMPONENT_REFRESH"] = args.component
        prepare(Path(__file__).resolve().parent.parent / "data",
                week_final_anchor(datetime.now(timezone.utc)).isoformat())
    else:
        os.environ.pop("BTE_COMPONENT_REFRESH", None)

    # One source for the whole run, stated once at the top of the log. The
    # engines read the variable directly; compute_breadth takes it as a flag
    # (translated below). Setting it here means every child step inherits the
    # same answer, which is the point — a book split between two sources by
    # accident is worse than either source used consistently.
    if args.price_source:
        os.environ["BTE_PRICE_SOURCE"] = args.price_source
    print(f"price source: {os.environ.get('BTE_PRICE_SOURCE', 'yfinance')} "
          f"(BTE_PRICE_SOURCE{' from --price-source' if args.price_source else ''})",
          flush=True)

    failures: list[str] = []
    timings: list[tuple[str, float]] = []

    # ----- Step 1: per-ETF constituents + breadth -----
    #
    # Preserve the weekly selection inputs. Refresh the risk overlay's
    # daily breadth, traded ETF prices and all valuation checks.
    weekly = None
    if args.post_fill:
        import postfill_inputs
        revision, weekly = postfill_inputs.prepare(REPO_ROOT, ETFS_ALL, target_friday)
    py = sys.executable
    # Recovery needs deployed D only; research candidates cannot change its book.
    _panels = ETFS_ALL if args.deployed_only or args.capture_only else ETFS_REFRESH
    from component_scope import select_panels
    _panels = select_panels(_panels, args.component)
    # The panels the refusal gate covers: the deployed set under the active
    # component, the same scope check_refresh_guard reads.
    _gate_panels = set(select_panels(ETFS_ALL, args.component))
    for i, etf in enumerate(_panels, start=1):
        # Pace the loop so the price vendor's rate limiter can refill.
        # Skipped before the first ETF, and skipped when the previous
        # compute_breadth was fast: a sub-THROTTLE_SKIP_UNDER_S step served
        # itself from the parquet cache and made no meaningful number of
        # requests, so there is nothing to pace.
        if args.throttle and i > 1 and timings and timings[-1][1] >= THROTTLE_SKIP_UNDER_S:
            print(f"\n  throttle {args.throttle}s before {etf} "
                  f"(previous step took {timings[-1][1]:.0f}s)", flush=True)
            time.sleep(args.throttle)

        if weekly is not None:
            print(f"[{i}/{len(_panels)}] {etf}: verified weekly constituents", flush=True)
        elif etf == "SOXX" and args.skip_soxx_fetch:
            print(f"\n[{i}/{len(_panels)}] {etf}: SKIPPED (--skip-soxx-fetch)",
                  flush=True)
        else:
            ok, dt = run_step(
                f"[{i}/{len(_panels)}] {etf} fetch_constituents",
                [py, "scripts/fetch_constituents.py", "--etf", etf,
                 "--end-friday", target_friday.isoformat()],
            )
            timings.append((f"fetch_constituents {etf}", dt))
            if not ok:
                failures.append(f"fetch_constituents {etf}")
                # Preserve the dependency: an old roster left on disk is not
                # a successful input to this run's breadth calculation.
                continue

        # THE REFUSAL GATE RUNS HERE, BEFORE THIS PANEL'S compute_breadth.
        #
        # It was a single post-loop pass, which was too late by a whole step:
        # with --skip-soxx-fetch and a refused SOXX roster already on disk,
        # no fetch ran, nothing failed, and compute_breadth computed breadth
        # on the refused roster before the gate ever looked. Per-panel and
        # ahead of the calculation is the only placement that actually
        # prevents the calculation.
        #
        # Scope is the deployed set under the active component, matching
        # check_refresh_guard's. A candidate panel is covered by the fetcher's
        # own exit code above; widening the gate to candidates is a policy
        # change and needs a demonstrated defect, not a tidy-up.
        if etf in _gate_panels and _check_refusals_on_disk([etf]):
            failures.append(f"roster refusal {etf}")
            continue

        if weekly is not None and etf not in postfill_inputs.DAILY_BREADTH:
            continue

        # BTE_PRICE_SOURCE=norgate is honoured by the sleeve engines directly
        # (they read the env var), but compute_breadth takes it as a flag, so
        # the orchestrator translates. Without this the panels would stay on
        # yfinance while B, C and the A/D proxies moved to Norgate — a book
        # split down the middle by accident rather than by decision, which is
        # worse than either source used consistently.
        _bcmd = [py, "scripts/compute_breadth.py", "--etf", etf]
        if os.environ.get("BTE_PRICE_SOURCE", "").strip().lower() in ("norgate", "auto"):
            # The panels are a mixed universe (no European or Chinese product
            # at Norgate), so their flag is always 'auto': Norgate where it
            # resolves, the incumbent elsewhere, per column.
            _bcmd += ["--price-source", "auto"]
        ok, dt = run_step(
            f"[{i}/{len(_panels)}] {etf} compute_breadth",
            _bcmd,
        )
        timings.append((f"compute_breadth {etf}", dt))
        if not ok:
            failures.append(f"compute_breadth {etf}")

    if args.capture_only:
        # Collect traded-fund prices even if a constituent source failed.
        # No ranking, held-basis preparation or publication is permitted here.
        ok, _ = run_step("Europe traded-price caches (collection only)",
                         [py, "scripts/export_holdings_prices.py",
                          "--refresh-caches-only", "--component", "europe"])
        print("Europe collection finished; publication was not attempted.", flush=True)
        return 0 if ok and not failures else 1

    # ----- Step 1b: roster refusals across the whole deployed set -----
    #
    # The per-panel gate above already stopped any refused panel before its
    # own compute_breadth. This sweep is the cross-panel backstop: it covers
    # deployed panels that step 1 did not walk at all under --deployed-only or
    # a component scope, so a refusal recorded by an earlier run cannot reach
    # the engines just because this run had no reason to visit its panel.
    #
    # It reads STATE, not exit codes, which is the point. A refused roster can
    # be sitting on disk with nothing having failed in this run: --skip-soxx-
    # fetch skips the fetch entirely, a re-run can be served from cache, and a
    # manual fetch_constituents invocation leaves its exit code in a terminal
    # nobody kept. The fetcher's exit code is the primary control; this is
    # what survives its absence.
    #
    # Scope is ETFS_ALL under the active component, identical to
    # check_refresh_guard's — the 14 screening candidates sit outside it for
    # the reason given in that module's scope note, and a refusal on one of
    # them is caught by the fetcher's own exit code in step 1 above.
    _refusal_failures = _check_refusals_on_disk(
        select_panels(ETFS_ALL, args.component))
    failures.extend(_refusal_failures)

    if failures:
        print("Capture failed; downstream calculations were not started: " + ", ".join(failures), flush=True)
        return 1

    # ----- Step 2: aggregated breadth sweep -----
    # Run the aggregate diagnostics on the validated constituent sessions.
    sweep = [py, "scripts/run_ma200_sweep.py"]
    if weekly is not None:
        sweep.append("--post-fill")
    ok, dt = run_step("run_ma200_sweep (aggregates per-ETF breadth)", sweep)
    timings.append(("run_ma200_sweep", dt))
    if not ok:
        failures.append("run_ma200_sweep")

    # ----- Step 2b: engine-facing price caches (MUST precede step 3) -----
    # Added 2026-08-15. Strategy A ran at 16:17 against a broken SOXX series
    # that export_holdings_prices repaired at 16:36 — three steps too late.
    # The sleeve published Sharpe 0.76 / CAGR 11.2% / +130% against committed
    # 0.93 / 16.9% / +238% and dragged the blend from 1.24 / +15.0% to
    # 1.20 / +13.0%; multi_strategy, portfolio_construction, phase7, phase8,
    # docs/index.html and the factsheet PDF all inherited it silently.
    #
    # This is the half of export_holdings_prices with no dependency on engine
    # output: it takes its symbols from etf_registry and its fetch window from
    # the constituent caches step 1 just wrote. The PANEL half stays at step 6
    # because collect_book_symbols reads the sleeve JSONs the engines write —
    # that is the circular dependency, and splitting the script is what
    # resolves it.
    ok, dt = run_step("engine price caches (repair before the engines read them)",
                       [py, "scripts/export_holdings_prices.py",
                        "--refresh-caches-only"])
    timings.append(("export_holdings_prices --refresh-caches-only", dt))
    if not ok:
        failures.append("export_holdings_prices --refresh-caches-only")

    if failures:
        print("Input preparation failed; strategy engines were not started: " + ", ".join(failures), flush=True)
        return 1

    # ----- Step 3: strategy engines -----
    strategy_steps = [
        ("Strategy A (topk_robustness)", "scripts/run_topk_robustness.py"),
        ("Strategy B (asset_class_rotation)", "scripts/run_asset_class_rotation.py"),
        ("Strategy C (thematic_rotation)", "scripts/run_thematic_rotation.py"),
        ("Strategy D (europe_rotation)", "scripts/run_europe_rotation.py"),
    ]
    for label, script in strategy_steps:
        from component_scope import engine_in_scope
        if not engine_in_scope(script, args.component):
            continue
        cmd = [py, script]
        if weekly is not None:
            cmd.extend(["--weekly-release", weekly["identity"]])
        ok, dt = run_step(label, cmd)
        timings.append((label, dt))
        if not ok:
            failures.append(label)

    if weekly is not None:
        if failures:
            return 1
        postfill_inputs.verify_fills(REPO_ROOT, weekly)

    # Refresh overlay inputs before both the historical overlay and live book.
    # A Europe retry retains the already-verified core overlay decision.
    if args.component == "core":
        ok, dt = run_step("current overlay decision", [py, "scripts/overlay_decision.py"])
        timings.append(("current overlay decision", dt))
        if not ok:
            return 1

    # ----- Step 4: blend + overlay -----
    blend_steps = [
        ("multi_strategy blend", "scripts/run_multi_strategy.py"),
        ("risk overlay (regime gate + EM tilt)", "scripts/run_risk_overlay.py"),
    ]
    for label, script in blend_steps:
        ok, dt = run_step(label, [py, script])
        timings.append((label, dt))
        if not ok:
            failures.append(label)

    # ----- Step 5: aggregated diagnostics (the silent-staleness offenders) -----
    diag_steps = [
        ("phase7_bootstrap (CIs on Sharpe)", "scripts/run_phase7_bootstrap.py"),
        ("phase8_right_tail (regime metrics + correlations)",
            "scripts/run_phase8_right_tail.py"),
        ("portfolio_construction (variants table)", "scripts/run_portfolio.py"),
    ]
    for label, script in diag_steps:
        ok, dt = run_step(label, [py, script])
        timings.append((label, dt))
        if not ok:
            failures.append(label)

    # ----- Step 6: live / dashboard -----
    live_steps = [
        ("mark_to_market_live (intra-week NAV)", "scripts/mark_to_market_live.py"),
        ("export_holdings_prices (1Y price series)",
            "scripts/export_holdings_prices.py"),
        # The SPY benchmark the email and the PDF compare against, committed
        # so the CI runner that sends them has it (2026-09-06; the engine
        # cache it used to come from is gitignored and absent there).
        ("export_benchmark (SPY series for the email and factsheet)",
            "scripts/export_benchmark.py"),
        ("c_seat_watch (WS7 OOS evidence accumulator)",
            "scripts/run_c_seat_watch.py"),
        # BEFORE the page builds, because both pages render its output. It
        # reads artefacts off disk and fetches nothing, so it describes the
        # state this refresh just produced. It runs here rather than being an
        # operator step for one reason: live_targets.json is an operator step
        # and sat a week stale on disk, and a freshness widget that is itself
        # stale is worse than none at all.
        # REPORT ONLY, by design. It surfaces isolated vendor holes so the
        # operator sees them; it does NOT fill them, because writing a
        # price the book ranks on is a state-changing action and the vault
        # rule puts a human in front of those. Fill with
        # `python scripts/repair_price_gaps.py --apply` after looking.
        ("price gap probe (isolated vendor holes, report only)",
            "scripts/repair_price_gaps.py"),
        ("strategy_freshness (per-sleeve data reach)",
            "scripts/strategy_freshness.py"),
        # The NEXT fill, ranked on the last close. It was an operator-only
        # step and its JSON sat a WEEK stale on disk, which is exactly the
        # state in which a forward-looking panel misleads worst -- it would
        # show last week's intended trade as this week's. Runs before the
        # page builds so the dashboard renders what this refresh computed.
        ("live_targets (next fill, not yet executed)",
            "scripts/live_targets.py"),
        # Derived commentary for the email and the dashboard (2026-09-06):
        # each planned move with the signal it followed, the held sleeves
        # with their reason, and the week in review. Reads only what the
        # steps above wrote, fetches nothing, and omits any sentence it
        # cannot derive rather than estimate one.
        ("commentary (why these moves, the week in review)",
            "scripts/build_commentary.py"),
        ("pipeline (build docs/index.html + factsheet PDF)",
            "scripts/pipeline.py"),
        ("simple page (build build/portfolio.html, the reduced public view)",
            "scripts/build_simple_page.py"),
    ]
    for label, script in live_steps:
        cmd = [py, script]
        if script == "scripts/pipeline.py":
            cmd.append("--strict-capture")
            if weekly is not None:
                cmd.extend(["--weekly-release", weekly["identity"]])
        ok, dt = run_step(label, cmd)
        timings.append((label, dt))
        if not ok:
            failures.append(label)

        if script == "scripts/live_targets.py" and args.component != "all":
            if failures:
                print("Live inputs failed; publication preparation was not started.", flush=True)
                return 1
            ok, _ = run_step("early book and traded-price preflight (not a release)",
                             [py, "scripts/component_release.py", "preflight"])
            if not ok:
                return 1

    # ----- Step 7: verification (guard layer) -----
    # These validate the state steps 1-6 just wrote, before the operator
    # commits. Failure semantics:
    #   - capture integrity: FAIL fails the run. --strict b,c mirrors the
    #     weekly factsheet workflow — the push produced by this refresh
    #     triggers that workflow, so a B/C series missing the newest
    #     Friday bar must be caught HERE, not after the email went out
    #     (2026-07-17 fencepost incident).
    #   - pair integrity: FAIL fails the run. A priced fund that does not
    #     move with its own constituent basket invalidates every signal
    #     for that member (EXH3/EXH4 defect class). SKIP on thin data is
    #     not a failure by design.
    #   - refresh guard: FAIL fails the run. Cross-panel coherence — one
    #     shared end_friday, healthy endpoints, no critical staleness,
    #     breadth ending on each ETF's own calendar, and no state lost
    #     versus the committed baseline.
    #   - engine price panels: FAIL fails the run. Added 2026-08-15, when
    #     all four checks above passed a sleeve A backtested on a broken
    #     SOXX series. The other four ask whether the panels are fresh,
    #     coherent and correctly paired; this one asks whether the close
    #     series an engine actually priced its universe off exists across
    #     the window it backtested, and it reads the tell directly — a
    #     large days_held beside an annualised return of exactly 0.0.
    #   - coverage depth: FAIL fails the run. Added 2026-09-02, when the
    #     five checks above passed a post-fill run from the automation
    #     clone whose caches had never received the WS11 / WS16 Norgate
    #     delisted-archive backfills. All fifteen US panels were rebuilt on
    #     the survivor basis (SOXX 2018 coverage 0.9997 -> 0.8193, IUCM
    #     0.9978 -> 0.5385), sleeve A's Sharpe rose 0.9196 -> 0.9623 and
    #     the blend 1.1864 -> 1.2011, and the result was published at
    #     62292ed. The checks above watch the TAIL -- newest bars, roster
    #     coverage on the last row, cross-panel agreement -- where a
    #     delisted name is not in the roster and cannot be missed. This one
    #     compares each US panel's per-year coverage with the committed
    #     baseline of the filed basis (data/coverage_baseline.json, written
    #     by hand from 670ca1c) and confirms the named delisted probes still
    #     carry prices in this tree's caches. Re-baselining is a sign-off
    #     act and is never done here.
    #   - freshness headroom: informational tripwire, exits 0 by design
    #     (it forecasts the CI hard guard; right after a refresh it
    #     should report lag 0-1). Recorded for timing only.
    verify_steps = [
        ("VERIFY capture integrity (--strict b,c)",
            [py, "scripts/check_capture_integrity.py",
             "--targets", "all", "--strict", "b,c"]),
        ("VERIFY pair integrity (fund vs own constituents)",
            [py, "scripts/check_pair_integrity.py"]),
        ("VERIFY refresh guard (cross-panel coherence)",
            [py, "scripts/check_refresh_guard.py", "--component", args.component,
             "--end-friday", target_friday.isoformat(),
             *(["--weekly-release", weekly["identity"]] if weekly else [])]),
        ("VERIFY engine price panels (sleeve vs the prices it backtested on)",
            [py, "scripts/check_engine_price_panels.py"]),
        ("VERIFY coverage depth (US panels vs the filed basis; delisted probes)",
            [py, "scripts/check_coverage_depth.py"]),
        ("VERIFY freshness headroom (informational)",
            [py, "scripts/check_freshness_headroom.py"]),
    ]
    for label, cmd in verify_steps:
        ok, dt = run_step(label, cmd)
        timings.append((label, dt))
        if not ok:
            failures.append(label)

    pytest_note = None
    if not args.no_tests:
        ok, dt = run_step("pytest (regression suite)",
                           [py, "-m", "pytest", "tests/", "-q"],
                           timeout_s=PYTEST_TIMEOUT_S)
        timings.append(("pytest", dt))
        record_pytest_duration(dt, ok)
        pytest_note = pytest_timing_note(dt, ok)
        if not ok:
            failures.append("pytest")

    # ----- Summary -----
    total = sum(t for _, t in timings)
    print(f"\n{'='*72}\nREFRESH SUMMARY (total {total:.0f}s = {total/60:.1f}m)\n{'='*72}")
    for label, dt in timings:
        print(f"  {dt:7.1f}s  {label}")
    if pytest_note:
        print(f"\n{pytest_note}")
    if failures:
        print(f"\n{len(failures)} FAILED STEP(S):")
        for f in failures:
            print(f"  - {f}")
        return 1
    if args.component != "all":
        ok, _ = run_step("seal component publication", [py, "scripts/component_release.py", "seal",
                                                        "--component", args.component])
        if not ok:
            return 1
    if weekly is not None:
        postfill_inputs.check_unchanged(REPO_ROOT, revision, ETFS_ALL)
        confirmed = postfill_inputs.verify_fills(REPO_ROOT, weekly)
        postfill_inputs.save_fills(REPO_ROOT, confirmed)
    print("\nAll steps OK. Review `git status`, commit, push.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
