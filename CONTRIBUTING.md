# Contributing

We welcome contributions and pull requests.
Extending the supported out-of-the-box tools is especially welcome, See `autom8/tools.py`.

## Install locally

Start by cloning the **GitHub** repository, then create and activate a virtual environment before installing with the dev extra:

```bash
git clone https://github.com/beakta/autom8.git
cd autom8
python -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
```

## Run the example

Runnable examples live in `examples/`, one subfolder per example.

Run the multi-agent CLI example from the repository root:

```bash
python examples/multi_agent_cli/autom8_CLI.py
```


## Interaction graph UI
Agents send traces through `autom8/tracing.py`; the FastAPI server that receives and serves them is in `autom8/server/` (`app.py` for the endpoints, `store.py` for SQLite), and the React source is in `ui/`.
Install the optional server dependencies with `pip install -e '.[ui]'` and the frontend dependencies:
```bash
npm --prefix ui ci
autom8 ui
```

Open `http://localhost:5173`.
The command starts both servers and `Ctrl+C` stops both.
API requests are proxied to port 8000, or the port selected with `autom8 ui --port`.
Run `python -m pytest` with the UI extra installed to include the web API checks.

To record multi-agent activity, run `python examples/multi_agent_cli/autom8_CLI.py` from the repository root with the dev extra installed and provider credentials configured.
Each question goes to `coder` and `reviewer` sequentially, then `synthesizer` combines their independent answers.
The executors share read-only Python and MCP tools; the synthesizer has no tools. All three agents record under the same configuration.
Ask both executors to list the current directory, then refresh the UI to inspect their separate uses of `list_files`.
