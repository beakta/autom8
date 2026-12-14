"""Local graph API and OTLP trace receiver, available through the optional ui extra."""

import argparse
from datetime import datetime
import gzip
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

from . import store
from ..tracing import DEFAULT_API_PORT, OTLP_CONTENT_TYPE, TRACES_PATH

FRONTEND_PORT = 5173
FRONTEND_ORIGINS = {f"http://localhost:{FRONTEND_PORT}", f"http://127.0.0.1:{FRONTEND_PORT}"}


def create_app(path: str | None = None):
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.responses import JSONResponse, Response
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    app = FastAPI(title="autom8", docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
    selected_path = store.database_path(path)

    @app.exception_handler(sqlite3.Error)
    async def database_error(request, error):
        return JSONResponse(status_code=503, content={"detail": "Cannot read the autom8 database. Check its schema version and permissions."})

    @app.post(TRACES_PATH)
    async def receive_traces(request: Request):
        # Browsers cannot send this content type cross-site without a CORS preflight, which this API never approves.
        if request.headers.get("content-type") != OTLP_CONTENT_TYPE:
            raise HTTPException(status_code=415, detail=f"Send OTLP traces as {OTLP_CONTENT_TYPE}.")
        body = await request.body()
        try:
            store.write_spans(selected_path, gzip.decompress(body) if request.headers.get("content-encoding") == "gzip" else body)
        except (DecodeError, gzip.BadGzipFile) as error:
            raise HTTPException(status_code=400, detail="The request body is not a valid OTLP export request.") from error
        return Response(content=ExportTraceServiceResponse().SerializeToString(), media_type=OTLP_CONTENT_TYPE)

    @app.get("/api/configurations")
    def configurations():
        with store.read_database(selected_path) as connection:
            return [] if connection is None else store.configurations(connection)

    @app.get("/api/runs")
    def runs(graph_id: str, agent_id: str | None = None, run_id: str | None = None, conversation_id: str | None = None,
             since: datetime | None = None, execution_id: str | None = None):
        condition, parameters = store.run_filter(graph_id, agent_id, run_id, conversation_id, since, execution_id)
        with store.read_database(selected_path) as connection:
            return [] if connection is None else store.runs(connection, condition, parameters)

    @app.get("/api/graph")
    def graph(graph_id: str, agent_id: str | None = None, run_id: str | None = None, conversation_id: str | None = None,
              since: datetime | None = None, execution_id: str | None = None):
        condition, parameters = store.run_filter(graph_id, agent_id, run_id, conversation_id, since, execution_id)
        with store.read_database(selected_path) as connection:
            return store.graph_data(connection, condition, parameters)

    @app.get("/api/calls")
    def calls(graph_id: str, agent_id: str | None = None, run_id: str | None = None, conversation_id: str | None = None,
              since: datetime | None = None, tool_key: str | None = None, limit: int = Query(default=100, ge=1, le=500),
              execution_id: str | None = None):
        condition, parameters = store.run_filter(graph_id, agent_id, run_id, conversation_id, since, execution_id)
        if tool_key:
            condition += " AND tool_executions.tool_key = ?"
            parameters.append(tool_key)
        with store.read_database(selected_path) as connection:
            return [] if connection is None else store.calls(connection, condition, parameters, limit)

    @app.get("/api/runs/{run_id}/spans")
    def run_spans(run_id: str):
        with store.read_database(selected_path) as connection:
            return [] if connection is None else store.run_steps(connection, run_id)

    @app.get("/api/spans/{span_id}")
    def span(span_id: str):
        with store.read_database(selected_path) as connection:
            details = None if connection is None else store.span_details(connection, span_id)
        if details is None:
            raise HTTPException(status_code=404, detail="Span not found.")
        return details

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: str):
        with store.read_database(selected_path) as connection:
            return [] if connection is None else store.conversation(connection, conversation_id)

    @app.delete("/api/data", status_code=204)
    def delete_all_data(request: Request):
        # DELETE with a custom header cannot be sent cross-site without a CORS preflight, which this API never approves.
        if request.headers.get("origin") not in FRONTEND_ORIGINS or request.headers.get("x-autom8-confirm") != "delete-all":
            raise HTTPException(status_code=403, detail="Deleting recorded activity must be confirmed in the autom8 UI.")
        store.delete_all(selected_path)
        return Response(status_code=204)

    return app


def main():
    parser = argparse.ArgumentParser(prog="autom8")
    commands = parser.add_subparsers(dest="command", required=True)
    ui_parser = commands.add_parser("ui", help="Start the React frontend and local interaction graph API")
    ui_parser.add_argument("--database", help="SQLite path (defaults to AUTOM8_DATABASE_PATH or ~/.autom8/autom8.db)")
    ui_parser.add_argument("--port", type=int, default=DEFAULT_API_PORT)
    arguments = parser.parse_args()
    try:
        import uvicorn
    except ImportError as error:
        parser.exit(1, f"Install the UI dependencies with: pip install 'autom8[ui]'\n{error}\n")
    frontend_directory = Path(__file__).resolve().parents[2] / "ui"
    vite_script = frontend_directory / "node_modules" / "vite" / "bin" / "vite.js"
    if not (frontend_directory / "package.json").is_file():
        parser.exit(1, "Run autom8 ui from an editable installation of the repository: pip install -e '.[ui]'\n")
    node = shutil.which("node")
    if node is None or not vite_script.is_file():
        parser.exit(1, "Install Node.js and run npm ci in the ui directory first.\n")
    environment = {**os.environ, "AUTOM8_DATABASE_PATH": str(store.database_path(arguments.database)),
                   "AUTOM8_API_URL": f"http://127.0.0.1:{arguments.port}"}
    processes = []

    def stop(signal_number, frame):
        raise KeyboardInterrupt

    # The servers run in their own sessions, so a closed terminal (SIGHUP) or kill (SIGTERM) must go through the same cleanup as Ctrl+C.
    for signal_name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, signal_name):  # Windows has no SIGHUP.
            signal.signal(getattr(signal, signal_name), stop)
    try:
        processes.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "autom8.server.app:create_app", "--factory", "--host", "127.0.0.1",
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
