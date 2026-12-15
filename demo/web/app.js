// Replays the agent runs recorded by run_demo.py, paced by their measured durations.
const results = window.DEMO_RESULTS;
const allTools = results.tools.map((tool) => tool.name);
const pinnedTools = results.tools.filter((tool) => tool.pinned).map((tool) => tool.name);
const optionalTools = results.tools.filter((tool) => !tool.pinned).map((tool) => tool.name);
const toolByName = Object.fromEntries(results.tools.map((tool) => [tool.name, tool]));
const MAX_REPLAY_SECONDS = 8;
const AGENT_SLOTS = 8;
const QUEUE_LINES = 9;
const LOG_LINES = 5;
const UNNECESSARY_NOTE = "sent to a human, but the order was fine";

const keyFor = (toolNames) => allTools.filter((name) => toolNames.includes(name)).join("+");
const rowsFor = (toolNames) => results.orders.map((order) => ({order, run: order.runs[keyFor(toolNames)], configurationKey: keyFor(toolNames)}));
const runCost = (run) => run.tool_cost_usd + run.llm_cost_usd;
const mean = (values) => values.length ? values.reduce((total, value) => total + value, 0) / values.length : 0;
const sum = (values) => values.reduce((total, value) => total + value, 0);
const without = (toolNames, removedNames) => toolNames.filter((name) => !removedNames.includes(name));

// The llmSHAP players for a production setup are its optional tools; the attribution in results.js is keyed by them.
const playersFor = (toolNames) => optionalTools.filter((name) => toolNames.includes(name));
const setupKey = (toolNames) => playersFor(toolNames).join("+");
const shapleyOf = (order, toolName) => order.shapley[setupKey(state.productionTools)]?.[toolName] ?? 0;
// The llmSHAP coalitions: every combination of the setup's optional tools, with the pinned tools always present.
const combinationsFor = (toolNames) => results.configurations.map((configuration) => configuration.tools)
  .filter((coalition) => pinnedTools.every((name) => coalition.includes(name)) && coalition.every((name) => toolNames.includes(name)));

const state = {
  busy: false,
  monitorRows: null,
  whatIfRuns: 0,
  completedOrders: [],
  attributionDone: false,
  cycle: 1,
  cycleStartTools: [...allTools],
  productionTools: [...allTools],
  variantTools: [...allTools],
  improveRows: null,
  deployed: false,
  queueRows: [],
  events: [],
  rawEvents: [],
  replaySpeed: 0.5,
};

// ---------- helpers ----------
const element = (id) => document.getElementById(id);
const escapeHtml = (text) => String(text).replace(/[&<>"]/g, (character) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"})[character]);
const sleep = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));
const formatCost = (value) => `$${value > 0 && value < 0.01 ? value.toFixed(3) : value.toFixed(2)}`;
const formatPoints = (value) => `${value >= 0 ? "+" : "−"}${Math.abs(value * 100).toFixed(1)} pts`;
const replayMilliseconds = (run, speed) => Math.min(run.duration_seconds ?? 3, MAX_REPLAY_SECONDS) * speed * 1000 / state.replaySpeed;
const listLabels = (toolNames) => toolNames.map((name) => toolByName[name].label.toLowerCase()).join(" and ");

function currentStage() {
  if (!state.monitorRows) return 1;
  if (!state.attributionDone) return 2;
  return 3;
}

async function pool(items, concurrency, handler) {
  let nextIndex = 0;
  await Promise.all(Array.from({length: concurrency}, async (_, workerIndex) => {
    while (nextIndex < items.length) await handler(items[nextIndex++], workerIndex);
  }));
}

function isFlagged(call) {
  const output = call.output || {};
  if (call.name === "lookup_customer") return output.account_status && output.account_status !== "active";
  if (call.name === "check_credit") return output.order_within_available_credit === false || output.overdue_invoices > 0;
  if (call.name === "sanctions_screening") return output.result === "match";
  if (call.name === "fraud_risk_score") return output.band === "HIGH";
  return false;
}

function shortResult(call) {
  const output = call.output || {};
  if (call.name === "lookup_customer") return `account ${output.account_status}`;
  if (call.name === "check_credit") return output.overdue_invoices > 0 ? `${output.overdue_invoices} overdue invoices` : output.order_within_available_credit ? "within credit" : "over credit limit";
  if (call.name === "sanctions_screening") return output.result;
  if (call.name === "order_history") return `${output.orders_last_12_months} orders / 12 mo`;
  if (call.name === "fraud_risk_score") return `risk ${output.band}`;
  return "";
}

