import functools

import pytest

from autom8 import Agent, load_agent_config
from autom8.tools import TOOL_REGISTRY, create_file_tools


def call_file_tool(file_tools, tool_name, path):
    arguments = {"filename" if tool_name == "read_file" else "path": str(path)}
    if tool_name == "edit_file":
        arguments["new_str"] = "changed"
    return file_tools[tool_name](**arguments)


@pytest.mark.parametrize("tool_name", ["read_file", "list_files", "edit_file", "create_directory"])
@pytest.mark.parametrize("path_kind", ["absolute", "parent", "home", "symlink"])
def test_file_tools_reject_paths_outside_workspace(tmp_path, tool_name, path_kind):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "workspace-other"
    outside.mkdir()
    target = outside / "target.txt"
    target.write_text("original")
    (workspace / "escape").symlink_to(outside, target_is_directory=True)
    paths = {"absolute": target, "parent": "../workspace-other/target.txt", "home": "~", "symlink": "escape/target.txt"}

    result = call_file_tool(create_file_tools(workspace), tool_name, paths[path_kind])

    assert result.is_error
    assert "outside the workspace" in result.model_output["error"]
    assert target.read_text() == "original"


@pytest.mark.parametrize("tool_name", ["edit_file", "create_directory"])
def test_file_tools_reject_creation_through_symlinked_parent(tmp_path, tool_name):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "escape").symlink_to(outside, target_is_directory=True)

    result = call_file_tool(create_file_tools(workspace), tool_name, "escape/new")

    assert result.is_error
    assert "outside the workspace" in result.model_output["error"]
    assert not (outside / "new").exists()


def test_file_tools_allow_operations_inside_workspace(tmp_path):
    file_tools = create_file_tools(tmp_path)

    assert not file_tools["create_directory"]("nested/deeper").is_error
    assert not file_tools["edit_file"]("nested/deeper/file.txt", new_str="original").is_error
    assert not file_tools["edit_file"]("nested/deeper/file.txt", old_str="original", new_str="updated").is_error
    assert file_tools["read_file"]("nested/deeper/file.txt").model_output["content"] == "updated"
    assert file_tools["list_files"]("nested/deeper").model_output["files"] == [{"filename": "file.txt", "type": "file"}]
    assert file_tools["read_file"](str(tmp_path / "nested/deeper/file.txt")).model_output["content"] == "updated"
    assert file_tools["read_file"]("nested/../nested/deeper/file.txt").model_output["content"] == "updated"
    assert not file_tools["list_files"]().is_error


def test_file_tools_allow_symlinks_within_workspace(tmp_path):
    (tmp_path / "target.txt").write_text("original")
    (tmp_path / "link.txt").symlink_to(tmp_path / "target.txt")
    workspace_alias = tmp_path / "alias"
    workspace_alias.symlink_to(tmp_path, target_is_directory=True)
    file_tools = create_file_tools(workspace_alias)

    assert file_tools["read_file"]("link.txt").model_output["content"] == "original"
    assert not file_tools["edit_file"]("link.txt", new_str="updated").is_error
    assert (tmp_path / "target.txt").read_text() == "updated"


def test_file_tools_keep_root_after_working_directory_changes(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "file.txt").write_text("inside")
    (workspace / "nested").mkdir()
    (tmp_path / "file.txt").write_text("outside")
    monkeypatch.chdir(workspace)
    file_tools = create_file_tools()

    monkeypatch.chdir(workspace / "nested")
    assert file_tools["read_file"]("file.txt").model_output["content"] == "inside"
    assert file_tools["read_file"](str(workspace / "file.txt")).model_output["content"] == "inside"
    monkeypatch.chdir(tmp_path)
    assert file_tools["read_file"]("file.txt").model_output["content"] == "inside"
    assert file_tools["read_file"]("../file.txt").is_error


@pytest.mark.parametrize("registry_source", ["default", "selected", "config"])
def test_agent_binds_default_file_tools_at_initialization(tmp_path, monkeypatch, registry_source):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "file.txt").write_text("inside")
    (tmp_path / "file.txt").write_text("outside")
    monkeypatch.chdir(workspace)
    if registry_source == "default":
        agent = Agent()
    elif registry_source == "selected":
        agent = Agent(tool_registry={"read_file": TOOL_REGISTRY["read_file"]})
    else:
        config_path = workspace / "agent.yaml"
        config_path.write_text("agents:\n  - system_prompt: Test\n    tool_names: [read_file]\n")
        agent = Agent.from_config(load_agent_config(str(config_path)))

    monkeypatch.chdir(tmp_path)

    assert agent.tool_registry["read_file"]("file.txt").model_output["content"] == "inside"
    assert agent.tool_registry["read_file"](str(tmp_path / "file.txt")).is_error
    schema = next(tool for tool in agent.tools if tool["name"] == "read_file")
    assert list(schema["parameters"]["properties"]) == ["filename"]


def test_agent_preserves_explicit_file_tool_root(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "file.txt").write_text("inside")
    file_tools = create_file_tools(workspace)
    monkeypatch.chdir(tmp_path)

    agent = Agent(tool_registry=file_tools)

    assert agent.tool_registry["read_file"] is file_tools["read_file"]
    assert agent.tool_registry["read_file"]("file.txt").model_output["content"] == "inside"
    assert agent.tool_registry["read_file"](str(tmp_path)).is_error


def test_agent_binds_renamed_default_file_tool_at_initialization(tmp_path, monkeypatch):
    (tmp_path / "file.txt").write_text("inside")
    monkeypatch.chdir(tmp_path)
    agent = Agent(tool_registry={"cat": TOOL_REGISTRY["read_file"]})
    assert agent.tool_registry["cat"]("file.txt").model_output["content"] == "inside"


def recording_decorator(decorated_tools):
    def tool_decorator(tool):
        decorated_tools.append(tool)
        return functools.wraps(tool)(lambda *args, **kwargs: tool(*args, **kwargs))
    return tool_decorator


def test_explicit_file_tools_are_decorated_and_keep_their_root(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "file.txt").write_text("inside")
    file_tools = create_file_tools(workspace)
    monkeypatch.chdir(tmp_path)
    decorated_tools = []

    agent = Agent(tool_registry=file_tools, builtin_tool_decorator=recording_decorator(decorated_tools))

    assert decorated_tools == list(file_tools.values())
    assert agent.tool_registry["read_file"]("file.txt").model_output["content"] == "inside"


def test_custom_wrapper_around_file_tool_is_not_decorated():
    @functools.wraps(TOOL_REGISTRY["read_file"])
    def custom_read_file(filename):
        return TOOL_REGISTRY["read_file"](filename)

    decorated_tools = []
    agent = Agent(tool_registry={"read_file": custom_read_file}, builtin_tool_decorator=recording_decorator(decorated_tools))

    assert decorated_tools == []
    assert agent.tool_registry["read_file"] is custom_read_file


def test_agents_keep_independent_roots_without_changing_shared_registry(tmp_path, monkeypatch):
    shared_registry = {"read_file": TOOL_REGISTRY["read_file"]}
    agents = []
    for name in ("first", "second"):
        workspace = tmp_path / name
        workspace.mkdir()
        (workspace / "file.txt").write_text(name)
        monkeypatch.chdir(workspace)
        agents.append(Agent(tool_registry=shared_registry))

    assert agents[0].tool_registry["read_file"]("file.txt").model_output["content"] == "first"
    assert agents[1].tool_registry["read_file"]("file.txt").model_output["content"] == "second"
    assert shared_registry["read_file"] is TOOL_REGISTRY["read_file"]
