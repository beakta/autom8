import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

async function get(path, parameters, signal) {
  const query = new URLSearchParams(Object.entries(parameters || {}).filter(([key, value]) => value != null && (value !== "" || key === "execution_id")));
  const response = await fetch(`${path}?${query}`, { signal });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.detail || "Could not load recorded activity.");
  }
  return response.json();
}

const date = value => value ? new Date(value).toLocaleString() : "—";
const duration = value => value == null ? "—" : `${Math.round(value)} ms`;
const status = event => event.replace("tool_call_", "").replace("run_", "").replace("started", "unfinished");
const money = value => value == null ? "—" : `$${value > 0 && value < 0.01 ? value.toFixed(4) : value.toFixed(2)}`;
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
const total = (items, field) => items.reduce((sum, item) => sum + (item[field] || 0), 0);
const number = value => value == null ? "—" : value.toLocaleString();
const tokens = item => item.input_tokens == null && item.output_tokens == null ? "—" : `${number(item.input_tokens)} in · ${number(item.output_tokens)} out`;
const elapsed = run => run.ended_at ? new Date(run.ended_at) - new Date(run.started_at) : null;
const parsed = value => { if (typeof value !== "string") return value; try { return JSON.parse(value); } catch { return value; } };
const latestRunsShown = 50;
const accessLabels = { used: "Used", has_access: "Available, never used", had_access: "No longer available", not_offered: "Not offered" };
const timeRanges = { all: "All time", hour: "Last hour", today: "Today", week: "Last 7 days", custom: "Custom" };
const pollingIntervalMs = 2000;

