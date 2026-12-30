"""Contracts between the weekly decision, the price refresh and the fill."""
from datetime import date, datetime
import json
from pathlib import Path
import sys

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import postfill_inputs as pf
import refresh_all as ra
from run_portfolio import run_portfolio
from run_asset_class_rotation import run_rotation as asset
from run_thematic_rotation import run_rotation as thematic


def order():
    return dict(venue="NYSE", sleeve="A", decision_session="2026-12-18",
                fill_date="2026-12-21", weights={"X": .25, "Y": .75}, status="READY")


def prices():
    return pd.DataFrame({"X": [100., 100., 100., 110., 110.],
                         "Y": [100., 100., 100., 80., 88.]},
                        index=pd.to_datetime(["2026-12-11", "2026-12-14", "2026-12-18",
                                              "2026-12-21", "2026-12-22"]))


@pytest.mark.parametrize("engine,venue", [(run_portfolio, "NYSE"), (run_portfolio, "XETR"),
                                           (asset, "NYSE"), (thematic, "NYSE")])
def test_fill_earns_old_weights_charges_cost_then_carries_published_weights(engine, venue):
    closes = prices()
    # Simulate a revised ranking that would buy only X on the decision date.
    normal = lambda row: pd.Series({"X": 1.})
    fn = pf.published_weights(normal, [dict(order(), venue=venue)], closes)
    kwargs = {"calendar": venue} if engine is run_portfolio else {}
    result = engine(closes, closes, fn, closes.index[0], cost=.001, **kwargs)
    assert result["weights"].iloc[-3:].values.tolist() == [[1., 0.], [.25, .75], [.25, .75]]
    r = result["equity"].pct_change()
    assert r.iloc[-2] == pytest.approx(.10 - .001 * 1.5)
    assert r.iloc[-1] == pytest.approx(.075)
    assert pf.published_weights(normal, None, closes) is normal


@pytest.mark.parametrize("bad", ["price", "gap", "decision", "unknown", "short", "negative"])
def test_missing_or_bad_fill_fails(bad):
    row, closes = order(), prices()
    if bad == "price":
        closes.loc["2026-12-21", "Y"] = float("nan")
    if bad == "gap":
        closes = closes.drop(pd.Timestamp("2026-12-21"))
    if bad == "decision":
        row["decision_session"] = "2026-12-14"
    if bad == "unknown":
        row["weights"] = {"Z": 1.}
    if bad == "short":
        row["weights"] = {"X": .5}
    if bad == "negative":
        row["weights"] = {"X": 1.1, "Y": -.1}
    with pytest.raises(ValueError):
        pf.published_weights(None, [row], closes)


def roster():
    return dict(etf="X", end_friday="2026-12-18", endpoint_health={"status": "ok"},
                staleness={"status": "fresh"}, roster_refusals=[], snapshots={
                    "2026-12-18": dict(actual_date="2026-12-17", tickers=["x"], n_tickers=1)})


@pytest.mark.parametrize("change", [dict(etf="Y"), dict(end_friday="2026-12-11"),
    dict(roster_refusals=[{}]), dict(endpoint_health={"status": "down"}),
    dict(staleness={"status": "critical"}), dict(staged_roster_changes_applied=True),
    dict(snapshots={}), dict(endpoint_unavailable=["x"])])
def test_reject_wrong_unavailable_or_refused_roster(change):
    friday = date.fromisoformat("2026-12-18")
    pf.check_roster(roster(), "X", friday)
    with pytest.raises((KeyError, ValueError)):
        pf.check_roster({**roster(), **change}, "X", friday)


# Python months are 1-indexed. Test month and year roll, Friday closure and Monday holiday.
@pytest.mark.parametrize("friday,anchor,run", [
    ("2026-01-30", "2026-01-30", "2026-02-03"),
    ("2026-12-25", "2026-12-24", "2026-12-29"),
    ("2027-01-01", "2026-12-31", "2027-01-05"),
    ("2026-09-04", "2026-09-04", "2026-09-09")])
