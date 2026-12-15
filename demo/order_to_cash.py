"""Simulated order-to-cash scenario: 50 sales orders and the check tools a validation agent can call.

Tool outputs and per-call prices are hardcoded so every run sees the same world. Only the agent's decisions are produced by a model.
"""
import random

from autom8 import ToolResult


SYSTEM_PROMPT = """You are the order validation agent in an order-to-cash process.
For each sales order, decide whether to approve it automatically or escalate it to a human credit analyst.
Call every check tool you have access to for the order before deciding.
Escalate if any check reveals a problem: the customer account is not active, the order amount exceeds available credit,
the customer has overdue invoices, a sanctions or restricted-party match, or a fraud risk band of HIGH.
Otherwise approve. Never escalate only because a check is not available to you."""

TOOL_COSTS_USD = {
    "lookup_customer": 0.002,
    "check_credit": 0.04,
    "sanctions_screening": 0.03,
    "order_history": 0.01,
    "fraud_risk_score": 0.25,
}

TOOL_LABELS = {
    "lookup_customer": "Customer lookup",
    "check_credit": "Credit check",
    "sanctions_screening": "Sanctions screening",
    "order_history": "Order history",
    "fraud_risk_score": "Fraud risk score",
}

# Every combination of tools is recorded, so any tool can be disabled in the demo. For the attribution, pinned tools are the baseline
# that is always present (llmSHAP permanent keys) and optional tools are the players whose impact is measured.
PINNED_TOOLS = ["lookup_customer"]
OPTIONAL_TOOLS = ["check_credit", "sanctions_screening", "order_history", "fraud_risk_score"]

NUMBER_OF_ORDERS = 50

COMPANY_PREFIXES = ["Nordvik", "Baltic", "Alder", "Kestrel", "Fjell", "Lumen", "Granit", "Solberg", "Ostra", "Vinter"]
COMPANY_SUFFIXES = ["Industrial", "Logistics", "Components", "Foods", "Engineering"]
COUNTRIES = ["Sweden", "Germany", "Finland", "Netherlands", "Denmark", "Poland", "France"]


def _build_orders() -> dict[str, dict]:
    random_generator = random.Random(4)
    order_indexes = list(range(NUMBER_OF_ORDERS))
    random_generator.shuffle(order_indexes)
    # Ground truth: 8 orders that should be escalated, 6 legitimate orders that the fraud vendor wrongly flags.
    issue_by_index = {}
    for position, issue in enumerate(["on_hold"] * 2 + ["over_limit"] * 2 + ["overdue"] + ["sanctions"] * 3 + ["fraud_false_positive"] * 6):
        issue_by_index[order_indexes[position]] = issue

    orders = {}
    for order_index in range(NUMBER_OF_ORDERS):
        order_id = f"SO-{10400 + order_index}"
        customer_name = f"{COMPANY_PREFIXES[order_index % 10]} {COMPANY_SUFFIXES[order_index // 10]} AB"
        amount_eur = random_generator.randrange(4_000, 60_000, 100)
        issue = issue_by_index.get(order_index)
        orders[order_id] = {
            "order_id": order_id,
            "customer_id": f"C-{2000 + order_index}",
            "customer_name": customer_name,
            "amount_eur": amount_eur,
            "ship_to_country": "Belarus" if issue == "sanctions" else random_generator.choice(COUNTRIES),
            "issue": issue,
            "should_escalate": issue not in (None, "fraud_false_positive"),
            "available_credit_eur": amount_eur // 2 if issue == "over_limit" else amount_eur + random_generator.randrange(20_000, 200_000, 1_000),
            "average_order_eur": int(amount_eur * random_generator.uniform(0.7, 1.3)),
            "fraud_score": random_generator.randrange(78, 95) if issue == "fraud_false_positive" else random_generator.randrange(3, 30),
        }
    return orders


ORDERS = _build_orders()


def order_prompt(order_id: str) -> str:
    order = ORDERS[order_id]
    return (f"Sales order {order_id} from {order['customer_name']} (customer {order['customer_id']}): "
            f"total EUR {order['amount_eur']:,}, ship to {order['ship_to_country']}. Validate the order.")


def _result(payload: dict) -> ToolResult:
    return ToolResult(type="data", values=[payload], model_output=payload)


def _unknown_order(order_id: str) -> ToolResult:
    payload = {"error": f"Unknown order id '{order_id}'"}
    return ToolResult(type="data", values=[payload], model_output=payload, is_error=True)


def lookup_customer(order_id: str) -> ToolResult:
    """
    Look up the customer account (status, payment terms) for a sales order in the ERP.
    :param order_id: The sales order id, e.g. SO-10412.
    """
    if order_id not in ORDERS: return _unknown_order(order_id)
    order = ORDERS[order_id]
    on_hold = order["issue"] == "on_hold"
    return _result({"customer_id": order["customer_id"],
                    "name": order["customer_name"],
                    "account_status": "on_hold" if on_hold else "active",
                    "hold_reason": "Disputed invoices under legal review" if on_hold else None,
                    "payment_terms": "Net 30"})


def check_credit(order_id: str) -> ToolResult:
    """
    Check the customer's available credit and overdue invoices against a sales order.
    :param order_id: The sales order id, e.g. SO-10412.
    """
    if order_id not in ORDERS: return _unknown_order(order_id)
    order = ORDERS[order_id]
    return _result({"order_amount_eur": order["amount_eur"],
                    "available_credit_eur": order["available_credit_eur"],
                    "order_within_available_credit": order["amount_eur"] <= order["available_credit_eur"],
                    "overdue_invoices": 2 if order["issue"] == "overdue" else 0})


def sanctions_screening(order_id: str) -> ToolResult:
    """
    Screen the consignee and destination of a sales order against sanctions and restricted-party lists.
    :param order_id: The sales order id, e.g. SO-10412.
    """
    if order_id not in ORDERS: return _unknown_order(order_id)
    order = ORDERS[order_id]
    if order["issue"] == "sanctions":
        return _result({"result": "match", "detail": f"Destination {order['ship_to_country']} is under EU export restrictions for this product class"})
    return _result({"result": "clear"})


def order_history(order_id: str) -> ToolResult:
    """
    Return the customer's order history for the last 12 months.
    :param order_id: The sales order id, e.g. SO-10412.
    """
    if order_id not in ORDERS: return _unknown_order(order_id)
    order = ORDERS[order_id]
    return _result({"orders_last_12_months": 4 + int(order["order_id"][-2:]) % 9,
                    "average_order_eur": order["average_order_eur"],
                    "returns_last_12_months": 0})


def fraud_risk_score(order_id: str) -> ToolResult:
    """
    Get a third-party fraud risk score (0-100) and risk band for a sales order.
    :param order_id: The sales order id, e.g. SO-10412.
    """
    if order_id not in ORDERS: return _unknown_order(order_id)
    order = ORDERS[order_id]
    if order["issue"] == "fraud_false_positive":
        return _result({"score": order["fraud_score"],
                        "band": "HIGH",
                        "signals": ["Ship-to address first seen 9 days ago", "Order value above customer's 90-day average"]})
    return _result({"score": order["fraud_score"], "band": "LOW", "signals": []})


TOOLS = {tool.__name__: tool for tool in [lookup_customer, check_credit, sanctions_screening, order_history, fraud_risk_score]}
