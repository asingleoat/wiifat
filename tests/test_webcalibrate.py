import threading
import time

import pytest

pytest.importorskip("flask")

from dataclasses import replace  # noqa: E402

from wiifat.calibration import (  # noqa: E402
    CORNERS,
    Calibration,
    load_calibration,
    save_calibration,
)
from wiifat.db import Database  # noqa: E402
from wiifat.scale import CalibrationGate, run as scale_run  # noqa: E402
from wiifat.server import create_app  # noqa: E402
from wiifat.webcalibrate import (  # noqa: E402
    PROMPT_CONFIRM,
    PROMPT_CONTINUE,
    PROMPT_NUMBER,
    classify_prompt,
)


GAINS = dict(zip(CORNERS, (0.97, 1.04, 1.00, 0.95)))
OFFSETS = dict(zip(CORNERS, (2.1, 0.6, 0.3, -0.55)))
JUG_LOADS = (1.5, 1.5, 1.5, 1.5)
ADDITIONS = (
    (2.0, 1.5, 1.5, 1.5),
    (1.5, 2.0, 1.5, 1.5),
    (1.5, 1.5, 2.0, 1.5),
    (1.5, 1.5, 1.5, 2.0),
)


def raw_readings(loads, offsets=OFFSETS):
    return {
        corner: max(GAINS[corner] * load + offsets[corner], 0.0)
        for corner, load in zip(CORNERS, loads)
    }


def protocol_frames():
    """A clean one-round protocol: every capture engages all four cells."""
    frames = []
    timestamp = 50_000.0

    def stable_block(loads, seconds=2.5):
        nonlocal timestamp
        readings = raw_readings(loads)
        for _ in range(int(seconds * 70) + 1):
            frames.append((timestamp, readings))
            timestamp += 1 / 70

    stable_block((0.0, 0.0, 0.0, 0.0))
    stable_block(JUG_LOADS)
    for addition in ADDITIONS:
        stable_block(JUG_LOADS)
        stable_block(addition)
    stable_block((2.625, 2.625, 2.625, 2.625))  # both jugs
    stable_block((1.125, 1.125, 1.125, 1.125))  # second jug alone
    stable_block((0.0, 0.0, 0.0, 0.0))
    return frames


def test_classify_prompt_kinds():
    assert classify_prompt("Precisely known calibration mass W, in kg: ") == PROMPT_NUMBER
    assert classify_prompt("Save this calibration? [y/n]: ") == PROMPT_CONFIRM
    assert classify_prompt("Empty the board, then press Enter: ") == PROMPT_CONTINUE


def test_active_gate_suppresses_weighing_and_power(tmp_path):
    gate = CalibrationGate()
    gate.activate()
    seen = []
    gate.attach(lambda ts, corners: seen.append((ts, corners)))

    frames = []
    timestamp = 1_000.0
    for _ in range(70 * 20):  # 20 s of a heavy, stable occupancy
        frames.append((timestamp, raw_readings((20.0, 20.0, 20.0, 20.0))))
        timestamp += 1 / 70
    disconnects = []

    db_path = tmp_path / "gate.sqlite3"
    scale_run(
        str(db_path),
        str(tmp_path / "cal.json"),
        frame_source=frames,
        device_mac="00:11:22:33:44:55",
        disconnect_fn=lambda mac: disconnects.append(mac) or True,
        battery_reader=lambda mac: None,
        no_activity_timeout_s=5.0,
        idle_timeout_s=1.0,
        calibration_gate=gate,
    )

    assert len(seen) == len(frames)
    assert disconnects == []
    assert Database(str(db_path)).fetch_recent(5) == []


