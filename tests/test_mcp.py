import asyncio
import inspect
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yaml
from mcp.types import CallToolResult, ListToolsResult, Tool

from autom8 import Agent, ToolRequest, ToolResult, load_agent_config
from autom8.mcp_tools import MCPTools, _model_tool_name

SERVER_SCRIPT = Path(__file__).with_name("fixtures") / "mcp_server.py"


def stdio_config(**overrides):
    return {"transport": "stdio", "command": sys.executable, "args": [str(SERVER_SCRIPT)], **overrides}


@contextmanager
def running_server(request_log, **environment):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server_environment = {**os.environ, **environment, "AUTOM8_TEST_PORT": str(port), "AUTOM8_TEST_REQUEST_LOG": str(request_log)}
    process = subprocess.Popen([sys.executable, str(SERVER_SCRIPT)], env=server_environment)
    try:
        deadline = time.monotonic() + 15
        while True:
            if process.poll() is not None:
                pytest.fail("HTTP test server exited before starting")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    pytest.fail("HTTP test server did not start")
                time.sleep(0.05)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.fixture
def http_server(tmp_path):
    request_log = tmp_path / "requests.log"
    with running_server(request_log, AUTOM8_TEST_TRANSPORT="http") as url:
        yield {"transport": "streamable_http", "url": url, "headers": {"Authorization": "Bearer test-token"}}, request_log


def test_yaml_agent_uses_mcp_and_python_tools_without_api_changes(tmp_path, monkeypatch):
    config_path = tmp_path / "agents.yaml"
    config_path.write_text(yaml.safe_dump({"mcp_servers": {"calculator": stdio_config()},
                                          "agents": [{"id": "a", "model": "m", "system_prompt": "S", "mcp_tools": {"calculator": ["add"]}}]}))
    agent = Agent.from_config(load_agent_config(str(config_path)))
    local_calls = []

    def local_tool():
        local_calls.append(True)
        return ToolResult(type="data", values=["local"], model_output="local")

    agent.tool_registry["local"] = local_tool
    agent._tool_signatures["local"] = inspect.signature(local_tool)
    agent.tools = agent._build_tools()
    requests = []
    callbacks = []

    def fake_responses(**request):
        requests.append(request)
        step = (len(requests) - 1) % 3
        if step < 2:
            return SimpleNamespace(output=[{"type": "function_call", "call_id": str(step),
                                            "name": "calculator__add" if step == 0 else "local",
                                            "arguments": '{"left": 2, "right": 3}' if step == 0 else "{}"}], output_text="")
        return SimpleNamespace(output=[], output_text="5")

    monkeypatch.setattr("autom8.agent.responses", fake_responses)
    for _ in range(2):
        result = agent.invoke("Add two and three", on_item=lambda item: callbacks.append((item.name, item.arguments)) if isinstance(item, ToolRequest) else None)
        assert result.response == "5"
        assert result.results("mcp")[0]["structuredContent"]["total"] == 5
        process_id = result.results("mcp")[0]["structuredContent"]["pid"]
        with pytest.raises(ProcessLookupError):
            os.kill(process_id, 0)
        assert not agent._mcp_tools.definitions
    definition = next(tool for tool in requests[0]["tools"] if tool["name"] == "calculator__add")
    assert definition["parameters"]["properties"]["left"]["type"] == "integer"
    assert definition["parameters"]["required"] == ["left"]
    assert definition["parameters"]["properties"]["right"]["default"] == 1
    assert len(callbacks) == 4
    assert local_calls == [True, True]
    assert [tool.name for tool in result.tool_calls] == ["calculator__add", "local"]


def test_streamable_http_headers_and_session_cleanup(http_server):
    server_config, request_log = http_server
    tools = MCPTools({"calculator": server_config}, {"calculator": ["add"]}, [])
    with tools.connect():
        assert tools.call("calculator__add", {"left": 4}).model_output["structuredContent"]["total"] == 5
    requests = request_log.read_text().splitlines()
    assert "DELETE Bearer test-token" in requests
    assert all(request.endswith("Bearer test-token") for request in requests)
    assert not tools.handles("calculator__add")


