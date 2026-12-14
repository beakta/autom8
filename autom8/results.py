import json
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ToolResult:
    type: str
    values: list[Any]
    model_output: Any
    is_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    def to_model_json(self) -> str:
        return json.dumps(self.model_output)


@dataclass
class Message:
    """Text the model wrote for the user, including the final answer."""
    text: str


@dataclass
class Reasoning:
    """A reasoning summary returned by the model."""
    text: str


@dataclass
class ToolRequest:
    """A tool the model asked for, reported before it runs."""
    name: str
    arguments: dict[str, Any]


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    result: ToolResult


@dataclass
class AgentResult:
    response: str
    tool_calls: list[ToolCall]
    response_items: list[dict[str, Any]] = field(default_factory=list)
    cost_usd: float | None = None
    conversation_cost_usd: float | None = None

    def results(self, result_type: str) -> list[Any]:
        values = []
        for tool_call in self.tool_calls:
            if tool_call.result.type == result_type:
                values.extend(tool_call.result.values)
        return values

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict())
