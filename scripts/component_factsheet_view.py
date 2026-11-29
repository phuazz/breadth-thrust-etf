"""Reader-facing factsheet from a verified release, never from mutable live data.

Python datetime months are 1-indexed. No fetching, ranking or delivery here.
The email is a short dossier; the PDF is its complete reference edition.

Section 02 is organised around the portfolio, not around the fund list: what
the strategy budgets did, the largest increases and reductions, what entered
and exited, then one compact held-to-target table per strategy with that
strategy's own driver stated once. Nothing here infers a signal, a scheme or a
market explanation that the sealed book does not already record.
"""
from datetime import datetime
from html import escape
from io import BytesIO
import json
import math
import subprocess

from component_publication import email_wording

NAMES = {"A": "US sectors", "B": "Asset classes", "C": "Thematic",
         "D": "Europe sectors", "TILT": "EM tilt", "GATE": "Defensive allocation"}
DISCLAIMER = ("Personal research artefact. Not investment advice and not affiliated with any regulated fund or manager. "
              "Past simulated performance is not indicative of future returns. Model results are not broker execution records.")

# Presentation order: strategy identity, not move size. A small Europe resize
# therefore cannot be pushed off the page by a large core move.
SLEEVE_ORDER = ("A", "B", "C", "D", "TILT", "GATE")
# A delta below this is not a proposed trade; it is arithmetic noise.
CHANGE_EPSILON = 1e-8
# The established model-held-basis rounding bound (see the HOLD rounding fix).
MODEL_ROUNDING_NAV = 1e-4
# Stored signal rows carry four decimals, which bounds any reconstruction.
SIGNAL_PRECISION = 1e-4
# The house small-move threshold, matching MATERIAL_NAV in build_email_body.
MATERIAL_NAV = 0.005
# A pathological week must not turn the email into a book; the PDF holds all.
EMAIL_CHANGE_LIMIT = 20
# Units, per the house rule: relative breadth in percentage points; breadth
# levels and price distance in percentages. A breadth level cannot be
# negative and is written unsigned; a relative or distance reading can be.
SIGNAL_UNITS = {"breadth_relative": ("breadth versus the sector average", "pp", True),
                "breadth": ("constituent breadth", "%", False),
                "ma_distance": ("price distance from the 200-day average", "%", True)}
OVERLAY_SLEEVES = ("TILT", "GATE")
# The dashboard factsheet's own vocabulary, so the two surfaces read alike.
# Direction is not lost: the signed, coloured change sits in the next column.
ACTION_WORDS = {"ENTER": "Enter", "EXIT": "Exit", "ADD": "Resize", "TRIM": "Resize"}


def pct(value, signed=False, dp=2):
    if value is None:
        return "Unavailable"
    return f"{value * 100:+.{dp}f}%" if signed else f"{value * 100:.{dp}f}%"


def pp(value):
    # Do not label a non-zero, sub-display-precision change as a zero trade.
    # Below six decimals it is float noise: "-0." + "pp" printed for a
    # -1e-17 net shift (2026-10-03).
    if 0 < abs(value) < .00005:
        text = f"{value*100:+.6f}".rstrip('0')
        return "+0.00pp" if text.endswith(".") else text + "pp"
    return f"{value*100:+.2f}pp"


def long_date(iso):
    return datetime.fromisoformat(iso).strftime("%a %d %b %Y") if iso else "Unavailable"


def exact_return(dates, values, start, end):
    """Never shorten a window or forward-fill a missing endpoint."""
    if not dates or not values or len(dates) != len(values) or len(set(dates)) != len(dates):
        return None
    if not start or not end or start >= end or start not in dates or end not in dates:
        return None
    a, b = values[dates.index(start)], values[dates.index(end)]
    if a is None or b is None or not all(math.isfinite(float(v)) and float(v) > 0 for v in (a, b)):
        return None
    return float(b) / float(a) - 1


def context_from_sources(release, reader):
    """Supporting facts are read from the same hashed sources as the release."""
    from build_email_body import _sleeve_series, _get_deployed_series
    book, stats = release["book"], release["performance"]
    start, end = stats["wtd_start"], stats["as_of"]
    weights = book["overlay_decision"]["weights"]
    files = dict(A="topk_robustness.json", B="asset_class_rotation.json",
                 C="thematic_rotation.json", D="europe_rotation.json")
    rows = []
    for sleeve, filename in files.items():
        series = _sleeve_series(reader("data/" + filename))
        ret = None if series is None else exact_return(
            [str(d.date()) for d in series.index], list(series.values), start, end)
        weight = weights[sleeve.lower()]
        rows.append(dict(sleeve=sleeve, weight=weight, ret=ret,
                         contribution=None if ret is None else weight * ret))
    prices = reader("data/holdings_prices_1y.json").get("prices", {})
    for sleeve, key, weight_key in (("TILT", "EEM", "tilt_nav"), ("GATE", "SHY", "shy_overlay")):
        weight = weights.get(weight_key, 0)
        if not weight:
            continue
        entry = prices.get(key, {})
        ret = exact_return(entry.get("dates"), entry.get("prices"), start, end)
        rows.append(dict(sleeve=sleeve, weight=weight, ret=ret,
                         contribution=None if ret is None else weight * ret))
    # A strategy in the book with no attribution source (a future Strategy E
    # before its series is wired in) is listed as Unavailable, which also
    # withholds the reconciliation, rather than vanishing from the chart and
    # leaving a total that silently omits it (owner, 2026-10-03).
    known = set(files) | set(OVERLAY_SLEEVES)
    for record in book["sleeves"]:
        if record["sleeve"] not in known:
            rows.append(dict(sleeve=record["sleeve"], weight=weights.get(record["sleeve"].lower(), 0),
                             ret=None, contribution=None))
    covered = all(r["contribution"] is not None or r["weight"] == 0 for r in rows)
    total = math.fsum(r["contribution"] for r in rows if r["contribution"] is not None)
    overlay = reader("data/risk_overlay.json")
    watchlist=[]
    parameters=overlay.get('gate_parameters',{})
    if all(k in parameters for k in ('off_threshold','on_threshold')):
        watchlist.append("Breadth rule: de-risk below "
                         f"{pct(parameters['off_threshold'],dp=0)}; re-engage above {pct(parameters['on_threshold'],dp=0)}.")
    tilt=overlay.get('phase22_eem_tilt',{})
    if tilt.get('signal_as_of')==book['as_of'] and all(tilt.get(k) is not None for k in ('current_fast_ma','current_slow_ma')):
        params=tilt.get('parameters',{})
        if params.get('fast_ma') and params.get('slow_ma'):
            watchlist.append(f"EM/reference ratio averages: {params['fast_ma']}-day {tilt['current_fast_ma']:.4f}; "
                             f"{params['slow_ma']}-day {tilt['current_slow_ma']:.4f}. The tilt follows their crossover.")
    from etf_registry import get_etf
    holding_returns = []
    for line in book["lines"]:
        if line["held"] <= 0:
            continue
        try:
            proxy = get_etf(line["etf"]).get("yfinance_trading_proxy") or line["etf"]
        except KeyError:
            proxy = line["etf"]
        # Same rule as component_release.price_evidence (2026-09-19): a return
        # labelled `price_key: proxy` must be that instrument's return. The
        # fallback to the registry KEY put a spot Bitcoin series behind an
        # "IBIT" label; here it would print a holding return the position never
        # earned. No entry means no return - `exact_return` already handles
        # None, and the row prints as unavailable rather than as wrong.
        entry = prices.get(proxy) or {}
        if not entry and proxy.split(".")[0] == line["etf"]:
            entry = prices.get(line["etf"], {})      # same fund, venue-suffixed
        ret = exact_return(entry.get("dates"), entry.get("prices"), start, end)
        holding_returns.append({**line, "ret": ret, "price_key": proxy})
    # The equity path the chart draws comes from the same hashed sources as
    # the headline figures, never from a newer file, and is rebased on the
    # deployed-model history the Sharpe and drawdown already describe. If a
    # snapshot cannot supply it the chart is simply dropped: it illustrates
    # figures that the tables state independently.
    try:
        _key, equity_dates, equity_values = _get_deployed_series(
            reader("data/multi_strategy.json"), reader("data/risk_overlay.json"),
            reader("data/live_track.json"))
    except (KeyError, TypeError, ValueError, IndexError):
        equity_dates, equity_values = [], []
    return {"start": start, "end": end, "attribution": rows, "coverage_complete": covered,
            "attribution_sum": total, "residual": stats["values"]["WTD"] - total
            if covered and stats["values"].get("WTD") is not None else None,
            # current_breadth can describe the blend's common history end,
            # despite gate_feed_last_bar being newer. Do not label that scalar
            # as a verified current gate observation. The book owns gate state.
            "holding_returns": holding_returns,
            "equity_dates": list(equity_dates), "equity_values": list(equity_values),
            "watchlist":watchlist}


def verified_context(root, release, committed=False):
    from component_release import MANIFEST, digest, read
    revision = None
    if committed:
        revision = subprocess.run(["git", "log", "-1", "--format=%H", "--", MANIFEST],
                                  cwd=root, check=True, capture_output=True, text=True).stdout.strip()
        if not revision:
            raise ValueError("presentation requires a committed release")
    def reader(name):
        value = (json.loads(subprocess.run(["git", "show", f"{revision}:{name}"], cwd=root,
                 check=True, capture_output=True).stdout) if revision else read(root / name))
        if digest(value) != release["sources"].get(name):
            raise ValueError(f"presentation source differs from sealed snapshot: {name}")
        return value
    return context_from_sources(release, reader)


# ---------------------------------------------------------------- signals ---

def sleeve_record(book, sleeve):
    return next((s for s in book["sleeves"] if s["sleeve"] == sleeve), {})


def signal_terms(record):
    return SIGNAL_UNITS.get(record.get("signal_kind"), ("the recorded signal", "", True))


def signal_level(value, suffix, signed):
    if value is None:
        return "Unavailable"
    return f"{value*100:+.2f}{suffix}" if signed else f"{value*100:.2f}{suffix}"


def signal_move(etf, record):
    """Before/after level and rank, taken only from the stored signal rows."""
    signals, previous = record.get("signals") or {}, record.get("signals_prev") or {}
    if etf not in signals:
        return None
    _, suffix, signed = signal_terms(record)
    order = sorted(signals, key=lambda k: (-signals[k], k))
    move = {"now": signal_level(signals[etf], suffix, signed), "rank": order.index(etf) + 1,
            "of": len(signals), "before": None, "rank_before": None}
    if etf in previous:
        move["before"] = signal_level(previous[etf], suffix, signed)
        move["rank_before"] = sorted(previous, key=lambda k: (-previous[k], k)).index(etf) + 1
    return move


def signal_cell(etf, record):
    """Compact evidence for one line: the level it moved to and its rank.

    The unit is written once, on the figure the reader ends on.
    """
    move = signal_move(etf, record)
    if move is None:
        return "No comparable signal recorded"
    unit = signal_terms(record)[1] or ""
    before = (move["before"] or "").removesuffix(unit) if unit else move["before"]
    level = f"{before} to {move['now']}" if move["before"] else move["now"]
    rank = (f"rank {move['rank_before']} to {move['rank']} of {move['of']}"
            if move["rank_before"] and move["rank_before"] != move["rank"]
            else f"rank {move['rank']} of {move['of']}")
    return f"{level} · {rank}"


def sizing_scheme(record):
    """Name the weighting only when this book's own numbers confirm it.

    Silence is the correct answer for an unrecognised scheme: the release
    records the signals and the weights, never a declared weighting rule.
    """
    weights, signals = record.get("weights") or {}, record.get("signals") or {}
    if len(weights) < 2:
        return None
    if max(weights.values()) - min(weights.values()) <= 1e-9:
        return "equal-weighted across the qualifying members"
    if set(weights) - set(signals):
        return None
    total = math.fsum(signals[k] for k in weights)
    if total <= 0:
        return None
    # Four-decimal signal rounding bounds how exactly a share can be rebuilt.
    tolerance = SIGNAL_PRECISION * (1 + len(weights)) / total
    if all(abs(weights[k] - signals[k] / total) <= tolerance for k in weights):
        return "sized in proportion to the recorded signal levels, so a weight can fall without a rank changing"
    return None


CASH_PROXIES = ("SHY", "IEF")


def gate_of(record):
    """The sleeve-level override recorded beside the weights, if it fired."""
    gate = record.get("gate") or {}
    return gate if gate.get("fired") else None


def gate_terms(gate):
    # Fires on breadth < threshold, so clearing it takes ceil(threshold x N)
    # names; the epsilon stops 0.3 x 20 = 6.0000000001 asking for 7.
    need = math.ceil(gate["threshold"] * gate["n_universe"] - 1e-9)
    return (f"{gate['n_above']} of {gate['n_universe']} names above the "
            f"{gate['floor'] * 100:+.0f}% floor, under the {gate['threshold'] * 100:.0f}% "
            f"threshold ({need} needed)")


# Each engine's eligibility rule, for naming the cause of a cash floor.
# B ranks only names strictly above their 200-day average (valid > 0,
# run_asset_class_rotation.py); C requires +5% (SIGNAL_FLOOR,
# run_thematic_rotation.py). The release records signals and weights, not
# the rule, so the rule is stated here and pinned by a test.
ELIGIBILITY_FLOOR = {"B": 0.0, "C": 0.05}


