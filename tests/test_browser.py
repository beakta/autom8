import builtins
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from autom8 import Agent, load_agent_config
from autom8 import tools


@pytest.fixture(autouse=True)
def close_browser():
    tools.browser_close_tool()
    yield
    tools.browser_close_tool()


def test_missing_dependency_returns_installation_instructions(monkeypatch):
    original_import = builtins.__import__

    def import_without_playwright(name, *args, **kwargs):
        if name == "playwright.sync_api":
            raise ModuleNotFoundError(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_playwright)
    result = tools.browser_navigate_tool("https://example.com")
    assert result.is_error
    assert "autom8[browser]" in result.model_output["error"]
    assert "playwright install chromium" in result.model_output["error"]
    assert tools._browser_playwright is None


def test_close_stops_playwright_even_when_browser_close_fails(monkeypatch):
    stopped = []

    def fail_close():
        raise RuntimeError("Close failed")

    monkeypatch.setattr(tools, "_browser", SimpleNamespace(close=fail_close))
    monkeypatch.setattr(tools, "_browser_playwright", SimpleNamespace(stop=lambda: stopped.append(True)))
    result = tools.browser_close_tool()
    assert result.is_error
    assert stopped == [True]
    assert tools._browser is None
    assert tools._browser_playwright is None
    assert tools._browser_page is None
    assert not tools.browser_close_tool().is_error


def test_browser_tools_are_selectable_without_starting_browser(tmp_path):
    config_path = tmp_path / "agent.yaml"
    config_path.write_text('agents:\n  - id: browser\n    system_prompt: Browse\n'
                           '    tool_names: [browser_navigate, browser_snapshot, browser_click, browser_fill, browser_close]\n', encoding="utf-8")
    agent = Agent.from_config(load_agent_config(str(config_path)))
    assert set(agent.tool_registry) == {"browser_navigate", "browser_snapshot", "browser_click", "browser_fill", "browser_close"}
    assert tools._browser_playwright is None


def test_failed_browser_start_stops_playwright(monkeypatch):
    playwright_api = pytest.importorskip("playwright.sync_api")
    stopped = []

    def fail_launch(**kwargs):
        raise RuntimeError("Chromium is not installed")

    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=fail_launch), stop=lambda: stopped.append(True))
    monkeypatch.setattr(playwright_api, "sync_playwright", lambda: SimpleNamespace(start=lambda: playwright))
    result = tools.browser_snapshot_tool()
    assert result.is_error
    assert "Chromium is not installed" in result.model_output["error"]
    assert stopped == [True]
    assert tools._browser_playwright is None


@pytest.mark.parametrize("url", ["file:///etc/passwd", "FILE:///etc/passwd", "data:text/html,<p>hi</p>", "javascript:alert(1)", "example.com", "https://[::1"])
def test_navigate_rejects_non_http_urls_without_starting_browser(url):
    result = tools.browser_navigate_tool(url)
    assert result.is_error
    assert "only http and https" in result.model_output["error"]
    assert tools._browser_playwright is None


@pytest.fixture
def local_browser_page(tmp_path):
    pytest.importorskip("playwright.sync_api")
    page_path = tmp_path / "form.html"
    page_path.write_text('''<!doctype html>
<html lang="en"><head><title>Local form</title></head><body>
<h1>Contact</h1>
<form onsubmit="event.preventDefault(); document.querySelector('output').textContent = 'Saved ' + document.querySelector('input').value;">
<label>Email <input type="email" name="email"></label>
<button type="submit">Submit</button>
</form><output aria-live="polite"></output>
<button>Duplicate</button><button>Duplicate</button>
</body></html>''', encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page_url = f"http://127.0.0.1:{server.server_address[1]}/form.html"
    try:
        result = tools.browser_navigate_tool(page_url)
        if result.is_error and "Executable doesn't exist" in result.model_output["error"]:
            pytest.skip("Install Chromium with python -m playwright install chromium")
        assert not result.is_error, result.model_output
        yield page_url, result
    finally:
        server.shutdown()
        server.server_close()


def test_form_workflow_reuses_browser_and_can_restart(local_browser_page):
    page_url, initial_result = local_browser_page
    assert initial_result.model_output["title"] == "Local form"
    assert 'textbox "Email"' in initial_result.model_output["snapshot"]
    original_browser = tools._browser

    filled = tools.browser_fill_tool('role=textbox[name="Email"]', "reader@example.com")
    assert not filled.is_error, filled.model_output
    submitted = tools.browser_click_tool('role=button[name="Submit"]')
    assert not submitted.is_error, submitted.model_output
    assert "Saved reader@example.com" in submitted.model_output["snapshot"]
    assert tools._browser is original_browser
    assert "Saved reader@example.com" in tools.browser_snapshot_tool().model_output["snapshot"]

    assert not tools.browser_close_tool().is_error
    assert not tools.browser_close_tool().is_error
    assert tools._browser_page is None
    restarted = tools.browser_navigate_tool(page_url)
    assert not restarted.is_error, restarted.model_output
    assert "reader@example.com" not in restarted.model_output["snapshot"]


def test_ambiguous_selector_returns_error_without_clicking(local_browser_page):
    result = tools.browser_click_tool('role=button[name="Duplicate"]')
    assert result.is_error
    assert "strict mode violation" in result.model_output["error"]
    assert not tools.browser_snapshot_tool().is_error


def test_snapshot_reports_truncation(local_browser_page):
    tools._browser_page.locator("body").evaluate("body => body.textContent = 'x'.repeat(25000)")
    result = tools.browser_snapshot_tool()
    assert not result.is_error
    assert result.model_output["truncated"] is True
    assert len(result.model_output["snapshot"]) == 20000


def test_browser_tools_run_through_agent_loop(local_browser_page, monkeypatch):
    requested_call = {"type": "function_call", "call_id": "1", "name": "browser_snapshot", "arguments": "{}"}
    responses = iter([SimpleNamespace(output=[requested_call], output_text=""), SimpleNamespace(output=[], output_text="Read the form")])
    agent = Agent(model="test", tool_registry={"browser_snapshot": tools.browser_snapshot_tool})
    monkeypatch.setattr(agent, "_execute_llm_call", lambda *args: next(responses))
    result = agent.invoke("Inspect the page")
    assert result.response == "Read the form"
    assert result.tool_calls[0].result.is_error is False
    assert result.results("data")[0]["title"] == "Local form"


def test_browser_screenshot_is_sent_to_model_as_image(local_browser_page, monkeypatch):
    requested_call = {"type": "function_call", "call_id": "1", "name": "browser_screenshot", "arguments": "{}"}
    responses = iter([SimpleNamespace(output=[requested_call], output_text=""), SimpleNamespace(output=[], output_text="Saw the form")])
    prompts = []
    agent = Agent(model="test", tool_registry={"browser_screenshot": tools.browser_screenshot_tool})
    monkeypatch.setattr(agent, "_execute_llm_call", lambda prompt, *args: prompts.append(list(prompt)) or next(responses))
    result = agent.invoke("Look at the page")
    assert result.response == "Saw the form"
    image_url = result.results("image")[0]
    assert image_url.startswith("data:image/jpeg;base64,")
    tool_output = next(item for item in prompts[1] if item.get("type") == "function_call_output")
    assert tool_output["output"] == [{"type": "input_image", "image_url": image_url}]
