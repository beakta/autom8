from contextlib import closing
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from autom8 import Agent, ToolResult, load_agent_config
from autom8.recording import RUN_COMPLETED, RUN_FAILED, TOOL_CALL_COMPLETED, TOOL_CALL_FAILED, TOOL_CALL_STARTED, SQLiteRecorder
from autom8.tools import TOOL_REGISTRY


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "activity" / "autom8.db"
    monkeypatch.setenv("AUTOM8_DATABASE_PATH", str(path))
    return path


def rows(database, table):
    with closing(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def response(*items):
    return SimpleNamespace(output=list(items), output_text="private answer", _hidden_params={"response_cost": 0.01})


def tool_request(name="custom", arguments='{"query": "private input"}'):
    return {"type": "function_call", "call_id": "call-1", "name": name, "arguments": arguments}


def test_recording_is_disabled_by_default(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    agent = Agent(model="m", tool_registry={})
    assert agent.invoke("private prompt").response == "private answer"
    assert not database.parent.exists()
    config = {"model": "m", "system_prompt": "S", "tool_registry": {}, "max_completion_tokens": 100, "tool_choice": "auto"}
    Agent.from_config(config).invoke("Q")
    assert not database.parent.exists()


@pytest.mark.parametrize("execution_id", [None, 0, 42, 10 ** 30, "42", "experiment-42", ""])
@pytest.mark.parametrize("from_config", [False, True])
def test_execution_id_is_normalized_and_recorded(database, monkeypatch, execution_id, from_config):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    if from_config:
        config = {"model": "m", "system_prompt": "S", "tool_registry": {}, "max_completion_tokens": 100, "tool_choice": "auto"}
        agent = Agent.from_config(config, record=True, execution_id=execution_id)
    else:
        agent = Agent(model="m", tool_registry={}, record=True, execution_id=execution_id)
    agent.invoke("Q")
    expected = str(execution_id) if execution_id is not None else None
    assert agent.execution_id == expected
    assert rows(database, "runs")[0]["execution_id"] == expected


@pytest.mark.parametrize("execution_id", [True, False, 1.5, [], {}, object()])
def test_execution_id_rejects_other_types(execution_id):
    with pytest.raises(TypeError, match="execution_id"):
        Agent(tool_registry={}, execution_id=execution_id)


def test_execution_id_groups_agents_and_survives_conversation_resets(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    first_agent = Agent(model="m", tool_registry={}, agent_id="first", record=True, execution_id=42)
    second_agent = Agent(model="m", tool_registry={}, agent_id="second", record=True, execution_id="42")
    first_agent.invoke("Q")
    first_agent.invoke("Again")
    first_agent.reset(0)
    first_agent.invoke("New conversation")
    second_agent.invoke("Q")
    runs = rows(database, "runs")
    assert {run["execution_id"] for run in runs} == {"42"}
    assert len({run["id"] for run in runs}) == 4
    assert runs[0]["conversation_id"] == runs[1]["conversation_id"]
    assert len({run["conversation_id"] for run in runs}) == 3


def test_records_custom_tools_without_changing_them_or_storing_payloads(database, monkeypatch):
    def custom(query):
        return ToolResult(type="data", values=["private output"], model_output="private result")

    responses = iter([response(tool_request()), response()])
    monkeypatch.setattr("autom8.agent.responses", lambda **request: next(responses))
    agent = Agent(model="m", tool_registry={"custom": custom}, record=True, graph_id="project", agent_id="researcher")
    result = agent.invoke("private prompt")
    assert result.results("data") == ["private output"]
    run = rows(database, "runs")[0]
    assert (run["graph_id"], run["agent_id"], run["event"], run["request_count"]) == ("project", "researcher", RUN_COMPLETED, 2)
    assert run["cost_usd"] == pytest.approx(0.02)
    call = rows(database, "tool_calls")[0]
    assert call["event"] == TOOL_CALL_COMPLETED
    assert call["duration_ms"] >= 0
    assert call["tool_key"] == "python:custom"
    assert len(rows(database, "availability")) == 2
    for table in ("runs", "tool_calls", "availability"):
        assert "private" not in str(rows(database, table))


@pytest.mark.parametrize("tool_name, arguments", [
    ("read_file", {"filename": "missing"}),
    ("list_files", {"path": "missing"}),
    ("create_directory", {"path": "existing.txt"}),
    ("edit_file", {"path": "missing", "old_str": "before", "new_str": "after"}),
    ("edit_file", {"path": "existing.txt", "old_str": "absent text", "new_str": "after"}),
    ("edit_file", {"path": ".", "new_str": "after"})])
def test_builtin_tool_failures_are_recorded_without_stopping_the_agent(database, tmp_path, monkeypatch, tool_name, arguments):
    monkeypatch.chdir(tmp_path)
    existing_file = tmp_path / "existing.txt"
    existing_file.write_text("original")
    responses = iter([response(tool_request(tool_name, json.dumps(arguments))), response()])
    monkeypatch.setattr("autom8.agent.responses", lambda **request: next(responses))
    agent = Agent(model="m", tool_registry={tool_name: TOOL_REGISTRY[tool_name]}, record=True)
    result = agent.invoke("Q")
    assert result.response == "private answer"
    assert result.tool_calls[0].result.is_error is True
    assert rows(database, "tool_calls")[0]["event"] == TOOL_CALL_FAILED
    assert rows(database, "runs")[0]["event"] == RUN_COMPLETED
    assert existing_file.read_text() == "original"
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("model_output", [{"error": "application data"}, {"isError": True}, "plain text"])
def test_explicit_tool_status_controls_recording_without_interpreting_payloads(database, monkeypatch, is_error, model_output):
    def custom(query):
        return ToolResult(type="data", values=[model_output], model_output=model_output, is_error=is_error)

    responses = iter([response(tool_request()), response()])
    monkeypatch.setattr("autom8.agent.responses", lambda **request: next(responses))
    agent = Agent(model="m", tool_registry={"custom": custom}, record=True)
    result = agent.invoke("Q")
    tool_result = result.tool_calls[0].result
    assert tool_result.to_dict()["is_error"] is is_error
    assert json.loads(tool_result.to_model_json()) == model_output
    assert result.results("data") == [model_output]
    assert rows(database, "tool_calls")[0]["event"] == (TOOL_CALL_FAILED if is_error else TOOL_CALL_COMPLETED)
    assert rows(database, "runs")[0]["event"] == RUN_COMPLETED


@pytest.mark.parametrize("failure", ["tool", "invalid_result"])
def test_records_failures_before_agent_result_exists(database, monkeypatch, failure):
    def custom(query):
        if failure == "invalid_result":
            return None
        raise ValueError("private error message")

    monkeypatch.setattr("autom8.agent.responses", lambda **request: response(tool_request()))
    agent = Agent(model="m", tool_registry={"custom": custom}, record=True)
    with pytest.raises((ValueError, TypeError)):
        agent.invoke("Q")
    run = rows(database, "runs")[0]
    call = rows(database, "tool_calls")[0]
    assert run["event"] == RUN_FAILED
    assert call["event"] == TOOL_CALL_FAILED
    assert run["error_type"] == call["error_type"]
    assert run["cost_usd"] == pytest.approx(0.01)
    assert "private" not in str(call)


@pytest.mark.parametrize("failure", ["invalid_arguments", "callback"])
def test_failures_before_tool_execution_fail_the_run_without_a_tool_call(database, monkeypatch, failure):
    def custom(query):
        raise AssertionError("tool must not run")

    def callback(name, arguments):
        raise RuntimeError("private callback error")

    arguments = "{" if failure == "invalid_arguments" else '{"query": "private input"}'
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response(tool_request(arguments=arguments)))
    agent = Agent(model="m", tool_registry={"custom": custom}, record=True)
    with pytest.raises((ValueError, RuntimeError)):
        agent.invoke("Q", on_tool_call=callback if failure == "callback" else None)
    run = rows(database, "runs")[0]
    assert run["event"] == RUN_FAILED
    assert run["error_type"] == ("JSONDecodeError" if failure == "invalid_arguments" else "RuntimeError")
    assert run["cost_usd"] == pytest.approx(0.01)
    assert not rows(database, "tool_calls")


def test_model_failure_is_recorded(database, monkeypatch):
    def fail(**request):
        raise RuntimeError("provider failure")

    monkeypatch.setattr("autom8.agent.responses", fail)
    with pytest.raises(RuntimeError):
        Agent(model="m", tool_registry={}, record=True).invoke("Q")
    assert rows(database, "runs")[0]["event"] == RUN_FAILED
    assert not rows(database, "tool_calls")


def test_later_model_failure_preserves_current_run_cost(database, monkeypatch):
    def custom(query):
        return ToolResult(type="data", values=[], model_output="done")

    responses = iter([response(), response(tool_request()), response(tool_request())])

    def respond(**request):
        return next(responses)

    monkeypatch.setattr("autom8.agent.responses", respond)
    agent = Agent(model="m", tool_registry={"custom": custom}, record=True)
    agent.invoke("First run")
    with pytest.raises(StopIteration):
        agent.invoke("Fail after two paid responses")
    run = rows(database, "runs")[1]
    assert run["event"] == RUN_FAILED
    assert run["cost_usd"] == pytest.approx(0.02)


def test_database_failure_does_not_break_agent(database, monkeypatch, caplog):
    database.parent.write_text("not a directory")
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    agent = Agent(model="m", tool_registry={}, record=True)
    assert agent.invoke("Q").response == "private answer"
    assert agent.invoke("Q again").response == "private answer"
    assert caplog.text.count("will continue without recording") == 1


def test_reused_provider_call_ids_and_failed_writes_do_not_stop_recording(database, monkeypatch, caplog):
    def custom(query):
        return ToolResult(type="data", values=[], model_output="result")

    responses = iter([response(tool_request()), response(tool_request()), response()])
    monkeypatch.setattr("autom8.agent.responses", lambda **request: next(responses))
    agent = Agent(model="m", tool_registry={"custom": custom}, record=True)
    agent._recorder.start_tool_call("missing-run", "call-0", {"key": "python:custom", "name": "custom", "kind": "python"})
    agent.invoke("Q")
    assert "could not record an event" in caplog.text
    assert [(call["call_id"], call["event"]) for call in rows(database, "tool_calls")] == [("call-1", TOOL_CALL_COMPLETED)] * 2


def test_skipped_run_insert_does_not_break_the_agent(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    agent = Agent(model="m", tool_registry={}, record=True)
    monkeypatch.setattr(agent._recorder, "start_run", lambda *arguments: "skipped-run")
    assert agent.invoke("Q").response == "private answer"
    assert not rows(database, "availability")


def test_run_failing_before_the_model_call_keeps_its_conversation(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    agent = Agent(model="m", system_prompt="S", tool_registry={}, record=True)
    connect = agent._mcp_tools.connect

    def fail_once():
        monkeypatch.setattr(agent._mcp_tools, "connect", connect)
        raise ConnectionError("unavailable")

    monkeypatch.setattr(agent._mcp_tools, "connect", fail_once)
    with pytest.raises(ConnectionError):
        agent.invoke("Q")
    agent.invoke("Q")
    runs = rows(database, "runs")
    assert [run["event"] for run in runs] == [RUN_FAILED, RUN_COMPLETED]
    assert runs[0]["conversation_id"] == runs[1]["conversation_id"]


def test_runs_keep_conversation_identity_until_reset_or_instruction_change(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    agent = Agent(model="m", tool_registry={}, record=True)
    agent.invoke("Q")
    agent.invoke("Q", model="override")
    agent.invoke("Q", chat_id=1)
    agent.reset(0)
    agent.invoke("Q")
    agent.invoke("Q", instructions="different")
    runs = rows(database, "runs")
    assert runs[0]["conversation_id"] == runs[1]["conversation_id"]
    assert len({run["conversation_id"] for run in runs}) == 4
    assert runs[1]["model"] == "override"


def test_hosted_tools_are_not_recorded(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response({"type": "web_search_call", "id": "hosted-1", "status": "completed"}))
    Agent(model="m", tool_registry={}, hosted_tools=[{"type": "web_search"}], record=True).invoke("Q")
    assert rows(database, "runs")[0]["event"] == RUN_COMPLETED
    assert not rows(database, "availability")
    assert not rows(database, "tool_calls")


def test_mcp_identity_errors_and_availability_changes_are_recorded(database, monkeypatch):
    server_script = Path(__file__).with_name("fixtures") / "mcp_server.py"
    agent = Agent(model="m", tool_registry={}, record=True,
                  mcp_servers={"calculator": {"transport": "stdio", "command": sys.executable, "args": [str(server_script)]}},
                  mcp_tools={"calculator": ["add", "fail"]})
    responses = iter([response(tool_request("calculator__add", '{"left": 2, "right": 3}')),
                      response(tool_request("calculator__fail", "{}") | {"call_id": "call-2"}), response()])
    monkeypatch.setattr("autom8.agent.responses", lambda **request: next(responses))
    agent.invoke("Q")
    calls = rows(database, "tool_calls")
    assert [call["tool_key"] for call in calls] == ["mcp:calculator:add", "mcp:calculator:fail"]
    assert [call["event"] for call in calls] == [TOOL_CALL_COMPLETED, TOOL_CALL_FAILED]
    assert all(call["server"] == "calculator" for call in calls)
    assert len(rows(database, "availability")) == 6


def test_cli_records_two_executors_sharing_tools_and_one_synthesizer(database, tmp_path, monkeypatch, capsys):
    import runpy

    monkeypatch.setitem(sys.modules, "pyfiglet", SimpleNamespace(Figlet=lambda **options: SimpleNamespace(renderText=lambda text: text)))
    monkeypatch.setitem(sys.modules, "dotenv", SimpleNamespace(load_dotenv=lambda: None))
    monkeypatch.setitem(sys.modules, "prompt_toolkit", None)
    namespace = runpy.run_path(str(Path(__file__).parents[1] / "examples" / "multi_agent_cli" / "autom8_CLI.py"))

    def local_config(path, agent_id):
        config = load_agent_config(path, agent_id)
        config.update(mcp_servers={}, mcp_tools={})
        return config

    monkeypatch.setitem(namespace["main"].__globals__, "load_agent_config", local_config)
    monkeypatch.chdir(tmp_path)
    responses = iter([response(tool_request("list_files", "{}")), SimpleNamespace(output=[], output_text="First independent answer"),
                      response(tool_request("list_files", "{}")), SimpleNamespace(output=[], output_text="Second independent answer"),
                      SimpleNamespace(output=[], output_text="Synthesized answer")])
    requests = []

    def fake_responses(**request):
        requests.append(request)
        return next(responses)

    monkeypatch.setattr("autom8.agent.responses", fake_responses)
    questions = iter(["Inspect the current directory"])

    def user_input(prompt):
        try:
            return next(questions)
        except StopIteration:
            raise EOFError()

    monkeypatch.setattr("builtins.input", user_input)
    namespace["main"]()
    assert requests[0]["input"][1]["content"] == requests[2]["input"][1]["content"] == "Inspect the current directory"
    synthesis_prompt = requests[4]["input"][1]["content"]
    assert all(text in synthesis_prompt for text in ("Inspect the current directory", "First independent answer", "Second independent answer"))
    assert requests[0]["tools"] == requests[2]["tools"]
    assert "tools" not in requests[4]
    assert "Synthesized answer" in capsys.readouterr().out
    runs = rows(database, "runs")
    assert [run["agent_id"] for run in runs] == ["coder", "reviewer", "synthesizer"]
    assert len({run["graph_id"] for run in runs}) == 1
    assert len({run["execution_id"] for run in runs}) == 1
    assert all(isinstance(run["execution_id"], str) and run["execution_id"].isdigit() for run in runs)
    assert all(run["event"] == RUN_COMPLETED for run in runs)
    calls = rows(database, "tool_calls")
    assert [call["tool_key"] for call in calls] == ["python:list_files", "python:list_files"]
    assert {call["run_id"] for call in calls} == {run["id"] for run in runs[:2]}


def test_unfinished_call_survives_reopening_database(database):
    recorder = SQLiteRecorder()
    run_id = recorder.start_run("project", "Project", "a", "conversation", 0, "m")
    recorder.start_tool_call(run_id, "call", {"key": "python:custom", "name": "custom", "kind": "python"})
    assert rows(database, "tool_calls")[0]["event"] == TOOL_CALL_STARTED
    assert rows(database, "tool_calls")[0]["ended_at"] is None


def test_yaml_graph_identity_is_stable_when_moved_and_separates_configurations(database, tmp_path, monkeypatch):
    first_path = tmp_path / "first.yaml"
    first_path.write_text("graph_id: project\nagents:\n  - id: researcher\n    model: m\n    system_prompt: S\n")
    second_path = tmp_path / "second.yaml"
    second_path.write_text(first_path.read_text())
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    for path in (first_path, second_path):
        Agent.from_config(load_agent_config(str(path)), record=True).invoke("Q")
    assert {run["graph_id"] for run in rows(database, "runs")} == {"project"}
    second_path.write_text(second_path.read_text().replace("graph_id: project\n", ""))
    config = load_agent_config(str(second_path))
    assert config["graph_id"] == str(second_path.resolve())
    Agent.from_config(config, record=True).invoke("Q")
    assert len({run["graph_id"] for run in rows(database, "runs")}) == 2


@pytest.mark.parametrize("graph_id", ["", " ", 123, []])
def test_yaml_rejects_invalid_graph_identity(tmp_path, graph_id):
    import yaml
    config_path = tmp_path / "agents.yaml"
    config_path.write_text(yaml.safe_dump({"graph_id": graph_id, "agents": [{"id": "a", "system_prompt": "S"}]}))
    with pytest.raises(ValueError, match="graph_id"):
        load_agent_config(str(config_path))


def test_numeric_agent_ids_are_recorded_as_strings(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    Agent(model="m", tool_registry={}, record=True, agent_id=1).invoke("Q")
    assert rows(database, "runs")[0]["agent_id"] == "1"


def test_recording_works_with_a_session_restored_by_the_caller(database, monkeypatch):
    monkeypatch.setattr("autom8.agent.responses", lambda **request: response())
    agent = Agent(model="m", system_prompt="S", tool_registry={}, record=True)
    agent.sessions[0] = agent._reset_prompt("S")
    agent.session_instructions[0] = "S"
    agent.session_costs[0] = 0.0
    agent.invoke("Q")
    agent.invoke("Q again")
    runs = rows(database, "runs")
    assert [run["event"] for run in runs] == [RUN_COMPLETED, RUN_COMPLETED]
    assert runs[0]["conversation_id"] == runs[1]["conversation_id"]


def test_tool_names_that_were_not_offered_return_an_error_and_are_recorded_as_unknown(database, monkeypatch):
    requests = []
    responses = iter([response(tool_request("invented")), response()])

    def respond(**request):
        requests.append(request)
        return next(responses)

    monkeypatch.setattr("autom8.agent.responses", respond)
    result = Agent(model="m", tool_registry={}, record=True).invoke("Q")
    assert result.response == "private answer"
    assert result.tool_calls[0].result.is_error is True
    assert "Unknown tool 'invented'" in requests[1]["input"][-1]["output"]
    assert rows(database, "runs")[0]["event"] == RUN_COMPLETED
    call = rows(database, "tool_calls")[0]
    assert (call["tool_key"], call["kind"], call["event"]) == ("unknown:invented", "unknown", TOOL_CALL_FAILED)


@pytest.mark.parametrize("costs, expected_cost", [([0.01, 0.02], 0.03), ([0.01, None], None), ([None, 0.01], None)])
def test_recorded_run_cost_is_unavailable_when_any_call_is_unpriced(database, monkeypatch, costs, expected_cost):
    first_response = response(tool_request())
    second_response = response()
    first_response._hidden_params = {"response_cost": costs[0]}
    second_response._hidden_params = {"response_cost": costs[1]}
    model_responses = iter([first_response, second_response])
    monkeypatch.setattr("autom8.agent.responses", lambda **request: next(model_responses))
    agent = Agent(model="m", tool_registry={"custom": lambda query: ToolResult(type="data", values=[], model_output="ok")}, record=True)
    result = agent.invoke("Q")
    run = rows(database, "runs")[0]
    if expected_cost is None:
        assert result.cost_usd is None
        assert run["cost_usd"] is None
    else:
        assert result.cost_usd == pytest.approx(expected_cost)
        assert run["cost_usd"] == pytest.approx(expected_cost)