def test_release_checked_at_seal_and_linked_to_current_week(monkeypatch, tmp_path, friday, anchor, run):
    sealed = datetime.fromisoformat(friday+"T23:00:00+00:00")
    now = datetime.fromisoformat(run+"T03:00:00+00:00")
    payload = dict(anchor=anchor, guards=["core", "europe"], book={"targets_final": True},
                   sealed_at=sealed.isoformat(), identity="id")
    monkeypatch.setattr(pf.subprocess, "check_output", lambda *a, **kw: "abc")
    monkeypatch.setattr(pf, "check_unchanged", lambda *a: None)
    monkeypatch.setattr(pf.release, "read", lambda path: payload)

    def verify(root, now, committed):
        assert committed and now == sealed
        return payload

    monkeypatch.setattr(pf.release, "verify", verify)
    def prepare():
        return pf.prepare(tmp_path, [], date.fromisoformat(friday), now)
    assert prepare() == ("abc", payload)
    payload["book"]["targets_final"] = False
    with pytest.raises(ValueError, match="HOLD"):
        prepare()
    payload["anchor"] = "2020-01-03"
    with pytest.raises(ValueError, match="Friday"):
        prepare()


def test_reject_changed_instruction(monkeypatch):
    p = {"book": {"targets_final": True, "sleeves": [order()]}}
    digest = pf.release.digest(p)
    monkeypatch.setattr(pf.release, "read", lambda path: dict(p, identity=digest))
    assert pf.instruction("A", ["--weekly-release", digest]) == dict(order(), release_id=digest)
    p["book"]["sleeves"][0]["weights"] = {"X": 1.}
    with pytest.raises(ValueError, match="changed"):
        pf.instruction("A", ["--weekly-release", digest])


def test_verify_no_trade_and_wrong_weight(tmp_path):
    p = {"identity": "id", "book": {"sleeves": [order()]}}
    now = datetime.fromisoformat("2026-12-22T03:00:00+00:00")
    record = dict(date="2026-12-21", decision_date="2026-12-18",
                  holdings=[dict(etf="X", weight=.25), dict(etf="Y", weight=.75)])
    frame = pd.DataFrame([[.25, .75]], columns=["X", "Y"], index=pd.to_datetime(["2026-12-21"]))
    pf.confirm_fill(record, dict(order(), release_id="id"), frame)
    path = tmp_path / "data/topk_robustness.json"
    path.parent.mkdir()
    def verify():
        path.write_text(json.dumps(dict(headline=dict(latest_rebalance=record, trade_history=[]))))
        pf.verify_fills(tmp_path, p, now)
    verify()
    record["holdings"][0]["weight"] = .24
    with pytest.raises(ValueError, match="confirmed"):
        verify()


def test_postfill_updates_daily_risk_and_prices_without_reselecting(monkeypatch):
    commands = []
    monkeypatch.setattr(sys, "argv", ["refresh_all.py", "--post-fill", "--deployed-only",
                                     "--throttle", "0"])
    monkeypatch.setattr(pf, "prepare", lambda *a: ("revision", {"identity": "id"}))
    monkeypatch.setattr(pf, "verify_fills", lambda *a: None)
    monkeypatch.setattr(pf, "check_unchanged", lambda *a: None)
    monkeypatch.setattr(ra, "record_pytest_duration", lambda *a: None)
    monkeypatch.setattr(ra, "_check_refusals_on_disk", lambda *a: [])
    def record(label, cmd, **kwargs):
        commands.append(cmd)
        return True, 0.
    monkeypatch.setattr(ra, "run_step", record)
    assert ra.main() == 0
    assert all("scripts/fetch_constituents.py" not in c for c in commands)
    assert [c[c.index("--etf")+1] for c in commands if "scripts/compute_breadth.py" in c] == ["CSP1"]
    assert sum("--weekly-release" in c for c in commands) == 6
    capture, = [c for c in commands if "scripts/pipeline.py" in c]
    assert capture[-3:] == ["--strict-capture", "--weekly-release", "id"]
    guard = next(c for c in commands if "scripts/check_refresh_guard.py" in c)
    assert guard[-2:] == ["--weekly-release", "id"]
    assert "--post-fill" in next(c for c in commands if "scripts/run_ma200_sweep.py" in c)
    for step in ("check_refresh_guard", "check_pair_integrity", "check_capture_integrity",
                 "mark_to_market_live", "run_ma200_sweep"):
        assert any(f"scripts/{step}.py" in c for c in commands)
    assert any("pytest" in c for c in commands)


@pytest.mark.parametrize("flags", [[], ["--deployed-only", "--no-tests"],
                                    ["--deployed-only", "--component", "core"]])
def test_reject_partial_or_unguarded_postfill(monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["refresh_all.py", "--post-fill", *flags])
    with pytest.raises(SystemExit):
        ra.main()


