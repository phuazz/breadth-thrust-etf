"""Post-fill inputs. The weekend selects positions, the fill session prices them.

Python calendar months are 1-indexed. A roster Friday is a calendar label.
The release anchor and each venue's decision and fill are trading sessions.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import math
from pathlib import Path
import subprocess

from component_contract import rounding_normalised
import component_release as release
from nyse_sessions import week_final_anchor


def check_roster(panel, ticker, friday):
    key = friday.isoformat()
    if panel["etf"] != ticker or panel["end_friday"] != key:
        raise ValueError(f"{ticker}: incorrect weekly roster or date, expected {key}")
    if (panel["endpoint_health"]["status"] != "ok" or panel.get("endpoint_unavailable")
            or panel["staleness"]["status"] not in ("fresh", "warning")
            or panel.get("staged_roster_changes_applied") or panel["roster_refusals"] != []):
        raise ValueError(f"{ticker}: unusable weekly capture")
    snapshot = panel["snapshots"][key]
    if (date.fromisoformat(snapshot["actual_date"]) > friday or not snapshot["tickers"]
            or len(snapshot["tickers"]) != snapshot["n_tickers"]):
        raise ValueError(f"{ticker}: invalid Friday snapshot")


# The deployed risk overlay consumes this breadth series at each close.
# The other constituent histories are weekly inputs to the selection.
DAILY_BREADTH = frozenset({"CSP1"})


def check_unchanged(root, revision, tickers):
    # The release manifest covers the traded universes. Also bind the other
    # deployed panels to the same Git tree, including their full histories.
    paths = [release.MANIFEST, *(f"data/constituents_{t.lower()}.json" for t in tickers)]
    paths.extend(f"data/breadth_{t.lower()}.json" for t in tickers if t not in DAILY_BREADTH)
    changes = subprocess.check_output(["git", "diff", "--name-only", revision, "--", *paths],
                                      cwd=root, text=True, timeout=60)
    if changes.strip():
        raise ValueError(f"Weekly inputs differ from the verified release: {changes.strip()}")


def prepare(root: Path, tickers, friday: date, now=None):
    now = now or datetime.now(timezone.utc)
    revision = subprocess.check_output(
        ["git", "log", "-1", "--format=%H", "--", release.MANIFEST],
        cwd=root, text=True, timeout=30).strip()
    if not revision:
        raise ValueError("No committed weekly release")
    check_unchanged(root, revision, tickers)
    sealed = datetime.fromisoformat(release.read(root / release.MANIFEST)["sealed_at"])
    if sealed.tzinfo is None or sealed > now:
        raise ValueError("Invalid weekly release time")
    # Recheck every original source and guard at the time of the decision.
    # The ordinary verifier at today's clock would demand NEXT week's orders.
    payload = release.verify(root, now=sealed, committed=True)
    anchor = week_final_anchor(now)
    if (payload["anchor"] != anchor.isoformat()
            or anchor.isocalendar()[:2] != friday.isocalendar()[:2]
            or friday.weekday() != 4):
        raise ValueError("Weekly release does not cover the requested Friday")
    if not payload["book"]["targets_final"] or payload["guards"] != ["core", "europe"]:
        raise ValueError("Incomplete weekly release or HOLD requires review before applying a fill")
    for ticker in tickers:
        check_roster(release.read(root / f"data/constituents_{ticker.lower()}.json"),
                     ticker, friday)
    print(f"Verified {len(tickers)} weekly rosters for {friday} at {revision}. "
          f"Using sealed targets {payload['identity']}.", flush=True)
    return revision, payload


def instruction(sleeve, argv):
    """Only the explicitly requested deployed engine reads the weekly book."""
    if not argv:
        return None
    if len(argv) != 2 or argv[0] != "--weekly-release":
        raise ValueError("Expected --weekly-release ID")
    payload = release.read(release.ROOT / release.MANIFEST)
    identity = payload.pop("identity")
    if identity != argv[1] or release.digest(payload) != identity:
        raise ValueError("Weekly release changed during the run")
    row, = [s for s in payload["book"]["sleeves"] if s["sleeve"] == sleeve]
    if not payload["book"]["targets_final"] or row["status"] != "READY":
        raise ValueError("Cannot rank a held or provisional sleeve")
    return dict(row, release_id=identity)


ARCHIVE = "data/weekly_fills.json"


def read_fills(root):
    path = root / ARCHIVE
    if not path.exists():
        return {}
    data = release.read(path)
    rows = data["fills"]
    if not rows or data["schema"] != 1 or release.digest(rows) != data["digest"]:
        raise ValueError("Damaged weekly fill history")
    for key, row in rows.items():
        if key != fill_key(row) or not row["release_id"] or row["sleeve"] not in ("A", "B", "C", "D"):
            raise ValueError("Invalid weekly fill identity")
    return rows


def fill_key(row):
    return f"{row['fill_date']}/{row['sleeve']}"


def add_fill(rows, order):
    # Keep only the model instruction. No quotes, broker data or future targets.
    row = {k: order[k] for k in ("sleeve", "decision_session", "fill_date", "weights", "release_id")}
    if rows.setdefault(fill_key(row), row) != row:
        raise ValueError(f"Conflicting model fill for {fill_key(row)}")


def save_fills(root, confirmed):
    """Only called after all checks succeed. A retry cannot replace a booked fill."""
    if not confirmed:
        return
    rows = read_fills(root)
    for order in confirmed:
        add_fill(rows, order)
    release.write(root / ARCHIVE, dict(schema=1, fills=rows, digest=release.digest(rows)))


def deployed_orders(sleeve, argv, root=release.ROOT):
    rows = read_fills(root)
    current = instruction(sleeve, argv)
    if current:
        add_fill(rows, current)
    return [rows[k] for k in sorted(rows) if rows[k]["sleeve"] == sleeve]


def published_weights(normal, orders, closes):
    """Substitute only the verified weekly decision, ahead of turnover and costs."""
    if not orders:
        return normal
    import pandas as pd

    decisions = {}
    for order in orders:
        if pd.Timestamp(order["fill_date"]) > closes.index[-1]:
            continue  # A venue may still be waiting for its holiday-rolled session.
        decision, weights = _priced_order(order, closes)
        if decision in decisions:
            raise ValueError("Duplicate weekly decision")
        decisions[decision] = pd.Series(weights, dtype=float)

    def choose(row):
        if row.name in decisions:
            return decisions[row.name]
        return normal(row)

    return choose if decisions else normal


def _priced_order(order, closes):
    import pandas as pd

    fill = pd.Timestamp(order["fill_date"])
    decision = pd.Timestamp(order["decision_session"])
    if fill not in closes.index or closes.index.get_loc(fill) == 0 or (
            closes.index[closes.index.get_loc(fill) - 1] != decision):
        raise ValueError(f"Missing or mismatched decision and fill for {order['sleeve']}")
    weights = rounding_normalised(order["weights"])
    if (not math.isclose(math.fsum(weights.values()), 1, abs_tol=1e-10)
            or not set(weights).issubset(closes.columns)):
        raise ValueError("Published sleeve does not reconcile to the price universe")
    for ticker, weight in weights.items():
        if not math.isfinite(weight) or weight < 0:
            raise ValueError("Invalid published weight")
        for day in (decision, fill):
            price = closes.at[day, ticker]
            if not math.isfinite(price) or price <= 0:
                raise ValueError(f"{ticker}: missing decision or fill price at {day}")

    return decision, weights


def confirm_fills(record, orders, result, closes):
    """Rebuilt history must preserve every previously verified weekly trade."""
    frame = result["weights"]
    dates = {d.date().isoformat() for d in result["rebalance_dates"]}
    for order in orders:
        fill = order["fill_date"]
        if fill > frame.index[-1].date().isoformat():
            continue
        if fill not in dates or not record or record["date"] < fill:
            raise ValueError("Engine omitted a verified rebalance")
        # An exit requires a real mark too, even when its target is zero.
        decision = order["decision_session"]
        previous = frame.loc[decision]
        for ticker in previous[previous > 0].index:
            for day in (decision, fill):
                price = closes.loc[day, ticker]
                if not math.isfinite(price) or price <= 0:
                    raise ValueError(f"{ticker}: missing held price at {day}")
        confirm_fill(record, order, frame)


def confirm_fill(record, order, frame):
    """Check each fill at full precision and retain the latest for daily pricing."""
    expected = rounding_normalised(order["weights"])
    held = frame.loc[order["fill_date"]]
    if any(not math.isclose(value, expected.get(k, 0.), abs_tol=1e-12, rel_tol=0)
           for k, value in held.items()) or not set(expected).issubset(held.index):
        raise ValueError("Full precision fill differs from the weekly decision")
    if record["date"] != order["fill_date"]:
        return
    if record["decision_date"] != order["decision_session"]:
        raise ValueError("Engine did not apply the scheduled weekly decision")
    record["weekly_fill"] = dict(release_id=order["release_id"], date=record["date"],
                                 decision_date=record["decision_date"], weights=expected)


def confirmed_weights(record):
    """Daily pricing uses only a confirmed fill, never the pending targets file."""
    fill = record["weekly_fill"]
    weights = fill["weights"]
    actual = {h["etf"]: h["weight"] for h in record["holdings"]}
    if (not fill["release_id"] or (record["date"], record["decision_date"]) != (
            fill["date"], fill["decision_date"])
            or len(actual) != len(record["holdings"])
            or any(not math.isfinite(v) or v < 0 for v in weights.values())
            or not math.isclose(math.fsum(weights.values()), 1, abs_tol=1e-10)
            or actual != {k: round(v, 4) for k, v in weights.items() if v > 1e-6}):
        raise ValueError("Daily positions do not match the confirmed weekly fill")
    return weights


def check_mark_basis(sleeves, anchor, archive):
    """Refuse a future, missing or conflicting receipt before pricing a blend."""
    releases = {}
    for key, sleeve in sleeves.items():
        rows = [r for r in archive.values() if r["sleeve"] == key.upper()]
        record = (sleeve.get("headline") or {}).get("latest_rebalance") or {}
        if not rows and "weekly_fill" not in record:
            continue  # Before the first confirmed release for this venue.
        if "weekly_fill" not in record or record["date"] > anchor:
            raise ValueError(f"{key}: missing fill or fill later than the valuation anchor")
        weights = confirmed_weights(record)
        identity = record["weekly_fill"]["release_id"]
        if releases.setdefault(record["date"], identity) != identity:
            raise ValueError("Mixed weekly releases for one fill date")
        if rows:
            latest = max(rows, key=lambda r: r["fill_date"])
            # During post-fill the newly verified engine output precedes the
            # archive update. Older or altered records must never pass.
            if record["date"] < latest["fill_date"] or (
                    record["date"] == latest["fill_date"] and (
                        identity != latest["release_id"]
                        or record["decision_date"] != latest["decision_session"]
                        or weights != rounding_normalised(latest["weights"]))):
                raise ValueError(f"{key}: daily positions disagree with the booked fill")


def verify_fills(root, payload, now=None):
    """Reconcile the actual engine records, including no-change rebalances."""
    from session_bounds import last_completed_session_on
    from venue_calendars import get_calendar

    now = now or datetime.now(timezone.utc)
    outputs = dict(A="topk_robustness", B="asset_class_rotation",
                   C="thematic_rotation", D="europe_rotation")
    confirmed = []
    for order in payload["book"]["sleeves"]:
        key = order["sleeve"]
        last = last_completed_session_on(get_calendar(order["venue"]), now)
        if last is None:
            raise ValueError(f"{key}: cannot establish the completed venue session")
        if last.date() < date.fromisoformat(order["fill_date"]):
            continue
        record = release.read(root / f"data/{outputs[key]}.json")["headline"]["latest_rebalance"]
        if (not record or record["date"] != order["fill_date"]
                or record["decision_date"] != order["decision_session"]
                or record.get("weekly_fill", {}).get("release_id") != payload["identity"]
                or confirmed_weights(record) != rounding_normalised(order["weights"])):
            raise ValueError(f"{key}: rebalance differs from the sealed weekly instruction")
        confirmed.append(dict(order, release_id=payload["identity"]))
    return confirmed