function usePolling(load, dependencies) {
  useEffect(() => {
    let timeout;
    let controller;
    let stopped = false;
    const poll = async () => {
      if (document.hidden || controller) return;
      controller = new AbortController();
      try { await load(controller.signal); }
      finally {
        controller.abort();
        controller = null;
        if (!stopped && !document.hidden) timeout = setTimeout(poll, pollingIntervalMs);
      }
    };
    const visibilityChanged = () => {
      clearTimeout(timeout);
      if (document.hidden) controller?.abort();
      else poll();
    };
    poll();
    document.addEventListener("visibilitychange", visibilityChanged);
    return () => {
      stopped = true;
      clearTimeout(timeout);
      controller?.abort();
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, dependencies);
}

const Outcome = ({ event }) => <span className={`pill ${status(event)}`}>{status(event)}</span>;

function RecentCalls({ scope, scopeKey, agentId, toolKey, event, emptyText }) {
  const [calls, setCalls] = useState();
  usePolling(signal => get("/api/calls", { ...scope(), agent_id: agentId || scope().agent_id, tool_key: toolKey, limit: 100 }, signal).then(setCalls)
    .catch(error => { if (error.name !== "AbortError") setCalls([]); }), [scopeKey, agentId, toolKey]);
  if (!calls) return <p className="note">Loading calls…</p>;
  const shown = calls.filter(call => !event || call.event === event).slice(0, 5);
  if (!shown.length) return <p className="note">{emptyText}</p>;
  return <ul className="compact-list">{shown.map(call => <li key={call.id}>
    <span><strong>{call.name}</strong>{!agentId && <span className="note"> · {call.agent_id}</span>}</span>
    <span className="compact-meta"><Outcome event={call.event} />{call.error_type && <span className="failure">{call.error_type}</span>}
      <span className="note">{duration(call.duration_ms)} · {date(call.started_at)}</span></span></li>)}</ul>;
}

function EstimatedCost({ cost }) {
  const [expanded, setExpanded] = useState(false);
  const explanation = "Estimate from model usage and pricing; may differ from your provider bill. Unavailable when any model call could not be priced.";
  return <span className="estimated-cost">{cost.cost_usd == null ? "Unavailable" : money(cost.cost_usd)}
    <button className="cost-info" aria-label="About estimated model cost" aria-expanded={expanded}
      onClick={() => setExpanded(!expanded)}>ⓘ</button>
    {expanded && <span className="cost-explanation">{explanation}</span>}</span>;
}

function Summary({ agentNodes, toolActivity }) {
  const runs = total(agentNodes, "runs");
  const failedRuns = total(agentNodes, "failures");
  const calls = total(toolActivity, "calls");
  const failedCalls = total(toolActivity, "failures");
  const cost = { cost_usd: agentNodes.some(agent => agent.cost_usd == null) ? null : total(agentNodes, "cost_usd") };
  const toolsUsed = new Set(toolActivity.filter(activity => activity.calls).map(activity => activity.tool_key)).size;
  const cards = [
    ["Runs", runs, failedRuns ? `${failedRuns} failed` : "None failed", failedRuns],
    ["Tool calls", calls, failedCalls ? `${failedCalls} failed (${Math.round(failedCalls / calls * 100)}%)` : "None failed", failedCalls],
    ["Agents", agentNodes.length, `${plural(toolsUsed, "tool")} used`, 0],
    ["Estimated model cost", <EstimatedCost cost={cost} />, `Tokens: ${tokens({ input_tokens: total(agentNodes, "input_tokens"), output_tokens: total(agentNodes, "output_tokens") })}`, 0],
  ];
  return <section className="summary" aria-label="Overview">{cards.map(([label, value, caption, failed]) =>
    <div className="summary-card" key={label}><span>{label}</span><strong>{value}</strong><small className={failed ? "failure" : ""}>{caption}</small></div>)}
  </section>;
}

const nodeWidth = 190;
const nodeHeight = 36;
const rowGap = 12;
const columnGap = 140;
const headerHeight = 32;
const truncate = (text, length) => text.length > length ? `${text.slice(0, length - 1)}…` : text;

function SelectionDetails({ node, toolActivity, scopeProps, onClose }) {
  const isAgent = node.kind === "agent";
  const rows = toolActivity.filter(activity => isAgent ? activity.agent_id === node.label : `tool:${activity.tool_key}` === node.id);
  const facts = isAgent ? [["Runs", node.runs], ["Failed runs", node.failures], ["Tool calls", total(rows, "calls")], ["Failed calls", total(rows, "failures")],
    ["Estimated model cost", <EstimatedCost cost={node} />], ["Models", node.models.join(", ")], ["Last active", date(node.last_active)]] :
    [["MCP server", node.server || "—"], ["Calls", total(rows, "calls")], ["Failed calls", total(rows, "failures")],
     ["Errors", [...new Set(rows.flatMap(row => row.error_types))].join(", ") || "—"]];
  return <div className="selection" aria-label={`Details for ${node.label}`}>
    <div className="selection-heading"><div><span className="note">{isAgent ? "Agent" : "Tool"}</span><h3>{node.label}</h3></div>
      <button className="ghost" onClick={onClose} aria-label="Close details">Close</button></div>
    <dl className="facts">{facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    <div className="selection-columns">
      <div><h4>{isAgent ? "Tools" : "Agents"}</h4><table className="mini-table"><thead><tr><th>{isAgent ? "Tool" : "Agent"}</th><th>Access</th><th>Calls</th><th>Failed</th></tr></thead>
        <tbody>{rows.map(row => <tr key={`${row.agent_id}:${row.tool_key}`}><td>{isAgent ? row.label : row.agent_id}</td><td>{accessLabels[row.relation]}</td>
          <td>{row.calls}</td><td className={row.failures ? "failure" : ""}>{row.failures}</td></tr>)}</tbody></table></div>
      <div><h4>Latest calls</h4><RecentCalls {...scopeProps} agentId={isAgent ? node.label : ""} toolKey={isAgent ? "" : node.id.slice(5)} emptyText="No calls in this selection." /></div>
    </div>
  </div>;
}

function ActivityMap({ nodes, toolActivity, scopeProps }) {
  const [hoveredId, setHoveredId] = useState(null);
  const [selectedId, setSelectedId] = useState(null);
  const byLabel = (first, second) => first.label.localeCompare(second.label);
  const agentNodes = nodes.filter(node => node.kind === "agent").sort(byLabel);
  const toolNodes = nodes.filter(node => node.id.startsWith("tool:")).sort((first, second) => (first.server || "").localeCompare(second.server || "") || byLabel(first, second));
  const serverNodes = nodes.filter(node => node.kind === "server").sort(byLabel);
  const selectedNode = nodes.find(node => node.id === selectedId);
  if (!agentNodes.length) return null;
  const columns = [["Agents", agentNodes], ["Tools", toolNodes], ...(serverNodes.length ? [["MCP servers", serverNodes]] : [])];
  const rows = Math.max(...columns.map(([, column]) => column.length), 1);
  const width = columns.length * nodeWidth + (columns.length - 1) * columnGap;
  const height = headerHeight + rows * (nodeHeight + rowGap);
  const positions = new Map();
  columns.forEach(([, column], columnIndex) => column.forEach((node, rowIndex) => positions.set(node.id, {
    x: columnIndex * (nodeWidth + columnGap), y: headerHeight + ((rows - column.length) / 2 + rowIndex) * (nodeHeight + rowGap) })));
  const usageEdges = toolActivity.map(activity => ({ ...activity, id: `${activity.agent_id}:${activity.tool_key}`, source: `agent:${activity.agent_id}`,
    target: `tool:${activity.tool_key}`, state: activity.relation }));
  const serverEdges = toolNodes.filter(tool => tool.server).map(tool => ({ id: `provider:${tool.id}`, source: tool.id, target: `server:${tool.server}`, state: "provided" }));
  const maxCalls = Math.max(...usageEdges.map(edge => edge.calls), 1);
  const focusId = hoveredId || selectedId;
  const toolFailures = new Map();
  usageEdges.forEach(edge => { const counts = toolFailures.get(edge.target) || { failures: 0, calls: 0 };
    toolFailures.set(edge.target, { failures: counts.failures + edge.failures, calls: counts.calls + edge.calls }); });
  const path = edge => {
    const source = positions.get(edge.source), target = positions.get(edge.target);
    if (!source || !target) return null;
    const startX = source.x + nodeWidth, startY = source.y + nodeHeight / 2, endY = target.y + nodeHeight / 2, middleX = (startX + target.x) / 2;
    return `M ${startX} ${startY} C ${middleX} ${startY}, ${middleX} ${endY}, ${target.x} ${endY}`;
  };
  const select = node => setSelectedId(current => current === node.id ? null : node.id);
  return <section className="panel"><div className="panel-heading"><h2>Map</h2><div className="legend" aria-label="Legend">
    {[["used", "Used"], ["has_access", "Available, never used"], ["had_access", "No longer available"]].map(([state, label]) =>
      <span key={state}><svg width="28" height="10" aria-hidden="true"><line className={`map-edge ${state}`} x1="2" y1="5" x2="26" y2="5" /></svg>{label}</span>)}
    <span><svg width="18" height="18" className="map-node failing" aria-hidden="true"><g transform="translate(9 9)"><circle r="8" className="map-badge" />
      <text textAnchor="middle" dominantBaseline="central">!</text></g></svg>Has failures</span></div></div>
    <div className="map-scroll"><svg className="map" viewBox={`-4 0 ${width + 8} ${height}`} style={{ minWidth: Math.min(width, 640) }} role="group" aria-label="Map of agents, tools, and MCP servers">
      {columns.map(([title], columnIndex) => <text key={title} className="map-column" x={columnIndex * (nodeWidth + columnGap)} y="16">{title}</text>)}
      {[...serverEdges, ...usageEdges].map(edge => { const d = path(edge); return d && <path key={edge.id} d={d}
        className={`map-edge ${edge.state}${!focusId || edge.source === focusId || edge.target === focusId ? "" : " dimmed"}`}
        strokeWidth={edge.calls ? 1.5 + 3 * edge.calls / maxCalls : undefined} />; })}
      {columns.flatMap(([, column]) => column).map(node => {
        const { x, y } = positions.get(node.id);
        const interactive = node.kind !== "server";
        const counts = toolFailures.get(node.id);
        const failing = Boolean(counts?.failures);
        return <g key={node.id} transform={`translate(${x} ${y})`} onMouseEnter={() => setHoveredId(node.id)} onMouseLeave={() => setHoveredId(null)}
          className={`map-node ${["agent", "server"].includes(node.kind) ? node.kind : "tool"}${node.kind === "unknown" ? " unknown" : ""}${failing ? " failing" : ""}${selectedId === node.id ? " selected" : ""}${interactive ? " interactive" : ""}`}
          {...(interactive && { role: "button", tabIndex: 0, "aria-pressed": selectedId === node.id, "aria-label": `${node.label}${failing ? ", has failures" : ""}`,
            onClick: () => select(node), onFocus: () => setHoveredId(node.id), onBlur: () => setHoveredId(null),
            onKeyDown: event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); select(node); } } })}>
          <title>{node.label}</title>
          <rect width={nodeWidth} height={nodeHeight} rx="8" />
          <text x="14" y={nodeHeight / 2} dominantBaseline="central">{truncate(node.label, failing ? 19 : 22)}</text>
          {failing && <g transform={`translate(${nodeWidth - 18} ${nodeHeight / 2})`} aria-hidden="true">
            <title>{`${counts.failures} of ${plural(counts.calls, "call")} failed`}</title><circle r="8" className="map-badge" /><text textAnchor="middle" dominantBaseline="central">!</text></g>}
        </g>;
      })}
    </svg></div>
    {selectedNode ? <SelectionDetails node={selectedNode} toolActivity={toolActivity} scopeProps={scopeProps} onClose={() => setSelectedId(null)} /> :
      <p className="map-hint">Select an agent or tool to see its details here.</p>}
  </section>;
}