def test_daily_mark_uses_actual_precision_without_reopening_the_decision(monkeypatch):
    import mark_to_market_live as live
    decision = dict(order(), weights={"X": .123456, "Y": .876544}, release_id="id")
    record = dict(date="2026-12-21", decision_date="2026-12-18",
                  holdings=[dict(etf="X", weight=.1235), dict(etf="Y", weight=.8765)])
    frame = pd.DataFrame([decision["weights"]], index=pd.to_datetime(["2026-12-21"]))
    pf.confirm_fill(record, decision, frame)
    sleeve = {"headline": {"latest_rebalance": record,
                           "trade_history": [{"holdings": [{"etf": "Z", "weight": 1.}]}]}}
    monkeypatch.setattr(pf.release, "read", lambda path: pytest.fail("no new weekly file required"))
    assert live._sleeve_holdings_as_weights(sleeve) == decision["weights"]
    assert live._build_effective_weights({"a": sleeve}, False, "RISK_ON")["X"] == pytest.approx(.35 * .123456)
    record["weekly_fill"]["date"] = "2026-12-14"
    with pytest.raises(ValueError, match="confirmed"):
        live._sleeve_holdings_as_weights(sleeve)


def test_fill_drift_below_display_precision_is_still_refused():
    record = dict(date="2026-12-21", decision_date="2026-12-18")
    frame = pd.DataFrame([[.250001, .749999]], columns=["X", "Y"],
                         index=pd.to_datetime(["2026-12-21"]))
    with pytest.raises(ValueError, match="precision"):
        pf.confirm_fill(record, dict(order(), release_id="id"), frame)


def test_friday_only_prices_do_not_apply_a_pending_trade(tmp_path):
    normal = lambda row: pd.Series({"X": 1.})
    assert pf.published_weights(normal, [order()], prices().iloc[:-2]) is normal
    p = {"identity": "id", "book": {"sleeves": [order()]}}
    pf.verify_fills(tmp_path, p, datetime.fromisoformat("2026-12-21T20:59:00+00:00"))
    path = tmp_path / "data/topk_robustness.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"headline": {"latest_rebalance": {"date": "2026-12-14"}}}))
    with pytest.raises(ValueError, match="differs"):
        pf.verify_fills(tmp_path, p, datetime.fromisoformat("2026-12-21T21:01:00+00:00"))


def test_postfill_preflight_failure_prevents_download_or_engine(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["refresh_all.py", "--post-fill", "--deployed-only"])
    monkeypatch.setattr(ra, "run_step", lambda *a, **kw: pytest.fail("started work before verification"))
    def refuse(*args):
        raise ValueError("unverified")
    monkeypatch.setattr(pf, "prepare", refuse)
    with pytest.raises(ValueError, match="unverified"):
        ra.main()


def test_next_week_rebuild_preserves_prior_fills_and_refuses_conflicts(tmp_path):
    first = dict(order(), decision_session="2026-12-11", fill_date="2026-12-14",
                 weights={"X": 1.}, release_id="old")
    second = dict(order(), release_id="new")
    pf.save_fills(tmp_path, [first])
    pf.save_fills(tmp_path, [second])
    path = tmp_path / pf.ARCHIVE
    original = path.read_bytes()
    pf.save_fills(tmp_path, [second])
    with pytest.raises(ValueError, match="Conflicting"):
        pf.save_fills(tmp_path, [dict(second, weights={"Y": 1.})])
    assert path.read_bytes() == original
    rows = pf.deployed_orders("A", [], tmp_path)
    assert not pf.deployed_orders("B", [], tmp_path)
    closes = prices()
    revised = lambda row: pd.Series({"Y": 1.})
    result = run_portfolio(closes, closes, pf.published_weights(revised, rows, closes),
                           closes.index[0], cost=.001)
    record = dict(date=second["fill_date"], decision_date=second["decision_session"],
                  holdings=[dict(etf="X", weight=.25), dict(etf="Y", weight=.75)])
    pf.confirm_fills(record, rows, result, closes)
    assert result["weights"].loc["2026-12-14", "X"] == 1.
    assert pf.confirmed_weights(record) == second["weights"]
    result["weights"].loc["2026-12-14", "X"] = .8
    with pytest.raises(ValueError, match="precision"):
        pf.confirm_fills(record, rows, result, closes)
    data = json.loads(original)
    data["fills"][pf.fill_key(first)]["weights"] = {"Y": 1.}
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Damaged"):
        pf.read_fills(tmp_path)


