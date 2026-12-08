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
    ["Estimated model cost", <EstimatedCost cost={cost} />, "Recorded model calls", 0],
  ];
  return <section className="summary" aria-label="Overview">{cards.map(([label, value, caption, failed]) =>
    <div className="summary-card" key={label}><span>{label}</span><strong>{value}</strong><small className={failed ? "failure" : ""}>{caption}</small></div>)}
  </section>;
}

function attentionItems(agentNodes, toolActivity, runs) {
  const notOffered = toolActivity.filter(activity => activity.relation === "not_offered")
    .map(activity => ({ key: `not-offered:${activity.agent_id}:${activity.tool_key}`, level: "Not offered", title: `${activity.agent_id} called a tool it doesn't have`,
      summary: `${activity.label} · ${plural(activity.calls, "attempt")}`,
      details: scopeProps => <><p>The model asked for a tool that wasn't offered to it, usually an invented name. Nothing runs; the model gets an "unknown tool" error and can continue.</p>
        <RecentCalls {...scopeProps} agentId={activity.agent_id} toolKey={activity.tool_key} emptyText="No calls in the latest 100." /></> }));
  const failing = toolActivity.filter(activity => activity.failures && activity.relation !== "not_offered")
    .sort((first, second) => second.failures / second.calls - first.failures / first.calls)
    .map(activity => ({ key: `failing:${activity.agent_id}:${activity.tool_key}`, level: "Failing", title: `${activity.label} is failing`,
      summary: `${activity.failures} of ${plural(activity.calls, "call")} failed · ${activity.agent_id}`,
      details: scopeProps => <>{activity.error_types.length > 0 && <p>Errors: <span className="failure">{activity.error_types.join(", ")}</span></p>}
        <RecentCalls {...scopeProps} agentId={activity.agent_id} toolKey={activity.tool_key} event="tool_call_failed" emptyText="No failed calls in the latest 100." /></> }));
  const failedRuns = agentNodes.filter(agent => agent.failures)
    .map(agent => ({ key: `runs:${agent.label}`, level: "Failing", title: `${agent.label} has failed runs`, summary: `${agent.failures} of ${plural(agent.runs, "run")} failed`,
      details: ({ scope }) => {
        const selectedRunId = scope().run_id;
        const recent = runs.filter(run => run.agent_id === agent.label && run.event === "run_failed" && (!selectedRunId || run.id === selectedRunId)).slice(0, 5);
        return recent.length ? <ul className="compact-list">{recent.map(run => <li key={run.id}><span><strong>{date(run.started_at)}</strong><span className="note"> · {run.model}</span></span>
          <span className="compact-meta"><span className="failure">{run.error_type || "Unknown error"}</span></span></li>)}</ul> : <p className="note">No failed runs among the latest 200 runs.</p>;
      } }));
  const unfinished = toolActivity.filter(activity => activity.unfinished)
    .map(activity => ({ key: `unfinished:${activity.agent_id}:${activity.tool_key}`, level: "Unfinished", title: `${activity.label} has unfinished calls`,
      summary: `${plural(activity.unfinished, "call")} by ${activity.agent_id} never finished`,
      details: scopeProps => <><p>These calls are still running, or the process stopped before they finished.</p>
        <RecentCalls {...scopeProps} agentId={activity.agent_id} toolKey={activity.tool_key} event="tool_call_started" emptyText="No unfinished calls in the latest 100." /></> }));
  const unused = agentNodes.map(agent => {
    const neverUsed = toolActivity.filter(activity => activity.agent_id === agent.label && activity.relation === "has_access");
    const available = toolActivity.filter(activity => activity.agent_id === agent.label && activity.available_last_observed).length;
    return neverUsed.length > 0 && { key: `unused:${agent.label}`, level: "Unused", title: `${agent.label} has unused tools`,
      summary: `${neverUsed.length} of ${plural(available, "available tool")} never called`,
      details: () => <><p>Offered to {agent.label} but never called in this selection. Removing unused tools keeps the agent focused and limits what it can do.</p>
        <ul className="chips">{neverUsed.map(activity => <li key={activity.tool_key}>{activity.label}{activity.server && <span className="note"> · {activity.server}</span>}</li>)}</ul></> };
  }).filter(Boolean);
  return [...notOffered, ...failing, ...failedRuns, ...unfinished, ...unused];
}

