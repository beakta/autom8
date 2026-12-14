"""SQLite store for spans received over OTLP, and the run, request, and tool-call views the UI reads."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

AUTOM8_DATABASE_PATH = "~/.autom8/autom8.db"
SCHEMA_VERSION = 1
STATUS_ERROR = 2  # OpenTelemetry StatusCode.ERROR.
RUN_STARTED = "run_started"
RUN_COMPLETED = "run_completed"
RUN_FAILED = "run_failed"
TOOL_CALL_COMPLETED = "tool_call_completed"
TOOL_CALL_FAILED = "tool_call_failed"
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
INLINE_IMAGE_PREFIX = "data:image/"

SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    trace_id TEXT NOT NULL, span_id TEXT NOT NULL, parent_span_id TEXT, name TEXT NOT NULL, kind INTEGER NOT NULL,
    start_time_unix_nano INTEGER NOT NULL, end_time_unix_nano INTEGER NOT NULL, status_code INTEGER NOT NULL, status_message TEXT,
    attributes TEXT NOT NULL, events TEXT NOT NULL, resource_attributes TEXT NOT NULL, scope_name TEXT,
    PRIMARY KEY (trace_id, span_id)
);
CREATE INDEX IF NOT EXISTS spans_parent ON spans(trace_id, parent_span_id);
"""


def attribute(name: str, column: str = "attributes") -> str:
    return f"""json_extract({column}, '$."{name}"')"""


OPERATION = attribute("gen_ai.operation.name")

VIEWS = f"""
CREATE TEMP VIEW agent_runs AS
WITH run_spans AS (
    SELECT trace_id, span_id, start_time_unix_nano, end_time_unix_nano, status_code, attributes FROM spans WHERE {OPERATION} = 'invoke_agent'
    UNION ALL
    -- A run whose own span has not arrived yet is in progress; its finished steps carry the run's attributes.
    SELECT trace_id, parent_span_id, MIN(start_time_unix_nano), NULL, NULL, attributes FROM spans AS step
    WHERE {OPERATION} IN ('chat', 'execute_tool') AND parent_span_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM spans AS run WHERE run.trace_id = step.trace_id AND run.span_id = step.parent_span_id)
    GROUP BY trace_id, parent_span_id),
usage AS (
    SELECT trace_id, parent_span_id AS run_id, SUM({attribute("gen_ai.usage.input_tokens")}) AS input_tokens,
           SUM({attribute("gen_ai.usage.output_tokens")}) AS output_tokens
    FROM spans WHERE {OPERATION} = 'chat' GROUP BY trace_id, parent_span_id)
SELECT span_id AS id, run_spans.trace_id, {attribute("autom8.graph.id")} AS graph_id, {attribute("autom8.graph.label")} AS graph_label,
       {attribute("gen_ai.agent.id")} AS agent_id, {attribute("gen_ai.conversation.id")} AS conversation_id, {attribute("autom8.chat_id")} AS chat_id,
       {attribute("gen_ai.request.model")} AS model, {attribute("autom8.execution_id")} AS execution_id,
       iso_time(start_time_unix_nano) AS started_at, iso_time(end_time_unix_nano) AS ended_at,
       CASE WHEN end_time_unix_nano IS NULL THEN '{RUN_STARTED}' WHEN status_code = {STATUS_ERROR} THEN '{RUN_FAILED}' ELSE '{RUN_COMPLETED}' END AS event,
       {attribute("error.type")} AS error_type, CASE WHEN end_time_unix_nano IS NULL THEN NULL ELSE {attribute("autom8.cost_usd")} END AS cost_usd,
       usage.input_tokens, usage.output_tokens
FROM run_spans LEFT JOIN usage ON usage.trace_id = run_spans.trace_id AND usage.run_id = run_spans.span_id
WHERE {attribute("autom8.graph.id", "run_spans.attributes")} IS NOT NULL;  -- Spans from other OpenTelemetry sources are stored but are not autom8 runs.

CREATE TEMP VIEW tool_offers AS
SELECT span_id AS request_id, trace_id, parent_span_id AS run_id, start_time_unix_nano AS request_started,
       json_extract(tool.value, '$.key') AS tool_key, json_extract(tool.value, '$.name') AS name,
       json_extract(tool.value, '$.kind') AS kind, json_extract(tool.value, '$.server') AS server
FROM spans, json_each({attribute("autom8.tools")}) AS tool WHERE {OPERATION} = 'chat';

CREATE TEMP VIEW model_requests AS
SELECT span_id AS id, trace_id, parent_span_id AS run_id, start_time_unix_nano FROM spans WHERE {OPERATION} = 'chat';

CREATE TEMP VIEW tool_executions AS
SELECT span_id AS id, trace_id, parent_span_id AS run_id, {attribute("gen_ai.tool.call.id")} AS call_id, {attribute("autom8.tool.key")} AS tool_key,
       {attribute("gen_ai.tool.name")} AS name, {attribute("autom8.tool.kind")} AS kind, {attribute("autom8.tool.server")} AS server,
       iso_time(start_time_unix_nano) AS started_at, iso_time(end_time_unix_nano) AS ended_at,
       CASE WHEN status_code = {STATUS_ERROR} THEN '{TOOL_CALL_FAILED}' ELSE '{TOOL_CALL_COMPLETED}' END AS event,
       {attribute("error.type")} AS error_type, (end_time_unix_nano - start_time_unix_nano) / 1e6 AS duration_ms
FROM spans WHERE {OPERATION} = 'execute_tool';
"""