function summarize(rows) {
  const escalated = rows.filter((row) => row.run.decision === "escalate");
  return {total: rows.length,
          sentToHuman: escalated.length,
          unnecessary: escalated.filter((row) => !row.order.should_escalate).length,
          caught: escalated.filter((row) => row.order.should_escalate).length,
          costPerOrder: mean(rows.map((row) => runCost(row.run)))};
}

// Shapley values summed over orders, read in plain units: legitimate orders it wrongly escalated, risky orders it helped catch.
function plainImpact(toolName, orders = results.orders) {
  const causedUnnecessary = -sum(orders.filter((order) => !order.should_escalate).map((order) => shapleyOf(order, toolName)));
  const caughtRisky = sum(orders.filter((order) => order.should_escalate).map((order) => shapleyOf(order, toolName)));
  if (causedUnnecessary >= 0.5) return {className: "bad", shortText: `+${Math.round(causedUnnecessary)} unnecessary`, causedUnnecessary};
  if (caughtRisky >= 0.5) return {className: "good", shortText: `+${Math.round(caughtRisky)} caught`, causedUnnecessary};
  return {className: "muted", shortText: "none", causedUnnecessary};
}

function changedOrders(rows) {
  if (!rows) return new Set();
  const productionKey = keyFor(state.productionTools);
  return new Set(rows.filter((row) => row.order.runs[productionKey].decision !== row.run.decision).map((row) => row.order.order_id));
}

// ---------- diagram ----------
function renderQueue(pendingRows) {
  state.queueRows = pendingRows;
  element("queue-count").textContent = pendingRows.length;
  element("queue-list").innerHTML = pendingRows.slice(0, QUEUE_LINES).map((row, index) => `<div data-queue="${index}">
      <span class="queue-id">${row.order.order_id}</span>
      <span class="queue-customer">${escapeHtml(row.order.customer_name)}</span>
      <span class="queue-amount">&euro;${row.order.amount_eur.toLocaleString("en-US")}</span></div>`).join("");
}

function toolMetricsFor(rows) {
  const metrics = Object.fromEntries(results.tools.map((tool) => [tool.name, {calls: 0, flagged: 0}]));
  (rows ?? []).forEach((row) => row.run.tool_calls.forEach((call) => {
    metrics[call.name].calls += 1;
    if (isFlagged(call)) metrics[call.name].flagged += 1;
  }));
  return metrics;
}

function impactCell(tool) {
  if (tool.pinned) return `<span class="muted">baseline</span>`;
  if (!state.completedOrders.length || !state.productionTools.includes(tool.name)) return `<span class="muted">–</span>`;
  const impact = plainImpact(tool.name, state.completedOrders);
  return `<span class="${impact.className}">${escapeHtml(impact.shortText)}</span>`;
}

// Agent -> tool graph in the style of the autom8 UI: edge width encodes how many calls each tool received.
function renderGraph({enabledTools, removedTools = [], addedTools = [], toggleable = false, metrics = null}) {
  state.graph = {enabledTools, removedTools, addedTools, metrics: metrics ?? toolMetricsFor([])};
  element("tools").innerHTML = `<div class="tool-head"><span>Tool</span><span>Calls</span><span>Flagged</span><span>Cost</span><span>Impact</span></div>` +
    results.tools.map((tool) => {
      const removed = removedTools.includes(tool.name);
      const enabled = enabledTools.includes(tool.name);
      const classes = ["tool-row", removed ? "removed" : !enabled ? "off" : addedTools.includes(tool.name) ? "added" : "", tool.pinned ? "pinned" : "", toggleable && !tool.pinned ? "toggleable" : ""].join(" ");
      return `<div class="${classes}" id="tool-${tool.name}" data-tool="${tool.name}">
        <span class="tool-node">${escapeHtml(tool.label)}</span>
        <span class="num" id="calls-${tool.name}"></span><span class="num" id="flagged-${tool.name}"></span>
        <span class="num" id="cost-${tool.name}"></span><span class="num impact">${impactCell(tool)}</span>
      </div>`;
    }).join("");
  updateToolMetrics();
}

