from contextlib import closing
import gzip
import json
import sqlite3
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Status, StatusCode, set_span_in_context

from autom8.server import store
from autom8.server.app import create_app
from autom8.server.store import RUN_COMPLETED, RUN_STARTED

DAY_NANOSECONDS = 86_400 * 1_000_000_000
MILLISECOND_NANOSECONDS = 1_000_000
JANUARY_1_2020_NANOSECONDS = 1_577_836_800 * 1_000_000_000
OTLP_HEADERS = {"content-type": "application/x-protobuf"}
TOOLS = [{"key": "python:custom", "name": "custom", "kind": "python"},
         {"key": "mcp:issues:search", "name": "search", "kind": "mcp", "server": "issues"}]


class AgentSpans:
    """Stores spans shaped like a recorded agent's. Each span starts one millisecond after the previous one unless a start is given."""

    def __init__(self, path):
        self.path = path
        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = provider.get_tracer("test")
        self.clock = JANUARY_1_2020_NANOSECONDS

    def otlp_request(self) -> bytes:
        request = encode_spans(self.exporter.get_finished_spans()).SerializeToString()
        self.exporter.clear()
        return request

    def _next(self, start=None, duration_ms=1):
        start = start if start is not None else self.clock + MILLISECOND_NANOSECONDS
        self.clock = max(self.clock, start + int(duration_ms * MILLISECOND_NANOSECONDS))
        return start

    def _end(self, span, end, error_type=None, failed=False):
        if error_type is not None:
            span.set_attribute("error.type", error_type)
        if failed or error_type is not None:
            span.set_status(Status(StatusCode.ERROR))
        span.end(end_time=end)
        store.write_spans(self.path, self.otlp_request())

    def run(self, graph_id, agent_id, conversation_id, model="m", execution_id=None, start=None):
        attributes = {"gen_ai.agent.id": agent_id, "gen_ai.conversation.id": conversation_id, "gen_ai.request.model": model,
                      "autom8.graph.id": graph_id, "autom8.graph.label": graph_id.title(), "autom8.chat_id": 0, "autom8.execution_id": execution_id}
        attributes = {key: value for key, value in attributes.items() if value is not None}
        return self.tracer.start_span(f"invoke_agent {agent_id}", attributes={"gen_ai.operation.name": "invoke_agent", **attributes},
                                      start_time=self._next(start, duration_ms=0))

    def request(self, run, tools, start=None):
        start = self._next(start)
        span = self.tracer.start_span("chat m", context=set_span_in_context(run), start_time=start,
                                      attributes={**run.attributes, "gen_ai.operation.name": "chat", "autom8.tools": json.dumps(tools)})
        self._end(span, start + MILLISECOND_NANOSECONDS)

    def call(self, run, tool, duration_ms=1, failed=False, error_type=None, start=None):
        start = self._next(start, duration_ms)
        attributes = {**run.attributes, "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": tool["name"], "gen_ai.tool.call.id": "call",
                      "autom8.tool.key": tool["key"], "autom8.tool.kind": tool["kind"], "autom8.tool.server": tool.get("server")}
        span = self.tracer.start_span(f"execute_tool {tool['name']}", context=set_span_in_context(run), start_time=start,
                                      attributes={key: value for key, value in attributes.items() if value is not None})
        self._end(span, start + int(duration_ms * MILLISECOND_NANOSECONDS), error_type, failed)

    def finish(self, run, cost_usd=None, error_type=None, end=None):
        if cost_usd is not None:
            run.set_attribute("autom8.cost_usd", cost_usd)
        self._end(run, self._next(end, duration_ms=0), error_type)
        return format(run.get_span_context().span_id, "016x")


@pytest.fixture
def recorded_ui(tmp_path):
    path = tmp_path / "autom8.db"
    spans = AgentSpans(path)
    first_run = spans.run("project", "a", "conversation")
    spans.request(first_run, TOOLS)
    spans.call(first_run, TOOLS[0], duration_ms=10)
    spans.call(first_run, TOOLS[0], duration_ms=30, error_type="ValueError")
    first_run_id = spans.finish(first_run, cost_usd=0.01)
    second_run = spans.run("project", "a", "conversation", model="override")
    spans.request(second_run, TOOLS[:1])
    second_run_id = spans.finish(second_run)
    spans.request(spans.run("other", "a", "other-conversation"), TOOLS[:1])  # Still running: only its model request has finished.
    return SimpleNamespace(client=TestClient(create_app(str(path))), path=path, spans=spans,
                           first_run_id=first_run_id, second_run=second_run, second_run_id=second_run_id)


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