def floor_fallers(sleeve, book):
    """Held lines that exit because their signal crossed the eligibility floor.

    These are what open a cash-floor slot: VGK went +2.59% to -0.21% on the
    2 Oct close and B's seventh slot went to SHY, yet the factsheet printed
    the exit and the SHY entry as two unrelated facts (owner, 2026-10-03).
    """
    record = sleeve_record(book, sleeve)
    floor = ELIGIBILITY_FLOOR.get(sleeve)
    now, prev = record.get("signals") or {}, record.get("signals_prev") or {}
    if floor is None:
        return []
    return [r for r in book["lines"]
            if r["sleeve"] == sleeve and action_of(r) == "EXIT" and r["etf"] in now
            and prev.get(r["etf"]) is not None and prev[r["etf"]] > floor >= now[r["etf"]]]


def floor_phrase(sleeve, plural):
    floor = ELIGIBILITY_FLOOR.get(sleeve, 0.0)
    if floor == 0:
        return "their 200-day average" if plural else "its 200-day average"
    return f"the {floor * 100:+.0f}% floor"


def cash_reason(row, book, short=False):
    """Why a strategy holds its cash proxy, from that strategy's own record.

    Two strategies can hold SHY in one book for different reasons: B's
    unfilled slots and C's sleeve-breadth gate. The sealed label said
    "sleeve cash floor" for both, and two identical SHY rows read as a
    duplicate (owner, 2026-10-03).
    """
    if row["etf"] not in CASH_PROXIES or row["sleeve"] in OVERLAY_SLEEVES:
        return None
    record = sleeve_record(book, row["sleeve"])
    gate = gate_of(record)
    if gate:
        if short:
            # The at-a-glance column is a fifth of a phone screen wide.
            need = math.ceil(gate["threshold"] * gate["n_universe"] - 1e-9)
            return (f"sleeve-breadth gate: {gate['n_above']} of {gate['n_universe']} "
                    f"above {gate['floor'] * 100:+.0f}%, {need} needed")
        return f"sleeve-breadth gate: {gate_terms(gate)}"
    k = record.get("top_k")
    filled = sum(1 for etf in (record.get("weights") or {}) if etf not in CASH_PROXIES)
    if k and filled >= k and action_of(row) == "EXIT":
        # The floor is released, not applied: every slot qualifies again. On
        # 2026-11-01 B's SHY exit read "the weight the signal floor leaves
        # unfilled" in its row and "No comparable signal recorded" in the
        # strategy sentence.
        return f"cash floor released: all {k} slots qualify"
    if not k or filled >= k:
        return "cash floor: the weight the signal floor leaves unfilled"
    fallen = floor_fallers(row["sleeve"], book)
    names = " and ".join(r["traded"] for r in fallen)
    signals, prev = record.get("signals") or {}, record.get("signals_prev") or {}
    if short:
        if fallen:
            return (f"cash floor: {names} fell below {floor_phrase(row['sleeve'], len(fallen) > 1)}; "
                    f"{filled} of {k} slots filled")
        return f"cash floor: {filled} of {k} slots qualify; {k - filled} unfilled"
    text = (f"cash floor: only {filled} of the {len(signals)} ranked ETFs are above "
            f"{floor_phrase(row['sleeve'], True)} for {k} slots")
    if fallen:
        moves = ", ".join((f"{r['traded']} " if len(fallen) > 1 else "")
                          + f"{prev[r['etf']] * 100:+.2f}% to {signals[r['etf']] * 100:+.2f}%"
                          for r in fallen)
        text += f" after {names} fell below {'them' if len(fallen) > 1 else 'it'}, {moves}"
    open_ = k - filled
    return text + f"; {row['traded']} takes the " + ("unfilled slot" if open_ == 1 else f"{open_} unfilled slots")


def row_context(row, book):
    """Strategy, and for a cash line its reason: what tells two SHY rows apart."""
    reason = cash_reason(row, book, short=True)
    if not reason and action_of(row) == "EXIT" and gate_of(sleeve_record(book, row["sleeve"])):
        reason = "exits on the sleeve-breadth gate"
    elif not reason and row in floor_fallers(row["sleeve"], book):
        reason = f"fell below {floor_phrase(row['sleeve'], False)}"
    return f"Strategy {row['sleeve']} · {NAMES[row['sleeve']]}" + (f" · {reason}" if reason else "")


def line_evidence(row, book):
    """The signal column: a cash line's reason, a gated exit's cause, else the signal."""
    record = sleeve_record(book, row["sleeve"])
    reason = cash_reason(row, book)
    if reason:
        return reason[0].upper() + reason[1:]
    cell = signal_cell(row["etf"], record)
    if gate_of(record) and action_of(row) == "EXIT":
        return f"{cell} · exits on the sleeve-breadth gate, not on rank"
    if row in floor_fallers(row["sleeve"], book):
        cash = next((r for r in book["lines"] if r["sleeve"] == row["sleeve"]
                     and r["etf"] in CASH_PROXIES and r["delta"] > 0), None)
        return (f"{cell} · fell below {floor_phrase(row['sleeve'], False)}"
                + (f"; its slot goes to {cash['traded']}" if cash else ""))
    return cell


def rationale(row, book):
    """Full-sentence driver for one line, used in the reference edition."""
    if row.get("risk_adjustment"):
        return "Portfolio-risk adjustment only; selection unchanged."
    record = sleeve_record(book, row["sleeve"])
    if record.get("status") == "HOLD":
        return "Selection held pending complete data; no new ranking."
    if row["sleeve"] in OVERLAY_SLEEVES:
        return "Allocation follows the verified portfolio overlay."
    if abs(row["delta"]) <= CHANGE_EPSILON:
        return "No change to the model-held weight."
    if cash_reason(row, book) or gate_of(record):
        return line_evidence(row, book) + "."
    move = signal_move(row["etf"], record)
    if move is None:
        return "No comparable signal recorded; proposed weight shown without an inferred driver."
    name = signal_terms(record)[0]
    return f"{name[0].upper()}{name[1:]}: {signal_cell(row['etf'], record)}."


# ------------------------------------------------------------- view model ---

def action_of(row):
    if abs(row["delta"]) <= CHANGE_EPSILON:
        return "HOLD"
    if row["held"] <= 0 and row["target"] > 0:
        return "ENTER"
    if row["target"] <= 0 and row["held"] > 0:
        return "EXIT"
    return "ADD" if row["delta"] > 0 else "TRIM"


def sleeve_shifts(book):
    """Held-to-target at strategy level, against the registered risk budget."""
    weights = book["overlay_decision"]["weights"]
    budgets = {"A": weights["a"], "B": weights["b"], "C": weights["c"], "D": weights["d"],
               "TILT": weights.get("tilt_nav", 0.0), "GATE": weights.get("shy_overlay", 0.0)}
    shifts = []
    for sleeve in SLEEVE_ORDER:
        rows = [r for r in book["lines"] if r["sleeve"] == sleeve]
        if not rows and not budgets.get(sleeve):
            continue
        held = math.fsum(r["held"] for r in rows)
        target = math.fsum(r["target"] for r in rows)
        shifts.append({"sleeve": sleeve, "name": NAMES[sleeve], "budget": budgets.get(sleeve, 0.0),
                       "held": held, "target": target, "net": target - held, "rows": rows,
                       "changed": sorted([r for r in rows if abs(r["delta"]) > CHANGE_EPSILON],
                                         key=lambda r: (-abs(r["delta"]), r["etf"]))})
    return shifts


def budgets_held(shifts):
    """True when no strategy's NAV share moves beyond the model rounding bound."""
    return all(abs(s["net"]) <= MODEL_ROUNDING_NAV for s in shifts)


def driver_label(sleeve):
    """Return-driver row label: the strategy letter as everywhere else in the
    factsheet, and an overlay marked as one so it cannot read as a fifth
    strategy."""
    if sleeve in OVERLAY_SLEEVES:
        return f"Overlay · {NAMES[sleeve]}" + (" (SHY)" if sleeve == "GATE" else "")
    return f"{sleeve} · {NAMES.get(sleeve, f'Strategy {sleeve}')}"


def inactive_overlays(book):
    """Name the overlays that contributed nothing because they were off.

    An overlay row appears only when it holds weight, so in a week like
    2026-10-02 both drop out without a word and a reader cannot tell "off"
    from "forgotten".
    """
    overlay = book["overlay_decision"]
    weights = overlay["weights"]
    off = []
    if not weights.get("tilt_nav"):
        off.append("EM tilt (off)")
    if not weights.get("shy_overlay"):
        off.append("defensive allocation (portfolio breadth gate "
                   + ("risk off" if overlay["gate_on"] else "risk on") + ")")
    return ("Overlays not active this week, so no overlay contribution: " + "; ".join(off) + ".") if off else ""


def view_model(decision, release):
    book = release["book"]
    rows = sorted(book["lines"], key=lambda r: (-abs(r["delta"]), r["sleeve"], r["etf"]))
    changed = [r for r in rows if abs(r["delta"]) > CHANGE_EPSILON]
    shifts = sleeve_shifts(book)
    return {"wording": email_wording(decision), "rows": rows, "changed": changed,
            "shifts": shifts, "budgets_held": budgets_held(shifts),
            "turnover": math.fsum(abs(r["delta"]) for r in rows)/2,
            # Resizes only: an entry sat under both Increased and Enters, an
            # exit under both Reduced and Exits (2026-10-03).
            "increases": [r for r in changed if action_of(r) == "ADD"],
            "reductions": [r for r in changed if action_of(r) == "TRIM"],
            "entering": [r for r in changed if action_of(r) == "ENTER"],
            "exiting": [r for r in changed if action_of(r) == "EXIT"],
            "entries": sum(r["held"] == 0 and r["target"] > 0 for r in changed),
            "exits": sum(r["held"] > 0 and r["target"] == 0 for r in changed)}


def book_by_instrument(rows):
    """One row per traded instrument for the flat complete book.

    B and C can each hold SHY; the account holds one SHY position, so the
    flat book reads "B+C" at the summed weight and states the split
    (owner, 2026-10-03). Strategy-grouped tables keep one row per strategy.
    """
    merged = {}
    for r in rows:
        merged.setdefault(r["traded"], []).append(r)
    out = []
    for traded, parts in merged.items():
        parts = sorted(parts, key=lambda r: r["sleeve"])
        out.append({"traded": traded, "etf": parts[0]["etf"],
                    "sleeves": [r["sleeve"] for r in parts],
                    "held": math.fsum(r["held"] for r in parts),
                    "target": math.fsum(r["target"] for r in parts),
                    "delta": math.fsum(r["delta"] for r in parts),
                    "split": " + ".join(f"{r['sleeve']} {pct(r['target'])}" for r in parts)
                             if len(parts) > 1 else ""})
    return sorted(out, key=lambda r: (-r["target"], r["sleeves"][0], r["etf"]))


def label_for(etf, labels, fallback=None):
    """The reader-facing name for a book key, at render time only.

    The sealed labels are the model's own descriptions. For a registry key with
    no constituent panel - a key that names a traded line and nothing else,
    today only BTC-USD - the registry ``name`` IS the traded instrument's name,
    and the model label ("Bitcoin (CoinDesk spot - deployed via IBIT, 25bps
    ER)") reads as working notes to a recipient. Substituted here rather than in
    the sealed labels, which are part of the release identity and cannot change
    under a sealed book.
    """
    from etf_registry import ETF_REGISTRY
    cfg = ETF_REGISTRY.get(etf) or {}
    if cfg.get("constituent_panel") is False and cfg.get("name"):
        return cfg["name"]
    # "(sleeve cash floor)" is wrong for a gated C line; the reason is stated
    # per row by cash_reason instead.
    return (labels or {}).get(etf, fallback or etf).removesuffix(" (sleeve cash floor)")


def display_label(etf, release):
    return label_for(etf, release["labels"])


def listing_note(row):
    """Reader-facing listing identity for the legacy Europe industrials key."""
    if (row["etf"], row["traded"]) == ("EXH3", "EXH4"):
        return "Xetra | ISIN DE000A0H08J9"
    return ""


def _listing_note_html(row):
    note = listing_note(row)
    return f"<br><small>{escape(note)}</small>" if note else ""


def position_name(row, release):
    return f"{display_label(row['etf'], release)} ({row['traded']})"


def allocation_strip(shifts):
    return " · ".join(f"{s['name']} {pct(s['target'], dp=1)}" for s in shifts if s["target"])


def budget_sentence(v):
    """State what happened to the strategy budgets, computed from the book."""
    if v["budgets_held"]:
        return ("The strategy budgets do not change. Every proposed move is a rotation inside a "
                f"strategy: {allocation_strip(v['shifts'])} of NAV.")
    moved = [s for s in v["shifts"] if abs(s["net"]) > MODEL_ROUNDING_NAV]
    return ("Strategy budgets change this week: "
            + " · ".join(f"{s['name']} {pct(s['held'], dp=1)} to {pct(s['target'], dp=1)} ({pp(s['net'])})"
                         for s in moved) + ".")