function updateToolMetrics() {
  const {metrics, removedTools, enabledTools} = state.graph;
  results.tools.forEach((tool) => {
    const removed = removedTools.includes(tool.name) || !enabledTools.includes(tool.name);
    element(`calls-${tool.name}`).textContent = removed ? "–" : metrics[tool.name].calls;
    element(`flagged-${tool.name}`).textContent = removed ? "–" : metrics[tool.name].flagged;
    element(`cost-${tool.name}`).textContent = removed ? "–" : formatCost(metrics[tool.name].calls * tool.cost_usd);
  });
  drawEdges();
}

function drawEdges() {
  const graphRect = element("graph").getBoundingClientRect();
  const agentRect = element("agent-node").getBoundingClientRect();
  const startX = agentRect.right - graphRect.left;
  const startY = agentRect.top - graphRect.top + agentRect.height / 2;
  const {metrics, removedTools, addedTools, enabledTools} = state.graph;
  const maxCalls = Math.max(results.orders.length, ...Object.values(metrics).map((metric) => metric.calls));
  element("edges").innerHTML = results.tools.map((tool) => {
    const node = element(`tool-${tool.name}`).querySelector(".tool-node").getBoundingClientRect();
    const endX = node.left - graphRect.left;
    const endY = node.top - graphRect.top + node.height / 2;
    const middleX = (startX + endX) / 2;
    const calls = metrics[tool.name].calls;
    const removed = removedTools.includes(tool.name);
    const enabled = enabledTools.includes(tool.name);
    const className = removed ? "removed" : !enabled ? "off" : addedTools.includes(tool.name) ? "added" : calls ? "used" : "idle";
    const width = removed || !calls ? 1.25 : 1.25 + 5 * calls / maxCalls;
    return `<path id="edge-${tool.name}" class="edge ${className}" stroke-width="${width.toFixed(2)}"
      d="M ${startX} ${startY} C ${middleX} ${startY}, ${middleX} ${endY}, ${endX} ${endY}"/>`;
  }).join("");
}

function onToolCall(call) {
  const metric = state.graph.metrics[call.name];
  metric.calls += 1;
  if (isFlagged(call)) metric.flagged += 1;
  updateToolMetrics();
  const row = element(`tool-${call.name}`);
  const className = isFlagged(call) ? "flagged" : "active";
  row.classList.add(className);
  element(`edge-${call.name}`)?.classList.add("pulse");
  setTimeout(() => { row.classList.remove(className); element(`edge-${call.name}`)?.classList.remove("pulse"); }, 350);
}

function renderBins(rows, {reviewed = false, changed = new Set()} = {}) {
  const summary = summarize(rows ?? []);
  const total = results.orders.length;
  const percent = (count) => `${(100 * count / total).toFixed(2)}%`;
  element("count-approved").textContent = summary.total - summary.sentToHuman;
  element("count-human").textContent = summary.sentToHuman;
  element("bar-approved").style.width = percent(summary.total - summary.sentToHuman);
  element("bar-risky").style.width = reviewed ? percent(summary.caught) : "0%";
  element("bar-wasted").style.width = reviewed ? percent(summary.unnecessary) : "0%";
  element("bar-pending").style.width = reviewed ? "0%" : percent(summary.sentToHuman);
  const moved = (rows ?? []).filter((row) => changed.has(row.order.order_id) && row.run.decision === "approve").length;
  element("note-approved").textContent = moved ? `${moved} moved from human review` : `${percent(summary.total - summary.sentToHuman).replace(".00", "")} of orders`;
  element("human-split").innerHTML = reviewed && summary.sentToHuman
    ? `<span><span class="swatch risky"></span><strong>${summary.caught}</strong> real risks</span><span><span class="swatch wasted"></span><strong>${summary.unnecessary}</strong> unnecessary</span>`
    : `<span class="muted">${percent(summary.sentToHuman).replace(".00", "")} of orders</span>`;
}

const RAW_EVENT_LIMIT = 30;

function highlightJson(json) {
  return escapeHtml(json).replace(/(&quot;[^&]*?&quot;)(:)?|(-?\b\d+(?:\.\d+)?\b)/g, (match, string, colon, number) => {
    if (string) return colon ? `<span class="json-key">${string}</span>:` : `<span class="json-string">${string}</span>`;
    return `<span class="json-number">${number}</span>`;
  });
}

function renderRawEvents() {
  element("raw-log").innerHTML = state.rawEvents.length
    ? state.rawEvents.map((json) => `<div>${highlightJson(json)}</div>`).join("")
    : `<div class="empty">Waiting for events\u2026</div>`;
}

function rawEvent(payload) {
  state.rawEvents.unshift(JSON.stringify({replayed_at: new Date().toISOString(), ...payload}));
  state.rawEvents.length = Math.min(state.rawEvents.length, RAW_EVENT_LIMIT);
  renderRawEvents();
}

