import atexit
import base64
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .results import ToolResult

GRAY = "\u001b[38;5;245m"
RESET = "\u001b[0m"



####################
# FILE - READ & WRITE
####################
class FileTools:
    """File tools confined to a workspace root, defaulting to the current working directory."""

    def __init__(self, workspace_root: str | Path | None = None):
        self.workspace_root = Path(workspace_root or Path.cwd()).expanduser().resolve()


    def _resolve_abs_path(self, path_str: str) -> Path:
        path = (self.workspace_root / Path(path_str).expanduser()).resolve()
        if not path.is_relative_to(self.workspace_root):
            raise PermissionError(f"{path_str} is outside the workspace {self.workspace_root}")
        return path


    def read_file(self, filename: str = ".") -> ToolResult:
        """
        Gets the full content of a file provided by the user.
        :param filename: The name of the file to read.
        :return: A tool result containing the file path and content.
        """
        print(f"{GRAY}Reading {filename} {RESET}")
        try:
            full_path = self._resolve_abs_path(filename)
            with open(str(full_path), "r") as f:
                content = f.read()
            result = {"file_path": str(full_path), "content": content}
            return ToolResult(type="data", values=[result], model_output=result)
        except Exception as e:
            result = {"error": str(e)}
            return ToolResult(type="data", values=[result], model_output=result, is_error=True)


    def list_files(self, path: str = ".") -> ToolResult:
        """
        Lists the files in a directory provided by the user.
        :param path: The path to a directory to list files from.
        :return: A tool result containing the files in the directory.
        """
        print(f"{GRAY}Listing files at {path} {RESET}")
        try:
            full_path = self._resolve_abs_path(path)
            all_files = []
            for item in full_path.iterdir():
                all_files.append({"filename": item.name, "type": "file" if item.is_file() else "dir"})
            result = {"path": str(full_path), "files": all_files}
            return ToolResult(type="data", values=[result], model_output=result)
        except Exception as e:
            result = {"error": str(e)}
            return ToolResult(type="data", values=[result], model_output=result, is_error=True)


    def edit_file(self, path: str = ".", old_str: str = "", new_str: str = "") -> ToolResult:
        """
        Replaces first occurrence of old_str with new_str in file. If old_str is empty,
        create/overwrite file with new_str.
        :param path: The path to the file to edit.
        :param old_str: The string to replace.
        :param new_str: The string to replace with.
        :return: A tool result containing the path and action taken.
        """
        print(f"{GRAY}Editing file {path} {RESET}")
        try:
            full_path = self._resolve_abs_path(path)
            if not full_path.exists() and old_str != "":
                result = {"path": str(full_path), "action": "path does not exist"}
                return ToolResult(type="data", values=[result], model_output=result, is_error=True)
            if old_str == "":
                full_path.write_text(new_str, encoding="utf-8")
                result = {"path": str(full_path), "action": f"Created file {path}"}
                return ToolResult(type="data", values=[result], model_output=result)
            original = full_path.read_text(encoding="utf-8")
            if original.find(old_str) == -1:
                result = {"path": str(full_path), "action": "old_str not found"}
                return ToolResult(type="data", values=[result], model_output=result, is_error=True)
            edited = original.replace(old_str, new_str, 1)
            full_path.write_text(edited, encoding="utf-8")
            result = {"path": str(full_path), "action": "Edited: old_str replaced by new_str successfully"}
            return ToolResult(type="data", values=[result], model_output=result)
        except Exception as e:
            result = {"error": str(e)}
            return ToolResult(type="data", values=[result], model_output=result, is_error=True)


    def create_directory(self, path: str = ".") -> ToolResult:
        """
        Creates a directory at the provided path. If parent directories do not exist,
        they are created automatically.
        :param path: The path to create.
        :return: A tool result containing the path and action taken.
        """
        print(f"{GRAY}Creating directory {path} {RESET}")
        try:
            full_path = self._resolve_abs_path(path)
            full_path.mkdir(parents=True, exist_ok=True)
            result = {"path": str(full_path), "action": "Directory created successfully"}
            return ToolResult(type="data", values=[result], model_output=result)
        except Exception as e:
            result = {"error": str(e)}
            return ToolResult(type="data", values=[result], model_output=result, is_error=True)


def create_file_tools(workspace_root: str | Path | None = None) -> dict:
    """Return a tool registry with the file tools confined to workspace_root."""
    file_tools = FileTools(workspace_root)
    return {
        "read_file": file_tools.read_file,
        "list_files": file_tools.list_files,
        "edit_file": file_tools.edit_file,
        "create_directory": file_tools.create_directory,
    }


