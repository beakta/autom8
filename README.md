<div align='center'>
    <picture>
        <source media="(prefers-color-scheme: light)" srcset="docs/autom8-lightmode-logo.png">
        <img alt="autom8 logo" src="docs/autom8-darkmode-logo.png" width="30%" height="50%">
    </picture>
</div>

[![Pytests](https://github.com/beakta/autom8/actions/workflows/pytests.yml/badge.svg)](https://github.com/beakta/autom8/actions/workflows/pytests.yml)


Autom8 is a framework for building AI agents.
It uses LiteLLM's Responses interface for model calls, so models are selected with provider-prefixed names like `openai/gpt-5`, `anthropic/claude-sonnet-4-5`, `mistral/mistral-large-latest`, or `gemini/gemini-2.0-flash`.

## Table of contents

- [Install from GitHub](#install-from-github)
- [Agent config reference](#agent-config-reference)
- [MCP tools](#mcp-tools)
- [Autom8 Built-in tools](#autom8-built-in-tools)
- [Browser tools](#browser-tools)
- [Observability](#observability)
- [Interaction graph](#interaction-graph)

## Install from GitHub

Install directly from GitHub with `pip`:
```bash
pip install git+https://github.com/beakta/autom8.git
```

If you install from GitHub, create your own script and pass an explicit path to your YAML config when calling `load_agent_config(...)`.
If you clone the repository locally, a runnable example script and sample config are included in `examples/`.

Example:
```python
from autom8 import Agent, load_agent_config

agent_config = load_agent_config("agent_config.yaml")
agent = Agent.from_config(agent_config)
```

Or with multiple agents:
```python
from autom8 import Agent, load_agent_config

researcher_config = load_agent_config("agents.yaml", agent_id="researcher")
researcher = Agent.from_config(researcher_config)

coder_config = load_agent_config("agents.yaml", agent_id="coder")
coder = Agent.from_config(coder_config)
```

For direct usage without YAML, pass the model to `invoke(...)`:

```python
from autom8 import Agent

agent = Agent()
result = agent.invoke("Hello", model="openai/gpt-5")
print(result.response)
```

Set `model` when most calls should use the same model:

```python
agent = Agent(model="openai/gpt-5")
agent.invoke("Hello")
agent.invoke("Hello", model="anthropic/claude-sonnet-4-5")
```

`Agent.invoke(...)` returns an `AgentResult` containing the final response and any Python or MCP tool calls made while producing it.
The `response_items` field contains the typed Responses output items, including hosted-tool calls and citation annotations.
`cost_usd` is the LiteLLM-provided or calculated cost of all model calls made for that answer and `conversation_cost_usd` is the running total for its `chat_id`. Both are `None` when any model call could not be priced.
Both are in USD. Missing costs are excluded from the estimate and counted separately.
Conversation totals reset with `Agent.reset(chat_id)` or when the conversation's instructions change.
These totals cover LiteLLM model calls, not costs incurred by locally executed tools, and are held in memory with the conversation history.
Every tool must return a `ToolResult`.
Wrap existing tools before passing them to Autom8.
Use `values` when a tool returns more than one value of the same type:
```python
from autom8 import ToolResult

def generate_images(prompt: str):
    image_paths = generate_and_save_images(prompt)
    return ToolResult(type="image",
                      values=image_paths,
                      model_output={"status": "success", "message": "The images will be delivered separately."})

result = agent.invoke("Generate two images")
images = result.results("image")
```
`values` are returned to the calling application through `results()`.
`model_output` is the only tool-result payload added to the LLM conversation.
Do not put sensitive or application-only data in `model_output`.
`ToolResult.is_error` defaults to `False`. Set it explicitly when a tool returns an unsuccessful result:

```python
return ToolResult(type="data", values=[], model_output={"error": "File not found"}, is_error=True)
```

Built-in Python tools and the MCP adapter set this flag for their error results; recording uses the same flag for every tool.
The flag is included in application-side serialization, while `to_model_json()` still returns only `model_output`.
Keys such as `error` or `isError` inside a custom tool's payload do not determine its status.

Configure provider keys with LiteLLM's standard environment variables, for example `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `MISTRAL_API_KEY`, or `GEMINI_API_KEY`.

For local development setup, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Agent config reference

```yaml
defaults:
  model: provider/model-name
  reasoning_effort: string
  max_turns: integer  # max LLM calls per invoke, default 100
  max_completion_tokens: integer
  tool_choice: string
  parallel_tool_calls: boolean
  hosted_tools:
    - type: provider-hosted-tool-type

custom_tools:
  <tool_name>: package.module:function_name

agents:
  - id: string
    model: provider/model-name
    system_prompt: string
    instruction_files:
      - path/relative/to/yaml.md
    max_turns: integer
    tool_names:
      - string
    hosted_tools:
      - type: provider-hosted-tool-type
```

`instruction_files` lists files whose contents are appended to `system_prompt`, in order, separated by blank lines.
Paths are relative to the YAML file, and an agent must define `system_prompt`, `instruction_files`, or both.
Files are read as plain text; `@path` references are not expanded. List additional files in `instruction_files`.
Missing files raise a `ValueError`.

`tool_names` selects Python functions that Autom8 executes locally.
`hosted_tools` contains tools that the model provider executes, for example:

```yaml
agents:
  - id: researcher
    model: openai/gpt-5
    system_prompt: Research the question and cite reliable sources.
    hosted_tools:
      - type: web_search
```
Autom8 checks only that each hosted tool is a mapping with a non-empty `type`, then passes it to LiteLLM unchanged.
Hosted-tools availability depend on the selected provider and model, unsupported configurations raise a LiteLLM or provider error directly.


Pass `response_format` to `Agent.invoke(...)` when a single call should use structured output.
Autom8 passes it to LiteLLM as the Responses text format.
```python
response_format = {
    "type": "json_schema",
    "json_schema": {
        "name": "answer",
        "schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"}
            },
            "required": ["summary"],
            "additionalProperties": False
        },
        "strict": True
    }
}

agent.invoke("Summarize this.", response_format=response_format)
```

`custom_tools` values must use normal Python imports in `module:function` format.
Custom tools must live in an importable Python module or package.
Autom8 does not resolve custom tools relative to the YAML file.
If your YAML file and custom tool module live in the same directory, run Python from that directory so the module is importable.
You may need to add an `__init__.py` file if your custom tools live in a package directory.

## MCP tools

Define server connections under `mcp_servers`, then select each agent's tools under `mcp_tools`:

```yaml
mcp_servers:
  issues:
    transport: streamable_http
    url: https://issues.example.com/mcp
    headers:
      Authorization: "Bearer ${ISSUES_TOKEN}"
    timeout_seconds: 60

  documents:
    transport: stdio
    command: python
    args: ["./integrations/document_server.py"]
    env:
      DOCUMENTS_TOKEN: "${DOCUMENTS_TOKEN}"
    cwd: /path/to/project  # Working directory for the server process.

agents:
  - id: project_assistant
    model: openai/gpt-5
    system_prompt: Help users understand project issues and documentation.
    tool_names:
      - read_file
    mcp_tools:
      issues:
        - search_issues
        - get_issue
      documents: "*"
```

Use the MCP server's connection details and advertised tool names.

| Setting | Purpose |
| --- | --- |
| `transport` | How to connect: `stdio` launches a local process; `streamable_http` connects to an HTTP endpoint. |
| `url`, `headers` | HTTP endpoint and optional authentication headers. |
| `command`, `args` | Command and optional arguments used to launch a local server. |
| `env`, `cwd` | Environment variables and working directory for the local server process. Pass local server credentials through `env`. |
| `startup_timeout_seconds` | Timeout for initialization and tool discovery, applied separately to each. Defaults to 10 seconds. |
| `timeout_seconds` | Timeout for MCP requests and HTTP operations. Defaults to 60 seconds. |
| `mcp_tools` | Per-agent tool selection for each server: a list of tool names, `"*"` for all tools, or `[]` to disable the server. |

`${VARIABLE}` expands environment variables.
Relative paths use the application's working directory, not the YAML file's directory.
See [examples/mcp/mcp_agent_config.yaml](examples/mcp/mcp_agent_config.yaml) for a complete HTTP configuration.

`agent.invoke()` opens and closes connections automatically.
For repeated calls, use `agent.connect()` to reuse connections:

```python
agent = Agent.from_config(load_agent_config("agents.yaml"))
with agent.connect():
    print(agent.mcp_status)  # Selected servers only: connected or unavailable.
    first_result = agent.invoke("Find the open issues.")
    second_result = agent.invoke("Summarize the first issue.")
```

Connections close when the context exits.
Servers that cannot connect or complete discovery are omitted; other tools remain usable.
If a tool call fails, its tools remain available and the model receives the error type and a warning that execution was not confirmed.
Autom8 does not automatically retry the call; the model can choose whether to make another attempt.
MCP calls appear in `result.tool_calls`, and `result.results("mcp")` returns their full results.

Supports stdio and Streamable HTTP with configured credentials or headers.
Interactive OAuth login is not supported.


## Autom8 Built-in tools
| Tool name | Arguments | Description |
| --- | --- | --- |
| `read_file` | `filename: str` | Read the full contents of a file. |
| `list_files` | `path: str` | List files and directories in a directory. |
| `edit_file` | `path: str`, `old_str: str`, `new_str: str` | Replace the first occurrence of `old_str`, or create/overwrite the file when `old_str` is empty. |
| `create_directory` | `path: str` | Create a directory, including parent directories. |
| `git_status` | none | Return `git status --porcelain`. |
| `git_add` | `path: str` | Stage a specific path with `git add -- path`. |
| `git_diff` | `path: str` | Return `git diff`, optionally limited to one path. |
| `git_commit` | `message: str` | Create a local git commit. |


## Browser tools

Install the optional browser dependency and Chromium:

```bash
pip install 'autom8[browser]'
playwright install chromium
```

Select browser tools using the existing `tool_names` setting:

```yaml
agents:
  - id: browser_assistant
    model: openai/gpt-5
    system_prompt: Use browser snapshots to inspect pages and identify controls. Close the browser when the task is finished.
    tool_names:
      - browser_navigate
      - browser_snapshot
      - browser_click
      - browser_fill
      - browser_close
```

| Tool name | Arguments | Description |
| --- | --- | --- |
| `browser_navigate` | `url: str` | Open an http or https URL and return the page snapshot. Other schemes, such as `file://`, are rejected. |
| `browser_snapshot` | none | Return the current URL, title, and accessibility tree. |
| `browser_screenshot` | none | Return a JPEG screenshot of the visible page. Requires a vision-capable model. |
| `browser_click` | `selector: str` | Click one matching element and return an updated snapshot. |
| `browser_fill` | `selector: str`, `value: str` | Fill one matching input and return an updated snapshot. |
| `browser_close` | none | Close the browser and discard session state. Safe to call repeatedly. |

Use roles and names from snapshots to construct Playwright selectors, such as `role=button[name="Submit"]` or `role=textbox[name="Email"]`.
Selectors must match exactly one element. Snapshots contain up to 20,000 characters and report whether they were truncated.
Dynamic content may appear after an action returns; call `browser_snapshot` again to inspect the latest page state.
Snapshots cover the active page's accessibility tree; this initial tool set does not provide tab switching, iframe targeting, or screenshot input.

Chromium starts headlessly on the first browser action. All browser tools share one page and session per Python process, including across agents and `invoke()` calls.
Call browser tools sequentially on the same thread; the synchronous Playwright API cannot run inside an active asyncio event loop.
Actions time out after 10 seconds and navigation after 30 seconds. An error after an action does not guarantee that the action had no effect.

The agent can call `browser_close` when finished. Applications can guarantee cleanup with a `finally` block:

```python
from autom8.tools import browser_close_tool

try:
    result = agent.invoke("Open https://example.com and describe the page")
finally:
    browser_close_tool()
```

Browser state persists until explicitly closed; resetting an agent conversation does not reset the browser.
Normal Python process exit also attempts cleanup through `atexit`.

## Observability
Pass `builtin_tool_decorator` to decorate Autom8's built-in tools. 

```python
from autom8 import Agent, load_agent_config

agent_config = load_agent_config("agent_config.yaml")
agent = Agent.from_config(agent_config, builtin_tool_decorator=<decorator>)
```

## Interaction graph

Enable recording when creating an agent:

```python
agent = Agent.from_config(load_agent_config("agents.yaml"), record=True)
# Direct Python configuration works too:
agent = Agent(model="openai/gpt-5", record=True, graph_id="my-project", agent_id="researcher")
```

`record` defaults to `False`: no database or recordings are created unless enabled.
Pass the same optional `execution_id` to participating agents to group their runs across agents and conversations:

```python
execution_id = "experiment-42"
coder = Agent.from_config(load_agent_config("agents.yaml", "coder"), record=True, execution_id=execution_id)
reviewer = Agent.from_config(load_agent_config("agents.yaml", "reviewer"), record=True, execution_id=execution_id)
```

`execution_id` defaults to `None` and accepts strings or integers; integers are normalized to strings (`42` and `"42"` identify the same execution).
Callers choose the ID and its scope. The CLI example generates one Unix-millisecond timestamp for all agents per launch.
Use the Execution ID filter under More filters to inspect one execution. Existing recordings have no execution ID and remain visible under All executions.

When enabled, Autom8 automatically records runs, tools available for each model request, and tool-call outcomes and durations.
Built-in and custom Python tools require no changes or decorators; MCP tools retain their server and original tool names.
Hosted tools are not recorded because providers such as OpenAI do not report them consistently.
Prompts, instructions, tool arguments, results, credentials, and exception messages are not stored.
Run costs cover model calls only. Calls and runs without a terminal record are shown as unfinished.
If SQLite recording fails, Autom8 logs a warning and continues with recording disabled for that agent.

Records are stored in `~/.autom8/autom8.db` by default.
Set the `AUTOM8_DATABASE_PATH` environment variable to use another database; `~` is expanded automatically.
Each YAML file has its own graph, scoped by its resolved path unless you set a stable top-level `graph_id`:

```yaml
graph_id: my-project
agents:
  - id: researcher
    model: openai/gpt-5
    system_prompt: Research the question.
    tool_names: [read_file]
```

Keep `graph_id` unchanged when moving or renaming the file to preserve its graph history.
Agents are scoped to their graph, so the same agent ID in two configurations remains separate.
For agents created directly in Python, the default graph is `default`.
Agents created in Python or without an `id` in YAML get an agent ID unique to the instance;
provide `graph_id` and `agent_id` (or `id` in YAML) to group activity across application restarts.
Only agents and tools observed during recorded runs appear in the inspector.

From a local checkout, install the optional web dependencies and frontend dependencies (requires Node.js and npm):

```bash
pip install -e '.[ui]'
npm --prefix ui ci
```

Start the React frontend and read-only API together:

```bash
autom8 ui
```

Open `http://localhost:5173`. The frontend proxies `/api` requests to the API on port 8000. Ctrl+C stops both servers.
The API binds to localhost and reads the database without loading agent configurations or running tools.
Use `autom8 ui --database /path/to/autom8.db` to select another database.
Use `--port` to change the API port; the frontend proxy follows it automatically.
The page starts with an overview of runs, tool calls, failures, and model cost, followed by Needs attention:
failing tools and runs, calls that never finished, and tools an agent can use but never called. Expand an item to see its details in place.
The map shows which agents use which tools and which MCP servers provide them; select an agent or tool to see its details under the map.
Choose the project in the header, then filter by time, agent, execution, conversation ID, or run.
The activity log lists the latest tool calls; expand a call’s run entry to inspect its run.
Available means the agent was offered the tool in its most recent recorded request within the selection, not a live permission check.
The view updates automatically every 2 seconds while the tab is visible; use Refresh to reload immediately.