const Code = ({ value }) => { const content = parsed(value); return <pre className="code-block">{typeof content === "string" ? content : JSON.stringify(content, null, 2)}</pre>; };
const roleLabels = { system: "Instructions", user: "User", assistant: "Assistant", tool: "Tool result" };

function MessagePart({ part }) {
  if (part.type === "text") return <p className="message-text">{part.content}</p>;
  if (part.type === "reasoning") return <p className="message-text reasoning">{part.content || "Reasoning without a summary."}</p>;
  if (part.type === "tool_call") return <div><span className="note">Calls <strong>{part.name}</strong></span><Code value={part.arguments} /></div>;
  if (part.type === "tool_call_response") return <Code value={part.response} />;
  return <Code value={part} />;
}

const Messages = ({ messages }) => messages?.length ? <div className="messages">{messages.map((message, index) =>
  <div key={index} className={`message ${message.role}`}><span className="message-role">{message.parts.every(part => part.type === "reasoning") ? "Reasoning" : roleLabels[message.role] || message.role}</span>
    {message.parts.map((part, partIndex) => <MessagePart key={partIndex} part={part} />)}</div>)}</div> : <p className="note">None.</p>;

const stepLabel = step => step.operation === "chat" ? `Model · ${step.model}` : step.operation === "execute_tool" ? `${step.server ? `${step.server} / ` : ""}${step.tool_name}` :
  step.operation === "invoke_agent" ? `Agent · ${step.agent_id}` : step.name;