def sleeve_story(shift, release):
    """One grounded sentence per strategy that moved. No market commentary."""
    book = release["book"]
    changed = shift["changed"]
    if not changed:
        return None
    record = sleeve_record(book, shift["sleeve"])
    if shift["sleeve"] in OVERLAY_SLEEVES:
        return "Set by the verified portfolio overlay, not by a ranking."
    if record.get("status") == "HOLD":
        return "Selection held pending complete data; no new ranking was run."
    if all(r.get("risk_adjustment") for r in changed):
        return "Portfolio-risk resize only; the selection is unchanged."
    gate = gate_of(record)
    if gate:
        # Under the gate no name was decided on, so no rank is a driver.
        cash = next((r for r in changed if r["etf"] in CASH_PROXIES and r["delta"] > 0), None)
        dest = f" to {cash['traded']}" if cash else " to cash"
        return (f"Sleeve-breadth gate on: {gate_terms(gate)}. The whole strategy moves{dest} "
                "and every holding exits regardless of rank.")
    name = signal_terms(record)[0]
    parts = [f"Re-ranked on {name}."]
    fallen = floor_fallers(shift["sleeve"], book)
    cash = next((r for r in changed if r["etf"] in CASH_PROXIES and r["delta"] > 0), None)
    if fallen and cash:
        signals, prev = record.get("signals") or {}, record.get("signals_prev") or {}
        k = record.get("top_k")
        filled = sum(1 for etf in (record.get("weights") or {}) if etf not in CASH_PROXIES)
        moves = "; ".join(f"{position_name(r, release)} fell below {floor_phrase(shift['sleeve'], False)}, "
                          f"{prev[r['etf']] * 100:+.2f}% to {signals[r['etf']] * 100:+.2f}%, and exits"
                          for r in fallen)
        parts.append(f"{moves}. That leaves {filled} of the {len(signals)} ranked ETFs above "
                     f"{floor_phrase(shift['sleeve'], True)} for {k} slots, so {cash['traded']} takes "
                     f"the unfilled weight at {pct(cash['target'])} of NAV.")
        # The remaining moves are reweights among the names still eligible.
        changed = [r for r in changed if r is not cash and r not in fallen]
        if not changed:
            return " ".join(parts)
    up = max(changed, key=lambda r: r["delta"])
    down = min(changed, key=lambda r: r["delta"])
    if up["delta"] > 0:
        parts.append(f"Largest addition: {position_name(up, release)}, {pp(up['delta'])} to "
                     f"{pct(up['target'])} ({cash_reason(up, book) or signal_cell(up['etf'], record)}).")
    if down["delta"] < 0:
        parts.append(f"Largest reduction: {position_name(down, release)}, {pp(down['delta'])} to "
                     f"{pct(down['target'])} ({cash_reason(down, book) or signal_cell(down['etf'], record)}).")
    return " ".join(parts)


def no_change_story(shift, release):
    """Why a ranked strategy with positions proposes no change.

    Only strategies with changes had a group, so on 2026-10-30 Strategy C,
    wholly in SHY behind its sleeve-breadth gate, appeared nowhere in the
    change section and its absence read as an error (owner, 2026-11-01).
    A held strategy is explained by the HOLD banner instead.
    """
    if shift["changed"] or not shift["rows"] or shift["sleeve"] in OVERLAY_SLEEVES:
        return None
    record = sleeve_record(release["book"], shift["sleeve"])
    if record.get("status") == "HOLD":
        return None
    gate = gate_of(record)
    cash = [r for r in shift["rows"] if r["etf"] in CASH_PROXIES and r["target"] > 0]
    if gate and len(cash) == len(shift["rows"]) == 1:
        return (f"No change. Sleeve-breadth gate on: {gate_terms(gate)}. The whole strategy "
                f"stays in {cash[0]['traded']} at {pct(cash[0]['target'])} of NAV, as held.")
    return "No change. The ranking keeps every position at its held weight."


def sizing_note(shifts, book):
    """State the weighting once, and only when every ranked strategy agrees."""
    schemes = set()
    for shift in shifts:
        if not shift["changed"] or shift["sleeve"] in OVERLAY_SLEEVES:
            continue
        schemes.add(sizing_scheme(sleeve_record(book, shift["sleeve"])))
    if len(schemes) != 1:
        return None
    scheme = schemes.pop()
    return None if scheme is None else f"Within each strategy shown, members are {scheme}."


def group_heading(shift, book, decision=None):
    budget = "unchanged budget" if abs(shift["net"]) <= MODEL_ROUNDING_NAV else f"budget {pp(shift['net'])}"
    record = sleeve_record(book, shift["sleeve"])
    note = ""
    if shift["sleeve"] == "D" and record.get("status") == "READY":
        note = " · newly verified this week"
    elif (decision or {}).get("action") == "d_update":
        # A D follow-up is only authorised while the core identity matches the
        # one already distributed, so these lines are provably the same lines.
        note = " · already sent in the initial email"
    return f"Strategy {shift['sleeve']} · {shift['name']} · {pct(shift['target'], dp=1)} of NAV, {budget}{note}"


def unchanged_sentence(v, book):
    """What a reader does not need to act on, stated rather than left implicit."""
    parts = []
    for shift in v["shifts"]:
        if shift["changed"] or not shift["rows"]:
            continue
        count = len(shift["rows"])
        only = shift["rows"][0] if count == 1 else None
        reason = cash_reason(only, book, short=True) if only else None
        parts.append(f"{shift['name']} {pct(shift['target'], dp=1)}"
                     + (f" across {count} positions" if count > 1 else "")
                     + (f" in {only['traded']} ({reason})" if reason else ""))
    overlay = book["overlay_decision"]
    # "Portfolio" because Strategy C has a breadth gate of its own, and
    # "no defensive allocation" read as false beside strategy-level SHY.
    parts.append(f"portfolio breadth gate {'RISK OFF' if overlay['gate_on'] else 'RISK ON'}")
    if not overlay["weights"].get("shy_overlay"):
        parts.append("no portfolio-level defensive allocation")
    return " · ".join(parts)


def highlight_rows(v, release):
    """Label/value pairs: the one-glance answer to what moves and what does not."""
    def listing(rows, phrase):
        return " · ".join(f"{position_name(r, release)} {pp(r['delta'])} {phrase} {pct(r['target'])}"
                          for r in rows)
    out = []
    if v["increases"]:
        out.append(("Increased", listing(v["increases"][:3], "to")))
    if v["reductions"]:
        out.append(("Reduced", listing(v["reductions"][:3], "to")))
    if v["entering"]:
        out.append(("Enters", " · ".join(f"{position_name(r, release)} at {pct(r['target'])} of NAV"
                                         for r in v["entering"])))
    if v["exiting"]:
        out.append(("Exits", " · ".join(f"{position_name(r, release)} from {pct(r['held'])} of NAV"
                                        for r in v["exiting"])))
    edges = v["entering"] + v["exiting"]
    if edges and all(max(r["held"], r["target"]) < MATERIAL_NAV for r in edges):
        out.append(("", f"Every entry and exit is below {pct(MATERIAL_NAV, dp=1)} of NAV: "
                        "ranking-tail positions, not a change of stance."))
    out.append(("Unchanged", unchanged_sentence(v, release["book"])))
    return out


# ----------------------------------------------------------------- render ---

REVISION_BANNER = (
    "This message changes the presentation only. The proposed positions, signals, dates and "
    "weights are identical to the factsheet already delivered for this week. It is not a new "
    "instruction and not a second set of orders; no action is required if you have already "
    "reviewed that email.")
# A revision sent after the weekend review checkpoint has to say so. By then
# the reader may already have submitted, and an email that looks like a
# factsheet arriving on fill day must not be mistaken for a change of mind.
LATE_REVISION_NOTE = (
    "It also arrives after this week's review checkpoint, on the day the orders fill. If you "
    "have already submitted them, nothing here changes them and nothing needs revisiting.")


def revision_banner(decision):
    return REVISION_BANNER + (" " + LATE_REVISION_NOTE if decision.get("late_authority") else "")


def _strategy_list(sleeves):
    sleeves = list(sleeves)
    if not sleeves:
        return ""
    if len(sleeves) == 1:
        return "Strategy " + sleeves[0]
    return "Strategies " + ", ".join(sleeves[:-1]) + " and " + sleeves[-1]


def restatement_banner(decision, release):
    """Every restated line with its delivered and restated target, and what stands.

    Read off the decision's derived difference, never off the book alone: the
    changes table shows held to target, which cannot tell a reader which lines
    differ from the email already sent. Each position is named through
    position_name, so no ticker is printed bare.
    """
    lines = decision.get("restated_lines") or []
    labels = {**{r["etf"]: r["label"] for r in lines if r.get("label")},
              **(release.get("labels") or {})}
    named = {"labels": labels}
    def displayed_pair(row):
        # Show enough precision to distinguish a real correction that rounds
        # to the same two-decimal percentage on both sides.
        for decimals in range(2, 7):
            before = pct(row["prior_target"], dp=decimals)
            after = pct(row["new_target"], dp=decimals)
            if before != after:
                return before, after
        raise ValueError("restated targets are indistinguishable at display precision")

    listed = "; ".join(
        f"{_strategy_list([r['sleeve']]) if r['sleeve'] in ('A', 'B', 'C', 'D') else NAMES.get(r['sleeve'], r['sleeve'])}: "
        f"{position_name(r, named)} from {displayed_pair(r)[0]} to {displayed_pair(r)[1]} of NAV"
        for r in lines)
    parts = [f"RESTATED INSTRUCTION for the week of {long_date(decision.get('anchor') or release['anchor'])}. "
             "This email arrives after the factsheet already sent for this week and supersedes "
             "its instructions."]
    if decision.get("delivery_mode") == "preview_supersession":
        parts[0] = (f"RESTATED INSTRUCTION for the week of {long_date(release['anchor'])}. " +
                    ("This instruction supersedes the latest delivered instruction. "
                     if decision.get("is_late_correction") else
                     "This instruction supersedes the initial preview. ") + "The original preview and "
                    "its confirmed delivery receipt remain in the audit history.")
        if decision.get("allowed_holds"):
            parts.append("Remaining HOLDs: " + ", ".join(decision["allowed_holds"]) +
                         "; the missing required observations have not been substituted.")
    if listed:
        parts.append(f"Restated lines: {listed}.")
    released = sorted(decision.get("released_holds") or [])
    imposed = sorted(decision.get("imposed_holds") or [])
    if released:
        parts.append(f"{_strategy_list(released)} {'was' if len(released) == 1 else 'were'} on "
                     "HOLD in the earlier factsheet and "
                     f"{'is' if len(released) == 1 else 'are'} now ready.")
    if imposed:
        parts.append(f"{_strategy_list(imposed)} {'was' if len(imposed) == 1 else 'were'} ranked "
                     f"in the earlier factsheet and {'is' if len(imposed) == 1 else 'are'} now on HOLD.")
    corrected = decision.get("corrected_lines") or []
    if corrected:
        n = len(corrected)
        parts.append(f"Every target weight stands as sent{' apart from the restated lines' if lines else ''}. "
                     f"{n} proposed {'change differs' if n == 1 else 'changes differ'} from the earlier "
                     "email because its held weights were wrong; the table below gives each change as "
                     "sent and as corrected.")
    touched = ({r["sleeve"] for r in lines} | {r["sleeve"] for r in corrected}
               | set(released) | set(imposed))
    fresh = sorted(decision.get("first_issue") or [])
    if fresh:
        one = len(fresh) == 1
        parts.append(f"{_strategy_list(fresh)} {'is' if one else 'are'} stated in full in this "
                     f"email; act on {'its' if one else 'their'} proposed changes as shown below.")
    standing = [s for s in ("A", "B", "C", "D") if s not in touched and s not in fresh]
    overlays = not touched & set(OVERLAY_SLEEVES)
    stand = _strategy_list(standing)
    if overlays:
        stand = (f"{stand}, and the portfolio overlays," if len(standing) > 1 else
                 f"{stand} and the portfolio overlays" if standing else "The portfolio overlays")
    if stand:
        single = len(standing) == 1 and not overlays
        parts.append(f"{stand} {'stands' if single else 'stand'} as sent.")
    return " ".join(parts)


# Text tones, from the dashboard factsheet's GOOD, BAD and AMBER. They are
# literals because the email must not import matplotlib; a test holds them
# equal to their source. The dark values exist because an inline colour
# survives a client that strips the stylesheet and therefore also survives
# the dark-theme rule unless that rule overrides it.
TONE = {"up": "#1d7a3a", "down": "#b3261e", "warn": "#9a5b00"}
ACTION_TONE = {"ENTER": "up", "EXIT": "down", "ADD": "warn", "TRIM": "warn"}
# The dashboard factsheet's sleeve hues, as literals because the email must
# not import matplotlib. build_factsheet.py remains the source of truth; the
# PDF reads them from it directly and a test holds the two in agreement.
SLEEVE_HEX = {"A": "#2563eb", "B": "#7c3aed", "C": "#b45309",
              "D": "#0891b2", "TILT": "#8a8a82", "GATE": "#cfcdc4"}


def _toned(text, tone, weight=""):
    """Colour a figure, never as its only signal: the sign or word stays."""
    if tone not in TONE:
        return escape(text)
    return (f"<span class='tone {tone}' style='color:{TONE[tone]}{weight}'>"
            f"{escape(text)}</span>")