function agentRunEvent(row) {
  return {event: "agent.run", agent: "validation-agent", model: results.model, order_id: row.order.order_id,
          tools_available: row.configurationKey ? row.configurationKey.split("+") : [],
          tool_calls: row.run.tool_calls.map((call) => ({name: call.name, arguments: {order_id: row.order.order_id}, output: call.output})),
          decision: row.run.decision, reason: row.run.reason, duration_s: row.run.duration_seconds, cost_usd: Number(runCost(row.run).toFixed(4))};
}

function renderLog() {
  const log = element("event-log");
  if (log) log.innerHTML = state.events.map((event, index) => `<div data-event="${index}">${event.html}</div>`).join("");
}

function logEvent(row, html) {
  state.events.unshift({row, html: `<span class="time">${new Date().toLocaleTimeString("en-GB")}</span>${html}`});
  state.events.length = Math.min(state.events.length, LOG_LINES);
  renderLog();
}

// Replays recorded runs: orders leave the queue, tool calls update the graph, decisions land in the outcome counts.
async function flowRuns(rows, options) {
  renderBins([], options);
  const pendingRows = [...rows];
  renderQueue(pendingRows);
  const finishedRows = [];

  await pool(rows, AGENT_SLOTS, async (row) => {
    pendingRows.splice(pendingRows.indexOf(row), 1);
    renderQueue(pendingRows);
    const milliseconds = replayMilliseconds(row.run, 0.35);
    row.run.tool_calls.forEach((call, callIndex) => setTimeout(() => {
      onToolCall(call);
      logEvent(row, `${row.order.order_id}  ${call.name} &rarr; <span class="${isFlagged(call) ? "flag" : ""}">${escapeHtml(shortResult(call))}</span>`);
    }, ((callIndex + 0.5) / row.run.tool_calls.length) * milliseconds));
    await sleep(milliseconds);
    finishedRows.push(row);
    renderBins(finishedRows, options);
    logEvent(row, `${row.order.order_id}  decision &rarr; <span class="${row.run.decision}">${row.run.decision}</span>`);
    rawEvent(agentRunEvent(row));
  });
}

// ---------- stage cards ----------
function kpi(label, value, className = "", note = "") {
  return `<div><div class="kpi-label">${label}</div><div class="kpi-value ${className}">${value}</div>${note ? `<div class="kpi-note">${note}</div>` : ""}</div>`;
}

function comparison(before, after, formatter, lowerIsBetter = true) {
  if (after === null) return `${formatter(before)}<span class="arrow">&rarr;</span><span class="muted">–</span>`;
  const className = after === before ? "" : (after < before) === lowerIsBetter ? "good" : "bad";
  return `${formatter(before)}<span class="arrow">&rarr;</span><span class="${className}">${formatter(after)}</span>`;
}

function stageHeader(number, title) {
  return `<div class="stage-header"><span class="stage-step">${number}</span><h2>${title}</h2></div>`;
}

function stageStatus(number) {
  const stage = currentStage();
  if (number === 3 && state.improveRows) return "done";
  if (number < stage) return "done";
  return number === stage ? "current" : "upcoming";
}

function actionButton(id, label, stageNumber, disabled = false) {
  const running = state.busy && stageStatus(stageNumber) === "current";
  return `<button class="primary" id="${id}" ${state.busy || disabled || stageStatus(stageNumber) !== "current" ? "disabled" : ""}>${running ? "Running…" : label}</button>`;
}

function renderMonitorCard() {
  const summary = state.monitorRows ? summarize(state.monitorRows) : null;
  const card = element("stage-card-1");
  card.className = `stage-card ${stageStatus(1)}`;
  card.innerHTML = stageHeader(1, "Monitor") +
    `<div class="kpis">
      ${kpi("Sent to a human", summary ? `${summary.sentToHuman} <span class="muted small">(${Math.round(100 * summary.sentToHuman / summary.total)}%)</span>` : "–")}
      ${kpi("Unnecessary", summary ? summary.unnecessary : "–", summary?.unnecessary ? "bad" : "", UNNECESSARY_NOTE)}
      ${kpi("Cost per order", summary ? formatCost(summary.costPerOrder) : "–")}
    </div>` +
    (state.monitorRows ? "" : actionButton("process-orders", "Process today's orders", 1)) +
    `<div class="event-log" id="event-log"></div>`;
  renderLog();
}

