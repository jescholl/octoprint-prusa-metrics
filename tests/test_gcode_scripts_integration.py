"""The G-code scripts endpoint against a real running OctoPrint: who may read it, and what
it returns."""

import requests
from test_event_stall_integration import make_rig  # noqa: F401

PATH = "/plugin/prusa_metrics/gcode_scripts"
PAUSE = "{% if pause_position.x is not none %}\nG1 X0 Y0\n{% endif %}"


def _read_only_session(rig):
    """A logged-in session of a new user in OctoPrint's Read-only Access group."""
    user = {"name": "viewer", "password": "viewer-pw", "active": True, "groups": ["readonly"]}
    r = rig.api("POST", "/api/access/users", json=user)
    assert r.ok, r.text
    session = requests.Session()
    session.get(rig.base + "/", timeout=60)  # hands out the CSRF cookie
    csrf = next(c.value for c in session.cookies if c.name.startswith("csrf_token"))
    session.headers["X-CSRF-Token"] = csrf
    login = {"user": "viewer", "pass": "viewer-pw"}
    r = session.post(rig.base + "/api/login", json=login, timeout=30)
    assert r.ok, r.text
    # Not an account that could have read the scripts through the settings anyway.
    assert session.post(rig.base + "/api/settings", json={}, timeout=30).status_code == 403
    return session


def test_read_only_account_sees_scripts_but_anonymous_does_not(make_rig):  # noqa: F811
    rig = make_rig()
    r = rig.api("POST", "/api/settings", json={"scripts": {"gcode": {"afterPrintPaused": PAUSE}}})
    assert r.ok, r.text
    viewer = _read_only_session(rig)

    r = viewer.get(rig.base + PATH, timeout=30)
    assert r.status_code == 200, r.text
    scripts = r.json()["scripts"]
    assert scripts["afterPrintPaused"].strip() == PAUSE  # source, not rendered
    # OctoPrint's built-in scripts, which have no file in the scripts folder.
    assert "M84" in scripts["afterPrintCancelled"]
    assert {"snippets/disable_hotends", "snippets/disable_bed"} <= scripts.keys()

    assert requests.get(rig.base + PATH, timeout=30).status_code == 403
    assert viewer.post(rig.base + PATH, timeout=30).status_code == 405
    # /metrics stays open for Prometheus.
    assert requests.get(rig.base + "/plugin/prusa_metrics/metrics", timeout=30).ok
