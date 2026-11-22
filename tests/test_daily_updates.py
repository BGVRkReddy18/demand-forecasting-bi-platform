"""The app keeps itself current: one more day of data every night, past unchanged."""
import json
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from forecastiq import config as C
from forecastiq.data import generate
from forecastiq.store import NAMES, load_local, load_remote, make_bundle


def test_the_past_never_changes():
    """Running the simulator later only adds days; every earlier day stays identical."""
    a = generate(end="2026-10-31")["sales"]
    b = generate(end="2026-12-31")["sales"]
    m = a.merge(b, on=["series_id", "date"], suffixes=("_a", "_b"))
    assert len(m) == len(a)
    assert (m.units_a == m.units_b).all() and (m.price_a == m.price_b).all()
    assert b.date.max() == pd.Timestamp("2026-12-31")


def test_planned_prices_become_history():
    """What was 'future' (planned prices, promotions) is what later shows up as history."""
    fut = generate(end="2026-10-31")["future"]
    later = generate(end="2026-11-30")["sales"]
    m = fut.merge(later, on=["series_id", "date"], suffixes=("_plan", "_actual"))
    assert len(m) == len(fut) and (m.price_plan == m.price_actual).all() and (m.promo_plan == m.promo_actual).all()


def test_history_continues_smoothly_into_new_years():
    s = generate(end="2027-12-31")["sales"]
    daily = s.groupby("date").units.sum()
    before = daily["2026-10-01":"2026-11-28"].mean()
    after = daily["2026-11-29":"2027-01-31"].mean()
    assert 0.8 < after / before < 1.25                       # no jump where the blocks meet
    diwali_week = s[s.days_from_major.between(-7, 0) & (s.date.dt.year == 2027)].units.mean()
    assert diwali_week > 1.3 * s.units.mean()                 # festivals keep working in later years


def test_end_defaults_to_yesterday_in_india(monkeypatch):
    monkeypatch.delenv("FORECASTIQ_END", raising=False)
    yesterday = datetime.now(C.IST).date() - timedelta(days=1)
    assert C.default_end() == str(min(yesterday, date.fromisoformat(C.SIM_END) - timedelta(days=C.HORIZON)))
    monkeypatch.setenv("FORECASTIQ_END", "2027-05-01")
    assert C.default_end() == "2027-05-01"


def test_festival_calendar_covers_the_simulation():
    years = {pd.Timestamp(d).year for d in C.HOLIDAYS["Diwali"]}
    assert set(range(2024, pd.Timestamp(C.SIM_END).year + 1)) <= years


def test_bundle_round_trip(tmp_path):
    out = make_bundle(out=tmp_path / "bundle.json.gz")
    data = load_remote(out.as_uri())
    assert set(NAMES) <= set(data) and data["meta"] == load_local()["meta"]


def test_app_switches_to_newer_results(tmp_path, monkeypatch, client):
    import app as web

    data = load_local()
    data["meta"] = dict(data["meta"], data_end="2099-01-01", generated_at="2099-01-01 00:00 UTC")
    folder = tmp_path / "newer"
    folder.mkdir()
    for n in NAMES:
        (folder / f"{n}.json").write_text(json.dumps(data[n]))
    bundle = make_bundle(folder, tmp_path / "newer.json.gz")
    monkeypatch.setenv("ARTIFACTS_URL", bundle.as_uri())
    try:
        assert web.refresh_if_newer() is True
        assert client.get("/api/health").json["data_end"] == "2099-01-01"
        assert web.refresh_if_newer() is False                 # same results: no switch
    finally:
        monkeypatch.delenv("ARTIFACTS_URL")
        web.load_artifacts()


def test_broken_download_keeps_current_results(monkeypatch, client):
    import app as web

    before = client.get("/api/health").json["data_end"]
    monkeypatch.setenv("ARTIFACTS_URL", "file:///does/not/exist.json.gz")
    assert web.refresh_if_newer() is False
    assert client.get("/api/health").json["data_end"] == before


def test_history_endpoint_adds_up(client):
    meta = client.get("/api/meta").json
    total = client.get("/api/history?node=total:All stores").json
    days = (pd.Timestamp(total["end"]) - pd.Timestamp(total["start"])).days + 1
    assert len(total["units"]) == len(total["revenue"]) == days
    parts = sum(np.array(client.get("/api/history?node=category:" + c.replace("&", "%26")).json["units"])
                for c in meta["categories"])
    assert (parts == np.array(total["units"])).all()
    assert client.get("/api/history?node=nope").status_code == 404
