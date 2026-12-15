"""Run the validation agent on every order under every optional-tool configuration and attribute decision quality to tools with llmSHAP.

Each llmSHAP coalition is one real autom8 agent run that only has the coalition's tools. The value of a run is 1 if the agent made the
correct decision for the order (approve or escalate) and 0 otherwise. Results are written to demo/web/results.js for the web page.

Usage, from the repository root:
    uv run --with llmshap python demo/run_demo.py
"""
import argparse
import itertools
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from llmSHAP import BasicPromptCodec, DataHandler, Generation, ShapleyAttribution, ValueFunction
from llmSHAP.llm.llm_interface import LLMInterface

from autom8 import Agent
from order_to_cash import CORE_TOOLS, OPTIONAL_TOOLS, ORDERS, SYSTEM_PROMPT, TOOL_COSTS_USD, TOOL_LABELS, TOOLS, order_prompt


RESULTS_PATH = Path(__file__).parent / "web" / "results.js"

DECISION_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "order_decision",
        "schema": {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": ["approve", "escalate"]},
                "reason": {"type": "string"},
            },
            "required": ["decision", "reason"],
            "additionalProperties": False,
        },
        "strict": True,
    },
}


class ValidationAgentInterface(LLMInterface):
    """llmSHAP model backend where each generation is one autom8 agent run with the coalition's tools."""

    def __init__(self, model_name: str):
        self.model_name = model_name
        self.runs_by_configuration: dict[tuple[str, ...], dict] = {}
        self._runs_lock = threading.Lock()

    def generate(self, prompt, tools=None, images=None) -> str:
        tool_registry = {tool.__name__: tool for tool in tools or []}
        start_time = time.perf_counter()
        for attempt in range(3):
            agent = Agent(model=self.model_name, system_prompt=prompt[0]["content"], tool_registry=tool_registry)
            try:
                agent_result = agent.invoke(prompt[1]["content"].strip(), response_format=DECISION_FORMAT)
                break
            except Exception:
                if attempt == 2: raise
                time.sleep(5 * (attempt + 1))
        decision = json.loads(agent_result.response)
        tool_calls = [{"name": tool_call.name, "output": tool_call.result.model_output} for tool_call in agent_result.tool_calls]
        run_record = {"decision": decision["decision"],
                      "reason": decision["reason"],
                      "tool_calls": tool_calls,
                      "tool_cost_usd": sum(TOOL_COSTS_USD.get(tool_call["name"], 0.0) for tool_call in tool_calls),
                      "llm_cost_usd": agent_result.cost_usd or 0.0,
                      "duration_seconds": round(time.perf_counter() - start_time, 2)}
        configuration = tuple(tool_name for tool_name in OPTIONAL_TOOLS if tool_name in tool_registry)
        with self._runs_lock:
            self.runs_by_configuration[configuration] = run_record
        return json.dumps(run_record)


class CorrectDecision(ValueFunction):
    """Pay-off of a coalition: 1 if the agent's decision matches the ground truth for the order, else 0."""

    def __init__(self, should_escalate: bool):
        self.expected_decision = "escalate" if should_escalate else "approve"

    def __call__(self, base_generation: Generation, coalition_generation: Generation) -> float:
        return 1.0 if json.loads(coalition_generation.output)["decision"] == self.expected_decision else 0.0


def attribute_order(order_id: str, model_name: str) -> tuple[str, dict[str, float], dict]:
    data_handler = DataHandler({"order": order_prompt(order_id), **TOOLS}, permanent_keys={"order", *CORE_TOOLS})
    validation_agent = ValidationAgentInterface(model_name)
    attribution = ShapleyAttribution(model=validation_agent,
                                     data_handler=data_handler,
                                     prompt_codec=BasicPromptCodec(system=SYSTEM_PROMPT),
                                     use_cache=True,
                                     verbose=False,
                                     num_threads=8,
                                     value_function=CorrectDecision(ORDERS[order_id]["should_escalate"])).attribution()
    shapley_values = {tool_name: attribution.attribution[tool_name]["score"] for tool_name in OPTIONAL_TOOLS}
    print(f"{order_id}: " + ", ".join(f"{tool_name}={value:+.2f}" for tool_name, value in shapley_values.items()), flush=True)
    return order_id, shapley_values, validation_agent.runs_by_configuration


