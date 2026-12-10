import json
import os
from datetime import datetime

import mf_api
from mf_api import JST, in_maintenance_window


def _cfg(tmp_path):
    p = tmp_path / "m.json"
    p.write_text(json.dumps({"daily": {"start": "01:00", "end": "06:00"},
                             "from": "2026-11-07", "until": "2027-01-05"}), encoding="utf-8")
    return str(p)


def at(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=JST)


def test_window(tmp_path):
    c = _cfg(tmp_path)
    assert in_maintenance_window(at("2026-12-08 01:00"), c)
    assert in_maintenance_window(at("2026-12-08 05:59"), c)
    assert not in_maintenance_window(at("2026-12-08 06:00"), c)
    assert not in_maintenance_window(at("2026-12-08 00:59"), c)
    assert not in_maintenance_window(at("2027-01-06 03:00"), c)
    assert in_maintenance_window(at("2027-01-05 03:00"), c)
    assert not in_maintenance_window(at("2026-11-06 03:00"), c)


def test_missing_config_is_not_window(tmp_path):
    assert not in_maintenance_window(at("2026-12-08 03:00"), str(tmp_path / "none.json"))


def test_request_stops_in_window(monkeypatch):
    monkeypatch.setattr(mf_api, "in_maintenance_window", lambda *a, **k: True)
    called = []
    monkeypatch.setattr(mf_api.urllib.request, "urlopen", lambda *a, **k: called.append(1))
    try:
        mf_api._request("t", "/offices", sleep=lambda s: None)
        assert False, "止まっていない"
    except mf_api.MfMaintenanceWindow as e:
        assert '"status":"maintenance"' in str(e)
    assert not called


def test_bad_config_never_stops_daytime(tmp_path):
    p = tmp_path / "b.json"
    for bad in ('null', '[]', '{"daily": {"start": "1:00", "end": "6:00"}}'):
        p.write_text(bad, encoding="utf-8")
        assert not in_maintenance_window(at("2026-12-08 12:00"), str(p))


def test_example_config_covers_night():
    ex = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mf-maintenance.example.json")
    assert in_maintenance_window(at("2026-12-09 03:00"), ex)
    assert not in_maintenance_window(at("2026-12-09 10:00"), ex)


def test_token_post_stops_in_window(monkeypatch):
    monkeypatch.setattr(mf_api, "in_maintenance_window", lambda *a, **k: True)
    try:
        mf_api._post_form("https://example.invalid", {}, "x")
        assert False
    except mf_api.MfMaintenanceWindow:
        pass