def test_otlp_endpoint_stores_spans_and_rejects_other_requests(tmp_path):
    path = tmp_path / "received" / "autom8.db"
    client = TestClient(create_app(str(path)))
    spans = AgentSpans(tmp_path / "unused.db")
    run = spans.run("project", "a", "conversation")
    spans.request(run, TOOLS)
    spans.exporter.clear()
    run.end()
    response = client.post("/v1/traces", content=gzip.compress(spans.otlp_request()), headers={**OTLP_HEADERS, "content-encoding": "gzip"})
    assert response.status_code == 200 and response.headers["content-type"] == "application/x-protobuf"
    assert [run["event"] for run in client.get("/api/runs", params={"graph_id": "project"}).json()] == [RUN_COMPLETED]
    assert client.post("/v1/traces", content=b"\xff", headers=OTLP_HEADERS).status_code == 400
    assert client.post("/v1/traces", json={}).status_code == 415
    assert client.post("/v1/traces", content=b"", headers={**OTLP_HEADERS, "host": "untrusted.example"}).status_code == 400


def test_spans_from_other_sources_are_stored_without_creating_runs(recorded_ui):
    spans = recorded_ui.spans
    external_run = spans.tracer.start_span("agent run")
    external_request = spans.tracer.start_span("chat gpt", context=set_span_in_context(external_run), attributes={"gen_ai.operation.name": "chat"})
    external_request.end()
    store.write_spans(recorded_ui.path, spans.otlp_request())
    external_run.set_attribute("gen_ai.operation.name", "invoke_agent")
    external_run.end()
    store.write_spans(recorded_ui.path, spans.otlp_request())
    assert {item["graph_id"] for item in recorded_ui.client.get("/api/configurations").json()} == {"project", "other"}
    with closing(sqlite3.connect(recorded_ui.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM spans WHERE name IN ('agent run', 'chat gpt')").fetchone()[0] == 2


def test_graph_aggregates_usage_and_preserves_historical_access(recorded_ui):
    client = recorded_ui.client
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
    graph = client.get("/api/graph", params={"graph_id": "project", "run_id": recorded_ui.first_run_id}).json()
    assert any(edge["relation"] == "has_access" for edge in graph["edges"])


def test_empty_latest_snapshot_removes_access_and_keeps_usage(recorded_ui):
    recorded_ui.spans.request(recorded_ui.second_run, [])
    graph = recorded_ui.client.get("/api/graph", params={"graph_id": "project"}).json()
    used = next(edge for edge in graph["edges"] if edge["relation"] == "used")
    assert used["available_last_observed"] is False
    assert not any(edge["relation"] == "has_access" for edge in graph["edges"])


@pytest.mark.parametrize("empty_snapshot", [False, True])
def test_overlapping_runs_select_availability_by_latest_request(recorded_ui, empty_snapshot):
    spans = recorded_ui.spans
    first_tool = {"key": "python:first", "name": "first", "kind": "python"}
    second_tool = {"key": "python:second", "name": "second", "kind": "python"}
    earlier_run = spans.run("overlap", "shared", "first")
    spans.request(earlier_run, [first_tool])
    later_run = spans.run("overlap", "shared", "second")
    spans.request(later_run, [second_tool])
    spans.request(earlier_run, [] if empty_snapshot else [first_tool])
    spans.finish(spans.run("overlap", "shared", "no-request"))
    later_run_id = spans.finish(later_run)

    graph = recorded_ui.client.get("/api/graph", params={"graph_id": "overlap"}).json()
    edges = {edge["tool_key"]: edge for edge in graph["edges"]}
    assert edges["python:first"]["available_last_observed"] is (not empty_snapshot)
    assert edges["python:first"]["relation"] == ("had_access" if empty_snapshot else "has_access")
    assert edges["python:second"]["available_last_observed"] is False
    assert edges["python:second"]["relation"] == "had_access"
    filtered_graph = recorded_ui.client.get("/api/graph", params={"graph_id": "overlap", "run_id": later_run_id}).json()
    assert filtered_graph["edges"][0]["available_last_observed"] is True


@pytest.mark.parametrize("run_ended_on, call_ended_on, expected_last_active", [
    (None, 3, "2020-01-04T00:00:00.000000+00:00"),
    (4, 3, "2020-01-05T00:00:00.000000+00:00"),
    (3, 4, "2020-01-05T00:00:00.000000+00:00")])
def test_agent_last_active_includes_runs_and_calls(tmp_path, run_ended_on, call_ended_on, expected_last_active):
    spans = AgentSpans(tmp_path / "autom8.db")
    run = spans.run("project", "a", "conversation", start=JANUARY_1_2020_NANOSECONDS)
    call_start = JANUARY_1_2020_NANOSECONDS + DAY_NANOSECONDS
    spans.call(run, TOOLS[0], start=call_start, duration_ms=(call_ended_on - 1) * DAY_NANOSECONDS / MILLISECOND_NANOSECONDS)
    if run_ended_on is not None:
        spans.finish(run, end=JANUARY_1_2020_NANOSECONDS + run_ended_on * DAY_NANOSECONDS)
    graph = TestClient(create_app(str(spans.path))).get("/api/graph", params={"graph_id": "project"}).json()
    agent = next(node for node in graph["nodes"] if node["kind"] == "agent")
    assert agent["last_active"] == expected_last_active


def test_run_conversation_agent_and_time_filters(recorded_ui):
    client, first_run, second_run = recorded_ui.client, recorded_ui.first_run_id, recorded_ui.second_run_id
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


def test_unfinished_runs_and_validation(recorded_ui):
    client = recorded_ui.client
    unfinished, = client.get("/api/runs", params={"graph_id": "other"}).json()
    assert (unfinished["event"], unfinished["ended_at"], unfinished["cost_usd"], unfinished["agent_id"]) == (RUN_STARTED, None, None, "a")
    assert client.get("/api/calls", params={"graph_id": "other", "limit": 0}).status_code == 422
    assert client.get("/api/calls", params={"graph_id": "other", "limit": 501}).status_code == 422
    assert client.post("/api/runs", json={}).status_code == 405
    assert client.get("/api/configurations", headers={"host": "untrusted.example"}).status_code == 400


def test_execution_filter_groups_agents_and_applies_to_all_activity(tmp_path):
    path = tmp_path / "executions.db"
    spans = AgentSpans(path)
    expected_runs = []
    for graph_id, agent_id, execution_id in [("project", "a", "42"), ("project", "b", "42"), ("project", "a", "other"),
                                             ("project", "a", None), ("project", "a", ""), ("other-project", "a", "42")]:
        run = spans.run(graph_id, agent_id, f"conversation-{agent_id}", execution_id=execution_id)
        spans.request(run, TOOLS[:1])
        spans.call(run, TOOLS[0], duration_ms=10)
        run_id = spans.finish(run)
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


@pytest.mark.parametrize("schema", ["", "CREATE TABLE runs (id TEXT)"])
def test_ui_treats_database_without_spans_as_empty(tmp_path, schema):
    path = tmp_path / "autom8.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(schema)
    assert TestClient(create_app(str(path))).get("/api/configurations").json() == []


def test_ui_rejects_unknown_database_versions(recorded_ui):
    with closing(sqlite3.connect(recorded_ui.path)) as connection:
        connection.execute("PRAGMA user_version = 99")
    assert recorded_ui.client.get("/api/configurations").status_code == 503


CONFIRMED_DELETE = {"origin": "http://localhost:5173", "x-autom8-confirm": "delete-all"}


@pytest.mark.parametrize("headers", [{}, {"x-autom8-confirm": "delete-all"}, {**CONFIRMED_DELETE, "origin": "https://evil.example"},
                                     {"origin": "http://localhost:5173"}, {**CONFIRMED_DELETE, "x-autom8-confirm": "yes"}])
def test_delete_all_requires_the_ui_origin_and_confirmation(recorded_ui, headers):
    client = recorded_ui.client
    assert client.delete("/api/data", headers=headers).status_code == 403
    assert client.post("/api/data", headers=CONFIRMED_DELETE).status_code == 405
    assert len(client.get("/api/configurations").json()) == 2


def test_delete_all_clears_every_row_but_keeps_the_database_usable(recorded_ui):
    client, spans = recorded_ui.client, recorded_ui.spans
    assert client.delete("/api/data", headers=CONFIRMED_DELETE).status_code == 204
    assert recorded_ui.path.is_file()
    assert client.get("/api/configurations").json() == []
    with closing(sqlite3.connect(recorded_ui.path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM spans").fetchone()[0] == 0
    spans.finish(spans.run("project", "a", "conversation"))
    assert len(client.get("/api/configurations").json()) == 1


def test_delete_all_without_database_does_not_create_one(tmp_path):
    path = tmp_path / "missing" / "autom8.db"
    assert TestClient(create_app(str(path))).delete("/api/data", headers=CONFIRMED_DELETE).status_code == 204
    assert not path.parent.exists()


def test_calls_to_tools_that_were_not_offered_are_labelled(recorded_ui):
    run = recorded_ui.spans.run("project", "a", "conversation")
    recorded_ui.spans.call(run, {"key": "unknown:invented", "name": "invented", "kind": "unknown"}, failed=True)
    recorded_ui.spans.finish(run)
    graph = recorded_ui.client.get("/api/graph", params={"graph_id": "project"}).json()
    edge = next(edge for edge in graph["edges"] if edge.get("tool_key") == "unknown:invented")
    assert (edge["relation"], edge["calls"], edge["failures"]) == ("not_offered", 1, 1)


def test_delete_all_overwrites_deleted_rows_on_disk(recorded_ui):
    spans = recorded_ui.spans
    spans.finish(spans.run("project", "agent-marker-7f3a", "conversation-marker-7f3a"))
    assert recorded_ui.client.delete("/api/data", headers=CONFIRMED_DELETE).status_code == 204
    for file in recorded_ui.path.parent.glob(f"{recorded_ui.path.name}*"):
        assert b"marker-7f3a" not in file.read_bytes(), file.name


def test_graph_cost_is_unavailable_when_any_finished_run_is_unpriced(recorded_ui):
    client, spans = recorded_ui.client, recorded_ui.spans

    def agent_cost(graph_id):
        return next(node for node in client.get("/api/graph", params={"graph_id": graph_id}).json()["nodes"] if node["kind"] == "agent")["cost_usd"]
    assert agent_cost("project") is None
    spans.finish(spans.run("priced", "a", "conversation"), cost_usd=0.01)
    spans.finish(spans.run("priced", "a", "conversation"), cost_usd=0.02)
    spans.request(spans.run("priced", "a", "conversation"), TOOLS)  # In flight: counts as zero until it finishes.
    assert agent_cost("priced") == pytest.approx(0.03)


def test_trace_steps_span_details_and_conversation_of_recorded_agents(database, monkeypatch):
    from autom8 import Agent, ToolResult

    def model_response(*items, input_tokens=10, output_tokens=5):
        return SimpleNamespace(output=list(items), output_text="Answer", _hidden_params={"response_cost": 0.01},
                               usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens))

    answer = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Answer"}]}
    responses = iter([model_response({"type": "function_call", "call_id": "call-1", "name": "ask_helper", "arguments": '{"question": "Inner?"}'}),
                      model_response(answer, input_tokens=1, output_tokens=1), model_response(answer)])
    monkeypatch.setattr("autom8.agent.responses", lambda **request: next(responses))
    helper = Agent(model="m", tool_registry={}, record=True, graph_id="project", agent_id="helper")

    def ask_helper(question):
        return ToolResult(type="data", values=[], model_output=helper.invoke(question).response)

    Agent(model="m", system_prompt="Be brief.", tool_registry={"ask_helper": ask_helper}, record=True, graph_id="project", agent_id="main").invoke("Outer?")
    client = TestClient(create_app(str(database)))
    runs = {run["agent_id"]: run for run in client.get("/api/runs", params={"graph_id": "project"}).json()}
    assert (runs["main"]["input_tokens"], runs["main"]["output_tokens"]) == (20, 10)
    agent_tokens = {node["label"]: node["input_tokens"] for node in client.get("/api/graph", params={"graph_id": "project"}).json()["nodes"] if node["kind"] == "agent"}
    assert agent_tokens == {"main": 20, "helper": 1}

    steps = client.get(f"/api/runs/{runs['main']['id']}/spans").json()
    assert [(step["operation"], step["depth"]) for step in steps] == [("chat", 0), ("execute_tool", 0), ("invoke_agent", 1), ("chat", 2), ("chat", 0)]
    assert steps[2]["agent_id"] == "helper" and steps[1]["tool_name"] == "ask_helper"
    assert all(step["end_ms"] - step["start_ms"] == pytest.approx(step["duration_ms"], abs=1e-3) for step in steps)
    tool_call = client.get(f"/api/spans/{steps[1]['id']}").json()
    assert json.loads(tool_call["attributes"]["gen_ai.tool.call.arguments"]) == {"question": "Inner?"}
    assert client.get("/api/spans/missing").status_code == 404

    transcript, = client.get(f"/api/conversations/{runs['main']['conversation_id']}").json()
    assert transcript["system_instructions"] == [{"type": "text", "content": "Be brief."}]
    messages = [message for request in transcript["requests"] for message in request["input"] + request["output"]]
    assert [message["role"] for message in messages] == ["user", "assistant", "tool", "assistant"]
    assert client.get("/api/conversations/missing").json() == []
