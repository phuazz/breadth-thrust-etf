"""A stale-cache refusal fails --strict-capture only inside its own component.

2026-09-26: the Saturday core pass failed its pipeline step because five
deployed Europe panels (EXH1, EXH3, EXH9, EXV1, EXV3) had price caches four
sessions old. Core does not refresh Europe caches, so the failure was one core
could never clear by itself.
"""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pipeline
from component_scope import select_panels
from refresh_all import ETFS_ALL

EUROPE = select_panels(ETFS_ALL, "europe")
CORE = select_panels(ETFS_ALL, "core")


def test_fixture_has_both_components():
    assert EUROPE and CORE
    assert "EXV1" in EUROPE and "CSP1" in CORE


def test_core_run_ignores_stale_europe_panels():
    assert not pipeline.stale_cache_fails_capture(EUROPE, "core")


def test_core_run_fails_on_stale_core_panel():
    assert pipeline.stale_cache_fails_capture(EUROPE + [CORE[0]], "core")


def test_europe_run_fails_on_stale_europe_panel():
    assert pipeline.stale_cache_fails_capture([EUROPE[0]], "europe")


def test_europe_run_ignores_stale_core_panel():
    assert not pipeline.stale_cache_fails_capture([CORE[0]], "europe")


def test_full_run_fails_on_either():
    assert pipeline.stale_cache_fails_capture([EUROPE[0]], "all")
    assert pipeline.stale_cache_fails_capture([CORE[0]], "all")


@pytest.mark.parametrize("component", ["all", "core", "europe"])
def test_undeployed_panel_never_fails(component):
    assert not pipeline.stale_cache_fails_capture(["NOT_A_PANEL"], component)


@pytest.mark.parametrize("component", ["all", "core", "europe"])
def test_unnamed_refusal_still_fails(component):
    assert pipeline.stale_cache_fails_capture([], component)


def test_component_read_from_environment(monkeypatch):
    monkeypatch.setenv("BTE_COMPONENT_REFRESH", "core")
    assert not pipeline.stale_cache_fails_capture(EUROPE)
    monkeypatch.delenv("BTE_COMPONENT_REFRESH")
    assert pipeline.stale_cache_fails_capture(EUROPE)


@pytest.mark.parametrize("expected", ["2026-12-01", "2027-01-04"])
def test_daily_capture_requires_verified_release_and_daily_cache(monkeypatch, tmp_path, expected):
    import pandas as pd
    import subprocess
    import postfill_inputs as book
    import build_panel_series as panels
    from datetime import date
    # Python calendar months are 1-indexed.
    day = date.fromisoformat(expected)
    docs = tmp_path / "docs"
    (docs / "panel").mkdir(parents=True)
    for name in ["data_audit.json", *(f"panel/{t}.json" for t in ETFS_ALL)]:
        (docs / name).write_text("{}")
    monkeypatch.setattr(pipeline, "DOCS", docs)
    monkeypatch.setattr(pipeline, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(book, "prepare", lambda *a: ("rev", {"identity": "sealed"}))
    calls = []
    monkeypatch.setattr(book, "verify_fills", lambda *a: calls.append("fills"))
    monkeypatch.setattr(panels, "last_completed_session", lambda now: day)
    monkeypatch.setattr(panels, "_current_roster", lambda t: {"TEST"})
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: calls.append("diff"))
    def read(path):
        calls.append(path.name)
        return pd.DataFrame({"TEST": [100.]}, index=[pd.Timestamp(day)])
    monkeypatch.setattr(pd, "read_parquet", read)
    with pytest.raises(ValueError, match="scope"):
        pipeline.verify_daily_capture("other")
    pipeline.verify_daily_capture("sealed")
    assert calls == ["fills", "prices_cache_csp1.parquet", "diff"]
    monkeypatch.setattr(pd, "read_parquet", lambda p: pd.DataFrame())
    with pytest.raises(ValueError, match="missing daily"):
        pipeline.verify_daily_capture("sealed")
    monkeypatch.setattr(pd, "read_parquet", read)
    (docs / "data_audit.json").write_text("")
    with pytest.raises(ValueError, match="Missing weekly"):
        pipeline.verify_daily_capture("sealed")
