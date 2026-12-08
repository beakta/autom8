"""Local graph API, available through the optional ui extra. It is read-only except for deleting all recorded activity."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

from .recording import RUN_FAILED, TOOL_CALL_FAILED, TOOL_CALL_STARTED, database_path

FRONTEND_PORT = 5173
FRONTEND_ORIGINS = {f"http://localhost:{FRONTEND_PORT}", f"http://127.0.0.1:{FRONTEND_PORT}"}


@contextmanager
def read_database(path):
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")  # Read every query from one snapshot while agents keep writing.
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            raise sqlite3.DatabaseError("Unsupported autom8 database version")
        yield connection if version else None  # Version 0: an agent is still creating the schema.


def run_filter(graph_id, agent_id=None, run_id=None, conversation_id=None, since=None, execution_id=None):
    conditions = ["runs.graph_id = ?"]
    parameters = [graph_id]
    if execution_id is not None:
        conditions.append("runs.execution_id = ?")
        parameters.append(execution_id)
    for column, value in (("agent_id", agent_id), ("id", run_id), ("conversation_id", conversation_id), ("started_at", since)):
        if value:
            if column == "started_at":
                value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
                value = value.isoformat(timespec="microseconds")
            operator = ">=" if column == "started_at" else "="
            conditions.append(f"runs.{column} {operator} ?")
            parameters.append(value)
    return " AND ".join(conditions), parameters


def graph_data(connection, condition, parameters):
    if connection is None:
        return {"nodes": [], "edges": []}
    selected_runs = f"""WITH selected AS (SELECT * FROM runs WHERE {condition}),
        latest AS (SELECT id, request_count FROM (SELECT id, request_count,
                                                         ROW_NUMBER() OVER (PARTITION BY agent_id ORDER BY last_request_at DESC, id DESC) AS position
                                                  FROM selected WHERE request_count > 0) WHERE position = 1) """

    def query(sql, *extra_parameters):
        return connection.execute(selected_runs + sql, [*parameters, *extra_parameters]).fetchall()

    agents = query("""SELECT agent_id, COUNT(*) AS runs, SUM(event = ?) AS failures, json_group_array(DISTINCT model) AS models,
                      MAX(COALESCE(ended_at, started_at)) AS last_active,
                      CASE WHEN SUM(ended_at IS NOT NULL AND cost_usd IS NULL) THEN NULL ELSE COALESCE(SUM(cost_usd), 0) END AS cost_usd
                      FROM selected GROUP BY agent_id""", RUN_FAILED)
    access = query("""SELECT selected.agent_id, availability.tool_key, availability.name, availability.kind, availability.server,
                      MAX(latest.id IS NOT NULL) AS available_last_observed FROM availability JOIN selected ON selected.id = availability.run_id
                      LEFT JOIN latest ON latest.id = availability.run_id AND latest.request_count = availability.request_index
                      GROUP BY selected.agent_id, availability.tool_key""")
    usage = query("""SELECT selected.agent_id, tool_calls.tool_key, tool_calls.name, tool_calls.kind, tool_calls.server, COUNT(*) AS calls,
                     SUM(tool_calls.event = ?) AS failures, SUM(tool_calls.event = ?) AS unfinished, MAX(tool_calls.started_at) AS last_used,
                     AVG(tool_calls.duration_ms) AS average_duration_ms, MAX(COALESCE(tool_calls.ended_at, tool_calls.started_at)) AS last_activity,
                     json_group_array(DISTINCT tool_calls.error_type) AS error_types
                     FROM tool_calls JOIN selected ON selected.id = tool_calls.run_id GROUP BY selected.agent_id, tool_calls.tool_key""",
                  TOOL_CALL_FAILED, TOOL_CALL_STARTED)
    nodes = {f"agent:{row['agent_id']}": {"id": f"agent:{row['agent_id']}", "label": row["agent_id"], "kind": "agent", "runs": row["runs"],
                                          "failures": row["failures"], "models": sorted(json.loads(row["models"])), "last_active": row["last_active"],
                                          "cost_usd": row["cost_usd"]}
             for row in agents}
    edges = {}
    usage_fields = ("calls", "failures", "unfinished", "last_used", "average_duration_ms")

    def tool_edge(row):
        tool_node_id = f"tool:{row['tool_key']}"
        nodes.setdefault(tool_node_id, {"id": tool_node_id, "label": row["name"], "kind": row["kind"], "server": row["server"]})
        if row["server"]:
            server_node_id = f"server:{row['server']}"
            nodes.setdefault(server_node_id, {"id": server_node_id, "label": row["server"], "kind": "server"})
            server_edge_id = f"provider:{row['tool_key']}"
            edges.setdefault(server_edge_id, {"id": server_edge_id, "source": tool_node_id, "target": server_node_id, "relation": "provided_by"})
        return edges.setdefault((row["agent_id"], row["tool_key"]), {
            "id": f"usage:{row['agent_id']}:{row['tool_key']}", "source": f"agent:{row['agent_id']}", "target": tool_node_id,
            "tool_key": row["tool_key"], "agent_id": row["agent_id"], "available_last_observed": False,
            "calls": 0, "failures": 0, "unfinished": 0, "last_used": None, "average_duration_ms": None, "error_types": [],
        })

    for row in access:
        tool_edge(row)["available_last_observed"] = bool(row["available_last_observed"])
    for row in usage:
        tool_edge(row).update({**{field: row[field] for field in usage_fields},
                               "error_types": sorted(error_type for error_type in json.loads(row["error_types"]) if error_type)})
        agent = nodes[f"agent:{row['agent_id']}"]
        agent["last_active"] = max(agent["last_active"], row["last_activity"])
    for edge in edges.values():
        if "calls" in edge:
            if nodes[edge["target"]]["kind"] == "unknown":
                edge["relation"] = "not_offered"  # The model called a tool name it was never offered.
            else:
                edge["relation"] = "used" if edge["calls"] else "has_access" if edge["available_last_observed"] else "had_access"
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


def create_app(path: str | None = None):
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.responses import JSONResponse, Response
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    app = FastAPI(title="autom8", docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
    selected_path = database_path(path)

    @app.exception_handler(sqlite3.Error)
    async def database_error(request, error):
        return JSONResponse(status_code=503, content={"detail": "Cannot read the autom8 database. Check its schema version and permissions."})

    @app.get("/api/configurations")
    def configurations():
        with read_database(selected_path) as connection:
            if connection is None:
                return []
            return [{**dict(row), "agents": sorted(json.loads(row["agents"])),
                     "execution_ids": sorted(value for value in json.loads(row["execution_ids"]) if value is not None)}
                    for row in connection.execute("""
                SELECT graph_id, (SELECT graph_label FROM runs AS latest WHERE latest.graph_id = runs.graph_id
                                  ORDER BY started_at DESC LIMIT 1) AS label,
                       COUNT(*) AS runs, MAX(started_at) AS last_run, json_group_array(DISTINCT agent_id) AS agents,
                       json_group_array(DISTINCT execution_id) AS execution_ids
                FROM runs GROUP BY graph_id ORDER BY last_run DESC
            """)]

    @app.get("/api/runs")
    def runs(graph_id: str, agent_id: str | None = None, run_id: str | None = None, conversation_id: str | None = None,
             since: datetime | None = None, execution_id: str | None = None):
        condition, parameters = run_filter(graph_id, agent_id, run_id, conversation_id, since, execution_id)
        with read_database(selected_path) as connection:
            if connection is None:
                return []
            return [dict(row) for row in connection.execute(f"SELECT * FROM runs WHERE {condition} ORDER BY started_at DESC LIMIT 200", parameters)]

    @app.get("/api/graph")
    def graph(graph_id: str, agent_id: str | None = None, run_id: str | None = None, conversation_id: str | None = None,
              since: datetime | None = None, execution_id: str | None = None):
        condition, parameters = run_filter(graph_id, agent_id, run_id, conversation_id, since, execution_id)
        with read_database(selected_path) as connection:
            return graph_data(connection, condition, parameters)

    @app.get("/api/calls")
    def calls(graph_id: str, agent_id: str | None = None, run_id: str | None = None, conversation_id: str | None = None,
              since: datetime | None = None, tool_key: str | None = None, limit: int = Query(default=100, ge=1, le=500),
              execution_id: str | None = None):
        condition, parameters = run_filter(graph_id, agent_id, run_id, conversation_id, since, execution_id)
        if tool_key:
            condition += " AND tool_calls.tool_key = ?"
            parameters.append(tool_key)
        with read_database(selected_path) as connection:
            if connection is None:
                return []
            return [dict(row) for row in connection.execute(f"""
                SELECT tool_calls.*, runs.agent_id, runs.chat_id, runs.conversation_id, runs.execution_id
                FROM tool_calls JOIN runs ON runs.id = tool_calls.run_id
                WHERE {condition} ORDER BY tool_calls.started_at DESC LIMIT ?
            """, [*parameters, limit])]

    @app.delete("/api/data", status_code=204)
    def delete_all_data(request: Request):
        # DELETE with a custom header cannot be sent cross-site without a CORS preflight, which this API never approves.
        if request.headers.get("origin") not in FRONTEND_ORIGINS or request.headers.get("x-autom8-confirm") != "delete-all":
            raise HTTPException(status_code=403, detail="Deleting recorded activity must be confirmed in the autom8 UI.")
        if selected_path.is_file():
            with closing(sqlite3.connect(selected_path)) as connection:
                connection.execute("PRAGMA secure_delete = ON")  # Overwrite deleted rows instead of only marking them free.
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    version = connection.execute("PRAGMA user_version").fetchone()[0]
                    if version not in (0, 1):
                        raise sqlite3.DatabaseError("Unsupported autom8 database version")
                    if version:
                        for table in ("availability", "tool_calls", "runs"):
                            connection.execute(f"DELETE FROM {table}")
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # Drop older copies of the rows from the write-ahead log.
        return Response(status_code=204)

    return app


def main():
    parser = argparse.ArgumentParser(prog="autom8")
    commands = parser.add_subparsers(dest="command", required=True)
    ui_parser = commands.add_parser("ui", help="Start the React frontend and local interaction graph API")
    ui_parser.add_argument("--database", help="SQLite path (defaults to AUTOM8_DATABASE_PATH or ~/.autom8/autom8.db)")
    ui_parser.add_argument("--port", type=int, default=8000)
    arguments = parser.parse_args()
    try:
        import uvicorn
    except ImportError as error:
        parser.exit(1, f"Install the UI dependencies with: pip install 'autom8[ui]'\n{error}\n")
    frontend_directory = Path(__file__).resolve().parent.parent / "ui"
    vite_script = frontend_directory / "node_modules" / "vite" / "bin" / "vite.js"
    if not (frontend_directory / "package.json").is_file():
        parser.exit(1, "Run autom8 ui from an editable installation of the repository: pip install -e '.[ui]'\n")
    node = shutil.which("node")
    if node is None or not vite_script.is_file():
        parser.exit(1, "Install Node.js and run npm ci in the ui directory first.\n")
    environment = {**os.environ, "AUTOM8_DATABASE_PATH": str(database_path(arguments.database)),
                   "AUTOM8_API_URL": f"http://127.0.0.1:{arguments.port}"}
    processes = []

    def stop(signal_number, frame):
        raise KeyboardInterrupt

    # The servers run in their own sessions, so a closed terminal (SIGHUP) or kill (SIGTERM) must go through the same cleanup as Ctrl+C.
    for signal_name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, signal_name):  # Windows has no SIGHUP.
            signal.signal(getattr(signal, signal_name), stop)
    try:
        processes.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "autom8.ui:create_app", "--factory", "--host", "127.0.0.1",
                                           "--port", str(arguments.port)], env=environment, start_new_session=True))
        processes.append(subprocess.Popen([node, str(vite_script), "--host", "localhost", "--port", str(FRONTEND_PORT), "--strictPort"],
                                           cwd=frontend_directory, env=environment, start_new_session=True))
        print(f"Autom8 graph: http://localhost:{FRONTEND_PORT}", flush=True)
        while all(process.poll() is None for process in processes):
            time.sleep(0.2)
        parser.exit(next(process.returncode for process in processes if process.returncode is not None))
    except KeyboardInterrupt:
        pass
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
