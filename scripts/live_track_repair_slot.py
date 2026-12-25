"""Repair slot for the daily live track: dispatch the mark-to-market run when,
and only when, the committed series is behind the NYSE calendar.

The 05:30 Singapore daily job can arrive during the vendor rebuild.
A morning probe checks a disposable mark using the normal pricing code.
Only a verified close can request the full guarded publisher. The late
backstop retains the original recovery and operator warning behaviour.
Manual checks are read-only unless explicitly forced by the operator.

Python datetime months are 1-indexed (January = 1).
"""

from __future__ import annotations

import argparse
import os
import sys
import subprocess
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_capture_integrity as cci  # noqa: E402
from nyse_sessions import last_completed_session  # noqa: E402

# Set by the workflow from its `force` input: dispatch regardless of the
# verdict, to prove the plumbing once. Costs one full publish.
FORCE_ENV = "LIVE_TRACK_REPAIR_FORCE"


def live_verdict(expected: date, data_dir: Path | None = None) -> dict:
    """check_capture_integrity's own verdict on the committed live track."""
    label, fname, dpath, epath, apath = cci.TARGETS["live"]
    return cci.evaluate_target(label, (data_dir or cci.DATA_DIR) / fname,
                               dpath, epath, expected, anchor_path=apath)


def decide(verdict: dict, force: bool = False) -> tuple[bool, str]:
    """(dispatch, reason). Any verdict other than ok dispatches: warn is the
    withheld-bar case this slot exists for; fail is a corrupt or unreadable
    committed file, which the daily job rewrites from the anchor and then
    judges under its own 2-session threshold, loudly."""
    if force:
        return True, "forced by the operator (plumbing test)"
    if verdict["status"] == "ok":
        return False, "committed series already reaches the last completed session"
    return True, f"committed series {verdict['status']}: {verdict['evidence']}"


def probe_close(expected: date, data_dir: Path) -> bool:
    """Never touch the booked series or promote the probe as a publication."""
    script = Path(__file__).resolve().with_name("mark_to_market_live.py")
    with tempfile.TemporaryDirectory(dir=data_dir) as temp:
        path = Path(temp).resolve() / "live_track.json"
        subprocess.run([sys.executable, str(script), "--out", str(path)],
                       check=True, timeout=240)
        result = live_verdict(expected, path.parent)
        print(result["evidence"])
        if result["status"] == "fail":
            raise ValueError("Invalid candidate close")
        return result["status"] == "ok"


def main(argv: list[str] | None = None, *, data_dir: Path | None = None,
         now_utc: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true",
                        help="dispatch even if the committed series is current")
    parser.add_argument("--probe", action="store_true", help="Check pricing without publishing")
    args = parser.parse_args(argv)
    force = (args.force
             or os.environ.get(FORCE_ENV, "").strip().lower() == "true")

    expected = last_completed_session(now_utc or datetime.now(timezone.utc))
    verdict = live_verdict(expected, data_dir)
    if args.probe:
        ready = verdict["status"] != "ok" and probe_close(expected, data_dir or cci.DATA_DIR)
        detail = f"Candidate ready for guarded refresh through {expected}: {ready}"
        print(detail)
        cci.write_github_output({"ready": str(ready).lower()}, detail)
        return 0

    dispatch, reason = decide(verdict, force)
    detail = "\n".join([
        f"expected last completed NYSE session: {expected.isoformat()}",
        f"{verdict['status'].upper():5s} {verdict['label']}: {verdict['evidence']}",
        ("DISPATCH daily_live_track.yml - " if dispatch else "SKIP - ") + reason,
    ])
    print(detail)
    cci.write_github_output({"dispatch": "true" if dispatch else "false",
                             "summary": reason}, detail)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