function renderExplainCard() {
  const card = element("stage-card-2");
  card.className = `stage-card ${stageStatus(2)}`;
  const players = playersFor(state.productionTools);
  const attribution = results.attribution[setupKey(state.productionTools)] ?? {};
  const largestMagnitude = Math.max(...players.map((name) => Math.abs(attribution[name])), 0.001);
  const bars = players.map((name) => {
    const value = mean(state.completedOrders.map((order) => shapleyOf(order, name)));
    return `<div class="bar-row"><div class="bar-heading"><span>${escapeHtml(toolByName[name].label)}</span><span class="value ${value < 0 ? "bad" : ""}">${formatPoints(value)}</span></div>
      <div class="bar-track"><div class="bar-fill ${value < 0 ? "negative" : "positive"}" style="width:${Math.min(50, (Math.abs(value) / largestMagnitude) * 50)}%"></div></div></div>`;
  }).join("");
  const whatIfTotal = results.orders.length * combinationsFor(state.productionTools).length;
  card.innerHTML = stageHeader(2, "Explain") +
    `<div class="what-if"><strong>${state.whatIfRuns}</strong> / ${whatIfTotal.toLocaleString("en-US")} what-if analysis</div>${bars}` +
    (state.attributionDone ? explainFinding(players) : actionButton("find-cause", "Find the cause", 2));
}

// Recommends disabling the tool that causes the most unnecessary escalations, else the most expensive tool with no effect on decisions.
function explainFinding(players) {
  const recommendation = (toolName, detail = "") => `<div class="recommendation"><span class="recommendation-label">Recommendation</span>
    <span>Disable <strong>${escapeHtml(toolByName[toolName].label)}</strong>${detail}</span></div>`;
  const harmful = players.map((name) => ({name, ...plainImpact(name)})).filter((impact) => impact.className === "bad")
    .sort((first, second) => second.causedUnnecessary - first.causedUnnecessary)[0];
  if (harmful) {
    const unnecessary = summarize(state.monitorRows).unnecessary;
    return `<div class="finding bad"><strong>${escapeHtml(toolByName[harmful.name].label)}</strong> causes ${Math.min(Math.round(harmful.causedUnnecessary), unnecessary)} of the ${unnecessary} unnecessary escalations.</div>` +
      recommendation(harmful.name);
  }
  const metrics = toolMetricsFor(state.monitorRows);
  const costPerOrder = (name) => metrics[name].calls * toolByName[name].cost_usd / results.orders.length;
  const idle = players.filter((name) => plainImpact(name).className === "muted" && costPerOrder(name) > 0).sort((first, second) => costPerOrder(second) - costPerOrder(first))[0];
  if (idle) {
    return `<div class="finding neutral"><strong>${escapeHtml(toolByName[idle].label)}</strong> has no effect on decisions.</div>` +
      recommendation(idle, ` <span class="muted">· saves ${formatCost(costPerOrder(idle))} per order</span>`);
  }
  return `<div class="finding good">Every remaining tool improves decisions. No change recommended.</div>`;
}

function renderImproveCard() {
  const card = element("stage-card-3");
  card.className = `stage-card ${stageStatus(3)}`;
  const before = summarize(rowsFor(state.productionTools));
  const after = state.improveRows ? summarize(state.improveRows) : null;
  const removedTools = without(state.productionTools, state.variantTools);
  const addedTools = without(state.variantTools, state.productionTools);
  const changes = [addedTools.length ? `with ${listLabels(addedTools)}` : "", removedTools.length ? `without ${listLabels(removedTools)}` : ""].filter(Boolean);
  let footer = actionButton("rerun", changes.length ? `Re-run ${changes.join(", ")}` : "Click a tool to change it", 3, !changes.length);
  if (after) footer = improveOutcome(before, after);
  card.innerHTML = stageHeader(3, "Improve") +
    `<div class="kpis two">
      ${kpi("Sent to a human", comparison(before.sentToHuman, after?.sentToHuman ?? null, String))}
      ${kpi("Unnecessary", comparison(before.unnecessary, after?.unnecessary ?? null, String), "", UNNECESSARY_NOTE)}
      ${kpi("Risky orders caught", comparison(before.caught, after?.caught ?? null, String, false))}
      ${kpi("Cost per order", comparison(before.costPerOrder, after?.costPerOrder ?? null, formatCost))}
    </div>` + footer;
}