def _tag(action):
    """Every row states its action in words, coloured the house way."""
    word, tone = ACTION_WORDS.get(action), ACTION_TONE.get(action)
    if not word or not tone:
        return ""
    return (" <span class='tag tone " + tone + "' style='font-size:13px;font-weight:bold;"
            f"letter-spacing:.04em;color:{TONE[tone]}'>{escape(word.upper())}</span>")


def _money_tone(value):
    return "up" if value > CHANGE_EPSILON else "down" if value < -CHANGE_EPSILON else None


def _change_table(shifts, release, decision=None, limit=None, unchanged=False, row_class="position"):
    """One compact held-to-target table, grouped by strategy, names and units."""
    e = book_e = escape
    book = release["book"]
    cell = "padding:7px 6px;border-bottom:1px solid #e3e8ee;vertical-align:top;font-size:13px"
    right = cell + ";text-align:right;white-space:nowrap"
    head = "padding:6px;border-bottom:1px solid #b5c3d3;font-size:13px;text-align:left"
    parts = ["<table class='changes' style='width:100%;table-layout:fixed;border-collapse:collapse'>",
             "<thead><tr>"
             f"<th style='{head};width:40%'>Trading ticker / fund</th>"
             f"<th style='{head};width:18%;text-align:right'>Held</th>"
             f"<th style='{head};width:18%;text-align:right'>Target</th>"
             f"<th style='{head};width:24%;text-align:right'>Change</th></tr></thead><tbody>"]
    shown = 0
    for shift in shifts:
        rows = shift["rows"] if unchanged else shift["changed"]
        quiet = no_change_story(shift, release)
        if not rows and not quiet:
            continue
        if limit is not None and rows:
            rows = rows[:max(0, limit - shown)]
            if not rows:
                continue
        story = sleeve_story(shift, release) or quiet
        detail = f"<br><span class='note' style='font-size:13px;line-height:1.5'>{book_e(story)}</span>" if story else ""
        # The strategy's own hue, as a rule down the side of its heading.
        parts.append(f"<tr class='group'><td colspan='4' style='padding:12px 6px 8px 10px;font-size:13px;"
                     f"border-left:4px solid {SLEEVE_HEX.get(shift['sleeve'], '#8a8a82')};"
                     f"border-bottom:1px solid #b5c3d3'><strong>{book_e(group_heading(shift, book, decision))}</strong>{detail}</td></tr>")
        for row in rows:
            shown += 1
            parts.append(
                f"<tr class='{row_class}'><td style='{cell};overflow-wrap:anywhere'>"
                f"<strong>{e(row['traded'])}</strong>{_tag(action_of(row))}<br>"
                f"<span class='note' style='font-size:13px'>{e(display_label(row['etf'], release))}"
                + (f" · {e(cash_reason(row, book))}" if cash_reason(row, book) else "") + "</span>" + _listing_note_html(row) + "</td>"
                f"<td style='{right}'>{e(pct(row['held']))}</td>"
                f"<td style='{right}'><strong>{e(pct(row['target']))}</strong></td>"
                f"<td style='{right}'>{_toned(pp(row['delta']), _money_tone(row['delta']), ';font-weight:bold')}</td></tr>")
    parts.append("</tbody></table>")
    return "".join(parts), shown


_ROW = "border-bottom:1px solid #e3e8ee;vertical-align:top"
_LABEL = f"padding:8px 8px 8px 0;font-size:13px;font-weight:bold;color:#475569;{_ROW}"


def correction_rows(decision, release):
    """(strategy, position, sent change, corrected change, target) per corrected line.

    Read off the decision's derived difference, like the banner, so the table
    names exactly the lines whose printed change was wrong.
    """
    labels = {**{r["etf"]: r["label"] for r in decision.get("corrected_lines") or ()
                 if r.get("label")}, **(release.get("labels") or {})}
    named = {"labels": labels}
    return [(r["sleeve"], position_name(r, named), r["prior_change"], r["new_change"], r["target"])
            for r in decision.get("corrected_lines") or ()]


def change_or_none(value):
    """A corrected-table change; "none" where no trade was or is proposed,
    which a reader would otherwise have to decode from "+0.00pp"."""
    return "none" if abs(value) <= CHANGE_EPSILON else pp(value)


def _correction_table(decision, release):
    """The sent and corrected change side by side, so nothing is left to compare."""
    rows = correction_rows(decision, release)
    if not rows:
        return ""
    e = escape
    cell = f"padding:6px;font-size:13px;{_ROW};overflow-wrap:anywhere"
    num = f"padding:6px 0 6px 6px;font-size:13px;{_ROW};text-align:right;white-space:nowrap"
    head = "padding:0 6px 4px;font-size:12px;color:#475569;text-align:right;border-bottom:1px solid #b5c3d3"
    out = ["<table class='corrections' style='width:100%;table-layout:fixed;border-collapse:collapse;margin:0 0 14px'>"
           f"<tr><th style='{head};text-align:left'>Trading ticker / fund</th><th style='{head};width:17%'>Sent</th>"
           f"<th style='{head};width:19%'>Corrected</th><th style='{head};width:15%'>Target</th></tr>"]
    for sleeve, name, sent, now, target in rows:
        out.append(f"<tr><td style='{cell};border-left:4px solid {SLEEVE_HEX.get(sleeve, '#8a8a82')}'>"
                   f"{e(name)}<br><span class='note' style='font-size:12px;color:#475569'>"
                   f"Strategy {e(sleeve)} · {e(NAMES.get(sleeve, sleeve))}</span></td>"
                   f"<td style='{num};color:#475569'>{e(change_or_none(sent))}</td>"
                   f"<td style='{num}'>{_toned(change_or_none(now), _money_tone(now), ';font-weight:bold')}</td>"
                   f"<td style='{num}'>{e(pct(target))}</td></tr>")
    return "".join(out) + "</table>"


def _budget_strip(shifts):
    """The strategy budgets once, as four cells in each strategy's own hue."""
    cells = []
    for s in shifts:
        if not s["target"] and not s["held"]:
            continue
        value = (pct(s["target"], dp=1) if abs(s["net"]) <= MODEL_ROUNDING_NAV
                 else f"{pct(s['held'], dp=1)} → {pct(s['target'], dp=1)}")
        cells.append(f"<td style='padding:6px 8px;background:#f3f6f9;vertical-align:top;"
                     f"border-left:4px solid {SLEEVE_HEX.get(s['sleeve'], '#8a8a82')}'>"
                     f"<span style='display:block;font-size:12px;line-height:1.3;color:#475569'>"
                     f"{escape(s['sleeve'])} · {escape(s['name'])}</span>"
                     f"<strong style='font-size:15px;white-space:nowrap'>{escape(value)}</strong></td>")
    return ("<table class='budgets' role='presentation' style='width:100%;table-layout:fixed;"
            "border-collapse:collapse;margin:10px 0 14px'><tr>" + "".join(cells) + "</tr></table>")


def _highlight_table(v, release):
    """The largest moves, one row per position, change and target aligned."""
    e = escape
    cell = f"padding:8px 6px;font-size:14px;{_ROW};overflow-wrap:anywhere"
    num = f"padding:8px 0 8px 6px;font-size:13px;{_ROW};text-align:right;white-space:nowrap"
    head = "padding:0 6px 4px;font-size:12px;color:#475569;text-align:right;border-bottom:1px solid #b5c3d3"
    out = ["<table class='shifts' style='width:100%;table-layout:fixed;border-collapse:collapse;margin:6px 0 14px'>"
           f"<tr><th style='{head};width:20%'></th><th style='{head};text-align:left'>Trading ticker / fund</th>"
           f"<th style='{head};width:17%'>Change</th><th style='{head};width:17%'>Target</th></tr>"]
    groups = (("Increased", v["increases"][:3]), ("Reduced", v["reductions"][:3]),
              ("Enters", v["entering"]), ("Exits", v["exiting"]))
    for label, rows in groups:
        for i, r in enumerate(rows):
            out.append(f"<tr><th style='{_LABEL};text-align:left'>{e(label) if i == 0 else ''}</th>"
                       f"<td style='{cell}'><strong>{e(r['traded'])}</strong> "
                       f"<span style='color:#475569'>{e(display_label(r['etf'], release))}</span>"
                       f"<br><span class='note' style='font-size:12px;color:#475569'>"
                       f"{e(row_context(r, release['book']))}</span>" + _listing_note_html(r) + "</td>"
                       f"<td style='{num}'>{_toned(pp(r['delta']), _money_tone(r['delta']), ';font-weight:bold')}</td>"
                       f"<td style='{num}'>{e(pct(r['target']))}</td></tr>")
    edges = v["entering"] + v["exiting"]
    if edges and all(max(r["held"], r["target"]) < MATERIAL_NAV for r in edges):
        tail = (f"Every entry and exit is below {pct(MATERIAL_NAV, dp=1)} of NAV: "
                "ranking-tail positions, not a change of stance.")
        out.append(f"<tr><th style='{_LABEL}'></th><td colspan='3' style='{cell};font-size:13px;color:#475569'>"
                   f"{e(tail)}</td></tr>")
    out.append(f"<tr><th style='{_LABEL};text-align:left'>Unchanged</th><td colspan='3' style='{cell}'>"
               f"{e(unchanged_sentence(v, release['book']))}</td></tr>")
    return "".join(out) + "</table>"


def _kv_table(rows):
    """Label/value rows; an optional grey note under the value."""
    out = []
    for label, value, note in rows:
        extra = (f"<br><span class='note' style='font-size:13px;color:#475569'>{escape(note)}</span>"
                 if note else "")
        out.append(f"<tr><th style='{_LABEL};text-align:left;width:28%'>{escape(label)}</th>"
                   f"<td style='padding:8px 0;font-size:14px;{_ROW}'>{value}{extra}</td></tr>")
    return ("<table class='kv' role='presentation' style='width:100%;table-layout:fixed;"
            "border-collapse:collapse;margin:6px 0 14px'>" + "".join(out) + "</table>")


