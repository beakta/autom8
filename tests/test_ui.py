from contextlib import closing
import sqlite3

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from autom8.recording import RUN_COMPLETED, TOOL_CALL_COMPLETED, TOOL_CALL_FAILED, SQLiteRecorder
from autom8.ui import create_app


@pytest.fixture
def recorded_ui(tmp_path, monkeypatch):
    path = tmp_path / "autom8.db"
    monkeypatch.setenv("AUTOM8_DATABASE_PATH", str(path))
    recorder = SQLiteRecorder()
    tools = [{"key": "python:custom", "name": "custom", "kind": "python"},
             {"key": "mcp:issues:search", "name": "search", "kind": "mcp", "server": "issues"}]
    first_run = recorder.start_run("project", "Project", "a", "conversation", 0, "m")
    recorder.record_availability(first_run, tools)
    recorder.finish_tool_call(recorder.start_tool_call(first_run, "1", tools[0]), TOOL_CALL_COMPLETED, duration_ms=10)
    recorder.finish_tool_call(recorder.start_tool_call(first_run, "2", tools[0]), TOOL_CALL_FAILED, duration_ms=30, error_type="ValueError")
    recorder.finish_run(first_run, RUN_COMPLETED, cost_usd=0.01)
    second_run = recorder.start_run("project", "Project", "a", "conversation", 0, "override")
    recorder.record_availability(second_run, tools[:1])
    recorder.finish_run(second_run, RUN_COMPLETED)
    other_run = recorder.start_run("other", "Other", "a", "other-conversation", 0, "m")
    recorder.record_availability(other_run, tools[:1])
    recorder.start_tool_call(other_run, "3", tools[0])
    return TestClient(create_app(str(path))), path, recorder, first_run, second_run


def test_ui_is_empty_without_creating_database(tmp_path):
    path = tmp_path / "missing" / "autom8.db"
    client = TestClient(create_app(str(path)))
    assert client.get("/api/configurations").json() == []
    assert client.get("/api/graph", params={"graph_id": "missing"}).json() == {"nodes": [], "edges": []}
    assert client.get("/api/runs", params={"graph_id": "missing"}).json() == []
    assert client.get("/api/calls", params={"graph_id": "missing"}).json() == []
    assert not path.parent.exists()
    assert client.get("/").status_code == 404
    assert client.get("/app.js").status_code == 404
    assert client.get("/app.css").status_code == 404