_default_file_tools = FileTools()
read_file_tool = _default_file_tools.read_file
list_files_tool = _default_file_tools.list_files
edit_file_tool = _default_file_tools.edit_file
create_directory_tool = _default_file_tools.create_directory


def bind_file_tools(tool_registry: dict) -> dict:
    """Return a copy of tool_registry with the default file tools rebound to the current working directory."""
    file_tools = FileTools()
    return {tool_name: getattr(file_tools, tool.__name__) if getattr(tool, "__self__", None) is _default_file_tools else tool
            for tool_name, tool in tool_registry.items()}



####################
# GIT
####################
def git_status_tool() -> ToolResult:
    """
    Return git status --porcelain output for the current repository.

    IMPORTANT: This function is read-only. It does not modify the working tree or index.
    Use it to determine what files are modified/untracked/staged in a parse-friendly format.

    Returns:
        A tool result containing the raw stdout from git status --porcelain.

    Raises:
        subprocess.CalledProcessError: If Git fails (e.g. repository not initialized).
    """
    import subprocess
    print(f"{GRAY}Running git status {RESET}")
    cmd = ["git", "status", "--porcelain"]
    result = subprocess.run(cmd, check=True, text=True, capture_output=True)
    return ToolResult(type="data", values=[result.stdout], model_output=result.stdout)


def git_add_tool(path: str) -> ToolResult:
    """
    Stage a specific path with git add -- path.

    IMPORTANT: Only call this function when the user has explicitly asked you to stage a file
    (or clearly instructed you to prepare changes for a commit). Do NOT call it proactively.

    This stages the provided file/directory path only (not the whole repo).

    Args:
        path: The file or directory path to stage.

    Raises:
        subprocess.CalledProcessError: If Git fails (e.g. path does not exist, repository not initialized).
    """
    import subprocess
    print(f"{GRAY}Running git add -- {path} {RESET}")
    cmd = ["git", "add", "--", path]
    subprocess.run(cmd, check=True, text=True)
    return ToolResult(type="data", values=[], model_output={"status": "success", "message": f"Staged {path}."})


def git_diff_tool(path: Optional[str] = None) -> ToolResult:
    """
    Return a unified diff from git diff.

    IMPORTANT: This function is read-only. It does not modify the working tree or index.
    Use it to review changes before staging or committing.

    Args:
        path: If provided, limits the diff to this path.

    Returns:
        A tool result containing the raw stdout from the diff command.

    Raises:
        subprocess.CalledProcessError: If Git fails (e.g. repository not initialized).
    """
    import subprocess
    cmd = ["git", "diff"]
    if path is not None:
        print(f"{GRAY}Running git diff -- {path} {RESET}")
        cmd.append("--")
        cmd.append(path)
    else: print(f"{GRAY}Running git diff {RESET}")
    result = subprocess.run(cmd, check=True, text=True, capture_output=True)
    return ToolResult(type="data", values=[result.stdout], model_output=result.stdout)


def git_commit_tool(message: str) -> ToolResult:
    """
    Create a local Git commit using the Autom8 bot identity.

    IMPORTANT: Only call this function when the user has explicitly requested that changes be committed
    or has clearly instructed you to upload/share the work via Git.
    Do NOT call this function proactively just because files changed, tests pass, or a task seems finished.
    If the user has not asked for a commit, leave the working tree as-is and report what changed instead.

    This function performs a local git commit and does not push to any remote.
    Authentication/SSH keys are not used here; those are only relevant for git push.

    Args:
        message: The commit message to use.

    Raises:
        subprocess.CalledProcessError: If Git refuses to create the commit (e.g. nothing staged to commit,
        commit hooks fail, repository not initialized, etc.).
    """
    import subprocess
    print(f"{GRAY}Committing changes with message: {message} {RESET}")
    cmd = [
        "git",
        "-c", "user.name=autom8",
        "-c", "user.email=autom8robot@proton.me",
        "-c", "commit.gpgsign=false",
        "commit",
        "-m", message,
    ]
    subprocess.run(cmd, check=True, text=True)
    return ToolResult(type="data", values=[], model_output={"status": "success", "message": "Commit created."})




####################
# BROWSER
####################
_browser_playwright = None
_browser = None
_browser_page = None


def _get_browser_page():
    global _browser_playwright, _browser, _browser_page
    if _browser_page is not None and not _browser_page.is_closed() and _browser.is_connected():
        return _browser_page
    cleanup_result = browser_close_tool()
    if cleanup_result.is_error:
        raise RuntimeError(cleanup_result.model_output["error"])
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise RuntimeError("Browser tools require pip install 'autom8[browser]' and python -m playwright install chromium.") from error
    try:
        _browser_playwright = sync_playwright().start()
        _browser = _browser_playwright.chromium.launch(headless=True)
        _browser_page = _browser.new_page()
        _browser_page.set_default_timeout(10000)
        _browser_page.set_default_navigation_timeout(30000)
    except Exception:
        browser_close_tool()
        raise
    return _browser_page