def render_html(decision, release, include_unchanged=False):
    e, book, stats = escape, release["book"], release["performance"]
    v = view_model(decision, release)
    w, context = v["wording"], release.get("presentation", {})
    revision = decision.get("action") == "revision"
    restated = decision.get("action") == "restatement"
    stage = ("REVISED PRESENTATION" if revision else
             "RESTATED INSTRUCTION" if restated else
             "INITIAL REVIEW" if decision["action"] == "preview" else
             "D UPDATE" if decision["action"] == "d_update" else "WEEKLY FACTSHEET")
    parts = [f"<p class='eyebrow'>{stage} · {e(long_date(release['anchor']))}</p>",
             "<h1>USD Multi-Strategy ETF Portfolio</h1>",
             f"<div class='status'><h2>{e(w['heading'])}</h2>"
             # The held core sleeve has no row in the changes table - its
             # positions did not move - so this sentence is the only place a
             # reader learns it held (2026-09-19).
             + (f"<p>{e(w['core_status'])}</p>" if w.get("core_status") else "")
             + f"<p>{e(w['difference'])}</p></div>"]
    if revision:
        parts.insert(0, f"<p><strong>{e(revision_banner(decision))}</strong></p>")
    if restated:
        parts.insert(0, f"<div class='restated' style='border-left:4px solid {TONE['warn']};"
                        "background:#fdf6ea;padding:8px 14px;margin:0 0 12px'><p style='margin:4px 0;"
                        f"font-size:16px;max-width:31em'><strong>{e(restatement_banner(decision, release))}</strong></p></div>"
                        + _correction_table(decision, release))
    if stats["series"].startswith("synthetic"):
        parts.insert(0, "<p><strong>SYNTHETIC NO-SEND REHEARSAL — not a live instruction.</strong></p>")
    if release.get("preview_only"):
        parts.insert(0, "<p><strong>DESIGN PREVIEW — already-sent snapshot; no new email or trade instruction.</strong></p>")
    # A fixed five-cell table, not flexbox: Gmail drops flex and the <main>
    # width cap, which left five uneven boxes and a Sharpe figure twice the
    # size of the others (2026-09-26). Every value carries one inline size.
    parts += ["<h2>01 · The week in numbers</h2>"
              "<table class='metrics' role='presentation' style='width:100%;table-layout:fixed;"
              "border-collapse:collapse;margin:8px 0'><tr>"]
    # A missing figure prints "n/a" in the cell and is named in the note below:
    # "Unavailable" at 13px is wider than a fifth of a 390px phone column and
    # ran into the next cell (2026-10-03).
    missing = []
    for key in ("WTD", "YTD", "1Y", "Sharpe", "Max drawdown"):
        value = stats["values"].get(key)
        text = "n/a" if value is None else f"{value:.2f}" if key == "Sharpe" else pct(value, True)
        label = {"WTD": "This week", "1Y": "One year"}.get(key, key)
        if value is None:
            missing.append(label)
        tone = None if key == "Sharpe" or value is None else _money_tone(value)
        parts.append(f"<td class='metric' style='width:20%;padding:10px 8px;vertical-align:top;"
                     f"background:#f3f6f9;border:1px solid #d5dce5'>"
                     f"<span class='label' style='display:block;font-size:12px;line-height:1.3;color:#475569'>{e(label)}</span>"
                     f"<strong class='value' style='display:block;font-size:17px;line-height:1.35;"
                     f"white-space:nowrap'>{_toned(text, tone)}</strong></td>")
    parts += ["</tr></table>", f"<p class='note'>Model valuation: {e(long_date(stats['as_of']))}. "
              f"Week: {e(stats['wtd_start'] or 'Unavailable')} to {e(stats['as_of'])}. "
              "YTD starts at the prior year-end close; 1Y is the trailing calendar year. "
              "Sharpe and maximum drawdown cover the full deployed-model history. Proposed trades are not included."
              + (f" Not available in this snapshot: {e(', '.join(missing))}." if missing else "") + "</p>"]
    if decision['d_hold']:
        parts.append("<p><strong>Performance is provisional while D data is incomplete.</strong> "
                     "The full-portfolio figures may change when D completes. "
                     + e(w.get("core_status", "")) + "</p>")
    if context.get("attribution"):
        parts.append("<h3>Return drivers by strategy</h3>")
        max_abs = max((abs(r["contribution"] or 0) for r in context["attribution"]), default=0) or 1
        # Label, bar and figure share one row of the same 600px column as the
        # text; a bare div bar ran the full window width in Gmail. The bar is
        # diverging about a centre zero line: losses run left in red, gains
        # right in green (owner, 2026-10-03). Inline-block divs in two half
        # cells, because Gmail drops flex and margin:auto.
        half = ("<td style='width:50%;padding:0;font-size:0;line-height:0;text-align:{align};{edge}'>"
                "<div style='display:inline-block;height:8px;width:{w:.2f}%;background:{fill}'></div></td>")
        rows = []
        for row in context["attribution"]:
            c = row["contribution"]
            text = "Unavailable" if c is None else pp(c)
            bar = 0 if c is None else abs(c)/max_abs*100
            neg, gain = (bar, 0) if c is not None and c < 0 else (0, bar)
            rows.append(f"<tr class='driver'><td style='width:34%;padding:6px 8px 6px 0;font-size:14px;"
                        f"border-bottom:1px solid #eef2f6'>{e(driver_label(row['sleeve']))}</td>"
                        f"<td style='padding:6px 0;border-bottom:1px solid #eef2f6'>"
                        f"<table class='track' role='presentation' style='width:100%;table-layout:fixed;"
                        f"border-collapse:collapse;background:#eef2f6'><tr>"
                        + half.format(align="right", edge="border-right:1px solid #94a3b8", w=neg, fill=TONE["down"])
                        + half.format(align="left", edge="", w=gain, fill=TONE["up"])
                        + "</tr></table></td>"
                        f"<td style='width:24%;padding:6px 0 6px 8px;text-align:right;white-space:nowrap;"
                        f"font-size:{'13px' if c is None else '14px'};font-weight:bold;"
                        f"border-bottom:1px solid #eef2f6'>{e(text)}</td></tr>")
        parts.append("<table class='drivers' role='presentation' style='width:100%;table-layout:fixed;"
                     "border-collapse:collapse;margin:8px 0'>" + "".join(rows) + "</table>")
        residual = "Not calculated: at least one endpoint is missing." if context["residual"] is None else pp(context["residual"])
        parts.append(f"<p class='note'>Approximation: decision-date sleeve allocation × sleeve model return over "
                     f"{e(context['start'] or 'Unavailable')} to {e(context['end'])}. Not realised attribution. "
                     f"Difference from the blend: {e(residual.rstrip('.'))}. No missing endpoint is filled. "
                     f"{e(inactive_overlays(book))}</p>")
    else:
        parts.append("<p class='note'>Return-driver detail is unavailable in this snapshot.</p>")
    priced = [r for r in context.get("holding_returns", []) if r["ret"] is not None]
    if priced:
        parts.append("<h3>Holding-price moves</h3>")
        for label, candidates in (("Strongest", sorted([r for r in priced if r['ret']>0], key=lambda r:-r['ret'])[:2]),
                                  ("Weakest", sorted([r for r in priced if r['ret']<0], key=lambda r:r['ret'])[:2])):
            if candidates:
                parts.append(f"<p><strong>{label}:</strong> " + "; ".join(
                    f"{e(position_name(r,release))}: {pct(r['ret'],True)}; model-held {pct(r['held'])} of NAV" for r in candidates) + "</p>")
        parts.append(f"<p class='note'>{len(priced)} of {len(context['holding_returns'])} model-held lines have both weekly endpoints. "
                     "Quote/proxy returns, not portfolio contributions; Europe FX is not added. The PDF identifies each price proxy.</p>")
    overlay = book["overlay_decision"]
    # ---- 02: count, budgets, moves at a glance, the table, one note ------
    # Rows and aligned columns rather than "·"-joined prose, which wrapped
    # mid-name; the budget list is printed once, here, not again in 03; the
    # three stacked notes are one (2026-09-26).
    parts += ["<h2>02 · What changes and why</h2>",
              f"<p><strong>{len(v['changed'])} proposed changes · {pct(v['turnover'])} one-way turnover · "
              f"{v['entries']} new · {v['exits']} closed.</strong></p>",
              "<p>" + e("The strategy budgets do not change; every proposed move is a rotation inside a strategy."
                        if v["budgets_held"] else budget_sentence(v)) + "</p>",
              _budget_strip(v["shifts"])]
    if v["changed"]:
        parts.append(_highlight_table(v, release))
    notes = ["Proposed positions, not executed trades. Held and target are percentages of total NAV; "
             "changes are percentage points. The held baseline is the model portfolio, not confirmation "
             "of broker holdings."]
    if any(row["etf"] != row["traded"] for row in v["rows"]):
        notes.append("In the attached JSON, use the traded field for the trading ticker. "
                     "The etf field is an internal model key.")
    if include_unchanged:
        parts.append("<h3>Complete proposed book</h3>")
        table, _ = _change_table(v["shifts"], release, decision, unchanged=True)
        parts.append(table)
    elif v["changed"]:
        table, shown = _change_table(v["shifts"], release, decision, limit=EMAIL_CHANGE_LIMIT)
        parts.append(table)
        if shown < len(v["changed"]):
            notes.append(f"{shown} of {len(v['changed'])} changes shown, the largest within each strategy. "
                         "Every change and unchanged position is in the attached PDF and complete HTML book.")
        else:
            notes.append(f"All {len(v['changed'])} proposed changes are listed above; none is omitted. "
                         "Unchanged positions are in the attached PDF and complete HTML book.")
        scheme = sizing_note(v["shifts"], book)
        if scheme:
            notes.append(scheme)
    else:
        parts.append("<p>No position changes.</p>")
    parts.append("<p class='note'>" + e(" ".join(notes)) + "</p>")
    held = []
    if decision["d_hold"]:
        held.append(f"<p style='margin:8px 0;font-size:14px'><strong>Strategy D · HOLD.</strong> "
                    f"{e(w['d_instruction'])} No Thursday-close substitute or new D ranking is used.</p>")
    elif include_unchanged:
        parts.append(f"<p><strong>Strategy D:</strong> {e(w['d_instruction'])}</p>")
    if not include_unchanged and not decision['d_hold']:
        # The same table component as the changes above, limited to D and
        # never truncated, with the D instruction under its heading. It was one
        # bare paragraph per line, "name: held x -> target y (+z)", beside a
        # separate "Strategy D:" line repeating the instruction (2026-09-27).
        parts.append("<h3>D confirmation</h3>")
        parts.append(f"<p>{e(w['d_instruction'])}</p>")
        d_changes = [r for r in v['changed'] if r['sleeve']=='D']
        if not d_changes:
            parts.append("<p>D is verified with no proposed weight changes.</p>")
        else:
            d_table, _ = _change_table([s for s in v["shifts"] if s["sleeve"] == "D"],
                                       release, decision, row_class="d-confirm")
            parts.append(d_table)
        # Only a D follow-up can assert an earlier email; a single all-ready
        # factsheet has no predecessor, and a revision says so in its banner.
        earlier = (" A–C and the overlays are unchanged from the initial email; do not submit them a second time."
                   if decision["action"] == "d_update" else "")
        parts.append("<p class='note'>All D changes are shown here, including any repeated in the table above."
                     + e(earlier) + "</p>")
    if abs(book.get("rounding_residual_nav", 0.0)) > 1e-12:
        # Name the sleeves it is actually about (2026-09-19). The residual is
        # summed over every held sleeve whose budget is unchanged, so saying
        # "D" is wrong the moment C holds too - and C holds whenever a vendor
        # bar is late.
        rounded = sorted(s["sleeve"] for s in book["sleeves"]
                         if s.get("status") == "HOLD")
        # No possessive: `escape` turns an apostrophe into &#x27; and the
        # sentence stops being greppable by anything reading the rendered page.
        if not rounded:
            who = "the held strategies"
        elif len(rounded) == 1:
            who = f"Strategy {rounded[0]}"
        else:
            who = ("Strategies " + ", ".join(rounded[:-1])
                   + f" and {rounded[-1]}")
        held.append(f"<p style='margin:8px 0;font-size:14px'>Holdings in {e(who)} are unchanged; small rounding "
                    "differences in totals are not trades.</p>")
    if held:
        # Everything a reader does NOT act on this week, in one amber box.
        parts.append(f"<div class='held' style='border-left:4px solid {TONE['warn']};background:#fdf6ea;"
                     "padding:4px 14px;margin:14px 0'>" + "".join(held) + "</div>")

    # ---- 03: the overlays and the fills, as one label/value table -------
    watch = context.get('watchlist', [])
    gate_note = " ".join(t for t in watch if t.startswith("Breadth rule"))
    tilt_note = " ".join(t for t in watch if not t.startswith("Breadth rule"))
    kv = [("Portfolio breadth gate", f"<strong>{'RISK OFF' if overlay['gate_on'] else 'RISK ON'}</strong>"
                           f" · verified to {e(release['anchor'])}", gate_note),
          ("EM tilt", f"<strong>{'ON' if overlay['tilt_on'] else 'OFF'}</strong>"
                      f" · verified to {e(release['anchor'])}", tilt_note)]
    for venue in sorted({s["venue"] for s in book["sleeves"]}):
        rows = [s for s in book["sleeves"] if s["venue"] == venue]
        tags = " · ".join(
            f"<span style='white-space:nowrap'>Strategy {e(s['sleeve'])} <span style='font-weight:bold;color:"
            f"{TONE['up'] if s['status'] == 'READY' else TONE['warn']}'>{e(s['status'])}</span></span>" for s in rows)
        kv.append((f"{venue} fill", f"<strong>{e(long_date(rows[0]['fill_date']))}</strong>, closing auction"
                                    f"<br>{tags}", ""))
    parts += ["<h2>03 · Positioning and review</h2>", _kv_table(kv)]
    parts += ["<p>Confirm broker submission times in the dashboard’s Execution Timing tab. "
              "An email review checkpoint is not an order cutoff. Review against actual holdings before submitting orders.</p>",
              "<p><a class='button' href='https://phuazz.github.io/breadth-thrust-etf/'>Open dashboard and Execution Timing</a></p>",
              f"<p class='note'>Source: sealed model release {e(release['identity'][:12])}; performance series {e(stats['series'])}. "
              "PDF: complete weekly brief and proposed book. HTML: accessible full book. JSON: exact proposed model weights.</p>",
              f"<p class='note'>{e(DISCLAIMER)}</p>"]
    css = """html{-webkit-text-size-adjust:100%;color-scheme:light}body{margin:0;background:#fff;color:#17212f;font:16px/1.6 Arial,sans-serif;padding:20px}
main{max-width:600px;margin:0 auto}p{overflow-wrap:anywhere;margin:10px 0}h1{font-size:26px;line-height:1.25;margin:12px 0 24px}h2{font-size:20px;line-height:1.4;margin:28px 0 12px}h3{font-size:16px;margin:0}
.eyebrow{font-size:13px;color:#475569;letter-spacing:.04em}.status{border-left:4px solid #245c94;background:#eef4fa;padding:14px 18px}.status h2{margin:0;font-size:19px}.status p{margin-bottom:0}
.metric .label{display:block;font-size:12px}.metric .value{display:block;font-size:17px}
.note{font-size:13px;color:#475569}.track{height:8px;background:#eef2f6}
table{margin:12px 0}.changes thead th{color:#475569;letter-spacing:.03em}.changes tr.group td{background:#f3f6f9}.shifts th{color:#475569;letter-spacing:.03em}
a{color:#164cb2}.button{display:inline-block;padding:12px 16px;background:#eef4fa;font-weight:bold;border:1px solid #b5c9dd}
@media(max-width:480px){body{padding:16px}h1{font-size:23px}.metric{padding:8px 4px!important}.metric .value{font-size:14px!important}.metric .label{font-size:11px!important;min-height:2.6em}}
html[data-theme=dark]{color-scheme:dark}html[data-theme=dark] body{background:#111827;color:#f3f4f6}html[data-theme=dark] .note,html[data-theme=dark] .eyebrow,html[data-theme=dark] .changes thead th,html[data-theme=dark] .shifts th{color:#cbd5e1}
html[data-theme=dark] .held,html[data-theme=dark] .restated,html[data-theme=dark] .budgets td,html[data-theme=dark] .kv th,html[data-theme=dark] .shifts th,html[data-theme=dark] .status,html[data-theme=dark] .metric,html[data-theme=dark] .button,html[data-theme=dark] .changes tr.group td{background:#1e293b;color:#f3f4f6}html[data-theme=dark] a{color:#93c5fd}
html[data-theme=dark] .held,html[data-theme=dark] .restated,html[data-theme=dark] .budgets td,html[data-theme=dark] .kv th,html[data-theme=dark] .shifts th,html[data-theme=dark] .status,html[data-theme=dark] .metric,html[data-theme=dark] .button,html[data-theme=dark] .changes tr.group td{background:#1e293b!important;color:#f3f4f6!important}
html[data-theme=dark] .column [style*="color:"]{color:#f3f4f6!important}
html[data-theme=dark] .tone.up{color:#86efac!important}html[data-theme=dark] .tone.down{color:#fca5a5!important}html[data-theme=dark] .tone.warn{color:#fcd34d!important}
"""
    # Critical email styling is inline as well as in the stylesheet. No scripts,
    # remote images or fonts are required; information survives stripped CSS —
    # a table without its stylesheet is still a table.
    html = ("<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{e(w['subject'])}</title><style>{css}</style></head>"
            "<body><main style='max-width:600px;margin:0 auto;font-family:Arial,sans-serif;line-height:1.6'>"
            # Gmail strips <main>'s style; the inner div keeps the 600px column.
            "<div class='column' style='max-width:600px;margin:0 auto;text-align:left'>"
            + "".join(parts) + "</div></main></body></html>")
    # Inline essential layout and type for mail clients that strip the head.
    replacements = {"<body>": "<body style='margin:0;padding:16px;font:16px/1.6 Arial,sans-serif'>",
                    "<h1>": "<h1 style='font-size:26px;line-height:1.25'>",
                    "<h2>": "<h2 style='font-size:20px;line-height:1.4;margin-top:28px'>",
                    "<h3>": "<h3 style='font-size:16px'>",
                    "<p class='note'>": "<p class='note' style='font-size:13px;line-height:1.6'>",
                    }
    for old,new in replacements.items():
        html=html.replace(old,new)
    return html


