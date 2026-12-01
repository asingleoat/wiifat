import json
import sqlite3
import threading
from datetime import datetime, time as datetime_time, timedelta, timezone

import pytest


pytest.importorskip("flask")

from wiifat.calibration import CORNERS  # noqa: E402
from wiifat.colors import color_from_key, user_color  # noqa: E402
from wiifat.db import Database, format_timestamp  # noqa: E402
from wiifat.recognize import UserModel, replay_belief  # noqa: E402
from wiifat.server import EventPublisher, create_app  # noqa: E402
from wiifat.statemachine import Measurement  # noqa: E402
from wiifat.units import POUNDS_PER_KG  # noqa: E402


DAY = 86_400.0


def measurement(timestamp, weight):
    return Measurement(
        timestamp=timestamp,
        weight_kg=weight,
        stdev_kg=0.05,
        tare_kg=3.0,
        corners={corner: weight / 4.0 for corner in CORNERS},
        duration_s=3.0,
        battery_pct=80,
    )


def expected_replay(database, user):
    return replay_belief(
        UserModel(user.id, user.name, None, None, None, 0),
        (
            (item.weight_kg, item.timestamp)
            for item in database.fetch_for_user(user.id)
        ),
    )


def assert_stored_belief(database, user_id, expected):
    stored = database.get_user(user_id)
    assert stored is not None
    if expected.mu_kg is None:
        assert stored.mu_kg is None
        assert stored.sigma_kg is None
        assert stored.last_seen_ts is None
    else:
        assert expected.sigma_kg is not None
        assert expected.last_seen_ts is not None
        assert stored.mu_kg == pytest.approx(expected.mu_kg)
        assert stored.sigma_kg == pytest.approx(expected.sigma_kg)
        assert stored.last_seen_ts == format_timestamp(expected.last_seen_ts)
    assert stored.weigh_count == expected.weigh_count
    return stored