def _browser_snapshot(page) -> ToolResult:
    snapshot = page.locator("body").aria_snapshot()
    result = {"url": page.url, "title": page.title(), "snapshot": snapshot[:20000], "truncated": len(snapshot) > 20000}
    return ToolResult(type="data", values=[result], model_output=result)


def browser_navigate_tool(url: str) -> ToolResult:
    """
    Open a URL in the shared browser page and inspect the resulting page.

    Args:
        url: A complete http or https URL, such as "https://example.com". Other schemes,
            such as file://, are rejected.

    Returns:
        On success, an object containing url (the current URL after redirects), title,
        snapshot (the page's accessibility tree as text), and truncated (whether the
        snapshot exceeded the 20,000-character limit). The tree describes content and
        controls using roles and accessible names, such as button "Submit".
        On failure, an object containing error and a message explaining what to check.

    Starts headless Chromium on first use. Navigation replaces the current page;
    cookies and session state are shared by all browser tools and agents in this process
    until browser_close. Call browser tools sequentially.
    Waits for the initial HTML document to load, with a 30-second navigation timeout.
    Dynamic content may still be loading; use browser_snapshot to inspect it again.
    Use the returned roles and names to choose targets for browser_click or browser_fill.
    A navigation error does not mean the page is unchanged; inspect before retrying.
    """
    try:
        url_scheme = urlparse(url).scheme
    except ValueError:
        url_scheme = None
    if url_scheme not in ("http", "https"):
        result = {"error": f"Invalid URL or unsupported scheme in {url!r}; only http and https URLs are allowed."}
        return ToolResult(type="data", values=[result], model_output=result, is_error=True)
    try:
        page = _get_browser_page()
        page.goto(url, wait_until="domcontentloaded")
        return _browser_snapshot(page)
    except Exception as error:
        result = {"error": str(error), "message": "Navigation or snapshot failed; inspect browser_snapshot before retrying."}
        return ToolResult(type="data", values=[result], model_output=result, is_error=True)


def browser_snapshot_tool() -> ToolResult:
    """
    Inspect the current shared browser page without navigating or interacting with it.
    Takes no arguments. Use this to identify controls, check an action's outcome,
    or inspect content that loaded after the previous snapshot.

    Returns:
        On success, an object containing url, title, snapshot (the page's accessibility
        tree as text, limited to 20,000 characters), and truncated (whether text was cut off).
        On failure, an object containing error.

    The tree describes content and controls using roles and accessible names.
    For example, textbox "Email" can be targeted with 'role=textbox[name="Email"]',
    and button "Submit" with 'role=button[name="Submit"]'. Use names observed in the
    snapshot; do not invent selectors or assume missing content is absent when truncated.
    This is structured text, not a screenshot or the page's HTML source. It does not
    provide iframe contents or switch tabs. It does not wait for all dynamic content.
    All browser tools share the same page. If no session exists, this starts a blank
    browser page; use browser_navigate to open a website.
    Call browser tools sequentially.
    """
    try:
        return _browser_snapshot(_get_browser_page())
    except Exception as error:
        result = {"error": str(error)}
        return ToolResult(type="data", values=[result], model_output=result, is_error=True)


def browser_screenshot_tool() -> ToolResult:
    """
    Capture the visible part of the current shared browser page as an image.
    Takes no arguments. Use this when the text snapshot is not enough, such as for
    layout, images, charts, or canvas content. Prefer browser_snapshot for finding
    controls and reading text; screenshots are much larger.

    Returns:
        On success, a JPEG image of the viewport. On failure, an object containing error.

    All browser tools share the same page.
    If no session exists, this starts a blank browser page.
    Call browser tools sequentially.
    """
    try:
        screenshot = _get_browser_page().screenshot(type="jpeg", quality=70)
        image_url = "data:image/jpeg;base64," + base64.b64encode(screenshot).decode()
        return ToolResult(type="image", values=[image_url], model_output=image_url)
    except Exception as error:
        result = {"error": str(error)}
        return ToolResult(type="data", values=[result], model_output=result, is_error=True)