def render_text(decision, release):
    """Readable plain-text alternative with the same figures as the HTML."""
    from html.parser import HTMLParser
    class Text(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts=[]
            self.hidden=False
            self.cell=0
        def handle_starttag(self,tag,attrs):
            if tag in ('style','head'):
                self.hidden=True
            if self.hidden:
                return
            if tag in ('td','th'):
                self.cell+=1
            # Inside a cell a line break is a separator, not a new line: the
            # plain-text table must keep one row on one line.
            # A div inside a cell is a drawn bar, not a block of text.
            if (tag in ('p','h1','h2','h3','section','tr') or (tag in ('br','div') and not self.cell)):
                self.parts.append('\n')
            elif tag in ('br','span','strong'):
                self.parts.append(' ')
        def handle_endtag(self,tag):
            if tag=='head':
                self.hidden=False
            if tag in ('td','th') and not self.hidden:
                self.cell=max(0,self.cell-1)
                # An empty cell (the bar) adds no second separator.
                if not self.parts or self.parts[-1] != ' · ':
                    self.parts.append(' · ')
        def handle_data(self,data):
            if not self.hidden:
                self.parts.append(data)
    parser=Text()
    parser.feed(render_html(decision,release))
    lines=(line.strip().strip('·').strip() for line in ''.join(parser.parts).splitlines())
    return '\n'.join(line for line in lines if line)


# ------------------------------------------------------------ PDF design ---
# The design system is build_factsheet.py's, imported rather than copied: the
# weekly dashboard factsheet and this verified component factsheet are the same
# publication to a reader, and a second private palette would let them drift.

CHART_DPI = 200
# A ranked sleeve gets its own hue; the two overlays are neutral, because they
# are not ranked and must not read as a fifth and sixth strategy. PALETTE_SPY
# is not used here: this book holds no benchmark line.
SLEEVE_KEY = {"A": "PALETTE_A", "B": "PALETTE_B", "C": "PALETTE_C",
              "D": "PALETTE_D", "TILT": "PALETTE_BENCH", "GATE": "PALETTE_ZERO"}


def _house():
    """build_factsheet owns the palette, the chart style and the page furniture."""
    import build_factsheet as house
    return house


def _sleeve_hex(house, sleeve):
    return getattr(house, SLEEVE_KEY.get(sleeve, "PALETTE_BENCH"))


def _bar_chart(rows, width_pts, axis_label, unit, height_per_row=.30, min_height=1.5):
    """Horizontal bars from (label, value, colour, annotation) rows.

    Values arrive as NAV fractions and are drawn in display units, so the
    axis reads in the same unit the annotation and the tables use. A missing
    value is dropped rather than drawn at zero.
    """
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter
    house = _house()
    rows = [r for r in rows if r[1] is not None]
    if not rows:
        return None
    labels = [r[0] for r in rows]
    values = [float(r[1]) * 100 for r in rows]
    fig, ax = plt.subplots(figsize=(width_pts / 72.0,
                                    max(min_height, height_per_row * len(rows) + .55)))
    ax.barh(range(len(rows)), values, color=[r[2] for r in rows], height=.62)
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels(labels, fontsize=7.5)
    ax.invert_yaxis()
    ax.axvline(0, color=house.PALETTE_ZERO, lw=.8)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_visible(False)
    ax.tick_params(axis="y", length=0)
    ax.set_xlabel(axis_label, fontsize=7)
    decimals = 0 if max(abs(v) for v in values) >= 4 else 2
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _pos: f"{v:.{decimals}f}{unit}"))
    span = max(abs(v) for v in values) or 1
    low, high = min(0, min(values)), max(0, max(values))
    ax.set_xlim(low - span * .45, high + span * .45)
    for i, (_, value, _colour, note) in enumerate(rows):
        right = float(value) >= 0
        ax.annotate(note, (float(value) * 100, i), xytext=(4 if right else -4, 0),
                    textcoords="offset points", va="center",
                    ha="left" if right else "right", fontsize=7, color="#3a4148")
    fig.tight_layout()
    return house._chart_to_image(fig, width_pts, dpi=CHART_DPI)


def sleeve_contribution_chart(context, width_pts):
    # Gains green, losses red, matching the email's driver bars (owner,
    # 2026-10-03); the strategy is named on the axis, so no sleeve hue is needed.
    house = _house()
    rows = [(driver_label(r["sleeve"]), r["contribution"],
             house.PALETTE_BENCH if not r["contribution"] else TONE["up" if r["contribution"] > 0 else "down"],
             pp(r["contribution"]) if r["contribution"] is not None else "")
            for r in context.get("attribution", [])]
    return _bar_chart(rows, width_pts, "Contribution to the week", "pp")


def holding_move_chart(context, width_pts, limit=10, labels=None):
    """Weekly quote move per held line. A price move, never a contribution.

    Bars are labelled by fund name as well as ticker (owner, 2026-09-27: a
    bare "EXV1 (D)" does not say which sector it is); the sleeve letter stays
    because the bar colours carry no legend.
    """
    house = _house()
    labels = labels or {}
    priced = [r for r in context.get("holding_returns", []) if r["ret"] is not None]
    priced = sorted(priced, key=lambda r: -abs(r["ret"]))[:limit]
    priced = sorted(priced, key=lambda r: -r["ret"])
    rows = [(f"{label_for(r['etf'], labels, r['traded'])} ({r['traded']}, {r['sleeve']})", r["ret"],
             _sleeve_hex(house, r["sleeve"]), pct(r["ret"], True)) for r in priced]
    return _bar_chart(rows, width_pts, "Quote / proxy move over the week", "%")


def equity_chart(context, width_pts):
    """Deployed-model path and drawdown, the same history Sharpe describes."""
    dates, values = context.get("equity_dates") or [], context.get("equity_values") or []
    if len(dates) != len(values) or len(dates) < 20:
        return None
    import matplotlib.pyplot as plt
    import pandas as pd
    house = _house()
    series = pd.Series([float(v) for v in values], index=pd.to_datetime(dates), dtype=float)
    series = series[series > 0]
    if len(series) < 20:
        return None
    growth = series / float(series.iloc[0]) - 1
    drawdown = series / series.cummax() - 1
    fig, (top, low) = plt.subplots(2, 1, figsize=(width_pts / 72.0, 2.45), sharex=True,
                                   gridspec_kw={"height_ratios": [3, 1], "hspace": .10})
    top.plot(growth.index, growth.values, color=house.PALETTE_BLEND, lw=1.1)
    top.fill_between(growth.index, growth.values, 0, color=house.PALETTE_FILL)
    top.axhline(0, color=house.PALETTE_ZERO, lw=.8)
    top.yaxis.set_major_formatter(lambda v, _pos: f"{v*100:.0f}%")
    low.fill_between(drawdown.index, drawdown.values, 0, color=house.PALETTE_DD, alpha=.28)
    low.plot(drawdown.index, drawdown.values, color=house.PALETTE_DD, lw=.7)
    low.yaxis.set_major_formatter(lambda v, _pos: f"{v*100:.0f}%")
    low.set_ylabel("Drawdown", fontsize=7)
    for ax in (top, low):
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.tick_params(labelsize=7)
    # Shared-axis figures are not tight_layout compatible; set the margins.
    fig.subplots_adjust(left=.085, right=.995, top=.97, bottom=.12)
    return house._chart_to_image(fig, width_pts, dpi=CHART_DPI)