def test_graph_aggregates_usage_and_preserves_historical_access(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    graph = client.get("/api/graph", params={"graph_id": "project"}).json()
    agent = next(node for node in graph["nodes"] if node["kind"] == "agent")
    assert agent["runs"] == 2
    assert agent["models"] == ["m", "override"]
    assert any(node["kind"] == "server" and node["label"] == "issues" for node in graph["nodes"])
    used = next(edge for edge in graph["edges"] if edge["relation"] == "used")
    assert (used["calls"], used["failures"], used["average_duration_ms"]) == (2, 1, 20)
    assert used["available_last_observed"] is True
    historical = next(edge for edge in graph["edges"] if edge["relation"] == "had_access")
    assert historical["tool_key"] == "mcp:issues:search"
    assert historical["available_last_observed"] is False
    graph = client.get("/api/graph", params={"graph_id": "project", "run_id": first_run}).json()
    assert any(edge["relation"] == "has_access" for edge in graph["edges"])


def test_empty_latest_snapshot_removes_access_and_keeps_usage(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    recorder.record_availability(second_run, [])
    graph = client.get("/api/graph", params={"graph_id": "project"}).json()
    used = next(edge for edge in graph["edges"] if edge["relation"] == "used")
    assert used["available_last_observed"] is False
    assert not any(edge["relation"] == "has_access" for edge in graph["edges"])


@pytest.mark.parametrize("empty_snapshot", [False, True])
def test_overlapping_runs_select_availability_by_latest_request(recorded_ui, monkeypatch, empty_snapshot):
    client, path, recorder, first_run, second_run = recorded_ui
    timestamps = iter(f"2020-01-01T00:00:0{index}.000000+00:00" for index in range(6))
    monkeypatch.setattr("autom8.recording.timestamp", lambda: next(timestamps))
    first_tool = {"key": "python:first", "name": "first", "kind": "python"}
    second_tool = {"key": "python:second", "name": "second", "kind": "python"}
    earlier_run = recorder.start_run("overlap", "Overlap", "shared", "first", 0, "m")
    recorder.record_availability(earlier_run, [first_tool])
    later_run = recorder.start_run("overlap", "Overlap", "shared", "second", 0, "m")
    recorder.record_availability(later_run, [second_tool])
    recorder.record_availability(earlier_run, [] if empty_snapshot else [first_tool])
    recorder.start_run("overlap", "Overlap", "shared", "no-request", 0, "m")

    graph = client.get("/api/graph", params={"graph_id": "overlap"}).json()
    edges = {edge["tool_key"]: edge for edge in graph["edges"]}
    assert edges["python:first"]["available_last_observed"] is (not empty_snapshot)
    assert edges["python:first"]["relation"] == ("had_access" if empty_snapshot else "has_access")
    assert edges["python:second"]["available_last_observed"] is False
    assert edges["python:second"]["relation"] == "had_access"
    filtered_graph = client.get("/api/graph", params={"graph_id": "overlap", "run_id": later_run}).json()
    assert filtered_graph["edges"][0]["available_last_observed"] is True


@pytest.mark.parametrize("run_ended_at, call_ended_at, expected_last_active", [
    (None, None, "2020-01-02T00:00:00+00:00"),
    ("2020-01-04T00:00:00+00:00", "2020-01-03T00:00:00+00:00", "2020-01-04T00:00:00+00:00"),
    ("2020-01-03T00:00:00+00:00", "2020-01-04T00:00:00+00:00", "2020-01-04T00:00:00+00:00")])
def test_agent_last_active_includes_runs_and_calls(recorded_ui, run_ended_at, call_ended_at, expected_last_active):
    client, path, recorder, first_run, second_run = recorded_ui
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE runs SET started_at = ?, ended_at = ? WHERE graph_id = 'project'", ("2020-01-01T00:00:00+00:00", run_ended_at))
        connection.execute("UPDATE tool_calls SET started_at = ?, ended_at = ? WHERE run_id = ?",
                           ("2020-01-02T00:00:00+00:00", call_ended_at, first_run))
        connection.commit()
    graph = client.get("/api/graph", params={"graph_id": "project"}).json()
    agent = next(node for node in graph["nodes"] if node["kind"] == "agent")
    assert agent["last_active"] == expected_last_active


def test_run_conversation_agent_and_time_filters(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    assert {item["graph_id"]: item["agents"] for item in client.get("/api/configurations").json()} == {"project": ["a"], "other": ["a"]}
    runs = client.get("/api/runs", params={"graph_id": "project"}).json()
    assert len(runs) == 2
    assert {run["conversation_id"] for run in runs} == {"conversation"}
    for endpoint in ("/api/graph", "/api/runs", "/api/calls"):
        result = client.get(endpoint, params={"graph_id": "project", "agent_id": "absent"}).json()
        assert result in ([], {"nodes": [], "edges": []})
        result = client.get(endpoint, params={"graph_id": "project", "conversation_id": "other-conversation"}).json()
        assert result in ([], {"nodes": [], "edges": []})
        result = client.get(endpoint, params={"graph_id": "project", "since": "2999-01-01T00:00:00Z"}).json()
        assert result in ([], {"nodes": [], "edges": []})
    assert len(client.get("/api/calls", params={"graph_id": "project", "run_id": first_run}).json()) == 2
    assert client.get("/api/calls", params={"graph_id": "project", "run_id": second_run}).json() == []
    assert [run["id"] for run in client.get("/api/runs", params={"graph_id": "project", "run_id": first_run}).json()] == [first_run]
    assert client.get("/api/runs", params={"graph_id": "other", "run_id": first_run}).json() == []
    assert client.get("/api/calls", params={"graph_id": "project", "tool_key": "mcp:issues:search"}).json() == []
    assert client.get("/api/runs", params={"graph_id": "project", "since": "bad-date"}).status_code == 422


def test_unfinished_calls_and_validation(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    graph = client.get("/api/graph", params={"graph_id": "other"}).json()
    assert next(edge for edge in graph["edges"] if edge["relation"] == "used")["unfinished"] == 1
    assert client.get("/api/calls", params={"graph_id": "other", "limit": 0}).status_code == 422
    assert client.get("/api/calls", params={"graph_id": "other", "limit": 501}).status_code == 422
    assert client.post("/api/runs", json={}).status_code == 405
    assert client.get("/api/configurations", headers={"host": "untrusted.example"}).status_code == 400


def test_execution_filter_groups_agents_and_applies_to_all_activity(tmp_path, monkeypatch):
    path = tmp_path / "executions.db"
    monkeypatch.setenv("AUTOM8_DATABASE_PATH", str(path))
    recorder = SQLiteRecorder()
    tool = {"key": "python:custom", "name": "custom", "kind": "python"}
    expected_runs = []
    for graph_id, agent_id, execution_id in [("project", "a", "42"), ("project", "b", "42"), ("project", "a", "other"),
                                             ("project", "a", None), ("project", "a", ""), ("other-project", "a", "42")]:
        run_id = recorder.start_run(graph_id, graph_id, agent_id, f"conversation-{agent_id}", 0, "m", execution_id=execution_id)
        recorder.record_availability(run_id, [tool])
        recorder.finish_tool_call(recorder.start_tool_call(run_id, "call", tool), TOOL_CALL_COMPLETED, duration_ms=10)
        if graph_id == "project" and execution_id == "42":
            expected_runs.append(run_id)
    client = TestClient(create_app(str(path)))
    parameters = {"graph_id": "project", "execution_id": 42}
    runs = client.get("/api/runs", params=parameters).json()
    assert {run["id"] for run in runs} == set(expected_runs)
    assert {run["execution_id"] for run in runs} == {"42"}
    calls = client.get("/api/calls", params=parameters).json()
    assert {call["run_id"] for call in calls} == set(expected_runs)
    assert {call["execution_id"] for call in calls} == {"42"}
    graph = client.get("/api/graph", params=parameters).json()
    assert {node["label"] for node in graph["nodes"] if node["kind"] == "agent"} == {"a", "b"}
    assert sum(edge["calls"] for edge in graph["edges"]) == 2
    assert len(client.get("/api/runs", params={"graph_id": "project"}).json()) == 5
    assert len(client.get("/api/calls", params={**parameters, "agent_id": "b"}).json()) == 1
    assert client.get("/api/runs", params={**parameters, "conversation_id": "absent"}).json() == []
    for endpoint in ("/api/graph", "/api/runs", "/api/calls"):
        result = client.get(endpoint, params={**parameters, "execution_id": "absent"}).json()
        assert result in ([], {"nodes": [], "edges": []})
        assert client.get(endpoint, params={**parameters, "execution_id": ""}).status_code == 200
    blank_runs = client.get("/api/runs", params={**parameters, "execution_id": ""}).json()
    assert len(blank_runs) == 1 and blank_runs[0]["execution_id"] == ""
    configurations = client.get("/api/configurations").json()
    project = next(item for item in configurations if item["graph_id"] == "project")
    assert project["execution_ids"] == ["", "42", "other"]


def test_ui_treats_uninitialized_database_as_empty(tmp_path):
    path = tmp_path / "autom8.db"
    sqlite3.connect(path).close()
    assert TestClient(create_app(str(path))).get("/api/configurations").json() == []


def test_ui_rejects_unknown_database_versions(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA user_version = 99")
    assert client.get("/api/configurations").status_code == 503


CONFIRMED_DELETE = {"origin": "http://localhost:5173", "x-autom8-confirm": "delete-all"}


@pytest.mark.parametrize("headers", [{}, {"x-autom8-confirm": "delete-all"}, {**CONFIRMED_DELETE, "origin": "https://evil.example"},
                                     {"origin": "http://localhost:5173"}, {**CONFIRMED_DELETE, "x-autom8-confirm": "yes"}])
def test_delete_all_requires_the_ui_origin_and_confirmation(recorded_ui, headers):
    client, path, recorder, first_run, second_run = recorded_ui
    assert client.delete("/api/data", headers=headers).status_code == 403
    assert client.post("/api/data", headers=CONFIRMED_DELETE).status_code == 405
    assert len(client.get("/api/configurations").json()) == 2


def test_delete_all_clears_every_row_but_keeps_the_database_usable(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    assert client.delete("/api/data", headers=CONFIRMED_DELETE).status_code == 204
    assert path.is_file()
    assert client.get("/api/configurations").json() == []
    with closing(sqlite3.connect(path)) as connection:
        assert [connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("runs", "availability", "tool_calls")] == [0, 0, 0]
    recorder.finish_run(recorder.start_run("project", "Project", "a", "conversation", 0, "m"), RUN_COMPLETED)
    assert len(client.get("/api/configurations").json()) == 1


def test_delete_all_without_database_does_not_create_one(tmp_path):
    path = tmp_path / "missing" / "autom8.db"
    assert TestClient(create_app(str(path))).delete("/api/data", headers=CONFIRMED_DELETE).status_code == 204
    assert not path.parent.exists()


def test_calls_to_tools_that_were_not_offered_are_labelled(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    recorder.finish_tool_call(recorder.start_tool_call(first_run, "4", {"key": "unknown:invented", "name": "invented", "kind": "unknown"}),
                              TOOL_CALL_FAILED, error_type="KeyError")
    graph = client.get("/api/graph", params={"graph_id": "project"}).json()
    edge = next(edge for edge in graph["edges"] if edge.get("tool_key") == "unknown:invented")
    assert (edge["relation"], edge["calls"], edge["failures"]) == ("not_offered", 1, 1)


def test_delete_all_overwrites_deleted_rows_on_disk(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui
    recorder.finish_run(recorder.start_run("project", "Project", "agent-marker-7f3a", "conversation-marker-7f3a", 0, "m"), RUN_COMPLETED)
    assert client.delete("/api/data", headers=CONFIRMED_DELETE).status_code == 204
    for file in path.parent.glob(f"{path.name}*"):
        assert b"marker-7f3a" not in file.read_bytes(), file.name


def test_graph_cost_is_unavailable_when_any_finished_run_is_unpriced(recorded_ui):
    client, path, recorder, first_run, second_run = recorded_ui

    def agent_cost():
        return next(node for node in client.get("/api/graph", params={"graph_id": "project"}).json()["nodes"] if node["kind"] == "agent")["cost_usd"]
    assert agent_cost() is None
    recorder.finish_run(second_run, RUN_COMPLETED, cost_usd=0.02)
    recorder.start_run("project", "Project", "a", "conversation", 0, "m")  # In flight: counts as zero until it finishes.
    assert agent_cost() == pytest.approx(0.03)