def browser_click_tool(selector: str) -> ToolResult:
    """
    Click one control in the current shared page, then inspect the resulting page.

    Args:
        selector: A Playwright selector matching exactly one element. Derive it from
            an observed snapshot, e.g. 'role=button[name="Submit"]' or
            'role=link[name="Sign in"]'. CSS selectors also work when attributes are known.

    Returns:
        On success, an object containing url, title, snapshot (the updated accessibility
        tree, limited to 20,000 characters), and truncated (whether text was cut off).
        On failure, an object containing error and a message explaining what to check.

    Navigate to a website before clicking. Waits up to 10 seconds for the target to
    become actionable. An ambiguous selector fails rather than choosing an element.
    Inspect the latest snapshot and refine the selector if it matches multiple controls.
    Clicking may submit a form or navigate. Check the returned snapshot to confirm the
    outcome; call browser_snapshot again if content is still loading. Links that open
    another tab do not change the page these tools control.
    If an error occurs, the click may already have taken effect. Inspect the page before
    retrying, especially for submissions.
    Call browser tools sequentially.
    """
    try:
        page = _get_browser_page()
        page.locator(selector).click()
        return _browser_snapshot(page)
    except Exception as error:
        result = {
            "error": str(error),
            "message": "Click or snapshot failed; inspect browser_snapshot before retrying. The click may have taken effect.",
        }
        return ToolResult(type="data", values=[result], model_output=result, is_error=True)


def browser_fill_tool(selector: str, value: str) -> ToolResult:
    """
    Replace the contents of one editable field in the current shared page.

    Args:
        selector: A Playwright selector matching exactly one input, textarea, or
            contenteditable element. Derive it from an observed snapshot, e.g.
            'role=textbox[name="Email"]'. CSS selectors also work when attributes are known.
        value: The complete text to enter. Replaces existing text; an empty string clears it.

    Returns:
        On success, an object containing url, title, snapshot (the updated accessibility
        tree, limited to 20,000 characters), and truncated (whether text was cut off).
        On failure, an object containing error and a message explaining what to check.

    Navigate to a website before filling fields. Waits up to 10 seconds for the field
    to become visible, enabled, and editable. An ambiguous selector fails rather than
    choosing a field; inspect the latest snapshot and refine the selector.
    Filling triggers input events but does not press Enter or explicitly submit a form.
    Use browser_click on the submit button when ready. This tool does not select dropdown
    options, toggle checkboxes, or upload files.
    If an error occurs, the value may already have been entered. Inspect browser_snapshot
    before retrying.
    Call browser tools sequentially.
    """
    try:
        page = _get_browser_page()
        page.locator(selector).fill(value)
        return _browser_snapshot(page)
    except Exception as error:
        result = {
            "error": str(error),
            "message": "Fill or snapshot failed; inspect browser_snapshot before retrying. The value may have been entered.",
        }
        return ToolResult(type="data", values=[result], model_output=result, is_error=True)


def browser_close_tool() -> ToolResult:
    """
    Close the shared browser and discard its cookies, login state, and open pages.
    Takes no arguments. Call when the browser task is finished and the session is no
    longer needed. Keep it open when subsequent steps need the same page or login state.

    Returns:
        On success, {"status": "closed"}, including when no browser was running.
        On failure, an object containing error; the stored session references are cleared.

    Affects every agent using these browser tools in this Python process. Closing is
    safe to repeat and does not start a browser. The next browser action starts a fresh
    session; use browser_navigate to open a website again.
    Browser sessions remain open across agent invocations and conversation resets until
    closed. Normal process exit also attempts cleanup.
    Call browser tools sequentially.
    """
    global _browser_playwright, _browser, _browser_page
    try:
        try:
            if _browser is not None:
                _browser.close()
        finally:
            if _browser_playwright is not None:
                _browser_playwright.stop()
    except Exception as error:
        result = {"error": str(error)}
        return ToolResult(type="data", values=[result], model_output=result, is_error=True)
    finally:
        _browser_playwright = None
        _browser = None
        _browser_page = None
    result = {"status": "closed"}
    return ToolResult(type="data", values=[result], model_output=result)


atexit.register(browser_close_tool)


TOOL_REGISTRY = {
    # CLI tools
    "read_file": read_file_tool,
    "list_files": list_files_tool,
    "edit_file": edit_file_tool,
    "create_directory": create_directory_tool,
    # Git tools
    "git_status": git_status_tool,
    "git_add": git_add_tool,
    "git_diff": git_diff_tool,
    "git_commit": git_commit_tool,
    # Browser tools (optional Playwright dependency)
    "browser_navigate": browser_navigate_tool,
    "browser_snapshot": browser_snapshot_tool,
    "browser_screenshot": browser_screenshot_tool,
    "browser_click": browser_click_tool,
    "browser_fill": browser_fill_tool,
    "browser_close": browser_close_tool,
}
