import subprocess
import time

import pytest

pytest.importorskip("flask")

from wiifat.pairing import PairingSession  # noqa: E402
from wiifat.server import create_app  # noqa: E402


class FakeScan:
    def __init__(self):
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True


def completed(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, returncode, stdout, stderr)


def make_runner(devices_outputs, verb_results):
    """bluetoothctl stub: `devices` pops scripted listings, verbs pop results."""
    calls = []

    def runner(args, **kwargs):
        calls.append(args)
        if args[:2] == ["bluetoothctl", "devices"]:
            output = devices_outputs.pop(0) if len(devices_outputs) > 1 else devices_outputs[0]
            return completed(args, 0, output)
        verb = args[1]
        returncode, stdout = verb_results[verb].pop(0)
        return completed(args, returncode, stdout)

    return runner, calls


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.001)
    assert predicate()


def test_pairing_happy_path_tolerates_pair_failure(tmp_path):
    name_file = tmp_path / "event7" / "device" / "name"
    name_file.parent.mkdir(parents=True)
    events = []
    scan = FakeScan()
    runner, calls = make_runner(
        devices_outputs=[
            "",  # not yet known: triggers the scan
            "Device 00:1F:32:AA:BB:CC Nintendo RVL-WBC-01",
        ],
        verb_results={
            "pair": [(1, "Failed to pair: org.bluez.Error.AlreadyExists")],
            "trust": [(0, "trust succeeded")],
            "connect": [(0, "Connection successful")],
        },
    )

    def sleeper(seconds):
        # The driver-bind wait starts after connect; surface the device then.
        if not name_file.exists():
            name_file.write_text("Nintendo Wii Remote Balance Board\n")

    session = PairingSession(
        publish=events.append,
        runner=runner,
        popen=lambda *a, **k: scan,
        input_name_glob=str(tmp_path / "event*" / "device" / "name"),
        sleep=sleeper,
    )
    assert session.start(timeout_s=5) is True
    assert session.start(timeout_s=5) is False  # single-flight
    wait_for(lambda: session.state != "running")

    assert session.state == "done", session.detail
    assert "event7" in session.detail
    assert scan.terminated
    logs = [e["text"] for e in events if e["event"] == "pair-log"]
    assert any("SYNC" in line for line in logs)
    assert any("Found board at 00:1F:32:AA:BB:CC" in line for line in logs)
    assert any("AlreadyExists" in line for line in logs)
    verbs = [args[1] for args in calls if args[0] == "bluetoothctl"]
    assert verbs.count("pair") == 1
    assert verbs.count("trust") == 1
    assert verbs.count("connect") == 1


def test_pairing_connect_failure_mentions_bluez_knob(tmp_path):
    events = []
    runner, _ = make_runner(
        devices_outputs=["Device 00:1F:32:AA:BB:CC Nintendo RVL-WBC-01"],
        verb_results={
            "pair": [(0, "")],
            "trust": [(0, "")],
            "connect": [(1, "Failed to connect: org.bluez.Error.Failed")],
        },
    )
    session = PairingSession(
        publish=events.append,
        runner=runner,
        popen=lambda *a, **k: FakeScan(),
        input_name_glob=str(tmp_path / "none*"),
        sleep=lambda seconds: None,
    )
    assert session.start(timeout_s=5)
    wait_for(lambda: session.state != "running")
    assert session.state == "failed"
    assert "ClassicBondedOnly" in session.detail


def test_pairing_scan_timeout_fails(tmp_path):
    events = []
    runner, _ = make_runner(devices_outputs=[""], verb_results={})
    session = PairingSession(
        publish=events.append,
        runner=runner,
        popen=lambda *a, **k: FakeScan(),
        input_name_glob=str(tmp_path / "none*"),
        sleep=lambda seconds: None,
    )
    assert session.start(timeout_s=3)
    wait_for(lambda: session.state != "running")
    assert session.state == "failed"
    assert "Timed out" in session.detail


def test_monitor_mode_reserves_and_releases_gate(tmp_path):
    app = create_app(
        str(tmp_path / "monitor.sqlite3"), config_path=str(tmp_path / "cal.json")
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    extension = app.extensions["wiifat"]
    gate = extension["calibration_gate"]
    session = extension["calibration_session"]

    page = client.get("/calibrate")
    assert b"Start pairing" in page.data
    assert b"Start readout" in page.data

    assert client.post("/monitor/start").status_code == 204
    assert gate.active
    assert session.state == "monitor"
    assert client.post("/monitor/start").status_code == 409
    # Frames stream to the page while monitoring.
    published = []
    session._publish_cb = lambda event: published.append(event)
    gate.feed(1.0, {"top-left": 1.0, "top-right": 2.0, "bottom-left": 3.0, "bottom-right": 4.0})
    assert any(event["event"] == "frame" for event in published)

    assert client.post("/monitor/stop").status_code == 204
    assert not gate.active
    assert session.state == "idle"

    # A calibration can start directly from monitor mode.
    assert client.post("/monitor/start").status_code == 204
    assert client.post("/calibrate/start", data={"rounds": "1"}).status_code == 204
    assert session.state == "running"
    assert gate.active
    client.post("/calibrate/cancel")
    deadline = time.monotonic() + 5.0
    while session.state == "running" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert session.state == "cancelled"
    assert not gate.active