function StepDetails({ step }) {
  const [details, setDetails] = useState();
  useEffect(() => {
    const controller = new AbortController();
    setDetails(undefined);
    get(`/api/spans/${step.id}`, {}, controller.signal).then(setDetails).catch(error => { if (error.name !== "AbortError") setDetails(null); });
    return () => controller.abort();
  }, [step.id]);
  if (details === undefined) return <p className="note">Loading step…</p>;
  if (details === null) return <p className="note">Step details unavailable.</p>;
  const attributes = details.attributes;
  const facts = [["Duration", duration(step.duration_ms)], ["Outcome", <Outcome event={step.outcome} />], step.error_type && ["Error", <span className="failure">{step.error_type}</span>]];
  let content = null;
  if (step.operation === "chat") {
    facts.push(["Model", attributes["gen_ai.response.model"] || step.model], ["Tokens", tokens(step)], ["Estimated cost", money(step.cost_usd)],
      ["Tools offered", (parsed(attributes["autom8.tools"]) || []).map(tool => tool.name).join(", ") || "—"]);
    content = <><h4>New input</h4><Messages messages={parsed(attributes["gen_ai.input.messages"])} />
      <h4>Output</h4><Messages messages={parsed(attributes["gen_ai.output.messages"])} /></>;
  } else if (step.operation === "execute_tool") {
    facts.push(["Tool", step.tool_name], ["MCP server", step.server || "—"], ["Call ID", attributes["gen_ai.tool.call.id"]]);
    content = <><h4>Arguments</h4><Code value={attributes["gen_ai.tool.call.arguments"]} /><h4>Result</h4><Code value={attributes["gen_ai.tool.call.result"]} /></>;
  } else if (step.operation === "invoke_agent") {
    facts.push(["Agent", step.agent_id], ["Model", step.model], ["Estimated cost", money(step.cost_usd)]);
    content = <Messages messages={[{ role: "system", parts: parsed(attributes["gen_ai.system_instructions"]) || [] }]} />;
  }
  return <div className="step-details" aria-label={`Details for ${stepLabel(step)}`}>
    <dl className="facts">{facts.filter(Boolean).map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    {content}
    {details.events.filter(event => event.name === "exception").map((event, index) => <div key={index}>
      <h4 className="failure">{event.attributes["exception.type"]}: {event.attributes["exception.message"]}</h4><pre className="code-block">{event.attributes["exception.stacktrace"]}</pre></div>)}
    <details><summary>All attributes</summary><Code value={attributes} /></details>
  </div>;
}

function Trace({ run, revision }) {
  const [steps, setSteps] = useState();
  const [selectedId, setSelectedId] = useState(null);
  usePolling(signal => get(`/api/runs/${run.id}/spans`, {}, signal).then(setSteps)
    .catch(error => { if (error.name !== "AbortError") setSteps([]); }), [run.id, revision]);
  if (!steps) return <p className="note">Loading trace…</p>;
  if (!steps.length) return <p className="note">No finished steps yet.</p>;
  const start = Math.min(new Date(run.started_at).getTime(), ...steps.map(step => step.start_ms));
  const end = Math.max(run.ended_at ? new Date(run.ended_at).getTime() : 0, ...steps.map(step => step.end_ms));
  const length = Math.max(end - start, 1);
  const selected = steps.find(step => step.id === selectedId);
  return <div className="trace">
    <div className="trace-rows">{steps.map(step => <button key={step.id} aria-pressed={step.id === selectedId}
      className={`trace-row ${step.operation}${step.outcome === "failed" ? " failed" : ""}`} onClick={() => setSelectedId(current => current === step.id ? null : step.id)}>
      <span className="trace-label" style={{ paddingLeft: `${step.depth}rem` }}>{stepLabel(step)}</span>
      <span className="trace-track"><span className="trace-bar" style={{ left: `${(step.start_ms - start) / length * 100}%`, width: `${step.duration_ms / length * 100}%` }} /></span>
      <span className="trace-duration">{duration(step.duration_ms)}</span></button>)}</div>
    {selected ? <StepDetails step={selected} /> : <p className="note">Select a step to see its messages, arguments, and result.</p>}
  </div>;
}

function Conversation({ conversationId, runId, revision }) {
  const [runs, setRuns] = useState();
  usePolling(signal => get(`/api/conversations/${encodeURIComponent(conversationId)}`, {}, signal).then(setRuns)
    .catch(error => { if (error.name !== "AbortError") setRuns([]); }), [conversationId, revision]);
  if (!runs) return <p className="note">Loading conversation…</p>;
  if (!runs.length) return <p className="note">No messages recorded.</p>;
  return <div className="conversation">{runs.map((run, index) => <section key={run.id} className={`conversation-run${run.id === runId ? " current" : ""}`}>
    <div className="conversation-run-heading"><span className="note">{date(run.started_at)} · {run.agent_id}{run.id === runId ? " · this run" : ""}</span><Outcome event={run.event} /></div>
    {index === 0 && run.system_instructions && <details><summary>Instructions</summary><Messages messages={[{ role: "system", parts: run.system_instructions }]} /></details>}
    <Messages messages={run.requests.flatMap(request => [...request.input, ...request.output])} />
  </section>)}</div>;
}

function RunDetails({ graphId, runId, revision, onConversation }) {
  const [run, setRun] = useState();
  const [error, setError] = useState("");
  const [view, setView] = useState("trace");
  usePolling(signal => {
    return get("/api/runs", { graph_id: graphId, run_id: runId }, signal).then(items => { setRun(items[0] || null); setError(""); })
      .catch(error => { if (error.name !== "AbortError") setError(error.message); });
  }, [graphId, runId, revision]);
  if (error) return <p className="error" role="alert">{error}</p>;
  if (!run) return <p className="empty">{run === undefined ? "Loading run…" : "Run details unavailable."}</p>;
  return <div className="inline-details"><dl className="facts"><div><dt>Run ID</dt><dd>{run.id}</dd></div><div><dt>Agent</dt><dd>{run.agent_id}</dd></div>
    <div><dt>Model</dt><dd>{run.model}</dd></div><div><dt>Outcome</dt><dd><Outcome event={run.event} /></dd></div>
    <div><dt>Duration</dt><dd>{duration(elapsed(run))}</dd></div><div><dt>Tokens</dt><dd>{tokens(run)}</dd></div>
    <div><dt>Estimated model cost</dt><dd><EstimatedCost cost={run} /></dd></div>
    <div><dt>Conversation ID</dt><dd>{run.conversation_id}</dd></div><div><dt>Execution ID</dt><dd>{run.execution_id == null ? "—" : run.execution_id || "(empty ID)"}</dd></div>
    {run.error_type && <div><dt>Error</dt><dd className="failure">{run.error_type}</dd></div>}</dl>
    <div className="run-view-actions"><div className="segmented" role="group" aria-label="Run view">{[["trace", "Trace"], ["conversation", "Conversation"]].map(([value, label]) =>
      <button key={value} aria-pressed={view === value} onClick={() => setView(value)}>{label}</button>)}</div>
      <button className="ghost" onClick={() => onConversation(run.conversation_id)}>Filter to this conversation</button></div>
    {view === "trace" ? <Trace run={run} revision={revision} /> : <Conversation conversationId={run.conversation_id} runId={run.id} revision={revision} />}</div>;
}

function DeleteAllDialog({ dialogRef, onDeleted }) {
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");
  const deleteAll = async () => {
    setDeleting(true);
    try {
      const response = await fetch("/api/data", { method: "DELETE", headers: { "X-Autom8-Confirm": "delete-all" } });
      if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || "Could not delete recorded activity.");
      dialogRef.current.close();
      onDeleted();
    } catch (error) {
      setError(error.message);
    } finally {
      setDeleting(false);
    }
  };
  return <dialog ref={dialogRef} className="confirm-dialog" aria-labelledby="delete-all-title" aria-describedby="delete-all-description"
    onCancel={event => { if (deleting) event.preventDefault(); }} onClose={() => setError("")}>
    <h2 id="delete-all-title">Delete all recorded activity?</h2>
    <p id="delete-all-description">This permanently removes every recorded trace, including runs, tool calls, and messages, for all projects. This cannot be undone.</p>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="dialog-actions"><button autoFocus onClick={() => dialogRef.current.close()} disabled={deleting}>Cancel</button>
      <button className="danger solid" onClick={deleteAll} disabled={deleting}>{deleting ? "Deleting…" : "Delete all"}</button></div>
  </dialog>;
}