def summarize_configuration(configuration: tuple[str, ...], runs_by_order: dict[str, dict]) -> dict:
    runs = {order_id: runs_by_configuration[configuration] for order_id, runs_by_configuration in runs_by_order.items()}
    escalated = [order_id for order_id, run in runs.items() if run["decision"] == "escalate"]
    risky_orders = [order_id for order_id in runs if ORDERS[order_id]["should_escalate"]]
    correct = [order_id for order_id, run in runs.items() if (run["decision"] == "escalate") == ORDERS[order_id]["should_escalate"]]
    return {"tools": list(configuration),
            "escalation_rate": len(escalated) / len(runs),
            "unnecessary_escalations": sum(1 for order_id in escalated if not ORDERS[order_id]["should_escalate"]),
            "risky_caught": sum(1 for order_id in risky_orders if order_id in escalated),
            "correct_rate": len(correct) / len(runs),
            "tool_cost_per_order_usd": sum(run["tool_cost_usd"] for run in runs.values()) / len(runs),
            "llm_cost_per_order_usd": sum(run["llm_cost_usd"] for run in runs.values()) / len(runs)}


def main():
    load_dotenv()
    argument_parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    argument_parser.add_argument("--model", default="openai/gpt-4.1-mini")
    argument_parser.add_argument("--orders", type=int, default=len(ORDERS), help="Only run the first N orders (for a quick test).")
    argument_parser.add_argument("--workers", type=int, default=6, help="Orders attributed in parallel.")
    arguments = argument_parser.parse_args()

    order_ids = list(ORDERS)[:arguments.orders]
    start_time = time.perf_counter()
    with ThreadPoolExecutor(max_workers=arguments.workers) as executor:
        order_results = list(executor.map(lambda order_id: attribute_order(order_id, arguments.model), order_ids))
    shapley_by_order = {order_id: shapley_values for order_id, shapley_values, _ in order_results}
    runs_by_order = {order_id: runs_by_configuration for order_id, _, runs_by_configuration in order_results}

    configurations = [configuration for size in range(len(OPTIONAL_TOOLS) + 1) for configuration in itertools.combinations(OPTIONAL_TOOLS, size)]
    results = {
        "model": arguments.model,
        "generated_on": date.today().isoformat(),
        "number_of_orders": len(order_ids),
        "risky_orders": sum(1 for order_id in order_ids if ORDERS[order_id]["should_escalate"]),
        "agent_runs": sum(len(runs) for runs in runs_by_order.values()),
        "tools": [{"name": tool_name, "label": TOOL_LABELS[tool_name], "cost_usd": TOOL_COSTS_USD[tool_name], "core": tool_name in CORE_TOOLS}
                  for tool_name in TOOLS],
        # Mean Shapley value over orders = each tool's contribution to the share of correct decisions.
        "attribution": {tool_name: sum(shapley_by_order[order_id][tool_name] for order_id in order_ids) / len(order_ids) for tool_name in OPTIONAL_TOOLS},
        "configurations": [summarize_configuration(configuration, runs_by_order) for configuration in configurations],
        "orders": [{"order_id": order_id,
                    "customer_name": ORDERS[order_id]["customer_name"],
                    "amount_eur": ORDERS[order_id]["amount_eur"],
                    "ship_to_country": ORDERS[order_id]["ship_to_country"],
                    "should_escalate": ORDERS[order_id]["should_escalate"],
                    "shapley": shapley_by_order[order_id],
                    "runs": {"+".join(configuration): runs_by_order[order_id][configuration] for configuration in configurations}}
                   for order_id in order_ids],
    }
    RESULTS_PATH.write_text("window.DEMO_RESULTS = " + json.dumps(results, indent=1) + ";\n", encoding="utf-8")

    print(f"\n{results['agent_runs']} agent runs in {time.perf_counter() - start_time:.0f}s -> {RESULTS_PATH}")
    print("Mean contribution to correct decisions:", {tool_name: round(value, 3) for tool_name, value in results["attribution"].items()})
    for configuration_summary in results["configurations"]:
        print(f"  {'+'.join(configuration_summary['tools']) or '(core only)':55} escalation {configuration_summary['escalation_rate']:.0%}  "
              f"correct {configuration_summary['correct_rate']:.0%}  tool cost ${configuration_summary['tool_cost_per_order_usd']:.3f}")


if __name__ == "__main__":
    main()