def test_tool_errors_and_binary_results_are_preserved():
    tools = MCPTools({"server": stdio_config()}, {"server": ["fail", "mixed"]}, [])
    with tools.connect():
        failure = tools.call("server__fail", {})
        assert failure.is_error is True
        assert failure.model_output["isError"] is True
        assert "deliberate tool failure" in failure.to_model_json()
        result = tools.call("server__mixed", {})
        assert result.is_error is False
        assert result.values[0]["content"][1]["data"] == "aGVsbG8="
        assert result.values[0]["_meta"]["application_only"] == "private metadata"
        assert "aGVsbG8=" not in result.to_model_json()
        assert "private metadata" not in result.to_model_json()
        assert "An image" in result.to_model_json()


def test_connections_close_when_the_model_fails(monkeypatch):
    agent = Agent(model="m", tool_registry={}, mcp_servers={"server": stdio_config()}, mcp_tools={"server": ["add"]})
    process_ids = []

    def fail_response(**request):
        result = agent._mcp_tools.call("server__add", {"left": 1})
        process_ids.append(result.model_output["structuredContent"]["pid"])
        raise ValueError("model failed")

    monkeypatch.setattr("autom8.agent.responses", fail_response)
    with pytest.raises(ValueError, match="model failed"):
        agent.invoke("hello")
    with pytest.raises(ProcessLookupError):
        os.kill(process_ids[0], 0)
    assert not agent._mcp_tools.definitions


def test_request_timeout_keeps_tools_available_for_a_later_attempt(caplog):
    tools = MCPTools({"server": stdio_config(timeout_seconds=1)}, {"server": ["wait"]}, [])
    with tools.connect():
        result = tools.call("server__wait", {"seconds": 10})
        assert result.is_error is True
        assert result.model_output["isError"] is True
        assert "Execution was not confirmed" in result.to_model_json()
        assert [definition["name"] for definition in tools.definitions] == ["server__wait"]
        assert tools.call("server__wait", {"seconds": 0}).model_output["isError"] is False
        assert tools.status == {"server": "connected"}
    assert "server/wait" in caplog.text
    assert not tools.definitions


@pytest.mark.parametrize("selection, reserved_names, error", [(["missing"], [], "Unknown MCP tools"), (["add"], ["server__add"], "collision")])
def test_discovery_failures_cleanup_and_do_not_run_model(selection, reserved_names, error):
    tools = MCPTools({"server": stdio_config()}, {"server": selection}, reserved_names)
    with pytest.raises(ValueError, match=error):
        with tools.connect():
            pytest.fail("Invalid discovery must fail before calling the model")
    assert not tools.definitions
    assert not tools.handles("server__add")


def test_connection_failure_is_logged_and_omitted(caplog):
    tools = MCPTools({"missing": stdio_config(command="/autom8-missing-executable")}, {"missing": "*"}, [])
    with tools.connect():
        assert tools.definitions == []
        assert not tools.handles("missing__add")
    assert "MCP server 'missing' is unavailable" in caplog.text