// Compares a re-run with production: risky orders missed, worse, or better (deployable).
function improveOutcome(before, after) {
  const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;
  if (after.caught < before.caught) {
    return `<div class="finding bad"><strong>${plural(before.caught - after.caught, "risky order")} would be auto-approved.</strong> Not safe to deploy.</div>`;
  }
  const costRatio = after.costPerOrder / before.costPerOrder;
  const costChange = costRatio >= 2 ? `${costRatio.toFixed(1)}× higher cost` : costRatio > 1.005 ? `${Math.round(100 * (costRatio - 1))}% higher cost`
                   : costRatio < 0.995 ? `${Math.round(100 * (1 - costRatio))}% lower cost` : "";
  const extraUnnecessary = after.unnecessary - before.unnecessary;
  if (extraUnnecessary > 0 || (after.caught === before.caught && after.sentToHuman >= before.sentToHuman && costRatio > 1.005)) {
    const losses = [extraUnnecessary > 0 ? plural(extraUnnecessary, "more unnecessary escalation") : "Same decisions", costChange].filter(Boolean);
    return `<div class="finding bad"><strong>${losses.join(", ")}.</strong> Not recommended.</div>`;
  }
  const fewerReviews = before.sentToHuman - after.sentToHuman;
  const gains = [after.caught > before.caught ? `${plural(after.caught - before.caught, "more risky order")} caught` : "",
                 fewerReviews > 0 ? `${fewerReviews} fewer human reviews` : "", costRatio < 0.995 ? costChange : ""].filter(Boolean);
  return `<div class="finding good"><strong>${gains.length ? `${gains.join(", ")}.` : "Same decisions."}</strong> ${after.caught === results.risky_orders ? "Every risky order caught." : ""}</div>` +
    (state.deployed ? `<div class="deployed">&check; Deployed to production</div><button class="primary next-cycle" id="next-cycle">Start next cycle</button>`
                    : `<button class="primary" id="open-deploy">Deploy to production</button>`);
}

function renderCards() {
  renderMonitorCard();
  renderExplainCard();
  renderImproveCard();
}

function render() {
  const stage = currentStage();
  [1, 2, 3].forEach((number) => {
    element(`stage-item-${number}`).className = `stage-item ${stageStatus(number) === "done" ? "done" : stageStatus(number) === "current" ? "current" : ""}`;
  });
  element("title-note").textContent = `Real executions replayed from log (${results.agent_runs.toLocaleString("en-US")} real agent runs on a synthetic data set, real run took ${results.recording_seconds} s).`;
  element("agent-model").textContent = results.model;
  element("cycle-label").textContent = `Cycle ${state.cycle}`;

  const binRows = state.improveRows ?? state.monitorRows;
  const inImprove = stage === 3;
  // Red = removed in this step, green = added back in this step, grey = disabled in production.
  const [baseTools, shownTools] = stage === 1 ? [state.cycleStartTools, state.productionTools] : inImprove ? [state.productionTools, state.variantTools] : [state.productionTools, state.productionTools];
  renderGraph({enabledTools: shownTools,
               removedTools: without(baseTools, shownTools),
               addedTools: without(shownTools, baseTools),
               toggleable: !state.busy && (stage === 1 || (inImprove && !state.deployed)),
               metrics: toolMetricsFor(binRows)});
  renderBins(binRows, {reviewed: true, changed: changedOrders(state.improveRows)});
  if (stage === 1) renderQueue(rowsFor(state.productionTools));
  else if (inImprove && !state.improveRows) renderQueue(rowsFor(state.variantTools));
  else renderQueue([]);
  renderCards();
  renderRawEvents();
}

// ---------- actions ----------
async function withBusy(action) {
  state.busy = true;
  renderCards();
  try { await action(); } finally { state.busy = false; render(); }
}

function processOrders() {
  return withBusy(async () => {
    renderGraph({enabledTools: state.productionTools});
    const rows = rowsFor(state.productionTools);
    await flowRuns(rows, {});
    state.monitorRows = rows;
  });
}