function App() {
  const [configurations, setConfigurations] = useState([]);
  const [graphId, setGraphId] = useState("");
  const [agentId, setAgentId] = useState("");
  const [runId, setRunId] = useState("");
  const [conversationId, setConversationId] = useState("");
  const [executionId, setExecutionId] = useState(null);
  const [since, setSince] = useState("");
  const [timeRange, setTimeRange] = useState("all");
  const [filtersExpanded, setFiltersExpanded] = useState(false);
  const [expandedCallIds, setExpandedCallIds] = useState(new Set());
  const [expandedRunIds, setExpandedRunIds] = useState(new Set());
  const [runs, setRuns] = useState([]);
  const [data, setData] = useState({ nodes: [], edges: [] });
  const [calls, setCalls] = useState([]);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const getSinceUtc = () => {
    if (timeRange === "all") return "";
    if (timeRange === "custom") return since ? new Date(since).toISOString() : "";
    const start = new Date();
    if (timeRange === "today") start.setHours(0, 0, 0, 0);
    else start.setTime(start.getTime() - (timeRange === "hour" ? 1 : 168) * 60 * 60 * 1000);
    return start.toISOString();
  };
  const scope = () => ({ graph_id: graphId, agent_id: agentId, run_id: runId, conversation_id: conversationId, execution_id: executionId, since: getSinceUtc() });
  const scopeKey = JSON.stringify([graphId, agentId, runId, conversationId, executionId, timeRange, since, revision]);
  const scopeProps = { scope, scopeKey };

  usePolling(signal => {
    return get("/api/configurations", {}, signal).then(items => {
      setConfigurations(items);
      setGraphId(current => items.some(item => item.graph_id === current) ? current : items[0]?.graph_id || "");
      setLoaded(true);
      if (!items.length) setLoading(false);
    }).catch(error => { if (error.name !== "AbortError") { setError(error.message); setLoading(false); } });
  }, [revision]);

  useEffect(() => {
    if (!graphId) return;
    setLoading(true);
    setError("");
    setCalls([]);
    setExpandedCallIds(new Set());
    setExpandedRunIds(new Set());
  }, [graphId, agentId, runId, conversationId, executionId, timeRange, since]);

  usePolling(signal => {
    if (!graphId) return;
    const { run_id, ...parameters } = scope();
    return Promise.all([get("/api/graph", { ...parameters, run_id }, signal), get("/api/runs", parameters, signal), get("/api/calls", scope(), signal)])
      .then(([graph, recentRuns, recentCalls]) => { setData(graph); setRuns(recentRuns); setCalls(recentCalls); setLoading(false); setError(""); })
      .catch(error => { if (error.name !== "AbortError") { setError(error.message); setLoading(false); } });
  }, [scopeKey]);

  const configuration = configurations.find(item => item.graph_id === graphId);
  const nodesById = new Map(data.nodes.map(node => [node.id, node]));
  const toolActivity = data.edges.filter(edge => edge.relation !== "provided_by")
    .map(edge => ({ ...edge, label: nodesById.get(edge.target).label, server: nodesById.get(edge.target).server }));
  const agentNodes = data.nodes.filter(node => node.kind === "agent");
  const selectedRun = runs.find(run => run.id === runId);
  const toggleExpanded = (identifier, setExpandedIds = setExpandedCallIds) => setExpandedIds(current => {
    const expanded = new Set(current);
    if (expanded.has(identifier)) expanded.delete(identifier);
    else expanded.add(identifier);
    return expanded;
  });
  const scopeChange = setter => event => { setter(event.target.value); setRunId(""); };
  const activeFilters = [
    { name: "Agent", value: agentId, clear: () => { setAgentId(""); setRunId(""); } },
    { name: "Execution", value: executionId === null ? "" : executionId || "(empty ID)", clear: () => { setExecutionId(null); setRunId(""); } },
    { name: "Conversation", value: conversationId, clear: () => { setConversationId(""); setRunId(""); } },
    { name: "Run", value: runId && (selectedRun ? date(selectedRun.started_at) : runId.slice(0, 8)), clear: () => setRunId("") },
  ].filter(filter => filter.value);
  const clearFilters = () => { setAgentId(""); setConversationId(""); setExecutionId(null); setRunId(""); setTimeRange("all"); setSince(""); };
  const deleteDialogRef = useRef(null);
  const allDataDeleted = () => {
    clearFilters();
    setGraphId("");
    setConfigurations([]);
    setData({ nodes: [], edges: [] });
    setRuns([]);
    setCalls([]);
    setRevision(value => value + 1);
  };

  return <>
    <header><div className="header-inner">
      <div className="brand">autom<span className="brand-accent">8</span></div>
      {configurations.length > 0 && <select className="project-select" aria-label="Project" value={graphId}
        onChange={event => { setGraphId(event.target.value); setAgentId(""); setRunId(""); setConversationId(""); setExecutionId(null); }}>
        {configurations.map(item => <option key={item.graph_id} value={item.graph_id}>{item.label}</option>)}</select>}
      <div className="header-actions"><button className="ghost" onClick={() => setRevision(value => value + 1)} disabled={loading}>Refresh</button>
        <button className="danger" onClick={() => deleteDialogRef.current.showModal()} disabled={!configurations.length}>Delete all</button></div>
    </div></header>
    <DeleteAllDialog dialogRef={deleteDialogRef} onDeleted={allDataDeleted} />
    <main>
      {error && <div className="error" role="alert">{error}</div>}
      {loaded && !configurations.length ? <div className="welcome"><h2>Your activity starts with a run.</h2>
        <p>Enable recording on an agent and run it. This page updates automatically.</p><pre>agent = Agent.from_config(config, record=True)</pre>
        <p>Custom tools are recorded automatically, including their inputs and outputs.</p></div> : <>
        <div className="toolbar">
          <div className="segmented" role="group" aria-label="Time range">{Object.entries(timeRanges).map(([value, label]) =>
            <button key={value} aria-pressed={timeRange === value} onClick={() => { setTimeRange(value); setRunId(""); }}>{label}</button>)}</div>
          {timeRange === "custom" && <input className="since-input" aria-label="Since" type="datetime-local" value={since} onChange={scopeChange(setSince)} />}
          <button className="ghost filter-toggle" aria-expanded={filtersExpanded} aria-controls="additional-filters"
            onClick={() => setFiltersExpanded(value => !value)}>Filters{activeFilters.length ? ` (${activeFilters.length})` : ""}</button>
          {activeFilters.map(filter => <button className="filter-chip" key={filter.name} aria-label={`Remove ${filter.name.toLowerCase()} filter`}
            onClick={filter.clear}>{filter.name}: {filter.value}<span aria-hidden="true">×</span></button>)}
        </div>
        {filtersExpanded && <div id="additional-filters" className="additional-filters">
          <label>Agent<select value={agentId} onChange={scopeChange(setAgentId)}><option value="">All agents</option>
            {(configuration?.agents || []).map(agent => <option key={agent} value={agent}>{agent}</option>)}</select></label>
          <label>Execution ID<select value={executionId === null ? "" : JSON.stringify(executionId)}
            onChange={scopeChange(value => setExecutionId(value ? JSON.parse(value) : null))}><option value="">All executions</option>
            {(configuration?.execution_ids || []).map(execution => <option key={execution} value={JSON.stringify(execution)}>{execution || "(empty ID)"}</option>)}</select></label>
          <label>Conversation ID<input value={conversationId} placeholder="Any conversation" onChange={scopeChange(setConversationId)} /></label>
          <label>Run<select value={runId} onChange={event => setRunId(event.target.value)}><option value="">All runs</option>
            {runs.map(run => <option key={run.id} value={run.id}>{date(run.started_at)} · {run.agent_id} · {status(run.event)}</option>)}</select></label>
        </div>}
        <div className="workspace" aria-busy={loading}>
          <Summary agentNodes={agentNodes} toolActivity={toolActivity} />
          <ActivityMap nodes={data.nodes} toolActivity={toolActivity} scopeProps={scopeProps} />
          <section className="panel runs-panel"><div className="panel-heading"><h2>Runs</h2><span className="note">Latest {latestRunsShown} runs</span></div>
            <div className="table-scroll"><table><thead><tr><th>Started</th><th>Agent</th><th>Outcome</th><th>Duration</th><th>Tokens</th><th>Cost</th><th>Run</th></tr></thead>
              {runs.filter(run => !runId || run.id === runId).slice(0, latestRunsShown).map(run => <tbody key={run.id}><tr><td>{date(run.started_at)}</td><td>{run.agent_id}</td>
                <td><Outcome event={run.event} />{run.error_type && <small>{run.error_type}</small>}</td><td>{duration(elapsed(run))}</td><td>{tokens(run)}</td>
                <td>{money(run.cost_usd)}</td>
                <td><button className="disclosure-button" aria-label={`Trace of run ${run.id}`} aria-expanded={expandedRunIds.has(run.id)}
                  aria-controls={`run-${run.id}`} onClick={() => toggleExpanded(run.id, setExpandedRunIds)}>
                  <span className="chevron" aria-hidden="true">›</span>{run.id.slice(0, 8)}</button></td></tr>
                <tr className="expanded-row" id={`run-${run.id}`} hidden={!expandedRunIds.has(run.id)}><td colSpan={7}>
                  {expandedRunIds.has(run.id) && <RunDetails graphId={graphId} runId={run.id} revision={revision}
                    onConversation={conversation => { setConversationId(conversation); setRunId(""); }} />}</td></tr></tbody>)}</table>
              {!runs.length && <p className="empty">{loading ? "Loading…" : "No runs in this selection."}</p>}</div>
          </section>
          <section className="panel call-panel"><div className="panel-heading"><h2>Activity log</h2><span className="note">Latest 100 tool calls</span></div>
            <div className="table-scroll"><table><thead><tr><th>Tool</th><th>Agent</th><th>Outcome</th><th>Duration</th><th>Time</th><th>Run</th></tr></thead>
              {calls.map(call => <tbody key={call.id}><tr className="call-summary"><td>{call.server ? <span className="note">{call.server} / </span> : ""}{call.name}</td>
                <td>{call.agent_id}</td><td><Outcome event={call.event} />{call.error_type && <small>{call.error_type}</small>}</td>
                <td>{duration(call.duration_ms)}</td><td>{date(call.started_at)}</td>
                <td><button className="disclosure-button" aria-label={`Run details for ${call.name}`} aria-expanded={expandedCallIds.has(call.id)}
                  aria-controls={`call-${call.id}`} onClick={() => toggleExpanded(call.id)}>
                  <span className="chevron" aria-hidden="true">›</span>{call.run_id.slice(0, 8)}</button></td></tr>
                <tr className="expanded-row" id={`call-${call.id}`} hidden={!expandedCallIds.has(call.id)}><td colSpan={6}>
                  {expandedCallIds.has(call.id) && <RunDetails graphId={graphId} runId={call.run_id} revision={revision}
                    onConversation={conversation => { setConversationId(conversation); setRunId(""); }} />}</td></tr></tbody>)}</table>
              {!calls.length && <p className="empty">{loading ? "Loading…" : "No tool calls in this selection."}</p>}</div>
          </section>
        </div></>}
    </main>
  </>;
}

createRoot(document.getElementById("root")).render(<App />);