def database_path(path: str | None = None) -> Path:
    return Path(path or os.environ.get("AUTOM8_DATABASE_PATH", AUTOM8_DATABASE_PATH)).expanduser().resolve()


def iso_time(unix_nano: int | None) -> str | None:
    return None if unix_nano is None else (UNIX_EPOCH + timedelta(microseconds=unix_nano // 1000)).isoformat(timespec="microseconds")


def check_version(connection):
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION):
        raise sqlite3.DatabaseError(f"Unsupported autom8 database version: {version}")


def has_spans(connection) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'spans'").fetchone() is not None


@contextmanager
def read_database(path: Path):
    """Yield a read-only connection with the views, or None while no span has been stored."""
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.create_function("iso_time", 1, iso_time, deterministic=True)
        check_version(connection)
        if not has_spans(connection):
            yield None
            return
        connection.executescript(VIEWS)
        connection.execute("BEGIN")  # Read every query from one snapshot while spans keep arriving.
        yield connection


def without_binary(value):
    """Replace base64 payloads (data URLs and MCP image, audio, and blob content) with a size placeholder so stored traces stay small.
    Strings holding JSON are searched too, because tool outputs and messages usually arrive serialized."""
    if isinstance(value, str):
        if value.startswith(INLINE_IMAGE_PREFIX):
            return f"[image: {len(value.partition(',')[2]) * 3 // 4 // 1024} KB]"
        if value.startswith(("[", "{")):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                return value
            redacted = without_binary(decoded)
            return value if redacted == decoded else json.dumps(redacted)
        return value
    if isinstance(value, list):
        return [without_binary(item) for item in value]
    if isinstance(value, dict):
        return {key: f"[{value['mimeType']}: {len(item) * 3 // 4 // 1024} KB]" if key in ("data", "blob") and "mimeType" in value and isinstance(item, str)
                else without_binary(item) for key, item in value.items()}
    return value


def _value(any_value):
    kind = any_value.WhichOneof("value")
    if kind == "array_value":
        return [_value(item) for item in any_value.array_value.values]
    if kind == "kvlist_value":
        return _attributes(any_value.kvlist_value.values)
    if kind == "bytes_value":
        return any_value.bytes_value.hex()
    return getattr(any_value, kind) if kind else None


def _attributes(key_values) -> dict:
    return {key_value.key: _value(key_value.value) for key_value in key_values}


def write_spans(path: Path, request_body: bytes):
    """Store every span of an OTLP/protobuf export request without binary payloads. A span sent again replaces the earlier copy."""
    request = ExportTraceServiceRequest.FromString(request_body)
    rows = [(span.trace_id.hex(), span.span_id.hex(), span.parent_span_id.hex() or None, span.name, span.kind,
             span.start_time_unix_nano, span.end_time_unix_nano, span.status.code, span.status.message or None,
             json.dumps(without_binary(_attributes(span.attributes))),
             json.dumps([{"name": event.name, "time_unix_nano": event.time_unix_nano, "attributes": without_binary(_attributes(event.attributes))}
                         for event in span.events]),
             json.dumps(_attributes(resource_spans.resource.attributes)), scope_spans.scope.name or None)
            for resource_spans in request.resource_spans for scope_spans in resource_spans.scope_spans for span in scope_spans.spans]
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        check_version(connection)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA + f"PRAGMA user_version = {SCHEMA_VERSION};")
        with connection:
            connection.executemany(f"INSERT OR REPLACE INTO spans VALUES ({', '.join('?' * 13)})", rows)