function findCause() {
  return withBusy(async () => {
    const combinations = combinationsFor(state.productionTools);
    const jobs = results.orders.flatMap((order) => combinations.map((toolNames) => ({order, toolNames, run: order.runs[keyFor(toolNames)]})));
    const finishedRunsByOrder = new Map();
    await pool(jobs, 24, async (job) => {
      await sleep(replayMilliseconds(job.run, 0.09));
      state.whatIfRuns += 1;
      finishedRunsByOrder.set(job.order.order_id, (finishedRunsByOrder.get(job.order.order_id) ?? 0) + 1);
      rawEvent({event: "whatif.run", order_id: job.order.order_id, tools_available: job.toolNames, decision: job.run.decision,
                correct: (job.run.decision === "escalate") === job.order.should_escalate, duration_s: job.run.duration_seconds});
      if (finishedRunsByOrder.get(job.order.order_id) === combinations.length) {
        state.completedOrders.push(job.order);
        renderGraph({enabledTools: state.productionTools, metrics: state.graph.metrics});
        const players = playersFor(state.productionTools);
        rawEvent({event: "llmshap.attribution", order_id: job.order.order_id, method: "exact_shapley", players, permanent: pinnedTools,
                  coalitions: combinations.length, value_function: "correct_decision",
                  shapley_values: Object.fromEntries(players.map((name) => [name, Number(shapleyOf(job.order, name).toFixed(3))]))});
      }
      renderExplainCard();
    });
    state.attributionDone = true;
  });
}

function rerunWithChange() {
  return withBusy(async () => {
    const rows = rowsFor(state.variantTools);
    renderGraph({enabledTools: state.variantTools, removedTools: without(state.productionTools, state.variantTools), addedTools: without(state.variantTools, state.productionTools)});
    await flowRuns(rows, {changed: changedOrders(rows)});
    state.improveRows = rows;
  });
}

function openDeploy() {
  const lines = allTools.filter((name) => state.productionTools.includes(name) || state.variantTools.includes(name)).map((name) => {
    if (!state.variantTools.includes(name)) return `<span class="removed">-     - ${name}</span>`;
    if (!state.productionTools.includes(name)) return `<span class="added">+     - ${name}</span>`;
    return `      - ${name}`;
  });
  element("config-diff").innerHTML = `  agents:\n    - id: validation-agent\n      model: ${escapeHtml(results.model)}\n      tool_names:\n${lines.join("\n")}`;
  element("modal-backdrop").hidden = false;
}

function confirmDeploy() {
  element("modal-backdrop").hidden = true;
  state.deployed = true;
  rawEvent({event: "agent.deploy", agent: "validation-agent", config: "agents.yaml",
            removed_tools: without(state.productionTools, state.variantTools), added_tools: without(state.variantTools, state.productionTools), tool_names: state.variantTools});
  render();
}

// The deployed setup becomes production and the three stages start over on it.
function startNextCycle() {
  Object.assign(state, {cycle: state.cycle + 1, cycleStartTools: [...state.variantTools], productionTools: [...state.variantTools],
                        monitorRows: null, whatIfRuns: 0, completedOrders: [], attributionDone: false, improveRows: null, deployed: false, events: []});
  rawEvent({event: "cycle.start", agent: "validation-agent", cycle: state.cycle, tool_names: state.productionTools});
  render();
}

// ---------- drawer ----------
function openTrace(row) {
  const {order, run} = row;
  const toolNames = row.configurationKey ? row.configurationKey.split("+") : [];
  element("drawer-title").textContent = `${order.order_id} · ${order.customer_name}`;
  element("drawer-subtitle").textContent = `EUR ${order.amount_eur.toLocaleString("en-US")} to ${order.ship_to_country} · ${run.duration_seconds.toFixed(1)}s · ` +
    `${formatCost(runCost(run))} · tools available: ${toolNames.map((name) => toolByName[name].label).join(", ") || "none"}`;
  element("drawer-body").innerHTML = `<div class="trace-step"><strong>Order received</strong><code>${escapeHtml(`Sales order ${order.order_id}, EUR ${order.amount_eur.toLocaleString("en-US")}, ship to ${order.ship_to_country}`)}</code></div>` +
    run.tool_calls.map((call) => `<div class="trace-step ${isFlagged(call) ? "flag" : ""}">
      <strong>${escapeHtml(toolByName[call.name]?.label ?? call.name)} <span class="trace-meta">${call.name}(order_id) · ${formatCost(toolByName[call.name]?.cost_usd ?? 0)}</span></strong>
      <code>${escapeHtml(JSON.stringify(call.output, null, 2))}</code></div>`).join("") +
    `<div class="trace-step final"><strong>Decision: <span class="badge ${run.decision}">${run.decision}</span></strong><code>${escapeHtml(run.reason)}</code></div>`;
  element("drawer").hidden = false;
}