def test_resume_after_calibration_resets_machine_and_reloads(tmp_path):
    gate = CalibrationGate()
    gate.activate()
    config_path = tmp_path / "cal.json"
    statuses = []

    def frames():
        timestamp = 1_000.0
        # Gated frames while "calibrating"; the session saves a new fit and
        # deactivates before the daemon sees the occupancy that follows.
        for _ in range(10):
            yield timestamp, raw_readings((0.0, 0.0, 0.0, 0.0))
            timestamp += 1 / 70
        save_calibration(
            replace(
                Calibration.identity(),
                gains=dict(GAINS),
                offsets=dict(OFFSETS),
                ts="2026-12-01T00:00:00Z",
            ),
            config_path,
        )
        gate.deactivate()
        # Fresh empty baseline for the reset state machine, then a step-on.
        for _ in range(70 * 3):
            yield timestamp, raw_readings((0.0, 0.0, 0.0, 0.0))
            timestamp += 1 / 70
        for _ in range(70 * 10):
            yield timestamp, raw_readings((20.0, 20.0, 20.0, 20.0))
            timestamp += 1 / 70
        for _ in range(70 * 3):
            yield timestamp, raw_readings((0.0, 0.0, 0.0, 0.0))
            timestamp += 1 / 70

    scale_run(
        str(tmp_path / "resume.sqlite3"),
        str(config_path),
        frame_source=frames(),
        device_mac=None,
        battery_reader=lambda mac: None,
        on_status=statuses.append,
        calibration_gate=gate,
        once=True,
    )

    rows = Database(str(tmp_path / "resume.sqlite3")).fetch_recent(5)
    assert len(rows) == 1
    # The reloaded calibration inverts the synthetic gains and offsets, so
    # the measured weight is the true 4 x 20 kg load.
    assert rows[0].weight_kg == pytest.approx(80.0, abs=0.1)
    assert any("Calibration in progress" in line for line in statuses)
    assert any("Calibration finished" in line for line in statuses)


def test_web_calibration_wizard_end_to_end(tmp_path):
    config_path = tmp_path / "cal.json"
    app = create_app(str(tmp_path / "wizard.sqlite3"), config_path=str(config_path))
    app.config.update(TESTING=True)
    client = app.test_client()
    extension = app.extensions["wiifat"]
    gate = extension["calibration_gate"]
    session = extension["calibration_session"]

    page = client.get("/calibrate")
    assert page.status_code == 200
    assert b"Start calibration" in page.data
    assert b'id="cal-log"' in page.data

    answers = iter(
        [
            "",  # empty baseline
            "0.5",  # known mass
            "",  # jug placed
            "",
            "",
            "",
            "",  # four corner additions
            "",  # both jugs
            "",  # second jug alone
            "",  # final empty
            "y",  # save
        ]
    )

    response = client.post("/calibrate/start", data={"rounds": "1"})
    assert response.status_code == 204
    assert client.post("/calibrate/start", data={"rounds": "1"}).status_code == 409

    frames = protocol_frames()
    cursor = 0
    answered_id = 0
    deadline = time.monotonic() + 30.0
    while session.state == "running" and time.monotonic() < deadline:
        pending = session.pending
        if pending is not None and pending["id"] != answered_id:
            text = next(answers)
            answer = client.post(
                "/calibrate/answer",
                data={"prompt_id": pending["id"], "text": text},
            )
            assert answer.status_code == 204
            answered_id = pending["id"]
        if cursor < len(frames) and session._frames.qsize() < 256:
            timestamp, corners = frames[cursor]
            gate.feed(timestamp, corners)
            cursor += 1
        else:
            time.sleep(0.001)

    assert session.state == "done", session.detail
    saved = load_calibration(config_path)
    assert saved is not None
    assert saved.fitted_bases_kg["X1"] == pytest.approx(6.0, abs=0.1)
    assert any(
        event.get("event") == "log" and "Saved calibration" in str(event.get("text"))
        for event in session.history
    )
    # The gate was released when the flow finished.
    assert not gate.active

    # Answers against a stale prompt id are refused.
    assert (
        client.post(
            "/calibrate/answer", data={"prompt_id": "999", "text": ""}
        ).status_code
        == 409
    )


def test_cancel_stops_the_flow(tmp_path):
    app = create_app(
        str(tmp_path / "cancel.sqlite3"), config_path=str(tmp_path / "cal.json")
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    session = app.extensions["wiifat"]["calibration_session"]

    assert client.post("/calibrate/start", data={"rounds": "1"}).status_code == 204
    deadline = time.monotonic() + 5.0
    while session.pending is None and time.monotonic() < deadline:
        time.sleep(0.001)
    assert session.pending is not None
    assert client.post("/calibrate/cancel").status_code == 204
    deadline = time.monotonic() + 5.0
    while session.state == "running" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert session.state == "cancelled"
    # A new run can start afterwards.
    assert session.start(rounds=1) is True
    session.cancel()
    deadline = time.monotonic() + 5.0
    while session.state == "running" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert session.state == "cancelled"