def test_flask_user_recognition_claim_unassign_chart_and_apis(tmp_path):
    database_path = tmp_path / "server.sqlite3"
    reroll_timestamp = 1_700_123_456.789
    app = create_app(
        str(database_path), time_fn=lambda: reroll_timestamp
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    extension = app.extensions["wiifat"]
    database = extension["database"]

    response = client.post("/users", data={"name": "Alice", "seed_weight": "70"})
    assert response.status_code == 302
    alice = database.list_users()[0]
    alice_seen = datetime.fromisoformat(
        alice.last_seen_ts.replace("Z", "+00:00")
    ).timestamp()

    auto_id, result = extension["inject_measurement"](
        measurement(alice_seen + DAY, 70.2)
    )
    assert result.assigned_user_id == alice.id
    auto = database.fetch_measurement(auto_id)
    assert auto is not None
    assert auto.user_id == alice.id
    assert auto.assign_method == "auto"
    assert auto.assign_confidence is not None

    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert b"Alice" in dashboard.data
    assert b"70.20 kg / 154.8 lb" in dashboard.data
    assert user_color("Alice").encode() in dashboard.data
    assert b"reroll color" in dashboard.data
    assert b'new EventSource("/events")' in dashboard.data
    assert b"live-progress-fill" in dashboard.data
    assert b"window.location.reload()" in dashboard.data
    assert b"data.assigned" in dashboard.data
    assert b'resultNote.textContent = "recorded"' in dashboard.data
    assert b'chart.png?window=month' in dashboard.data
    assert b'<option value="month" selected>Last month</option>' in dashboard.data

    dashboard_year = client.get("/?window=year")
    assert dashboard_year.status_code == 200
    assert b'chart.png?window=year' in dashboard_year.data
    assert b'<option value="year" selected>Last year</option>' in dashboard_year.data
    assert client.get("/?window=bogus").status_code == 400

    user_page = client.get(f"/user/{alice.id}")
    assert user_page.status_code == 200
    assert b'<span class="badge editable-user-name"' in user_page.data
    assert b"data-rename-url" in user_page.data
    assert b'addEventListener("dblclick"' in user_page.data
    assert b'class="rename-fallback"' in user_page.data
    assert f'action="/users/{alice.id}/rename"'.encode() in user_page.data
    assert b">Rename</button>" in user_page.data
    assert f'action="/users/{alice.id}/hidden"'.encode() in user_page.data
    assert b"Hide from dashboard" in user_page.data
    assert b'getElementById("hidden-user-toggle")' in user_page.data
    assert f'/chart/{alice.id}.png?window=month'.encode() in user_page.data
    assert b'<option value="month" selected>Last month</option>' in user_page.data

    user_page_year = client.get(f"/user/{alice.id}?window=year")
    assert user_page_year.status_code == 200
    assert f'/chart/{alice.id}.png?window=year'.encode() in user_page_year.data
    assert b'<option value="year" selected>Last year</option>' in user_page_year.data
    assert client.get(f"/user/{alice.id}?window=bogus").status_code == 400

    expected_color = color_from_key(str(reroll_timestamp))
    assert expected_color != user_color("Alice")
    response = client.post(
        f"/users/{alice.id}/reroll-color",
        headers={"Referer": f"http://localhost/user/{alice.id}"},
    )
    assert response.status_code == 302
    assert response.location.endswith(f"/user/{alice.id}")
    assert database.get_user(alice.id).color == expected_color
    assert Database(database_path).get_user(alice.id).color == expected_color
    dashboard = client.get("/")
    assert expected_color.encode() in dashboard.data

    client.post("/users", data={"name": "Bob"})
    bob = next(user for user in database.list_users() if user.name == "Bob")
    visitor_id, visitor_result = extension["inject_measurement"](
        measurement(alice_seen + 2 * DAY, 90.0)
    )
    assert visitor_result.assigned_user_id is None
    response = client.post(
        "/assign",
        data={"measurement_id": visitor_id, "user_id": bob.id},
    )
    assert response.status_code == 302
    claimed = database.fetch_measurement(visitor_id)
    assert claimed is not None
    assert claimed.user_id == bob.id
    assert claimed.assign_method == "manual"
    assert claimed.assign_confidence is None
    assert database.get_user(bob.id).mu_kg == pytest.approx(90.0)

    response = client.post("/unassign", data={"measurement_id": visitor_id})
    assert response.status_code == 302
    assert database.fetch_measurement(visitor_id).user_id is None
    assert_stored_belief(
        database, bob.id, UserModel(bob.id, bob.name, None, None, None, 0)
    )

    dashboard = client.get("/")
    assert dashboard.status_code == 200
    unclaimed_table = dashboard.data.split(
        b'<span class="ac-panel__title">Unclaimed</span>', 1
    )[1].split(b"</table>", 1)[0]
    delete_form = (
        f'<form class="inline" method="post" action="/measurements/{visitor_id}/delete">'
        '\n    <button type="submit">Delete</button>\n  </form>'
    ).encode()
    assert delete_form in unclaimed_table
    assert b"90.00 kg" in dashboard.data
    api_rows = client.get("/api/measurements").get_json()
    assert visitor_id in [item["id"] for item in api_rows]

    delete_response = client.post(f"/measurements/{visitor_id}/delete")
    assert delete_response.status_code == 302
    assert delete_response.location.endswith("/")
    dashboard = client.get(delete_response.location)
    assert dashboard.status_code == 200
    assert b"90.00 kg" not in dashboard.data
    assert database.fetch_measurement(visitor_id) is None
    api_rows = client.get("/api/measurements").get_json()
    assert visitor_id not in [item["id"] for item in api_rows]

    chart = client.get(f"/chart/{alice.id}.png")
    assert chart.status_code == 200
    assert chart.data.startswith(b"\x89PNG\r\n\x1a\n")
    for chart_url in (
        "/chart.png?window=all",
        "/chart.png?window=year",
        f"/chart/{alice.id}.png?window=all",
        f"/chart/{alice.id}.png?window=year",
    ):
        chart_response = client.get(chart_url)
        assert chart_response.status_code == 200
        assert chart_response.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert client.get("/chart.png?window=bogus").status_code == 400
    assert client.get(f"/chart/{alice.id}.png?window=bogus").status_code == 400

    users_json = client.get("/api/users").get_json()
    assert isinstance(users_json, list)
    assert {
        "id",
        "name",
        "color",
        "mu_kg",
        "sigma_kg",
        "weigh_count",
        "hidden",
    } <= set(
        users_json[0]
    )
    measurements_json = client.get(
        f"/api/measurements?user={alice.id}&limit=5"
    ).get_json()
    assert isinstance(measurements_json, list)
    assert measurements_json[0]["id"] == auto_id
    assert {"weight_kg", "weight_lb", "user_id", "assign_method"} <= set(
        measurements_json[0]
    )


def test_user_rename_route_json_form_and_failures(tmp_path):
    database_path = tmp_path / "rename.sqlite3"
    app = create_app(str(database_path))
    app.config.update(TESTING=True)
    client = app.test_client()
    database = app.extensions["wiifat"]["database"]
    alice = database.create_user("Alice", 70.0)
    bob = database.create_user("Bob", 82.0)

    response = client.post(
        f"/users/{alice.id}/rename", json={"name": "  Alicia  "}
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "id": alice.id, "name": "Alicia"}
    assert Database(database_path).get_user(alice.id).name == "Alicia"

    response = client.post(
        f"/users/{alice.id}/rename",
        data={"name": "Alice Smith"},
        headers={"Referer": f"http://localhost/user/{alice.id}"},
    )
    assert response.status_code == 302
    assert response.location.endswith(f"/user/{alice.id}")
    assert database.get_user(alice.id).name == "Alice Smith"

    response = client.post(
        f"/users/{alice.id}/rename", json={"name": bob.name}
    )
    assert response.status_code == 409
    assert response.get_json() == {
        "ok": False,
        "error": "That display name is already in use.",
    }

    response = client.post(f"/users/{alice.id}/rename", json={"name": "  "})
    assert response.status_code == 400
    assert response.get_json() == {
        "ok": False,
        "error": "Display name must not be empty.",
    }

    response = client.post("/users/9999/rename", json={"name": "Nobody"})
    assert response.status_code == 404
    assert response.get_json() == {"ok": False, "error": "User not found."}

    response = client.post(
        f"/users/{alice.id}/rename",
        data={"name": "A. Smith"},
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 200
    assert response.get_json() == {
        "ok": True,
        "id": alice.id,
        "name": "A. Smith",
    }


def test_manual_measurement_route_renders_entry_and_replays_belief(tmp_path):
    now = 1_700_000_000.0
    app = create_app(str(tmp_path / "manual.sqlite3"), time_fn=lambda: now)
    app.config.update(TESTING=True)
    client = app.test_client()
    extension = app.extensions["wiifat"]
    database = extension["database"]
    user = database.create_user("Alice", 70.0, timestamp=now - DAY)
    belief_before = database.get_user(user.id)
    subscriber = extension["publisher"].subscribe()
    entry_date = datetime.fromtimestamp(now).date()

    response = client.post(
        f"/user/{user.id}/measurements",
        data={"weight": "71.25", "date": entry_date.isoformat(), "time": "08:30"},
    )

    assert response.status_code == 302
    assert response.location.endswith(f"/user/{user.id}")
    stored = database.fetch_for_user(user.id)
    assert len(stored) == 1
    assert stored[0].weight_kg == pytest.approx(71.25)
    assert stored[0].assign_method == "entered"
    assert stored[0].source == "manual"
    expected = expected_replay(database, user)
    belief_after = assert_stored_belief(database, user.id, expected)
    assert belief_after != belief_before
    assert belief_after.mu_kg == pytest.approx(71.25)
    assert belief_after.sigma_kg == pytest.approx(2.0)
    assert belief_after.weigh_count == 1
    assert belief_after.last_seen_ts == format_timestamp(stored[0].timestamp)
    assert subscriber.empty()
    extension["publisher"].unsubscribe(subscriber)

    user_page = client.get(f"/user/{user.id}")
    assert user_page.status_code == 200
    assert b"Add historical entry" in user_page.data
    assert f'action="/user/{user.id}/measurements"'.encode() in user_page.data
    assert b'name="weight" type="number" min="0.01" step="0.01" required' in user_page.data
    assert b'name="date" type="date" required' in user_page.data
    assert b'name="time" type="time"' in user_page.data
    assert b'name="unit"' in user_page.data
    assert b'<option value="lb">lb</option>' in user_page.data
    assert b"71.25 kg / 157.1 lb" in user_page.data
    assert "μ 71.25 kg / 157.1 lb".encode() in user_page.data
    assert "σ 2.00 kg / 4.4 lb".encode() in user_page.data

    dashboard = client.get("/")
    assert "σ 2.00 kg / 4.4 lb".encode() in dashboard.data
    assert f'action="/measurements/{stored[0].id}/delete"'.encode() in user_page.data
    assert b">Delete</button>" in user_page.data
    assert b">Unassign</button>" not in user_page.data

    measurements_json = client.get(
        f"/api/measurements?user={user.id}"
    ).get_json()
    assert measurements_json[0]["source"] == "manual"


def test_manual_measurement_route_validation_and_unknown_user(tmp_path):
    now = 1_700_000_000.0
    app = create_app(str(tmp_path / "manual-validation.sqlite3"), time_fn=lambda: now)
    app.config.update(TESTING=True)
    client = app.test_client()
    database = app.extensions["wiifat"]["database"]
    user = database.create_user("Alice", timestamp=now)
    today = datetime.fromtimestamp(now).date()
    valid = {"weight": "70.0", "date": today.isoformat(), "time": "09:15"}

    invalid_forms = [
        {**valid, "weight": "not-a-weight"},
        {**valid, "weight": "0"},
        {**valid, "weight": "nan"},
        {**valid, "weight": "inf"},
        {**valid, "date": "not-a-date"},
        {**valid, "date": (today + timedelta(days=1)).isoformat()},
        {**valid, "time": "25:00"},
        {**valid, "unit": "stone"},
    ]
    for form in invalid_forms:
        response = client.post(f"/user/{user.id}/measurements", data=form)
        assert response.status_code == 400

    response = client.post("/user/9999/measurements", data=valid)
    assert response.status_code == 404
    assert database.fetch_for_user(user.id) == []


def test_manual_measurement_accepts_pounds(tmp_path):
    now = 1_700_000_000.0
    app = create_app(str(tmp_path / "manual-lb.sqlite3"), time_fn=lambda: now)
    app.config.update(TESTING=True)
    client = app.test_client()
    database = app.extensions["wiifat"]["database"]
    user = database.create_user("Alice", timestamp=now)
    entry_date = datetime.fromtimestamp(now).date() - timedelta(days=1)

    response = client.post(
        f"/user/{user.id}/measurements",
        data={
            "weight": "154.5",
            "unit": "lb",
            "date": entry_date.isoformat(),
            "time": "08:00",
        },
    )

    assert response.status_code == 302
    stored = database.fetch_for_user(user.id)
    assert len(stored) == 1
    assert stored[0].weight_kg == pytest.approx(154.5 / POUNDS_PER_KG)
    assert database.get_user(user.id).mu_kg == pytest.approx(
        154.5 / POUNDS_PER_KG
    )


def test_manual_measurement_local_times_and_delete_route(tmp_path):
    now = 1_700_000_000.0
    app = create_app(str(tmp_path / "manual-delete.sqlite3"), time_fn=lambda: now)
    app.config.update(TESTING=True)
    client = app.test_client()
    database = app.extensions["wiifat"]["database"]
    user = database.create_user("Alice", timestamp=now)
    recent_date = datetime.fromtimestamp(now).date() - timedelta(days=1)
    backfill_date = recent_date - timedelta(days=1)

    explicit_response = client.post(
        f"/user/{user.id}/measurements",
        data={
            "weight": "70.20",
            "date": recent_date.isoformat(),
            "time": "07:45",
        },
    )
    assert explicit_response.status_code == 302
    belief_before_backfill = database.get_user(user.id)

    noon_response = client.post(
        f"/user/{user.id}/measurements",
        data={"weight": "70.10", "date": backfill_date.isoformat(), "time": ""},
    )
    assert noon_response.status_code == 302

    history = database.fetch_for_user(user.id)
    noon = next(item for item in history if item.weight_kg == pytest.approx(70.10))
    explicit = next(item for item in history if item.weight_kg == pytest.approx(70.20))
    expected_noon = (
        datetime.combine(backfill_date, datetime_time(12, 0))
        .astimezone(timezone.utc)
        .timestamp()
    )
    expected_explicit = (
        datetime.combine(recent_date, datetime_time(7, 45))
        .astimezone(timezone.utc)
        .timestamp()
    )
    assert noon.timestamp == pytest.approx(expected_noon)
    assert explicit.timestamp == pytest.approx(expected_explicit)
    assert [item.id for item in history] == [noon.id, explicit.id]
    replayed = assert_stored_belief(
        database, user.id, expected_replay(database, user)
    )
    assert replayed.weigh_count == 2

    board_id = database.insert(measurement(now - 100.0, 70.3))
    delete_response = client.post(
        f"/measurements/{noon.id}/delete",
        headers={"Referer": f"http://localhost/user/{user.id}"},
    )
    assert delete_response.status_code == 302
    assert delete_response.location.endswith(f"/user/{user.id}")
    assert database.fetch_measurement(noon.id) is None
    assert database.get_user(user.id) == belief_before_backfill

    connection = sqlite3.connect(database.path)
    raw_deleted_ts = connection.execute(
        "SELECT deleted_ts FROM measurements WHERE id = ?", (noon.id,)
    ).fetchone()
    connection.close()
    assert raw_deleted_ts == (format_timestamp(now),)
    assert client.post(f"/measurements/{noon.id}/delete").status_code == 404

    user_page = client.get(f"/user/{user.id}")
    assert b"70.10 kg" not in user_page.data
    api_rows = client.get(f"/api/measurements?user={user.id}").get_json()
    assert [item["id"] for item in api_rows] == [explicit.id]
    chart = client.get(f"/chart/{user.id}.png")
    assert chart.status_code == 200
    assert chart.data.startswith(b"\x89PNG\r\n\x1a\n")

    assign_response = client.post(
        "/assign", data={"measurement_id": board_id, "user_id": user.id}
    )
    assert assign_response.status_code == 302
    assert database.get_user(user.id).weigh_count == 2
    assert database.fetch_measurement(board_id).user_id == user.id
    assert client.post(f"/measurements/{board_id}/delete").status_code == 400
    assert database.fetch_measurement(board_id) is not None
    unassign_response = client.post(
        "/unassign", data={"measurement_id": board_id}
    )
    assert unassign_response.status_code == 302
    assert database.get_user(user.id) == belief_before_backfill

    only_observation_response = client.post(
        "/unassign", data={"measurement_id": explicit.id}
    )
    assert only_observation_response.status_code == 302
    assert_stored_belief(
        database, user.id, UserModel(user.id, user.name, None, None, None, 0)
    )

    assert client.post(f"/measurements/{board_id}/delete").status_code == 302
    assert database.fetch_measurement(board_id) is None
    assert client.post("/measurements/9999/delete").status_code == 404


def test_hidden_user_dashboard_toggle_api_and_recognition_semantics(tmp_path):
    app = create_app(str(tmp_path / "hidden.sqlite3"))
    app.config.update(TESTING=True)
    client = app.test_client()
    extension = app.extensions["wiifat"]
    database = extension["database"]
    start = 1_700_000_000.0
    visible = database.create_user("Visible", 65.0, timestamp=start)
    hidden = database.create_user("Hidden", 82.0, timestamp=start)
    hidden = database.set_user_hidden(hidden.id, True)

    visible_measurement_id = database.insert(
        measurement(start + DAY / 2.0, 65.1)
    )
    database.assign_measurement(
        visible_measurement_id,
        visible.id,
        method="manual",
        confidence=None,
    )

    assigned_id, result = extension["inject_measurement"](
        measurement(start + DAY, 82.1)
    )
    assert result.assigned_user_id == hidden.id
    assert database.fetch_measurement(assigned_id).user_id == hidden.id
    database.insert(measurement(start + 2 * DAY, 110.0))

    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert f'href="/user/{visible.id}"'.encode() in dashboard.data
    assert f'href="/user/{hidden.id}"'.encode() not in dashboard.data
    assert f'name="user_id" value="{hidden.id}"'.encode() not in dashboard.data
    hidden_badge = (
        f'<span class="badge" style="background: {hidden.color}">Hidden</span>'
    ).encode()
    assert hidden_badge not in dashboard.data
    assert b"Hidden" not in dashboard.data
    assert b"82.10 kg" not in dashboard.data
    assert b"65.10 kg" in dashboard.data
    assert b"110.00 kg" in dashboard.data

    user_page = client.get(f"/user/{hidden.id}")
    assert user_page.status_code == 200
    assert b'name="hidden" value="1" checked' in user_page.data

    users_json = client.get("/api/users").get_json()
    hidden_json = next(item for item in users_json if item["id"] == hidden.id)
    assert hidden_json["hidden"] is True

    response = client.post(f"/users/{hidden.id}/hidden", data={})
    assert response.status_code == 302
    assert response.location.endswith(f"/user/{hidden.id}")
    assert database.get_user(hidden.id).hidden is False

    response = client.post(
        f"/users/{hidden.id}/hidden", data={"hidden": "1"}
    )
    assert response.status_code == 302
    assert database.get_user(hidden.id).hidden is True

    assert client.post("/users/9999/hidden", data={"hidden": "1"}).status_code == 404


def test_sse_measurement_event_contains_recognition_and_stored_color(tmp_path):
    app = create_app(str(tmp_path / "events.sqlite3"))
    app.config.update(TESTING=True)
    client = app.test_client()
    extension = app.extensions["wiifat"]
    database = extension["database"]
    alice = database.create_user("Alice", 70.0)
    alice = database.update_user_color(alice.id, color_from_key("chosen color"))
    alice_seen = datetime.fromisoformat(
        alice.last_seen_ts.replace("Z", "+00:00")
    ).timestamp()

    response = client.get("/events", buffered=False)
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    assert extension["publisher"].client_count == 1

    measurement_id, result = extension["inject_measurement"](
        measurement(alice_seen + DAY, 70.2)
    )
    assert result.assigned_user_id == alice.id

    status_payloads = []
    measurement_payload = None
    for _ in range(4):
        chunk = next(response.response).decode()
        if chunk.startswith("event: status\n"):
            data_line = next(
                line for line in chunk.splitlines() if line.startswith("data: ")
            )
            status_payloads.append(json.loads(data_line.removeprefix("data: ")))
        if chunk.startswith("event: measurement\n"):
            data_line = next(
                line for line in chunk.splitlines() if line.startswith("data: ")
            )
            measurement_payload = json.loads(data_line.removeprefix("data: "))
            break
    response.close()

    assert extension["publisher"].client_count == 0
    assert any(item["battery_pct"] == 80 for item in status_payloads)
    assert measurement_payload is not None
    assert measurement_payload["id"] == measurement_id
    assert measurement_payload["weight_kg"] == pytest.approx(70.2)
    assert measurement_payload["battery_pct"] == 80
    assert measurement_payload["user"] == {
        "id": alice.id,
        "name": "Alice",
        "color": alice.color,
    }
    assert measurement_payload["assigned"] is True
    assert measurement_payload["method"] == "auto"
    assert measurement_payload["confidence"] >= 0.90


def test_sse_hidden_assignment_is_anonymous_but_marked_recorded(tmp_path):
    app = create_app(str(tmp_path / "hidden-events.sqlite3"))
    app.config.update(TESTING=True)
    client = app.test_client()
    extension = app.extensions["wiifat"]
    database = extension["database"]
    start = 1_700_000_000.0
    hidden = database.create_user("Private Person", 82.0, timestamp=start)
    database.set_user_hidden(hidden.id, True)

    response = client.get("/events", buffered=False)
    measurement_id, result = extension["inject_measurement"](
        measurement(start + DAY, 82.1)
    )
    assert result.assigned_user_id == hidden.id

    measurement_payload = None
    measurement_chunk = None
    for _ in range(4):
        chunk = next(response.response).decode()
        if chunk.startswith("event: measurement\n"):
            measurement_chunk = chunk
            data_line = next(
                line for line in chunk.splitlines() if line.startswith("data: ")
            )
            measurement_payload = json.loads(data_line.removeprefix("data: "))
            break
    response.close()

    stored = database.fetch_measurement(measurement_id)
    assert stored is not None
    assert stored.user_id == hidden.id
    assert measurement_payload is not None
    assert measurement_payload["user"] is None
    assert measurement_payload["assigned"] is True
    assert measurement_payload["method"] == "auto"
    assert measurement_chunk is not None
    assert hidden.name not in measurement_chunk
    assert hidden.color not in measurement_chunk


def test_progress_publication_is_throttled_but_state_transitions_are_immediate(
    tmp_path,
):
    app = create_app(str(tmp_path / "progress-events.sqlite3"))
    extension = app.extensions["wiifat"]
    publisher = extension["publisher"]
    client = publisher.subscribe()
    progress = extension["on_progress"]

    progress(10.0, {"state": "IDLE", "fill": 0.0, "stdev_kg": None}, 2.0)
    progress(10.1, {"state": "IDLE", "fill": 0.0, "stdev_kg": None}, 2.0)
    progress(
        10.11,
        {"state": "MEASURING", "fill": 0.2, "stdev_kg": 0.4},
        72.0,
    )
    progress(
        10.2,
        {"state": "MEASURING", "fill": 0.3, "stdev_kg": 0.3},
        72.0,
    )
    progress(
        10.36,
        {"state": "MEASURING", "fill": 0.4, "stdev_kg": 0.1},
        72.0,
    )

    messages = []
    while not client.empty():
        messages.append(client.get_nowait())
    publisher.unsubscribe(client)
    assert [message.splitlines()[0] for message in messages] == [
        "event: progress",
        "event: progress",
        "event: progress",
    ]
    assert '"state":"IDLE"' in messages[0]
    assert '"state":"MEASURING"' in messages[1]


def test_event_publisher_drops_oldest_for_slow_clients_without_blocking():
    publisher = EventPublisher(queue_size=2)
    client = publisher.subscribe()

    def publish_many():
        for sequence in range(100):
            publisher.publish("progress", {"sequence": sequence})

    worker = threading.Thread(target=publish_many)
    worker.start()
    worker.join(timeout=1.0)

    assert not worker.is_alive()
    messages = [client.get_nowait(), client.get_nowait()]
    assert '"sequence":98' in messages[0]
    assert '"sequence":99' in messages[1]
    publisher.unsubscribe(client)


def test_theme_toggle_switches_stylesheet_and_chart(tmp_path):
    app = create_app(str(tmp_path / "theme.sqlite3"))
    app.config.update(TESTING=True)
    client = app.test_client()

    amber_marker = b"/static/css/amber-console.css"
    default_dashboard = client.get("/").data
    assert amber_marker not in default_dashboard
    assert b"Wii-inspired theme" in default_dashboard

    response = client.post("/theme", data={"theme": "plain"})
    assert response.status_code == 302
    plain_dashboard = client.get("/").data
    assert amber_marker not in plain_dashboard
    assert b"Plain fallback theme" in plain_dashboard

    chart_response = client.get("/chart.png?window=month")
    assert chart_response.status_code == 200
    assert chart_response.data.startswith(b"\x89PNG")

    response = client.post("/theme", data={"theme": "wii"})
    assert response.status_code == 302
    wii_dashboard = client.get("/").data
    assert amber_marker not in wii_dashboard
    assert b"Wii-inspired theme" in wii_dashboard
    wii_chart = client.get("/chart.png?window=month")
    assert wii_chart.status_code == 200
    assert wii_chart.data.startswith(b"\x89PNG")

    response = client.post("/theme", data={"theme": "amber"})
    assert response.status_code == 302
    assert amber_marker in client.get("/").data
