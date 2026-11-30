"""config.yaml must mirror settings.DEFAULTS exactly (the app also runs outside HA on the defaults)."""
import collections
import os

import yaml

from settings import DEFAULTS

CONFIG = os.path.join(os.path.dirname(__file__), "..", "config.yaml")


class _NoDuplicates(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    keys = [loader.construct_object(k) for k, _ in node.value]
    dups = [k for k, n in collections.Counter(keys).items() if n > 1]
    assert not dups, f"duplicate keys in config.yaml: {dups}"
    return loader.construct_mapping(node, deep)


_NoDuplicates.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def test_options_mirror_defaults_and_every_option_has_a_schema():
    with open(CONFIG) as f:
        cfg = yaml.load(f, _NoDuplicates)
    assert cfg["options"] == DEFAULTS
    assert set(cfg["options"]) == set(cfg["schema"])


# ---- options that differ, and the car reset (0.42.0) ---------------------------------------------
def test_changed_options_and_the_car_reset_payload():
    from settings import CAR_RESET_KEYS, DEFAULTS, car_reset_payload, changed_options
    stored = {**DEFAULTS, "car_one_session": False, "car_one_session_max_dkk": 1.0, "car_min_start_pct": 40,
              "car_device_id": "abc", "car_soc_entity": "sensor.x", "battery_capacity_kwh": 7.5,
              "car_refresh_test": True, "car_pnc_test": True, "car_battery_kwh": 106.0}
    changed = {c["key"]: c for c in changed_options(stored)}
    assert set(changed) == {"car_one_session", "car_one_session_max_dkk", "car_min_start_pct", "car_device_id",
                            "car_soc_entity", "battery_capacity_kwh", "car_refresh_test", "car_pnc_test", "car_battery_kwh"}
    assert changed["car_one_session"]["car"] and not changed["car_device_id"]["car"]
    assert not changed["car_soc_entity"]["car"] and not changed["car_battery_kwh"]["car"]
    assert list(changed_options(stored))[0]["car"]                       # the car's options first
    payload, keys = car_reset_payload(stored)
    assert set(keys) == {"car_one_session", "car_one_session_max_dkk", "car_min_start_pct", "car_refresh_test", "car_pnc_test"}
    assert payload["car_one_session"] is True and payload["car_min_start_pct"] == DEFAULTS["car_min_start_pct"]
    assert payload["car_device_id"] == "abc" and payload["battery_capacity_kwh"] == 7.5 and payload["car_battery_kwh"] == 106.0
    assert "charger_restart_with_pnc" in CAR_RESET_KEYS and "car_enabled" not in CAR_RESET_KEYS
    assert changed_options(DEFAULTS) == []


def test_reset_endpoint_writes_the_whole_options_through_supervisor_and_restarts(tmp_path, monkeypatch):
    import json

    import requests
    from fastapi.testclient import TestClient

    import main
    import settings
    from settings import DEFAULTS
    f = tmp_path / "options.json"
    f.write_text(json.dumps({**DEFAULTS, "car_one_session": False, "car_device_id": "abc"}))
    monkeypatch.setattr(settings, "OPTIONS_FILE", str(f))
    monkeypatch.setattr(settings.stored_options, "__defaults__", (str(f),))
    calls = []

    class R:
        def __init__(self, code):
            self.status_code, self.text = code, "error text"

    def post(url, json=None, headers=None, timeout=None):
        calls.append((url, json))
        return R(200)
    monkeypatch.setattr(requests, "post", post)
    client = TestClient(main.app)
    assert client.get("/api/options/changed").json()["car_reset"] == ["car_one_session"]
    r = client.post("/api/options/reset_car").json()
    assert r == {"reset": ["car_one_session"], "restarting": True}
    assert calls[0][0].endswith("/addons/self/options") and calls[0][1]["options"]["car_one_session"] is True
    assert calls[0][1]["options"]["car_device_id"] == "abc" and calls[1][0].endswith("/addons/self/restart")
    monkeypatch.setattr(requests, "post", lambda url, json=None, headers=None, timeout=None: R(403))
    r = client.post("/api/options/reset_car")
    assert r.status_code == 502 and "403" in r.json()["detail"]