def test_no_missing_exit_price():
    row = dict(order(), weights={"Y": 1.}, release_id="id")
    closes = prices()
    frame = pd.DataFrame([[1., 0.], [0., 1.]], columns=["X", "Y"], index=closes.index[2:4])
    closes.loc["2026-12-21", "X"] = float("nan")
    with pytest.raises(ValueError, match="missing held price"):
        pf.confirm_fills({"date": row["fill_date"]}, [row],
                         {"weights": frame, "rebalance_dates": frame.index[-1:]}, closes)


def test_mark_basis_checks_date_release_and_full_precision(tmp_path):
    row = dict(order(), release_id="id")
    pf.save_fills(tmp_path, [row])
    archive = pf.read_fills(tmp_path)
    record = dict(date=row["fill_date"], decision_date=row["decision_session"],
                  holdings=[dict(etf="X", weight=.25), dict(etf="Y", weight=.75)])
    frame = pd.DataFrame([row["weights"]], index=pd.to_datetime([row["fill_date"]]))
    pf.confirm_fill(record, row, frame)
    sleeves = {"a": {"headline": {"latest_rebalance": record}}}
    pf.check_mark_basis(sleeves, "2026-12-21", archive)
    with pytest.raises(ValueError, match="anchor"):
        pf.check_mark_basis(sleeves, "2026-12-18", archive)
    other = json.loads(json.dumps(sleeves["a"]))
    other["headline"]["latest_rebalance"]["weekly_fill"]["release_id"] = "other"
    with pytest.raises(ValueError, match="Mixed"):
        pf.check_mark_basis(dict(sleeves, b=other), "2026-12-21", archive)
    record["weekly_fill"]["weights"] = {"X": .250001, "Y": .749999}
    with pytest.raises(ValueError, match="disagree"):
        pf.check_mark_basis(sleeves, "2026-12-21", archive)
    del record["weekly_fill"]
    with pytest.raises(ValueError, match="missing fill"):
        pf.check_mark_basis(sleeves, "2026-12-21", archive)


# Python calendar months are 1-indexed. The provider can return a partial
# constituent row after a complete decision session, including across holidays.
@pytest.mark.parametrize("decision,later", [
    ("2026-12-18", "2026-12-21"), ("2026-01-30", "2026-02-02"),
    ("2026-12-31", "2027-01-04")])
def test_weekly_tail_is_bounded_but_daily_stays_strict(tmp_path, decision, later):
    import check_refresh_guard as guard
    roster = [str(i) for i in range(63)]
    path = tmp_path / "cache.parquet"
    day = date.fromisoformat(decision)
    full = [1.] * 63
    sparse = [1.] * 2 + [float("nan")] * 61
    def write(first, second):
        pd.DataFrame([first, second], columns=roster,
                     index=pd.to_datetime([decision, later])).to_parquet(path)
    write(full, sparse)
    daily = guard.price_cache_side(path, roster)
    assert daily["newest_row_populated"] == "2/63"
    assert guard.hollow_price_tails({"X": daily})
    weekly = guard.price_cache_side(path, roster, through=day)
    assert guard.weekly_price_check("X", weekly, day, decision) is None
    assert guard.weekly_price_check("X", weekly, day, later)["status"] == guard.FAIL
    write(sparse, full)
    assert guard.price_cache_side(path, roster)["populated_end"] == later
    missing = guard.price_cache_side(path, roster, through=day)
    assert guard.weekly_price_check("X", missing, day, decision)["status"] == guard.FAIL
    assert guard.weekly_price_check("X", {"status": "missing"}, day, decision)["status"] == guard.FAIL


def test_incorrect_release_cannot_scope_guard(monkeypatch):
    import check_refresh_guard as guard
    monkeypatch.setattr(pf, "prepare", lambda *args: ("sha", {"identity": "real"}))
    with pytest.raises(ValueError, match="release has changed"):
        guard.main(["--weekly-release", "other"])
    with pytest.raises(SystemExit):
        guard.main(["--component", "core", "--weekly-release", "real"])


def test_changed_weekly_panels_and_rosters_stop_pricing(tmp_path, monkeypatch):
    def changed(cmd, **_):
        assert "data/constituents_csp1.json" in cmd
        assert "data/breadth_csp1.json" not in cmd
        assert "data/constituents_exv1.json" in cmd
        assert "data/breadth_exv1.json" in cmd
        return "data/breadth_exv1.json"
    monkeypatch.setattr(pf.subprocess, "check_output", changed)
    with pytest.raises(ValueError, match="Weekly inputs differ"):
        pf.check_unchanged(tmp_path, "sha", ra.ETFS_ALL)