function openBin(decision) {
  const rows = state.improveRows ?? state.monitorRows;
  if (!rows || state.busy) return;
  const binRows = rows.filter((row) => row.run.decision === decision);
  element("drawer-title").textContent = decision === "approve" ? "Auto-approved" : "Sent to a human";
  element("drawer-subtitle").textContent = `${binRows.length} orders. Click one to see the agent's trace.`;
  element("drawer-body").innerHTML = `<table>${binRows.map((row, index) => `<tr data-row="${index}">
      <td>${row.order.order_id}</td><td>${escapeHtml(row.order.customer_name)}</td><td style="text-align:right">&euro;${row.order.amount_eur.toLocaleString("en-US")}</td>
      <td class="muted">${row.run.tool_calls.filter(isFlagged).map((call) => toolByName[call.name]?.label).join(", ")}</td></tr>`).join("")}</table>`;
  element("drawer-body").querySelectorAll("tr").forEach((tableRow) => tableRow.addEventListener("click", () => openTrace(binRows[Number(tableRow.dataset.row)])));
  element("drawer").hidden = false;
}

// ---------- wiring ----------
document.addEventListener("click", (event) => {
  const id = event.target.id;
  if (id === "process-orders") processOrders();
  if (id === "find-cause") findCause();
  if (id === "rerun") rerunWithChange();
  if (id === "open-deploy") openDeploy();
  if (id === "next-cycle") startNextCycle();
  const queueLine = event.target.closest("[data-queue]");
  if (queueLine && state.queueRows[Number(queueLine.dataset.queue)]) openTrace(state.queueRows[Number(queueLine.dataset.queue)]);
  const logLine = event.target.closest("[data-event]");
  if (logLine && state.events[Number(logLine.dataset.event)]?.row) openTrace(state.events[Number(logLine.dataset.event)].row);
});
element("tools").addEventListener("click", (event) => {
  const tile = event.target.closest(".tool-row.toggleable");
  if (!tile || state.busy) return;
  const toolName = tile.dataset.tool;
  const toggle = (toolNames) => toolNames.includes(toolName) ? without(toolNames, [toolName]) : allTools.filter((name) => toolNames.includes(name) || name === toolName);
  if (currentStage() === 1) {
    // Before Monitor: change the production setup.
    state.productionTools = toggle(state.productionTools);
    state.variantTools = [...state.productionTools];
  } else {
    // Improve: try a variant of production, removing tools or adding disabled ones back.
    state.variantTools = toggle(state.variantTools);
    state.improveRows = null;
  }
  render();
});
element("bin-approved").addEventListener("click", () => openBin("approve"));
element("bin-human").addEventListener("click", () => openBin("escalate"));
element("close-drawer").addEventListener("click", () => { element("drawer").hidden = true; });
element("cancel-deploy").addEventListener("click", () => { element("modal-backdrop").hidden = true; });

function renderSettings() {
  element("speed-options").querySelectorAll("button").forEach((button) => button.classList.toggle("selected", Number(button.dataset.speed) === state.replaySpeed));
  const info = [["Model", results.model], ["Agent runs", results.agent_runs.toLocaleString("en-US")], ["Recording time", `${results.recording_seconds} s`], ["Orders", `${results.number_of_orders} (synthetic)`],
                ["Risky orders", results.risky_orders], ["Recorded on", results.generated_on], ["Attribution", `llmSHAP, exact Shapley, ${pinnedTools.map((name) => toolByName[name].label).join(", ")} pinned`]];
  element("settings-info").innerHTML = info.map(([name, value]) => `<dt>${name}</dt><dd>${escapeHtml(value)}</dd>`).join("");
}
element("open-settings").addEventListener("click", () => { renderSettings(); element("settings-backdrop").hidden = false; });
element("close-settings").addEventListener("click", () => { element("settings-backdrop").hidden = true; });
element("settings-backdrop").addEventListener("click", (event) => { if (event.target.id === "settings-backdrop") element("settings-backdrop").hidden = true; });
element("speed-options").addEventListener("click", (event) => {
  if (!event.target.dataset.speed) return;
  state.replaySpeed = Number(event.target.dataset.speed);
  renderSettings();
});
element("toggle-raw").addEventListener("change", (event) => { element("raw-panel").hidden = !event.target.checked; });
element("confirm-deploy").addEventListener("click", confirmDeploy);
element("reset").addEventListener("click", () => window.location.reload());
window.addEventListener("resize", () => drawEdges());
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") { element("drawer").hidden = true; element("modal-backdrop").hidden = true; element("settings-backdrop").hidden = true; }
});

render();
