from contextlib import contextmanager
import inspect
import json
import logging
from uuid import uuid4

from litellm import BadRequestError, completion_cost, get_llm_provider, get_supported_openai_params, responses
from opentelemetry.trace import NoOpTracer, Status, StatusCode
from typing import Any, Callable, Dict, List

from . import tracing
from .mcp_tools import MCPTools
from .results import AgentResult, Message, Reasoning, ToolCall, ToolRequest, ToolResult
from .tools import TOOL_REGISTRY, FileTools, bind_file_tools

logger = logging.getLogger("autom8.agent")

DEFAULT_GRAPH_ID = "default"
DEFAULT_MAX_TURNS = 100

# Type def.
ToolDecorator = Callable[[Callable[..., Any]], Callable[..., Any]]


class Agent:
    def __init__(
        self,
        model: str | None = None,
        system_prompt: str = "",
        tool_registry: Dict[str, Any] = TOOL_REGISTRY,
        max_completion_tokens: int = 2000,
        tool_choice: str = "auto",
        parallel_tool_calls: bool | None = None,
        builtin_tool_decorator: ToolDecorator | None = None,
        reasoning_effort: str | None = None,
        hosted_tools: List[Dict[str, Any]] | None = None,
        mcp_servers: Dict[str, Any] | None = None,
        mcp_tools: Dict[str, Any] | None = None,
        record: bool = False,
        graph_id: str = DEFAULT_GRAPH_ID,
        graph_label: str | None = None,
        agent_id: str | None = None,
        execution_id: str | int | None = None,
        max_turns: int = DEFAULT_MAX_TURNS,
    ):
        if execution_id is not None and (isinstance(execution_id, bool) or not isinstance(execution_id, (str, int))):
            raise TypeError("execution_id must be a string, integer, or None")
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1:
            raise ValueError("max_turns must be a positive integer")
        self.execution_id = str(execution_id) if execution_id is not None else None
        self.default_model = model
        self.tool_registry = bind_file_tools(tool_registry)
        self._tool_signatures = {tool_name: inspect.signature(tool) for tool_name, tool in tool_registry.items()}
        if builtin_tool_decorator is not None:
            for tool_name, tool in tool_registry.items():
                if TOOL_REGISTRY.get(tool_name) is tool or isinstance(getattr(tool, "__self__", None), FileTools):
                    self.tool_registry[tool_name] = builtin_tool_decorator(self.tool_registry[tool_name])
        self.max_completion_tokens = max_completion_tokens
        self.tool_choice = tool_choice
        self.reasoning_effort = reasoning_effort
        self._models_warned_about_reasoning_effort: set[str] = set()
        self.max_turns = max_turns
        self.parallel_tool_calls = parallel_tool_calls
        self.hosted_tools = [dict(hosted_tool) for hosted_tool in hosted_tools or []]
        self.tools = self._build_tools()
        self._mcp_tools = MCPTools(mcp_servers or {}, mcp_tools or {}, self.tool_registry)
        self.SYSTEM_PROMPT = system_prompt
        self.sessions: Dict[int, List[Dict[str, Any]]] = {}
        self.session_instructions: Dict[int, str] = {}
        self.session_costs: Dict[int, float | None] = {}
        self.graph_id = graph_id
        self.graph_label = graph_label or graph_id
        self.agent_id = str(agent_id) if agent_id is not None else uuid4().hex
        self._tracer = tracing.tracer() if record else NoOpTracer()
        self._conversation_ids: dict[int, str] = {}


    @classmethod
    def from_config(cls, config: Dict[str, Any], builtin_tool_decorator: ToolDecorator | None = None, *, record: bool = False,
                    execution_id: str | int | None = None) -> "Agent":
        agent = cls(model=config["model"],
                    system_prompt=config["system_prompt"],
                    tool_registry=config["tool_registry"],
                    max_completion_tokens=config["max_completion_tokens"],
                    tool_choice=config["tool_choice"],
                    reasoning_effort=config.get("reasoning_effort"),
                    max_turns=config.get("max_turns", DEFAULT_MAX_TURNS),
                    parallel_tool_calls=config.get("parallel_tool_calls"),
                    hosted_tools=config.get("hosted_tools"),
                    mcp_servers=config.get("mcp_servers"),
                    mcp_tools=config.get("mcp_tools"),
                    builtin_tool_decorator=builtin_tool_decorator,
                    record=record,
                    graph_id=config.get("graph_id", DEFAULT_GRAPH_ID),
                    graph_label=config.get("graph_label"),
                    agent_id=config.get("id"),
                    execution_id=execution_id)
        return agent


    @contextmanager
    def connect(self):
        """Initialize selected MCP servers and reuse their connections until the context exits."""
        with self._mcp_tools.connect():
            yield self


    @property
    def mcp_status(self) -> dict[str, str]:
        """Return connection status for selected servers only."""
        return self._mcp_tools.status


    def _reset_prompt(self, system_prompt: str) -> List[Dict[str, Any]]:
        return [{
            "role": "system",
            "content": system_prompt
        }]


    def _build_tools(self) -> List[Dict[str, Any]]:
        tools = []
        for tool_name, tool in self.tool_registry.items():
            signature = self._tool_signatures[tool_name]
            properties = {name: {"type": "string"} for name in signature.parameters}
            tools.append({
                "type": "function",
                "name": tool_name,
                "description": (tool.__doc__ or "").strip(),
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": list(signature.parameters.keys()),
                    "additionalProperties": False
                },
                "strict": False,
            })
        tools.extend(self.hosted_tools)
        return tools


    def _execute_llm_call(self, prompt: List[Dict[str, Any]], model: str, response_format: Dict[str, Any] | None):
        request_options = {
            "model": model,
            "input": prompt,
            "max_output_tokens": self.max_completion_tokens,
            "num_retries": 5,
            "retry_strategy": "exponential_backoff_retry",
        }
        available_tools = self.tools + self._mcp_tools.definitions
        if available_tools:
            request_options["tools"] = available_tools
            request_options["tool_choice"] = self.tool_choice
            if self.parallel_tool_calls is not None:
                request_options["parallel_tool_calls"] = self.parallel_tool_calls
        if response_format is not None:
            request_options["text_format"] = response_format
        if self.reasoning_effort is not None and self._supports_reasoning_effort(model):
            request_options["reasoning"] = {"effort": self.reasoning_effort}

        return responses(**request_options)  # type: ignore


    def _supports_reasoning_effort(self, model: str) -> bool:
        try:
            # LiteLLM's per-model support rules expect the model name without its provider prefix.
            model_name, provider, _, _ = get_llm_provider(model=model)
        except BadRequestError:
            return True  # Unknown provider: let the model call itself report the error.
        supported_params = get_supported_openai_params(model=model_name, custom_llm_provider=provider)
        if supported_params is None or "reasoning_effort" in supported_params:
            return True
        if model not in self._models_warned_about_reasoning_effort:
            self._models_warned_about_reasoning_effort.add(model)
            logger.warning("Model '%s' does not support reasoning_effort; ignoring the configured value '%s'.", model, self.reasoning_effort)
        return False


    def _format_prompt(self, prompt: List[Dict[str, Any]], role: str, input: Any):
        message = {"role": role}
        if isinstance(input, str):
            message["content"] = input.strip()
        else:
            message["content"] = "" if input is None else input
        prompt.append(message)


    def _build_user_content(self, message: str | None, image_url: str | None) -> Any:
        if image_url is None:
            if message is None:
                raise ValueError("message is required when image_url is not provided")
            return message
        content: List[Dict[str, Any]] = [{"type": "input_image", "image_url": image_url}]
        if message is not None:
            content.insert(0, {"type": "input_text", "text": message})
        return content


    def _serialize_response_item(self, response_item: Any) -> Dict[str, Any]:
        if isinstance(response_item, dict):
            return dict(response_item)
        return response_item.model_dump(exclude_none=True)


    def _progress_item(self, response_item: Dict[str, Any]) -> Message | Reasoning | None:
        if response_item.get("type") == "message":
            text = "".join(part.get("text", "") for part in response_item.get("content") or [] if part.get("type") == "output_text")
            return Message(text=text) if text else None
        if response_item.get("type") == "reasoning":
            text = "\n".join(summary.get("text", "") for summary in response_item.get("summary") or [])
            return Reasoning(text=text) if text else None
        return None


    def _recording_tools(self) -> dict[str, dict[str, str]]:
        python_tools = {name: {"key": f"python:{name}", "name": name, "kind": "python"} for name in self.tool_registry}
        return python_tools | self._mcp_tools.metadata


    def invoke(self,
               message: str | None = None,
               *,
               chat_id: int = 0,
               instructions: str | None = None,
               model: str | None = None,
               image_url: str | None = None,
               response_format: Dict[str, Any] | None = None,
               on_item: Callable[[Message | Reasoning | ToolRequest | ToolCall], Any] | None = None) -> AgentResult:
        if model is None and self.default_model is None:
            raise ValueError("No model specified")
        active_instructions = self.SYSTEM_PROMPT if instructions is None else instructions
        if self.session_instructions.get(chat_id) != active_instructions or chat_id not in self.sessions:
            self.sessions[chat_id] = self._reset_prompt(active_instructions)
            self.session_instructions[chat_id] = active_instructions
            self.session_costs[chat_id] = 0.0
            self._conversation_ids[chat_id] = uuid4().hex
        conversation_id = self._conversation_ids.setdefault(chat_id, uuid4().hex)
        # Every span carries the run's identity, so a run in progress can be shown from its finished steps.
        run_attributes = {"gen_ai.agent.id": self.agent_id, "gen_ai.conversation.id": conversation_id, "gen_ai.request.model": model or self.default_model,
                          "autom8.graph.id": self.graph_id, "autom8.graph.label": self.graph_label, "autom8.chat_id": chat_id,
                          "autom8.execution_id": self.execution_id}
        run_cost: dict[str, float | None] = {"cost_usd": 0.0}
        with tracing.span(self._tracer, f"invoke_agent {self.agent_id}", {"gen_ai.operation.name": "invoke_agent", **run_attributes}) as run_span:
            if run_span.is_recording():
                run_span.set_attribute("gen_ai.system_instructions", json.dumps([{"type": "text", "content": active_instructions}]))
            try:
                with self._mcp_tools.connect():
                    return self._invoke(message, chat_id=chat_id, model=model, image_url=image_url,
                                        response_format=response_format, on_item=on_item, run_attributes=run_attributes, run_cost=run_cost)
            finally:
                if run_cost["cost_usd"] is not None:
                    run_span.set_attribute("autom8.cost_usd", run_cost["cost_usd"])


    def _invoke(self,
               message: str | None = None,
               *,
               chat_id: int = 0,
               model: str | None = None,
               image_url: str | None = None,
               response_format: Dict[str, Any] | None = None,
               on_item=None,
               run_attributes: dict[str, Any] | None = None,
               run_cost: dict[str, float | None] | None = None) -> AgentResult:
        if model is None:
            model = self.default_model
        prompt = self.sessions[chat_id]
        user_content = self._build_user_content(message, image_url)
        new_items_start = len(prompt)
        self._format_prompt(prompt, "user", user_content)
        tool_calls: List[ToolCall] = []
        response_items: List[Dict[str, Any]] = []
        cost_usd: float | None = 0.0
        for _ in range(self.max_turns):
            recorded_tools = self._recording_tools()
            with tracing.span(self._tracer, f"chat {model}", {**(run_attributes or {}), "gen_ai.operation.name": "chat", "gen_ai.request.model": model}) as request_span:
                if request_span.is_recording():
                    request_span.set_attributes({"autom8.tools": json.dumps(list(recorded_tools.values())),
                                                 "gen_ai.tool.definitions": json.dumps(self.tools + self._mcp_tools.definitions),
                                                 "gen_ai.input.messages": tracing.messages(prompt[new_items_start:])})
                response = self._execute_llm_call(prompt, model, response_format)
                response_cost = (getattr(response, "_hidden_params", None) or {}).get("response_cost")
                if response_cost is None and getattr(response, "usage", None) is not None:
                    try:
                        response_cost = completion_cost(completion_response=response, model=model)
                    except Exception:
                        response_cost = None
                cost_usd = cost_usd + response_cost if cost_usd is not None and response_cost is not None else None
                conversation_cost = self.session_costs[chat_id]
                self.session_costs[chat_id] = conversation_cost + response_cost if conversation_cost is not None and response_cost is not None else None
                if run_cost is not None:
                    run_cost["cost_usd"] = cost_usd
                current_response_items = [self._serialize_response_item(response_item) for response_item in response.output] # type: ignore
                if request_span.is_recording():
                    usage = getattr(response, "usage", None)
                    request_span.set_attributes({key: value for key, value in {
                        "gen_ai.output.messages": tracing.messages(current_response_items),
                        "gen_ai.response.id": getattr(response, "id", None),
                        "gen_ai.response.model": getattr(response, "model", None),
                        "gen_ai.usage.input_tokens": getattr(usage, "input_tokens", None),
                        "gen_ai.usage.output_tokens": getattr(usage, "output_tokens", None),
                        "autom8.cost_usd": response_cost,
                    }.items() if value is not None})
            response_items.extend(current_response_items)
            prompt.extend(current_response_items)
            new_items_start = len(prompt)
            if on_item is not None:
                for progress_item in filter(None, map(self._progress_item, current_response_items)):
                    on_item(progress_item)
            requested_tool_calls = [response_item for response_item in current_response_items if response_item.get("type") == "function_call"]
            if not requested_tool_calls:
                return AgentResult(response=response.output_text, tool_calls=tool_calls, response_items=response_items, # type: ignore
                                   cost_usd=cost_usd, conversation_cost_usd=self.session_costs[chat_id]) # type: ignore
            for call in requested_tool_calls:
                name = call["name"]
                args = json.loads(call.get("arguments") or "{}")
                if on_item is not None:
                    on_item(ToolRequest(name=name, arguments=args))
                recorded_tool = recorded_tools.get(name, {"key": f"unknown:{name}", "name": name, "kind": "unknown"})
                tool_attributes = {**(run_attributes or {}), "gen_ai.operation.name": "execute_tool", "gen_ai.tool.type": "function",
                                   "gen_ai.tool.name": recorded_tool["name"], "gen_ai.tool.call.id": call["call_id"], "autom8.tool.key": recorded_tool["key"],
                                   "autom8.tool.kind": recorded_tool["kind"], "autom8.tool.server": recorded_tool.get("server")}
                with tracing.span(self._tracer, f"execute_tool {recorded_tool['name']}", tool_attributes) as tool_span:
                    if tool_span.is_recording():
                        tool_span.set_attribute("gen_ai.tool.call.arguments", json.dumps(args))
                    if self._mcp_tools.handles(name):
                        tool_result = self._mcp_tools.call(name, args)
                    elif name not in self.tool_registry:
                        result = {"error": f"Unknown tool '{name}'. It is not available; use one of the offered tools."}
                        tool_result = ToolResult(type="data", values=[result], model_output=result, is_error=True)
                    else:
                        tool = self.tool_registry[name] # type: ignore
                        signature = self._tool_signatures[name] # type: ignore
                        kwargs = {
                            param: args.get(param)
                            for param in signature.parameters
                            if param in args
                        }
                        tool_result = tool(**kwargs)
                    if not isinstance(tool_result, ToolResult):
                        raise TypeError(f"Tool '{name}' must return ToolResult, got {type(tool_result).__name__}")
                    if tool_span.is_recording():
                        tool_span.set_attribute("gen_ai.tool.call.result", tracing.to_json(vars(tool_result)))
                    if tool_result.is_error:
                        tool_span.set_status(Status(StatusCode.ERROR))
                tool_call = ToolCall(name=name, arguments=args, result=tool_result) # type: ignore
                tool_calls.append(tool_call)
                prompt.append({
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": [{"type": "input_image", "image_url": tool_result.model_output}] if str(tool_result.model_output).startswith("data:image/") else tool_result.to_model_json()
                })
                if on_item is not None:
                    on_item(tool_call)
        raise RuntimeError(f"Agent exceeded max_turns ({self.max_turns}) without producing a final answer")


    def reset(self, chat_id: int) -> None:
        self.sessions.pop(chat_id, None)
        self.session_instructions.pop(chat_id, None)
        self.session_costs.pop(chat_id, None)
        self._conversation_ids.pop(chat_id, None)