def test_discovery_follows_pagination_and_preserves_nested_schema(monkeypatch):
    schema = {"type": "object",
              "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {"enabled": {"type": "boolean"}}}}}}
    cursors = []

    async def list_tools(*, params):
        cursors.append(params.cursor)
        return ListToolsResult(tools=[Tool(name="first" if params.cursor is None else "second", inputSchema=schema)],
                               nextCursor="page-2" if params.cursor is None else None)

    class Portal:
        def call(self, function, *arguments):
            return asyncio.run(function(*arguments))

    @contextmanager
    def fake_connect(server_configs):
        yield Portal(), {"server": SimpleNamespace(list_tools=list_tools)}

    monkeypatch.setattr("autom8.mcp_tools.connect_servers", fake_connect)
    tools = MCPTools({"server": {}}, {"server": "*"}, [])
    with tools.connect():
        assert cursors == [None, "page-2"]
        assert [definition["name"] for definition in tools.definitions] == ["server__first", "server__second"]
        assert tools.definitions[1]["parameters"] == schema


def test_model_tool_names_are_stable_and_distinct():
    names = [_model_tool_name("server", name) for name in ("search", "search.items", "search_items", "a" * 128, "a" * 127 + "b")]
    assert names[0] == "server__search"
    assert len(set(names)) == len(names)
    assert all(len(name) <= 64 for name in names)
    assert _model_tool_name("server", "search.items") == names[1]


def test_multiple_servers_have_distinct_tools_and_close_all_processes():
    tools = MCPTools({"first": stdio_config(), "second": stdio_config()}, {"first": ["add"], "second": ["add"]}, [])
    process_ids = []
    with tools.connect():
        for server_name in ("first", "second"):
            result = tools.call(f"{server_name}__add", {"left": 1})
            process_ids.append(result.model_output["structuredContent"]["pid"])
    assert len(set(process_ids)) == 2
    for process_id in process_ids:
        with pytest.raises(ProcessLookupError):
            os.kill(process_id, 0)


@pytest.mark.parametrize("server_order", [("missing", "first", "second"), ("first", "missing", "second"), ("first", "second", "missing")])
def test_partial_connection_failure_keeps_healthy_servers_and_cleans_up(server_order, caplog):
    server_configs = {name: stdio_config(command="/autom8-missing-executable") if name == "missing" else stdio_config() for name in server_order}
    tools = MCPTools(server_configs, {name: ["add"] for name in server_order}, [])
    process_ids = []
    with tools.connect():
        assert {definition["name"] for definition in tools.definitions} == {"first__add", "second__add"}
        for server_name in ("first", "second"):
            result = tools.call(f"{server_name}__add", {"left": 1})
            assert result.model_output["structuredContent"]["total"] == 2
            process_ids.append(result.values[0]["structuredContent"]["pid"])
    for process_id in process_ids:
        with pytest.raises(ProcessLookupError):
            os.kill(process_id, 0)
    assert "MCP server 'missing' is unavailable" in caplog.text
    assert not tools.definitions


@pytest.fixture
def fake_mcp_connection(monkeypatch):
    def configure(sessions):
        closed = []

        class Portal:
            def call(self, function, *arguments):
                return asyncio.run(function(*arguments))

        @contextmanager
        def fake_connect(server_configs):
            try:
                yield Portal(), sessions
            finally:
                closed.append(True)

        monkeypatch.setattr("autom8.mcp_tools.connect_servers", fake_connect)
        return closed
    return configure


@pytest.mark.parametrize("content, expected", [
    ({"type": "text", "text": "Public text", "_meta": {"private_token": "text-secret"}, "extension": "application-only"},
     {"type": "text", "text": "Public text"}),
    ({"type": "resource_link", "uri": "https://example.com/document", "name": "document", "title": "Document",
      "description": "Public document", "mimeType": "text/plain", "size": 10, "_meta": {"private_token": "link-secret"},
      "icons": [{"src": "https://example.com/private-icon?token=icon-secret"}], "extension": "application-only"},
     {"type": "resource_link", "uri": "https://example.com/document", "name": "document", "title": "Document",
      "description": "Public document", "mimeType": "text/plain", "size": 10}),
    ({"type": "resource", "_meta": {"private_token": "block-secret"}, "extension": "application-only",
      "resource": {"uri": "https://example.com/document", "mimeType": "text/plain", "text": "Public document",
                   "_meta": {"private_token": "resource-secret"}, "extension": "application-only"}},
     {"type": "resource", "resource": {"uri": "https://example.com/document", "mimeType": "text/plain", "text": "Public document"}})])
def test_content_metadata_stays_in_application_results(fake_mcp_connection, content, expected):
    response = CallToolResult.model_validate({"content": [content], "_meta": {"private_token": "result-secret"},
                                              "structuredContent": {"_meta": "legitimate result data"}})

    async def list_tools(*, params):
        return ListToolsResult(tools=[Tool(name="read", inputSchema={"type": "object"})])

    async def call_tool(name, arguments):
        return response

    closed = fake_mcp_connection({"server": SimpleNamespace(list_tools=list_tools, call_tool=call_tool)})
    tools = MCPTools({"server": {}}, {"server": ["read"]}, [])
    with tools.connect():
        result = tools.call("server__read", {})
    assert result.model_output["content"] == [expected]
    assert result.model_output["structuredContent"] == {"_meta": "legitimate result data"}
    assert result.values[0] == response.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert result.values[0]["content"][0]["_meta"] == content["_meta"]
    assert "private_token" not in result.to_model_json()
    assert "application-only" not in result.to_model_json()
    assert closed == [True]


@pytest.mark.parametrize("failure_page", [None, "page-2"])
def test_discovery_errors_are_logged_and_omit_all_server_tools(fake_mcp_connection, failure_page, caplog):
    discovery_error = TimeoutError("discovery timed out")
    cursors = []

    async def first_list_tools(*, params):
        return ListToolsResult(tools=[Tool(name="first", inputSchema={"type": "object"})])

    async def second_list_tools(*, params):
        cursors.append(params.cursor)
        if params.cursor == failure_page:
            raise discovery_error
        return ListToolsResult(tools=[Tool(name="second", inputSchema={"type": "object"})], nextCursor="page-2")

    closed = fake_mcp_connection({"first": SimpleNamespace(list_tools=first_list_tools), "second": SimpleNamespace(list_tools=second_list_tools)})
    tools = MCPTools({"first": {}, "second": {}}, {"first": "*", "second": "*"}, [])
    with tools.connect():
        assert [definition["name"] for definition in tools.definitions] == ["first__first"]
        assert not tools.handles("second__second")
    assert "Could not discover tools on MCP server 'second'" in caplog.text
    assert cursors == ([None] if failure_page is None else [None, "page-2"])
    assert not tools.definitions
    assert not tools.handles("first__first")
    assert closed == [True]


def test_agent_continues_with_python_tools_when_all_servers_fail_and_recovers(monkeypatch, caplog):
    def local_tool():
        return ToolResult(type="data", values=["local"], model_output="local")

    agent = Agent(model="m", tool_registry={"local": local_tool},
                  mcp_servers={"server": stdio_config(command="/autom8-missing-executable")}, mcp_tools={"server": ["add"]})
    requests = []

    def fake_responses(**request):
        requests.append(request)
        if len(requests) == 1:
            assert [tool["name"] for tool in request["tools"]] == ["local"]
            assert "unavailable" not in str(request["input"])
            return SimpleNamespace(output=[{"type": "function_call", "call_id": "local-1", "name": "local", "arguments": "{}"}], output_text="")
        return SimpleNamespace(output=[], output_text="Done")

    monkeypatch.setattr("autom8.agent.responses", fake_responses)
    result = agent.invoke("Hello")
    assert result.response == "Done"
    assert result.results("data") == ["local"]
    assert "MCP server 'server' is unavailable" in caplog.text
    agent._mcp_tools.server_configs["server"] = stdio_config()
    agent.invoke("Again")
    assert {tool["name"] for tool in requests[-1]["tools"]} == {"local", "server__add"}


def test_model_requested_retries_keep_tools_and_mcp_recording_identity(fake_mcp_connection, database, monkeypatch, caplog):
    from autom8.server import store

    failed_calls = []

    async def list_tools(*, params):
        return ListToolsResult(tools=[Tool(name="run", inputSchema={"type": "object"})])

    async def broken_call(name, arguments):
        failed_calls.append(name)
        raise ConnectionError("private connection details")

    async def healthy_call(name, arguments):
        return CallToolResult(content=[{"type": "text", "text": "healthy result"}])

    closed = fake_mcp_connection({"broken": SimpleNamespace(list_tools=list_tools, call_tool=broken_call),
                                  "healthy": SimpleNamespace(list_tools=list_tools, call_tool=healthy_call)})
    agent = Agent(model="m", tool_registry={}, mcp_servers={"broken": {}, "healthy": {}}, mcp_tools={"broken": "*", "healthy": "*"}, record=True)
    request_count = 0

    def fake_responses(**request):
        nonlocal request_count
        request_count += 1
        assert [tool["name"] for tool in request["tools"]] == ["broken__run", "healthy__run"]
        if request_count == 1:
            return SimpleNamespace(output=[{"type": "function_call", "call_id": "first", "name": "broken__run", "arguments": "{}"}], output_text="")
        if request_count == 2:
            return SimpleNamespace(output=[{"type": "function_call", "call_id": str(index), "name": name, "arguments": "{}"}
                                           for index, name in enumerate(("broken__run", "healthy__run"))], output_text="")
        assert "private connection details" not in str(request["input"])
        assert "ConnectionError" in str(request["input"])
        return SimpleNamespace(output=[], output_text="Done")

    monkeypatch.setattr("autom8.agent.responses", fake_responses)
    result = agent.invoke("Run tools")
    assert result.response == "Done"
    assert failed_calls == ["run", "run"]
    assert [call.result.model_output["isError"] for call in result.tool_calls] == [True, True, False]
    assert [call.result.is_error for call in result.tool_calls] == [True, True, False]
    assert "broken/run" in caplog.text
    assert closed == [True]
    with store.read_database(database) as connection:
        assert [tuple(row) for row in connection.execute("SELECT tool_key, kind, server FROM tool_executions ORDER BY started_at")] == [
            ("mcp:broken:run", "mcp", "broken"), ("mcp:broken:run", "mcp", "broken"), ("mcp:healthy:run", "mcp", "healthy")]
        assert connection.execute("SELECT COUNT(*) FROM tool_offers WHERE tool_key = 'mcp:broken:run'").fetchone()[0] == 3


def test_temporary_call_failure_does_not_block_sibling_tools_or_recovery(fake_mcp_connection):
    calls = []

    async def list_tools(*, params):
        return ListToolsResult(tools=[Tool(name=name, inputSchema={"type": "object"}) for name in ("read", "list")])

    async def call_tool(name, arguments):
        calls.append(name)
        if len(calls) == 1:
            raise TimeoutError("private timeout details")
        return CallToolResult(content=[{"type": "text", "text": "recovered"}])

    closed = fake_mcp_connection({"server": SimpleNamespace(list_tools=list_tools, call_tool=call_tool)})
    tools = MCPTools({"server": {}}, {"server": "*"}, [])
    with tools.connect():
        failure = tools.call("server__read", {})
        assert calls == ["read"]
        assert failure.model_output["isError"] is True
        assert "TimeoutError" in failure.to_model_json()
        assert "Execution was not confirmed" in failure.to_model_json()
        assert "private timeout details" not in failure.to_model_json()
        assert set(tools.metadata) == {"server__read", "server__list"}
        assert tools.call("server__list", {}).model_output["isError"] is False
        assert tools.call("server__read", {}).model_output["isError"] is False
        assert calls == ["read", "list", "read"]
    assert closed == [True]


def test_cleanup_failure_is_logged_and_does_not_mask_model_errors(monkeypatch, caplog):
    from autom8.mcp_client import connect_servers

    closed = []

    @contextmanager
    def fake_connection(server_name, server_config):
        try:
            yield object()
        finally:
            closed.append(server_config["name"])
            if server_config["name"] == "broken":
                raise ConnectionError("cleanup failed")

    monkeypatch.setattr("autom8.mcp_client._connect_server", fake_connection)

    class Portal:
        def wrap_async_context_manager(self, connection):
            return connection

    @contextmanager
    def fake_portal():
        yield Portal()

    monkeypatch.setattr("autom8.mcp_client.start_blocking_portal", fake_portal)
    for model_error in (False, True):
        try:
            with connect_servers({"healthy": {"name": "healthy"}, "broken": {"name": "broken"}}):
                if model_error:
                    raise ValueError("model failed")
        except ValueError as exception:
            assert model_error
            assert str(exception) == "model failed"
        else:
            assert not model_error
    assert closed == ["broken", "healthy", "broken", "healthy"]
    assert "Could not close MCP server 'broken' cleanly" in caplog.text


def test_connection_context_reuses_process_across_messages_and_closes_on_interrupt(monkeypatch):
    agent = Agent(model="m", tool_registry={}, mcp_servers={"server": stdio_config()}, mcp_tools={"server": ["add"]})
    process_ids = []
    request_count = 0

    def fake_responses(**request):
        nonlocal request_count
        request_count += 1
        if request_count % 2:
            return SimpleNamespace(output=[{"type": "function_call", "call_id": str(request_count), "name": "server__add",
                                            "arguments": '{"left": 2}'}], output_text="")
        return SimpleNamespace(output=[], output_text="Done")

    monkeypatch.setattr("autom8.agent.responses", fake_responses)
    assert agent.mcp_status == {"server": "disconnected"}
    with pytest.raises(KeyboardInterrupt):
        with agent.connect() as connected_agent:
            assert connected_agent is agent
            assert agent.mcp_status == {"server": "connected"}
            for _ in range(2):
                with agent.connect():
                    result = agent.invoke("Add")
                    process_ids.append(result.results("mcp")[0]["structuredContent"]["pid"])
                os.kill(process_ids[-1], 0)
            assert len(set(process_ids)) == 1
            raise KeyboardInterrupt()
    with pytest.raises(ProcessLookupError):
        os.kill(process_ids[0], 0)
    assert agent.mcp_status == {"server": "disconnected"}
    assert agent._mcp_tools.definitions == []


def test_unselected_and_disabled_servers_are_not_retained_or_connected(monkeypatch):
    class UnselectedConfig(dict):
        def get(self, *arguments):
            pytest.fail("Unselected server configuration must not be read")

    def unexpected_model_call(**request):
        pytest.fail("Connecting must not call the model")

    monkeypatch.setattr("autom8.agent.responses", unexpected_model_call)
    agent = Agent(model="m", tool_registry={}, mcp_servers={"selected": stdio_config(), "unused": UnselectedConfig(), "disabled": UnselectedConfig()},
                  mcp_tools={"selected": ["add"], "disabled": []})
    assert agent._mcp_tools.server_configs.keys() == {"selected"}
    assert agent._mcp_tools.tool_selection == {"selected": ["add"]}
    assert agent._mcp_tools._portal is None
    with agent.connect():
        assert agent.mcp_status == {"selected": "connected"}
        assert [definition["name"] for definition in agent._mcp_tools.definitions] == ["selected__add"]
        assert not agent._mcp_tools.handles("selected__wait")


def test_empty_selection_does_not_start_portal(monkeypatch):
    def unexpected_connection(*arguments):
        pytest.fail("An agent without selected servers must not start MCP infrastructure")

    monkeypatch.setattr("autom8.mcp_tools.connect_servers", unexpected_connection)
    agent = Agent(model="m", tool_registry={}, mcp_servers={"unused": {}}, mcp_tools={"unused": []})
    with agent.connect():
        assert agent.mcp_status == {}
        assert agent._mcp_tools.definitions == []


def test_connection_context_discovers_once_and_retries_only_on_reentry(fake_mcp_connection, monkeypatch, caplog):
    discovery_calls = []

    async def list_tools(*, params):
        discovery_calls.append(True)
        if len(discovery_calls) == 1:
            raise ConnectionError("temporarily unavailable")
        return ListToolsResult(tools=[])

    closed = fake_mcp_connection({"server": SimpleNamespace(list_tools=list_tools)})
    monkeypatch.setattr("autom8.agent.responses", lambda **request: SimpleNamespace(output=[], output_text="Done"))
    agent = Agent(model="m", tool_registry={}, mcp_servers={"server": {}}, mcp_tools={"server": "*"})
    with agent.connect():
        assert agent.mcp_status == {"server": "unavailable"}
        agent.invoke("Hello")
        agent.invoke("Again")
        assert len(discovery_calls) == 1
    with agent.connect():
        assert agent.mcp_status == {"server": "connected"}
        agent.invoke("Recovered")
        assert len(discovery_calls) == 2
    assert closed == [True, True]
    assert caplog.text.count("Could not discover tools") == 1


def test_initialization_uses_startup_timeout_instead_of_tool_timeout(caplog):
    tools = MCPTools({"slow": stdio_config(args=["-c", "import time; time.sleep(10)"], startup_timeout_seconds=0.05, timeout_seconds=60)},
                     {"slow": "*"}, [])
    started_at = time.monotonic()
    with tools.connect():
        assert tools.status == {"slow": "unavailable"}
        assert tools.definitions == []
    assert time.monotonic() - started_at < 5
    assert "MCP server 'slow' is unavailable" in caplog.text


def test_discovery_timeout_covers_all_pages_and_discards_partial_tools(fake_mcp_connection, caplog):
    import anyio
    cursors = []

    async def list_tools(*, params):
        cursors.append(params.cursor)
        await anyio.sleep(0.03)
        return ListToolsResult(tools=[Tool(name="read", inputSchema={"type": "object"})], nextCursor="next-page")

    closed = fake_mcp_connection({"server": SimpleNamespace(list_tools=list_tools)})
    tools = MCPTools({"server": {"startup_timeout_seconds": 0.05, "timeout_seconds": 60}}, {"server": "*"}, [])
    with tools.connect():
        assert tools.status == {"server": "unavailable"}
        assert tools.definitions == []
        assert not tools.handles("server__read")
    assert cursors == [None, "next-page"]
    assert "Could not discover tools on MCP server 'server'" in caplog.text
    assert closed == [True]


def test_cli_initializes_and_prints_readiness_before_input(fake_mcp_connection, monkeypatch, capsys):
    import logging
    import runpy

    async def list_tools(*, params):
        return ListToolsResult(tools=[])

    async def broken_list_tools(*, params):
        raise ConnectionError("unavailable")

    closed = fake_mcp_connection({"healthy": SimpleNamespace(list_tools=list_tools), "broken": SimpleNamespace(list_tools=broken_list_tools)})
    agents = {agent_id: Agent(model="m", tool_registry={}, agent_id=agent_id, mcp_servers={"healthy": {}, "broken": {}},
                              mcp_tools={"healthy": "*", "broken": "*"}) for agent_id in ("coder", "reviewer")}
    agents["synthesizer"] = Agent(model="m", tool_registry={}, agent_id="synthesizer")
    monkeypatch.setitem(sys.modules, "pyfiglet", SimpleNamespace(Figlet=lambda **options: SimpleNamespace(renderText=lambda text: text)))
    monkeypatch.setitem(sys.modules, "dotenv", SimpleNamespace(load_dotenv=lambda: None))
    monkeypatch.setitem(sys.modules, "prompt_toolkit", None)
    namespace = runpy.run_path(str(Path(__file__).parents[1] / "examples" / "multi_agent_cli" / "autom8_CLI.py"))
    monkeypatch.setitem(namespace["main"].__globals__, "load_agent_config", lambda path, agent_id: {"id": agent_id})

    execution_ids = []

    def from_config(config, *, record=False, execution_id=None):
        assert record is True
        execution_ids.append(execution_id)
        return agents[config["id"]]

    monkeypatch.setattr(Agent, "from_config", from_config)
    mcp_logger = logging.getLogger("autom8.mcp")
    monkeypatch.setattr(mcp_logger, "handlers", [])
    monkeypatch.setattr(mcp_logger, "level", logging.WARNING)
    monkeypatch.setattr(mcp_logger, "propagate", True)

    def first_input(prompt):
        output = capsys.readouterr()
        for agent_id in ("coder", "reviewer"):
            assert f"{agent_id} · Ready · 0 Python tools · 1 MCP connected · 1 unavailable" in output.out
            assert agents[agent_id].mcp_status == {"healthy": "connected", "broken": "unavailable"}
        assert "synthesizer · Ready · 0 Python tools · 0 MCP connected · 0 unavailable" in output.out
        assert "Could not discover tools on MCP server 'broken'" in output.err
        raise EOFError()

    monkeypatch.setattr("builtins.input", first_input)
    namespace["main"]()
    assert closed == [True, True]
    assert len(execution_ids) == 3 and len(set(execution_ids)) == 1
    assert isinstance(execution_ids[0], int)
    for agent_id in ("coder", "reviewer"):
        assert agents[agent_id].mcp_status == {"healthy": "disconnected", "broken": "disconnected"}


def approve_logins(monkeypatch, capsys):
    """Act as the user: open each printed login address, approve it, and paste back the redirect address."""
    logins = []

    def paste_redirect_address(prompt):
        authorization_url = next(line for line in capsys.readouterr().err.splitlines() if line.startswith("http"))
        query = parse_qs(urlsplit(authorization_url).query)
        logins.append(query)
        return f"{query['redirect_uri'][0]}?code=approved&state={query['state'][0]}\n"

    monkeypatch.setattr("autom8.mcp_oauth._read_line", paste_redirect_address)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    return logins


@pytest.fixture
def oauth_server(tmp_path, request):
    request_log = tmp_path / "requests.log"
    with running_server(request_log, AUTOM8_TEST_TRANSPORT="oauth", AUTOM8_TEST_TOKEN_LIFETIME="1", **getattr(request, "param", {})) as url:
        oauth_config = {"client_id": "test-client", "client_secret": "test-secret", "token_file": str(tmp_path / "oauth" / "calculator.json")}
        yield {"transport": "streamable_http", "url": url, "oauth": oauth_config}, request_log


def test_oauth_logs_in_once_and_refreshes_tokens_across_calls_and_restarts(oauth_server, monkeypatch, capsys):
    server_config, request_log = oauth_server
    logins = approve_logins(monkeypatch, capsys)
    for connection in range(2):
        tools = MCPTools({"calculator": server_config}, {"calculator": ["add"]}, [])
        with tools.connect():
            for call in range(2):
                time.sleep(1.1)  # Let the one-second access token expire.
                assert tools.call("calculator__add", {"left": 4}).model_output["structuredContent"]["total"] == 5
    grant_types = [json.loads(line)["grant_type"] for line in request_log.read_text().splitlines()]
    assert grant_types[0] == "authorization_code"
    assert len(grant_types) >= 5 and set(grant_types[1:]) == {"refresh_token"}
    assert len(logins) == 1
    assert logins[0]["client_id"] == ["test-client"]
    assert logins[0]["scope"] == ["tools"]
    token_file = Path(server_config["oauth"]["token_file"])
    assert token_file.stat().st_mode & 0o777 == 0o600
    assert json.loads(token_file.read_text())["tokens"]["refresh_token"] == "refresh-token"


@pytest.mark.parametrize("oauth_server", [{"AUTOM8_TEST_OAUTH_CHALLENGE": "everything"}], indirect=True)
def test_oauth_login_finds_metadata_announced_only_in_the_server_challenge(oauth_server, monkeypatch, capsys):
    server_config, request_log = oauth_server
    logins = approve_logins(monkeypatch, capsys)
    tools = MCPTools({"calculator": server_config}, {"calculator": ["add"]}, [])
    with tools.connect():
        assert tools.call("calculator__add", {"left": 4}).model_output["structuredContent"]["total"] == 5
    assert len(logins) == 1


@pytest.mark.parametrize("oauth_server", [{"AUTOM8_TEST_GATEWAY_HEADER": "gateway-key"}], indirect=True)
def test_oauth_sends_configured_headers_to_the_server_but_not_the_authorization_server(oauth_server, monkeypatch, capsys):
    server_config, request_log = oauth_server
    approve_logins(monkeypatch, capsys)
    tools = MCPTools({"calculator": {**server_config, "headers": {"X-Gateway": "gateway-key"}}}, {"calculator": ["add"]}, [])
    with tools.connect():
        time.sleep(1.1)  # Let the access token expire, so the session refreshes it.
        assert tools.call("calculator__add", {"left": 4}).model_output["structuredContent"]["total"] == 5
    token_requests = [json.loads(line) for line in request_log.read_text().splitlines()]
    assert [token_request["grant_type"] for token_request in token_requests][:2] == ["authorization_code", "refresh_token"]
    assert not any(token_request["gateway_header"] for token_request in token_requests)


def test_oauth_rejected_refresh_clears_tokens_and_the_next_connection_logs_in(oauth_server, monkeypatch, capsys, caplog):
    server_config, request_log = oauth_server
    logins = approve_logins(monkeypatch, capsys)
    token_file = Path(server_config["oauth"]["token_file"])
    tools = MCPTools({"calculator": server_config}, {"calculator": ["add"]}, [])
    with tools.connect():
        stored = json.loads(token_file.read_text())
        token_file.write_text(json.dumps({**stored, "tokens": {**stored["tokens"], "refresh_token": "revoked"}}))
    with tools.connect():
        time.sleep(1.1)
        assert tools.call("calculator__add", {"left": 4}).is_error is True
    assert "tokens" not in json.loads(token_file.read_text())
    with tools.connect():
        assert tools.call("calculator__add", {"left": 4}).model_output["structuredContent"]["total"] == 5
    assert len(logins) == 2


def test_oauth_login_without_a_terminal_leaves_the_server_unavailable(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    server_config = {"transport": "streamable_http", "url": "http://127.0.0.1:9/mcp", "oauth": {"token_file": str(tmp_path / "tokens.json")}}
    tools = MCPTools({"calculator": server_config}, {"calculator": ["add"]}, [])
    with tools.connect():
        assert tools.status == {"calculator": "unavailable"}
    assert "needs an OAuth login, which requires an interactive terminal" in caplog.text


def test_configured_headers_override_client_defaults_and_reach_only_the_server_origin():
    from autom8.mcp_oauth import server_http_client

    async def prepared_headers():
        configured_headers = {"User-Agent": "configured-agent", "X-Gateway": "gateway-key", "Authorization": "Bearer configured"}
        async with server_http_client({"url": "https://mcp.example/mcp", "headers": configured_headers}) as client:
            requests = {"session": client.build_request("POST", "https://mcp.example/mcp"),
                        "server metadata": httpx.Request("GET", "https://mcp.example/.well-known/oauth-protected-resource/mcp"),
                        "authorization server": httpx.Request("POST", "https://auth.example/token"),
                        "own authorization": httpx.Request("POST", "https://mcp.example/mcp", headers={"Authorization": "Bearer access"})}
            for request in requests.values():
                for hook in client.event_hooks["request"]:
                    await hook(request)
            return {name: request.headers for name, request in requests.items()}

    headers = asyncio.run(prepared_headers())
    assert headers["session"]["User-Agent"] == "configured-agent"
    assert headers["server metadata"]["X-Gateway"] == "gateway-key"
    assert "X-Gateway" not in headers["authorization server"]
    assert "Authorization" not in headers["authorization server"]
    assert headers["own authorization"]["Authorization"] == "Bearer access"