def delete_all(path: Path):
    if not path.is_file():
        return
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA secure_delete = ON")  # Overwrite deleted rows instead of only marking them free.
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            check_version(connection)
            if has_spans(connection):
                connection.execute("DELETE FROM spans")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # Drop older copies of the rows from the write-ahead log.


def run_filter(graph_id, agent_id=None, run_id=None, conversation_id=None, since=None, execution_id=None):
    conditions = ["agent_runs.graph_id = ?"]
    parameters = [graph_id]
    if execution_id is not None:
        conditions.append("agent_runs.execution_id = ?")
        parameters.append(execution_id)
    for column, value in (("agent_id", agent_id), ("id", run_id), ("conversation_id", conversation_id), ("started_at", since)):
        if value:
            if column == "started_at":
                value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
                value = value.isoformat(timespec="microseconds")
            operator = ">=" if column == "started_at" else "="
            conditions.append(f"agent_runs.{column} {operator} ?")
            parameters.append(value)
    return " AND ".join(conditions), parameters


def configurations(connection):
    return [{**dict(row), "agents": sorted(json.loads(row["agents"])),
             "execution_ids": sorted(value for value in json.loads(row["execution_ids"]) if value is not None)}
            for row in connection.execute("""
        SELECT graph_id, (SELECT graph_label FROM agent_runs AS latest WHERE latest.graph_id = agent_runs.graph_id
                          ORDER BY started_at DESC LIMIT 1) AS label,
               COUNT(*) AS runs, MAX(started_at) AS last_run, json_group_array(DISTINCT agent_id) AS agents,
               json_group_array(DISTINCT execution_id) AS execution_ids
        FROM agent_runs GROUP BY graph_id ORDER BY last_run DESC
    """)]


def runs(connection, condition, parameters):
    return [dict(row) for row in connection.execute(f"SELECT * FROM agent_runs WHERE {condition} ORDER BY started_at DESC LIMIT 200", parameters)]


def calls(connection, condition, parameters, limit):
    return [dict(row) for row in connection.execute(f"""
        SELECT tool_executions.*, agent_runs.agent_id, agent_runs.chat_id, agent_runs.conversation_id, agent_runs.execution_id
        FROM tool_executions JOIN agent_runs ON agent_runs.trace_id = tool_executions.trace_id AND agent_runs.id = tool_executions.run_id
        WHERE {condition} ORDER BY tool_executions.started_at DESC LIMIT ?
    """, [*parameters, limit])]


def graph_data(connection, condition, parameters):
    if connection is None:
        return {"nodes": [], "edges": []}
    selected_runs = f"""WITH selected AS (SELECT * FROM agent_runs WHERE {condition}),
        latest AS (SELECT id FROM (SELECT model_requests.id,
                                          ROW_NUMBER() OVER (PARTITION BY selected.agent_id ORDER BY model_requests.start_time_unix_nano DESC, model_requests.id DESC) AS position
                                   FROM model_requests JOIN selected ON selected.trace_id = model_requests.trace_id AND selected.id = model_requests.run_id)
                   WHERE position = 1) """

    def query(sql, *extra_parameters):
        return connection.execute(selected_runs + sql, [*parameters, *extra_parameters]).fetchall()

    agents = query("""SELECT agent_id, COUNT(*) AS runs, SUM(event = ?) AS failures, json_group_array(DISTINCT model) AS models,
                      MAX(COALESCE(ended_at, started_at)) AS last_active, SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                      CASE WHEN SUM(ended_at IS NOT NULL AND cost_usd IS NULL) THEN NULL ELSE COALESCE(SUM(cost_usd), 0) END AS cost_usd
                      FROM selected GROUP BY agent_id""", RUN_FAILED)
    access = query("""SELECT selected.agent_id, tool_offers.tool_key, tool_offers.name, tool_offers.kind, tool_offers.server,
                      MAX(latest.id IS NOT NULL) AS available_last_observed
                      FROM tool_offers JOIN selected ON selected.trace_id = tool_offers.trace_id AND selected.id = tool_offers.run_id
                      LEFT JOIN latest ON latest.id = tool_offers.request_id
                      GROUP BY selected.agent_id, tool_offers.tool_key""")
    usage = query("""SELECT selected.agent_id, tool_executions.tool_key, tool_executions.name, tool_executions.kind, tool_executions.server, COUNT(*) AS calls,
                     SUM(tool_executions.event = ?) AS failures, MAX(tool_executions.started_at) AS last_used,
                     AVG(tool_executions.duration_ms) AS average_duration_ms, MAX(tool_executions.ended_at) AS last_activity,
                     json_group_array(DISTINCT tool_executions.error_type) AS error_types
                     FROM tool_executions JOIN selected ON selected.trace_id = tool_executions.trace_id AND selected.id = tool_executions.run_id
                     GROUP BY selected.agent_id, tool_executions.tool_key""",
                  TOOL_CALL_FAILED)
    nodes = {f"agent:{row['agent_id']}": {"id": f"agent:{row['agent_id']}", "label": row["agent_id"], "kind": "agent", "runs": row["runs"],
                                          "failures": row["failures"], "models": sorted(json.loads(row["models"])), "last_active": row["last_active"],
                                          "cost_usd": row["cost_usd"], "input_tokens": row["input_tokens"], "output_tokens": row["output_tokens"]}
             for row in agents}
    edges = {}
    usage_fields = ("calls", "failures", "last_used", "average_duration_ms")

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
            "calls": 0, "failures": 0, "last_used": None, "average_duration_ms": None, "error_types": [],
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