def render_pdf(decision, release):
    """Deterministic PDF, built from the identical release as the email.

    Same reader-facing design as the weekly dashboard factsheet: navy header
    band, KPI strip, sleeve-coloured charts, coloured action column, state
    cards. Section 02 keeps the portfolio-first order the email uses.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.pdfgen import canvas as pdfcanvas
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Table, TableStyle,
                                    PageBreak, Spacer, KeepTogether, CondPageBreak)
    house = _house()
    INK, SOFT, FAINT = house.INK, house.INK_SOFT, house.INK_FAINT
    PANEL, BORDER, STRONG = house.BG_PANEL, house.BORDER, house.BORDER_STRONG
    GOOD, BAD, BAND = house.GOOD, house.BAD, house.BG_HEADER
    WARN = house.WARN
    width = A4[0] - 30 * mm

    v, book, stats = view_model(decision, release), release["book"], release["performance"]
    ctx = release.get("presentation", {})
    overlay = book["overlay_decision"]
    stage = ("REVISED PRESENTATION" if decision.get("action") == "revision" else
             "RESTATED INSTRUCTION" if decision.get("action") == "restatement" else
             "INITIAL REVIEW · A-C VERIFIED" if decision["action"] == "preview" else
             "WEEKLY FACTSHEET")

    def ascii_text(text):
        # Built-in PDF fonts: printable ASCII punctuation, names kept intact.
        return (str(text).replace("→", " to ").replace("—", "-").replace("–", "-")
                .replace("’", "'").replace("·", " / ").replace("×", " x ")
                .replace("–", "-").replace("‑", "-"))

    def st(name, size, colour=INK, bold=False, mono=False, align=TA_LEFT,
           leading=None, space=4, italic=False):
        font = ("Courier-Bold" if bold else "Courier") if mono else (
            "Helvetica-Oblique" if italic else ("Helvetica-Bold" if bold else "Helvetica"))
        return ParagraphStyle(name, fontName=font, fontSize=size,
                              leading=leading or size * 1.35, textColor=colour,
                              alignment=align, spaceBefore=0, spaceAfter=space)

    body = st("body", 9, INK, space=6)
    note = st("note", 7.5, FAINT, space=4)
    lead = st("lead", 10, INK, leading=14, space=8)

    def p(text, style=None):
        return Paragraph(escape(ascii_text(text)), style or body)

    def cell(text, colour=INK, size=8.5, bold=False, mono=False, align=TA_LEFT):
        return Paragraph(escape(ascii_text(text)),
                         st("c", size, colour, bold=bold, mono=mono, align=align, space=0))

    def section(title, sub=None):
        rule = Table([[""]], colWidths=[width], rowHeights=[0.5], style=TableStyle([
            ("LINEABOVE", (0, 0), (-1, 0), 0.5, STRONG),
            ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))
        # A heading never ends a page: on the restated edition "01 / The week
        # in numbers" printed alone under the correction table (2026-11-01).
        out = [CondPageBreak(90),
               Paragraph(escape(ascii_text(title.upper())), st("s", 10, INK, bold=True, space=1))]
        if sub:
            out.append(Paragraph(escape(ascii_text(sub)), st("ss", 8, FAINT, italic=True, space=4)))
        return out + [rule, Spacer(1, 4)]

    def grid(rows, widths, align=(), header=True, pad=4):
        style = [("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("TOPPADDING", (0, 0), (-1, -1), pad),
                 ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
                 ("LEFTPADDING", (0, 0), (-1, -1), 6),
                 ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                 ("LINEBELOW", (0, 0), (-1, -1), 0.3, BORDER)]
        if header:
            style += [("BACKGROUND", (0, 0), (-1, 0), PANEL),
                      ("LINEBELOW", (0, 0), (-1, 0), 0.5, STRONG)]
        style += [("ALIGN", (c, 0), (c, -1), "RIGHT") for c in align]
        table = Table(rows, colWidths=widths, repeatRows=1 if header else 0, hAlign="LEFT")
        table.setStyle(TableStyle(style))
        return table

    def money(weight):
        # Weights are abstract; a $1.0M book makes them concrete. House rule:
        # every figure of 1,000 or more is comma-grouped.
        return f"${weight * 1_000_000:,.0f}"

    # ---- page furniture -----------------------------------------------
    provenance = f"Sealed release {release['identity'][:12]} / decision {release['anchor']}"

    class Furnished(pdfcanvas.Canvas):
        """Two-pass canvas so the band can print 'Page n of m'."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for number, state in enumerate(self._pages, start=1):
                self.__dict__.update(state)
                page_w, page_h = A4
                self.setFillColor(BAND)
                self.rect(0, page_h - 12 * mm, page_w, 12 * mm, fill=1, stroke=0)
                self.setFillColor(colors.white)
                self.setFont("Helvetica-Bold", 9)
                self.drawString(15 * mm, page_h - 7.6 * mm,
                                f"USD MULTI-STRATEGY ETF PORTFOLIO   ·   {stage}")
                self.setFillColor(colors.HexColor("#c8ccd2"))
                self.setFont("Helvetica", 8)
                self.drawRightString(page_w - 15 * mm, page_h - 7.6 * mm,
                                     f"Decision {release['anchor']}   ·   Page {number} of {total}")
                self.setFillColor(PANEL)
                self.rect(0, 0, page_w, 9 * mm, fill=1, stroke=0)
                self.setStrokeColor(BORDER)
                self.setLineWidth(0.4)
                self.line(0, 9 * mm, page_w, 9 * mm)
                self.setFillColor(FAINT)
                self.setFont("Helvetica", 6.5)
                self.drawString(15 * mm, 4.4 * mm,
                                "Personal research artefact · NOT investment advice · "
                                "Proposed model positions, not executed trades")
                self.drawRightString(page_w - 15 * mm, 4.4 * mm, provenance)
                super().showPage()
            super().save()

    # ---- banners --------------------------------------------------------
    flow = []

    def banner(text, edge, fill):
        return Table([[Paragraph(f"<b>{escape(ascii_text(text))}</b>",
                                 st("b", 9, INK, leading=12, space=0))]],
                     colWidths=[width], style=TableStyle([
                         ("BACKGROUND", (0, 0), (-1, -1), fill),
                         ("LINEBEFORE", (0, 0), (0, -1), 3, edge),
                         ("TOPPADDING", (0, 0), (-1, -1), 9),
                         ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
                         ("LEFTPADDING", (0, 0), (-1, -1), 12),
                         ("RIGHTPADDING", (0, 0), (-1, -1), 12)]))

    if release.get("preview_only") or stats["series"].startswith("synthetic"):
        flow += [banner("NO-SEND PREVIEW - not a new instruction.", BAD,
                        colors.HexColor("#fdeceb")), Spacer(1, 8)]
    if decision.get("action") == "revision":
        flow += [banner(revision_banner(decision), colors.HexColor("#2563eb"),
                        colors.HexColor("#eef4fa")), Spacer(1, 8)]
    if decision.get("action") == "restatement":
        flow += [banner(restatement_banner(decision, release), WARN,
                        colors.HexColor("#fff7ea")), Spacer(1, 8)]
        fixes = correction_rows(decision, release)
        if fixes:
            table = grid([[cell("POSITION", FAINT, 7.5, bold=True),
                           cell("SENT", FAINT, 7.5, bold=True, align=TA_RIGHT),
                           cell("CORRECTED", FAINT, 7.5, bold=True, align=TA_RIGHT),
                           cell("TARGET", FAINT, 7.5, bold=True, align=TA_RIGHT)],
                          *[[[cell(name, INK, 8.5),
                              cell(f"Strategy {sleeve} / {NAMES.get(sleeve, sleeve)}", SOFT, 7.5)],
                             cell(change_or_none(sent), SOFT, 8.5, mono=True, align=TA_RIGHT),
                             cell(change_or_none(now), GOOD if now > 0 else BAD if now < 0 else SOFT, 8.5,
                                  bold=True, mono=True, align=TA_RIGHT),
                             cell(pct(target), INK, 8.5, mono=True, align=TA_RIGHT)]
                            for sleeve, name, sent, now, target in fixes]],
                         [width - 210, 66, 78, 66], align=(1, 2, 3), pad=3)
            table.setStyle(TableStyle([("LINEBEFORE", (0, i), (0, i), 3,
                                        _sleeve_hex(house, row[0]))
                                       for i, row in enumerate(fixes, start=1)]))
            flow += [table, Spacer(1, 10)]
    flow += [Paragraph(escape(ascii_text(v["wording"]["heading"])),
                       st("t", 17, INK, bold=True, leading=21, space=3)),
             p(v["wording"]["difference"], st("d", 9, SOFT, space=10))]
    # Same sentence in the attachment, for the same reason.
    if v["wording"].get("core_status"):
        flow.insert(len(flow) - 1,
                    p(v["wording"]["core_status"], st("c", 9, SOFT, space=6)))

    # ---- 01 the week ----------------------------------------------------
    flow += section("01 / The week in numbers",
                    f"Model valuation {stats['as_of']}; week {stats['wtd_start']} to {stats['as_of']}. "
                    "Proposed trades are not included.")
    if decision["d_hold"]:
        flow += [banner("Performance is provisional while D data is incomplete. Full-portfolio "
                        "figures may change when D completes. " + v["wording"].get("core_status", ""),
                        WARN, colors.HexColor("#fff7ea")), Spacer(1, 8)]
    tiles = []
    for key, label in (("WTD", "THIS WEEK"), ("YTD", "YEAR TO DATE"), ("1Y", "ONE YEAR"),
                       ("Sharpe", "SHARPE"), ("Max drawdown", "MAX DRAWDOWN")):
        value = stats["values"].get(key)
        if key == "Sharpe":
            text, colour = ("Unavailable" if value is None else f"{value:.2f}"), INK
        else:
            text = "Unavailable" if value is None else pct(value, True)
            colour = SOFT if value is None else (GOOD if value > 0 else BAD if value < 0 else SOFT)
        tiles.append(Table([[cell(label, FAINT, 7.5, bold=True)],
                            [cell(text, colour, 17 if value is not None else 10, bold=True)]],
                           colWidths=[width / 5 - 10], style=TableStyle([
                               ("LEFTPADDING", (0, 0), (-1, -1), 9),
                               ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                               ("TOPPADDING", (0, 0), (0, 0), 2),
                               ("BOTTOMPADDING", (0, 0), (0, 0), 3),
                               ("TOPPADDING", (0, 1), (0, 1), 0),
                               ("BOTTOMPADDING", (0, 1), (0, 1), 2)])))
    flow.append(Table([tiles], colWidths=[width / 5] * 5, style=TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), PANEL), ("BOX", (0, 0), (-1, -1), 0.6, BORDER),
        ("LINEAFTER", (0, 0), (-2, -1), 0.6, BORDER), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 9)])))
    flow += [Spacer(1, 4),
             p("YTD anchors to the prior year-end close; one year is the trailing calendar year. "
               "Sharpe and maximum drawdown cover the full deployed-model history.", note)]

    # ---- portfolio state, before the charts that explain it ----------
    gate_on = overlay["gate_on"]
    cards = [("PORTFOLIO BREADTH GATE", "RISK OFF" if gate_on else "RISK ON", BAD if gate_on else GOOD,
              f"Verified to {release['anchor']}"),
             ("EM TILT", "ON" if overlay["tilt_on"] else "OFF",
              colors.HexColor("#2563eb") if overlay["tilt_on"] else SOFT,
              f"{pct(overlay['weights'].get('tilt_nav', 0), dp=1)} of NAV"),
             ("TARGET BLEND", " / ".join(f"{s['target']*100:.0f}"
                                         for s in v["shifts"] if s["target"]),
              INK, " / ".join(s["sleeve"] for s in v["shifts"] if s["target"]) + ", per cent of NAV")]
    flow += [Spacer(1, 12), Table([[Table([[cell(label, FAINT, 7.5, bold=True)],
                                           [cell(value, colour, 13 if len(value) < 16 else 9, bold=True)],
                                           [cell(sub, SOFT, 7)]],
                                          colWidths=[width / 3 - 10], style=TableStyle([
                                              ("LEFTPADDING", (0, 0), (-1, -1), 9),
                                              ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                                              ("TOPPADDING", (0, 0), (-1, -1), 1),
                                              ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
                                   for label, value, colour, sub in cards]],
                                  colWidths=[width / 3] * 3, style=TableStyle([
                                      ("BACKGROUND", (0, 0), (-1, -1), PANEL),
                                      ("BOX", (0, 0), (-1, -1), 0.6, BORDER),
                                      ("LINEAFTER", (0, 0), (-2, -1), 0.6, BORDER),
                                      ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                      ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                      ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                      ("TOPPADDING", (0, 0), (-1, -1), 9),
                                      ("BOTTOMPADDING", (0, 0), (-1, -1), 9)]))]


    # ---- 02 what changes and why ---------------------------------------
    # No page break: the decision starts on page one, under the numbers and
    # the state that qualify it. That is the order the reader needs it in.
    flow += [Spacer(1, 14)] + section(
        "02 / What changes and why",
        "The portfolio first, then the strategies, then the lines. Held and target are "
        "percentages of total NAV; changes are percentage points.")
    # The count in bold, then one budget sentence. The budgets themselves are
    # in the strategy table directly below, so they are not listed twice.
    flow.append(p(f"{len(v['changed'])} proposed changes  ·  {pct(v['turnover'])} one-way turnover  ·  "
                  f"{v['entries']} new  ·  {v['exits']} closed.", st("leadb", 10, INK, bold=True, leading=14, space=2)))
    flow.append(p("The strategy budgets do not change; every proposed move is a rotation inside a strategy."
                  if v["budgets_held"] else budget_sentence(v), lead))
    flow.append(KeepTogether([grid([[cell("STRATEGY", FAINT, 7.5, bold=True), cell("HELD", FAINT, 7.5, bold=True, align=TA_RIGHT),
                       cell("TARGET", FAINT, 7.5, bold=True, align=TA_RIGHT),
                       cell("NET SHIFT", FAINT, 7.5, bold=True, align=TA_RIGHT),
                       cell("CHANGES", FAINT, 7.5, bold=True, align=TA_RIGHT),
                       cell("$ ON $1.0M", FAINT, 7.5, bold=True, align=TA_RIGHT)],
                      *[[cell(f"{s['sleeve']} · {s['name']}", _sleeve_hex(house, s["sleeve"]), 9, bold=True),
                         cell(pct(s["held"]), SOFT, 8.5, mono=True, align=TA_RIGHT),
                         cell(pct(s["target"]), INK, 8.5, bold=True, mono=True, align=TA_RIGHT),
                         # Within the rounding bound the note calls it rounding, so
                         # print 0.00pp, not "-0.003535pp" wrapped over two lines.
                         cell("0.00pp" if abs(s["net"]) <= MODEL_ROUNDING_NAV else pp(s["net"]),
                              SOFT if abs(s["net"]) <= MODEL_ROUNDING_NAV else (GOOD if s["net"] > 0 else BAD),
                              8.5, mono=True, align=TA_RIGHT),
                         cell(str(len(s["changed"])), SOFT, 8.5, mono=True, align=TA_RIGHT),
                         cell(money(s["target"]), SOFT, 8.5, mono=True, align=TA_RIGHT)]
                        for s in v["shifts"]]],
                     [165, 62, 62, 68, 60, 94], align=(1, 2, 3, 4, 5)),
        p(f"Net shift is the strategy's change in NAV share. A shift within the model rounding "
          f"bound of {pct(MODEL_ROUNDING_NAV)} is rounding, not a budget decision. Dollar column "
          "sizes the proposed weight at full precision for a $1.0M book, so it can differ slightly from the rounded percentage beside it.", note)]))

    if v["changed"]:
        # The table splits under its repeated header rather than moving whole:
        # kept together it jumped to page 2 and left its heading alone on page
        # 1 above half a blank page (2026-11-01). The conditional break keeps
        # the heading with at least its first rows.
        flow += [Spacer(1, 10), CondPageBreak(120)] + section("The largest moves at a glance", None)
        # (section() adds its own smaller break; the larger one here also
        # keeps the table's first rows with the heading.)
        # One row per position with change and target in aligned columns, as
        # in the email; the old "·"-joined sentences wrapped mid-name.
        moves = [[cell(" ", FAINT, 7.5), cell("POSITION", FAINT, 7.5, bold=True),
                  cell("CHANGE", FAINT, 7.5, bold=True, align=TA_RIGHT),
                  cell("TARGET", FAINT, 7.5, bold=True, align=TA_RIGHT)]]
        spans = []
        for label, rows_ in (("INCREASED", v["increases"][:3]), ("REDUCED", v["reductions"][:3]),
                             ("ENTERS", v["entering"]), ("EXITS", v["exiting"])):
            for i, r in enumerate(rows_):
                moves.append([cell(label if i == 0 else " ", FAINT, 7.5, bold=True),
                              [cell(f"{r['traded']}  {display_label(r['etf'], release)}", INK, 8.5),
                               cell(row_context(r, book), SOFT, 7.5)],
                              cell(pp(r["delta"]), GOOD if r["delta"] > 0 else BAD, 8.5, bold=True,
                                   mono=True, align=TA_RIGHT),
                              cell(pct(r["target"]), INK, 8.5, mono=True, align=TA_RIGHT)])
        edges = v["entering"] + v["exiting"]
        if edges and all(max(r["held"], r["target"]) < MATERIAL_NAV for r in edges):
            moves.append([cell(" ", FAINT, 7.5),
                          cell(f"Every entry and exit is below {pct(MATERIAL_NAV, dp=1)} of NAV: "
                               "ranking-tail positions, not a change of stance.", SOFT, 8), "", ""])
            spans.append(len(moves) - 1)
        moves.append([cell("UNCHANGED", FAINT, 7.5, bold=True),
                      cell(unchanged_sentence(v, book), INK, 8.5), "", ""])
        spans.append(len(moves) - 1)
        table = grid(moves, [70, width - 190, 60, 60], align=(2, 3), pad=4)
        table.setStyle(TableStyle([("SPAN", (1, r), (3, r)) for r in spans]))
        flow.append(table)
        for shift in v["shifts"]:
            quiet = no_change_story(shift, release)
            if not shift["changed"] and not quiet:
                continue
            record = sleeve_record(book, shift["sleeve"])
            overlay_sleeve = shift["sleeve"] in OVERLAY_SLEEVES
            name, suffix, _signed = signal_terms(record)
            head = ("Basis" if overlay_sleeve else
                    "Signal: " + name + (f" ({'percentage points' if suffix == 'pp' else 'per cent'})"
                                         if suffix else ""))
            story = sleeve_story(shift, release) or quiet
            colour = _sleeve_hex(house, shift["sleeve"])
            block = [Spacer(1, 12),
                     Table([[cell(group_heading(shift, book, decision), INK, 9.5, bold=True)]],
                           colWidths=[width], style=TableStyle([
                               ("LINEBEFORE", (0, 0), (0, -1), 3, colors.HexColor(colour)),
                               ("BACKGROUND", (0, 0), (-1, -1), PANEL),
                               ("LEFTPADDING", (0, 0), (-1, -1), 10),
                               ("TOPPADDING", (0, 0), (-1, -1), 6),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))]
            if story:
                block += [Spacer(1, 3), p(story, note)]
            if not shift["changed"]:
                flow.append(KeepTogether(block))
                continue
            rows = [[cell("ACTION", FAINT, 7.5, bold=True), cell("POSITION", FAINT, 7.5, bold=True),
                     cell("HELD", FAINT, 7.5, bold=True, align=TA_RIGHT),
                     cell("TARGET", FAINT, 7.5, bold=True, align=TA_RIGHT),
                     cell("CHANGE", FAINT, 7.5, bold=True, align=TA_RIGHT),
                     cell(head.upper(), FAINT, 7.5, bold=True)]]
            for row in shift["changed"]:
                action = action_of(row)
                rows.append([
                    cell(ACTION_WORDS.get(action, action).upper(),
                         {"ENTER": GOOD, "EXIT": BAD}.get(action, WARN), 7.5, bold=True),
                    cell(f"{row['traded']}  {display_label(row['etf'], release)}", INK, 8.5),
                    cell(pct(row["held"]), SOFT, 8.5, mono=True, align=TA_RIGHT),
                    cell(pct(row["target"]), INK, 8.5, bold=True, mono=True, align=TA_RIGHT),
                    cell(pp(row["delta"]), GOOD if row["delta"] > 0 else BAD, 8.5, bold=True,
                         mono=True, align=TA_RIGHT),
                    cell("Verified portfolio overlay allocation" if overlay_sleeve else
                         "Portfolio-risk adjustment only" if row.get("risk_adjustment") else
                         line_evidence(row, book), SOFT, 7.5)])
            block.append(grid(rows, [52, 150, 48, 50, 54, width - 354], align=(2, 3, 4)))
            # A strategy's coloured chip, its driver and its lines are one
            # unit: a heading stranded at the foot of a page is the defect
            # this whole section exists to remove.
            flow.append(KeepTogether(block))
        scheme = sizing_note(v["shifts"], book)
        if scheme:
            flow.append(p(scheme, note))
    else:
        flow.append(p("No position changes."))
    if decision["d_hold"]:
        flow += [Spacer(1, 10), banner("Strategy D · HOLD. " + v["wording"]["d_instruction"]
                                       + " No Thursday-close substitute or new D ranking is used.",
                                       WARN, colors.HexColor("#fff7ea"))]
    else:
        flow.append(p("Strategy D: " + v["wording"]["d_instruction"], body))

    # ---- 03 holding moves ------------------------------------------------
    # ---- 03 performance and what moved it -------------------------------
    # The charts sit behind the decision, not in front of it: this factsheet
    # exists to get orders reviewed, and section 02 is the thing to read first.
    # Flows rather than breaks: each block below is a KeepTogether unit, so
    # letting them fill the page cannot strand a header from its figure.
    # The section heading travels with its first chart: on 2026-09-25 it was
    # left alone at the foot of page 2 with the chart overleaf.
    head03 = [Spacer(1, 14)] + section(
        "03 / Performance and what moved it",
        "Model results, not broker execution records.")
    curve = equity_chart(ctx, width)
    if curve is not None:
        flow.append(KeepTogether(head03 + section(
            "Deployed-model path", "Growth from the start of the deployed history, with its "
            "drawdown beneath. The same history Sharpe and maximum drawdown describe.") + [curve]))
    else:
        flow += head03
    chart = sleeve_contribution_chart(ctx, width)
    if chart is not None:
        residual = (pp(ctx["residual"]) if ctx.get("residual") is not None
                    else "unavailable because endpoint coverage is incomplete")
        flow.append(KeepTogether([Spacer(1, 10)] + section(
            "What drove this week", "Decision-date sleeve allocation x sleeve model return over the "
            "exact weekly window. An approximation, not realised attribution.") + [chart,
            p(f"Difference from the blend: {residual}. No missing endpoint is filled. "
              f"{inactive_overlays(book)}", note)]))
    else:
        flow.append(p("Return-driver detail is unavailable in this snapshot.", note))
    if ctx.get("holding_returns"):
        moves = holding_move_chart(ctx, width, labels=release.get("labels"))
        block = [Spacer(1, 10)] + section(
            "Holding moves over the same week",
            f"{ctx['start']} to {ctx['end']}. Quote and proxy returns, not portfolio contributions. "
            "Held weights identify exposure, not weights held throughout the window. Europe FX is not added.")
        if moves is not None:
            block += [moves, Spacer(1, 8)]
        flow.append(KeepTogether(block))
        # The table and its note are one unit: a header and a single row left
        # at the foot of a page, with the rest overleaf, is the defect this
        # removes. KeepTogether still splits a table longer than a page.
        flow.append(KeepTogether([grid([[cell("FUND / PRICE PROXY", FAINT, 7.5, bold=True),
                           cell("STRATEGY", FAINT, 7.5, bold=True),
                           cell("MODEL-HELD", FAINT, 7.5, bold=True, align=TA_RIGHT),
                           cell("WEEK MOVE", FAINT, 7.5, bold=True, align=TA_RIGHT)],
                          *[[cell(f"{position_name(r, release)} / {r['price_key']}", INK, 8.5),
                             cell(r["sleeve"], _sleeve_hex(house, r["sleeve"]), 8.5, bold=True),
                             cell(pct(r["held"]), SOFT, 8.5, mono=True, align=TA_RIGHT),
                             cell(pct(r["ret"], True) if r["ret"] is not None else "Unavailable",
                                  SOFT if r["ret"] is None else (GOOD if r["ret"] > 0 else BAD),
                                  8.5, bold=r["ret"] is not None, mono=True, align=TA_RIGHT)]
                            for r in sorted(ctx["holding_returns"],
                                            key=lambda r: (r["ret"] is None, -(r["ret"] or 0)))]],
                         [width - 240, 70, 82, 88], align=(2, 3), pad=2.5),
            p("All held lines are shown; a line without both exact weekly endpoints reads "
              "Unavailable and is never filled. The chart shows the largest moves only.", note)]))

    # ---- 04 complete book ------------------------------------------------
    flow += [PageBreak()] + section(
        "04 / Complete proposed book",
        "Model-held baseline, not broker holdings. Targets are for the next fill, not trades already "
        "completed. Exit lines remain visible at zero target weight. An instrument held by more "
        "than one strategy is one line at the combined weight.")
    flow.append(KeepTogether([grid([[cell("TRADING TICKER", FAINT, 7.5, bold=True), cell("FUND", FAINT, 7.5, bold=True),
                       cell("STR", FAINT, 7.5, bold=True),
                       cell("HELD", FAINT, 7.5, bold=True, align=TA_RIGHT),
                       cell("TARGET", FAINT, 7.5, bold=True, align=TA_RIGHT),
                       cell("CHANGE", FAINT, 7.5, bold=True, align=TA_RIGHT),
                       cell("$ ON $1.0M", FAINT, 7.5, bold=True, align=TA_RIGHT)],
                      *[[cell(r["traded"], INK, 8.5, bold=True, mono=True),
                         [cell(display_label(r["etf"], release), SOFT, 8.5)]
                         + ([cell(listing_note(r), SOFT, 7.5)] if listing_note(r) else [])
                         + ([cell(f"Target by strategy: {r['split']}", SOFT, 7.5)] if r["split"] else []),
                         cell("+".join(r["sleeves"]),
                              _sleeve_hex(house, r["sleeves"][0]) if len(r["sleeves"]) == 1 else INK,
                              8.5, bold=True),
                         cell(pct(r["held"]), SOFT, 8.5, mono=True, align=TA_RIGHT),
                         cell(pct(r["target"]), INK, 8.5, bold=True, mono=True, align=TA_RIGHT),
                         cell(pp(r["delta"]),
                              SOFT if abs(r["delta"]) <= CHANGE_EPSILON else (GOOD if r["delta"] > 0 else BAD),
                              8.5, mono=True, align=TA_RIGHT),
                         cell(money(r["target"]), SOFT, 8.5, mono=True, align=TA_RIGHT)]
                        for r in book_by_instrument(v["rows"])]],
                     [56, width - 394, 34, 60, 62, 68, 84], align=(3, 4, 5, 6)),
        p(f"Explicit non-trading rounding residual: {book.get('rounding_residual_nav', 0):.8f} NAV. "
          "It is not a cash leg or an order. The dollar column sizes the proposed weights for a "
          "$1.0M book at full precision, so it can differ slightly from the rounded percentage beside it; it is arithmetic on the weight, not an order value.", note)]))

    # ---- 05 readiness ----------------------------------------------------
    flow += [PageBreak()] + section(
        "05 / Readiness, timing and provenance",
        "Venue-specific dates. An email review checkpoint is not an order cutoff.")
    ready_rows = [[cell("STRATEGY", FAINT, 7.5, bold=True), cell("STATUS", FAINT, 7.5, bold=True),
                   cell("OBSERVED", FAINT, 7.5, bold=True), cell("REQUIRED", FAINT, 7.5, bold=True),
                   cell("PROPOSED FILL", FAINT, 7.5, bold=True)]]
    for s in book["sleeves"]:
        ready = s["status"] == "READY"
        ready_rows.append([
            cell(f"{s['sleeve']} · {NAMES[s['sleeve']]}", _sleeve_hex(house, s["sleeve"]), 9, bold=True),
            cell(s["status"], GOOD if ready else WARN, 8.5, bold=True),
            cell(s["decision_session"], SOFT, 8.5, mono=True),
            cell(s["decision_session_for_fill"], SOFT, 8.5, mono=True),
            cell(f"{long_date(s['fill_date'])}, {s['venue']}", INK, 8.5)])
    flow.append(KeepTogether([grid(ready_rows, [150, 62, 82, 82, width - 376])]))
    for s in book["sleeves"]:
        if s["status"] == "HOLD":
            flow.append(p("No Thursday substitution or new ranking for " + s["sleeve"] + ". "
                          + (s.get("reason") or "Data pending."), note))
    if ctx.get("watchlist"):
        flow += [Spacer(1, 10)] + section("Recorded rule thresholds", None)
        flow.extend(p(text) for text in ctx["watchlist"])
    flow += [Spacer(1, 10)] + section("Provenance", None)
    flow.append(grid([[cell(k, FAINT, 7.5, bold=True), cell(value, SOFT, 8, mono=mono)]
                      for k, value, mono in (
                          ("PERFORMANCE SERIES", stats["series"], True),
                          ("SEALED RELEASE", release["identity"], True),
                          ("MODEL-HELD BASELINE", release["basis"]["model_as_of"], True),
                          ("PORTFOLIO BREADTH GATE", "RISK OFF" if gate_on else "RISK ON", False),
                          ("EM TILT", "ON" if overlay["tilt_on"] else "OFF", False))],
                     [150, width - 150], header=False))
    flow.append(Spacer(1, 8))
    flow.append(p(DISCLAIMER, note))

    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, rightMargin=15 * mm, leftMargin=15 * mm,
                            topMargin=18 * mm, bottomMargin=14 * mm,
                            title="Verified weekly portfolio factsheet",
                            author="Portfolio research", invariant=1)
    doc.build(flow, canvasmaker=Furnished)
    return output.getvalue()
