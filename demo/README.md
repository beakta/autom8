# Order-to-cash investor demo

A validation agent (autom8) approves or escalates 50 simulated sales orders using five tools with hardcoded responses and per-call prices.
llmSHAP attributes the agent's decision quality to each optional tool by running every order under every tool combination.
The page is a small product UI that tells the story of slide 4 of the deck: what happened, why it happened, what to change.

## Show the demo

Open `demo/web/index.html` in a browser. It is fully static and works offline: it replays the recorded agent runs from `web/results.js`,
paced by their measured durations.

Everything happens on one page: the agent diagram on top, and three stage cards below that fill in as you go.

1. **Monitor**: "Process today's orders". Orders leave the incoming list, the agent-to-tool graph counts every call (edge width = calls),
   and decisions land in "Auto-approved" or "Sent to a human". 14 go to a human, 6 of them unnecessarily.
2. **Explain**: "Find the cause". 800 what-if runs (customer lookup is pinned as the baseline); each tool gets its impact badge and the llmSHAP bars fill in.
   The fraud risk score causes the unnecessary escalations; a recommendation says to disable it. Nothing changes automatically.
3. **Improve**: click tools in the graph to disable them (every combination of all five tools is recorded), then re-run.
   Without fraud risk score: 8 sent to a human, every risky order still caught, cost per order $0.32 to $0.08. Deploy to production.
4. **Next cycle**: after deploying, "Start next cycle" makes the deployed setup production and runs the stages again on it.
   Cycle 2 recommends disabling order history (no effect on decisions); cycle 3 recommends no change.

Customer lookup is pinned and cannot be disabled. Before "Process today's orders" you can also click tools to change the starting setup.

"Reset" in the top bar starts over. Every queued order, outcome box, and trace-log line is clickable and opens the recorded agent trace.

## Regenerate the results

Needs `OPENAI_API_KEY` in `.env` at the repository root. Takes about a minute and costs well under a dollar with the default model.

```bash
uv run --with llmshap python demo/run_demo.py              # all 50 orders, 1,600 agent runs
uv run --with llmshap python demo/run_demo.py --orders 2   # quick smoke test
uv run --with llmshap python demo/run_demo.py --reuse-runs # re-attribute the runs in results.js, no LLM calls
```

Agent decisions come from a real model, so numbers can shift slightly between runs. Check the printed summary before a pitch.

## Files

- `order_to_cash.py`: the scenario: orders, ground truth, tools, prices, and the agent's escalation policy.
- `run_demo.py`: runs autom8 agents inside llmSHAP and writes `web/results.js`.
- `web/`: the page.