function Attention({ items, scopeProps }) {
  const [expanded, setExpanded] = useState(new Set());
  const toggle = key => setExpanded(current => { const next = new Set(current); next.has(key) ? next.delete(key) : next.add(key); return next; });
  return <section className="panel attention"><div className="panel-heading"><h2>Needs attention</h2>
    {items.length > 0 && <span className="count">{items.length}</span>}</div>
    {items.length ? <ul>{items.map(item => <li key={item.key} className={`attention-item ${item.level.toLowerCase().replace(" ", "-")}`}>
      <button className="attention-toggle" aria-expanded={expanded.has(item.key)} onClick={() => toggle(item.key)}>
        <span className={`pill ${item.level.toLowerCase().replace(" ", "-")}`}>{item.level}</span>
        <span className="attention-text"><strong>{item.title}</strong><span>{item.summary}</span></span>
        <span className="chevron" aria-hidden="true">›</span></button>
      {expanded.has(item.key) && <div className="attention-details">{item.details(scopeProps)}</div>}</li>)}</ul> :
      <p className="empty">All clear: no failures, and every recorded tool was used.</p>}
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
    target: `tool:${activity.tool_key}`, state: activity.failures ? "failing" : activity.relation }));
  const serverEdges = toolNodes.filter(tool => tool.server).map(tool => ({ id: `provider:${tool.id}`, source: tool.id, target: `server:${tool.server}`, state: "provided" }));
  const maxCalls = Math.max(...usageEdges.map(edge => edge.calls), 1);
  const focusId = hoveredId || selectedId;
  const failingTools = new Set(usageEdges.filter(edge => edge.failures).map(edge => edge.target));
  const path = edge => {
    const source = positions.get(edge.source), target = positions.get(edge.target);
    if (!source || !target) return null;
    const startX = source.x + nodeWidth, startY = source.y + nodeHeight / 2, endY = target.y + nodeHeight / 2, middleX = (startX + target.x) / 2;
    return `M ${startX} ${startY} C ${middleX} ${startY}, ${middleX} ${endY}, ${target.x} ${endY}`;
  };
  const select = node => setSelectedId(current => current === node.id ? null : node.id);
  return <section className="panel"><div className="panel-heading"><h2>Map</h2><div className="legend" aria-label="Legend">
    {[["used", "Used"], ["failing", "Has failures"], ["has_access", "Available, never used"], ["had_access", "No longer available"]].map(([state, label]) =>
      <span key={state}><svg width="28" height="10" aria-hidden="true"><line className={`map-edge ${state}`} x1="2" y1="5" x2="26" y2="5" /></svg>{label}</span>)}</div></div>
    <div className="map-scroll"><svg className="map" viewBox={`-4 0 ${width + 8} ${height}`} style={{ minWidth: Math.min(width, 640) }} role="group" aria-label="Map of agents, tools, and MCP servers">
      {columns.map(([title], columnIndex) => <text key={title} className="map-column" x={columnIndex * (nodeWidth + columnGap)} y="16">{title}</text>)}
      {[...serverEdges, ...usageEdges].map(edge => { const d = path(edge); return d && <path key={edge.id} d={d}
        className={`map-edge ${edge.state}${!focusId || edge.source === focusId || edge.target === focusId ? "" : " dimmed"}`}
        strokeWidth={edge.calls ? 1.5 + 3 * edge.calls / maxCalls : undefined} />; })}
      {columns.flatMap(([, column]) => column).map(node => {
        const { x, y } = positions.get(node.id);
        const interactive = node.kind !== "server";
        const failing = failingTools.has(node.id);
        return <g key={node.id} transform={`translate(${x} ${y})`} onMouseEnter={() => setHoveredId(node.id)} onMouseLeave={() => setHoveredId(null)}
          className={`map-node ${["agent", "server"].includes(node.kind) ? node.kind : "tool"}${node.kind === "unknown" ? " unknown" : ""}${failing ? " failing" : ""}${selectedId === node.id ? " selected" : ""}${interactive ? " interactive" : ""}`}
          {...(interactive && { role: "button", tabIndex: 0, "aria-pressed": selectedId === node.id, "aria-label": `${node.label}${failing ? ", has failures" : ""}`,
            onClick: () => select(node), onFocus: () => setHoveredId(node.id), onBlur: () => setHoveredId(null),
            onKeyDown: event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); select(node); } } })}>
          <title>{node.label}</title>
          <rect width={nodeWidth} height={nodeHeight} rx="8" />
          <text x="14" y={nodeHeight / 2} dominantBaseline="central">{truncate(node.label, failing ? 19 : 22)}</text>
          {failing && <g transform={`translate(${nodeWidth - 18} ${nodeHeight / 2})`} aria-hidden="true">
            <circle r="8" className="map-badge" /><text textAnchor="middle" dominantBaseline="central">!</text></g>}
        </g>;
      })}
    </svg></div>
    {selectedNode ? <SelectionDetails node={selectedNode} toolActivity={toolActivity} scopeProps={scopeProps} onClose={() => setSelectedId(null)} /> :
      <p className="map-hint">Select an agent or tool to see its details here.</p>}
  </section>;
}

function RunDetails({ graphId, runId, revision, onConversation }) {
  const [run, setRun] = useState();
  const [error, setError] = useState("");
  usePolling(signal => {
    return get("/api/runs", { graph_id: graphId, run_id: runId }, signal).then(items => { setRun(items[0] || null); setError(""); })
      .catch(error => { if (error.name !== "AbortError") setError(error.message); });
  }, [graphId, runId, revision]);
  if (error) return <p className="error" role="alert">{error}</p>;
  if (!run) return <p className="empty">{run === undefined ? "Loading run…" : "Run details unavailable."}</p>;
  return <div className="inline-details"><dl className="facts"><div><dt>Run ID</dt><dd>{run.id}</dd></div><div><dt>Model</dt><dd>{run.model}</dd></div>
    <div><dt>Outcome</dt><dd><Outcome event={run.event} /></dd></div><div><dt>Estimated model cost</dt><dd><EstimatedCost cost={run} /></dd></div>
    <div><dt>Conversation ID</dt><dd>{run.conversation_id}</dd></div><div><dt>Execution ID</dt><dd>{run.execution_id == null ? "—" : run.execution_id || "(empty ID)"}</dd></div>
    {run.error_type && <div><dt>Error</dt><dd className="failure">{run.error_type}</dd></div>}</dl>
    <button onClick={() => onConversation(run.conversation_id)}>Filter to this conversation</button></div>;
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
    <p id="delete-all-description">This permanently removes every run, tool call, and availability record for all projects. This cannot be undone.</p>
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
  const toggleExpanded = identifier => setExpandedCallIds(current => {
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
        <p>Custom tools are recorded automatically. Tool inputs and outputs stay out of the database.</p></div> : <>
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
          {!loading && <Attention items={attentionItems(agentNodes, toolActivity, runs)} scopeProps={scopeProps} />}
          <ActivityMap nodes={data.nodes} toolActivity={toolActivity} scopeProps={scopeProps} />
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