def run_steps(connection, run_id):
    """Every span below a run, nested agents included, without content. A run in progress has no span of its own yet, so this starts from its children."""
    return [dict(row) for row in connection.execute(f"""
        WITH RECURSIVE steps(trace_id, span_id, depth) AS (
            SELECT trace_id, span_id, 0 FROM spans WHERE parent_span_id = ?
            UNION ALL
            SELECT spans.trace_id, spans.span_id, steps.depth + 1 FROM spans JOIN steps ON spans.trace_id = steps.trace_id AND spans.parent_span_id = steps.span_id)
        SELECT span_id AS id, parent_span_id, depth, name, {OPERATION} AS operation,
               start_time_unix_nano / 1e6 AS start_ms, end_time_unix_nano / 1e6 AS end_ms, (end_time_unix_nano - start_time_unix_nano) / 1e6 AS duration_ms,
               CASE WHEN status_code = {STATUS_ERROR} THEN 'failed' ELSE 'completed' END AS outcome, {attribute("error.type")} AS error_type,
               {attribute("gen_ai.agent.id")} AS agent_id, {attribute("gen_ai.request.model")} AS model, {attribute("gen_ai.tool.name")} AS tool_name,
               {attribute("autom8.tool.server")} AS server, {attribute("gen_ai.usage.input_tokens")} AS input_tokens,
               {attribute("gen_ai.usage.output_tokens")} AS output_tokens, {attribute("autom8.cost_usd")} AS cost_usd
        FROM steps JOIN spans USING (trace_id, span_id) ORDER BY start_time_unix_nano, depth
    """, (run_id,))]


def span_details(connection, span_id):
    row = connection.execute("""SELECT span_id AS id, trace_id, parent_span_id, name, status_message, attributes, events, resource_attributes, scope_name
                                FROM spans WHERE span_id = ?""", (span_id,)).fetchone()
    if row is None:
        return None
    return {**dict(row), **{column: json.loads(row[column]) for column in ("attributes", "events", "resource_attributes")}}


def _json(value):
    return None if value is None else json.loads(value)


def conversation(connection, conversation_id):
    """The messages of every run in a conversation, in order. Each model request stores only its new input messages, so they add up to the whole transcript."""
    runs = [dict(row) for row in connection.execute(f"""
        SELECT agent_runs.id, agent_runs.agent_id, agent_runs.started_at, agent_runs.event, {attribute("gen_ai.system_instructions", "spans.attributes")} AS system_instructions
        FROM agent_runs LEFT JOIN spans ON spans.trace_id = agent_runs.trace_id AND spans.span_id = agent_runs.id
        WHERE agent_runs.conversation_id = ? ORDER BY agent_runs.started_at""", (conversation_id,))]
    requests = connection.execute(f"""
        SELECT parent_span_id AS run_id, span_id AS id, {attribute("gen_ai.input.messages")} AS input, {attribute("gen_ai.output.messages")} AS output
        FROM spans WHERE {OPERATION} = 'chat' AND {attribute("gen_ai.conversation.id")} = ? ORDER BY start_time_unix_nano""", (conversation_id,)).fetchall()
    for run in runs:
        run["system_instructions"] = _json(run["system_instructions"])
        run["requests"] = [{"id": request["id"], "input": _json(request["input"]) or [], "output": _json(request["output"]) or []}
                           for request in requests if request["run_id"] == run["id"]]
    return runs
