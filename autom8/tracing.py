"""OpenTelemetry tracing for recorded agents. Spans are sent over OTLP to AUTOM8_OTLP_ENDPOINT, by default the local autom8 UI."""

from contextlib import contextmanager
from functools import cache
import json
import logging
import os

import httpx
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode

DEFAULT_API_PORT = 8000
TRACES_PATH = "/v1/traces"
DEFAULT_OTLP_ENDPOINT = f"http://127.0.0.1:{DEFAULT_API_PORT}{TRACES_PATH}"
OTLP_CONTENT_TYPE = "application/x-protobuf"
EXPORT_DELAY_MILLISECONDS = 200
EXPORT_TIMEOUT_SECONDS = 2

logger = logging.getLogger("autom8.tracing")


class OTLPExporter(SpanExporter):
    """Posts each batch once. Spans are dropped while the endpoint is unreachable, which is reported once."""

    def __init__(self, endpoint: str):
        self.endpoint = endpoint
        self.client = httpx.Client(timeout=EXPORT_TIMEOUT_SECONDS)
        self.warned = False

    def export(self, spans):
        try:
            self.client.post(self.endpoint, content=encode_spans(spans).SerializeToString(),
                             headers={"Content-Type": OTLP_CONTENT_TYPE}).raise_for_status()
        except httpx.HTTPError:
            if not self.warned:
                self.warned = True
                logger.warning("Autom8 cannot send traces to %s; start `autom8 ui` or set AUTOM8_OTLP_ENDPOINT. Traces are dropped meanwhile.",
                               self.endpoint)
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    def shutdown(self):
        self.client.close()


@cache
def tracer():
    """One provider per process, separate from the global one so an application's own OpenTelemetry setup is left alone."""
    provider = TracerProvider(resource=Resource.create({"service.name": "autom8"}))
    exporter = OTLPExporter(os.environ.get("AUTOM8_OTLP_ENDPOINT", DEFAULT_OTLP_ENDPOINT))
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=EXPORT_DELAY_MILLISECONDS))
    return provider.get_tracer("autom8")


@contextmanager
def span(span_tracer, name: str, attributes: dict):
    """Start a span that records the error type and fails on any exception, including interrupts that OpenTelemetry ignores."""
    with span_tracer.start_as_current_span(name, attributes={key: value for key, value in attributes.items() if value is not None}) as current_span:
        try:
            yield current_span
        except BaseException as error:
            current_span.set_attribute("error.type", type(error).__name__)
            current_span.set_status(Status(StatusCode.ERROR))
            raise


def _message(item: dict) -> dict:
    item_type = item.get("type", "message")
    if item_type == "message":
        content = item.get("content")
        parts = [{"type": "text", "content": content}] if isinstance(content, str) else [
            {"type": "text", "content": part["text"]} if "text" in part else part for part in content or []]
        return {"role": item.get("role"), "parts": parts}
    if item_type == "function_call":
        return {"role": "assistant", "parts": [{"type": "tool_call", "id": item.get("call_id"), "name": item.get("name"), "arguments": item.get("arguments")}]}
    if item_type == "function_call_output":
        return {"role": "tool", "parts": [{"type": "tool_call_response", "id": item.get("call_id"), "response": item.get("output")}]}
    if item_type == "reasoning":
        return {"role": "assistant", "parts": [{"type": "reasoning", "content": "\n".join(summary.get("text", "") for summary in item.get("summary") or [])}]}
    return {"role": "assistant", "parts": [item]}  # Hosted tool calls and other provider items are kept as they are.


def to_json(value) -> str:
    """Serialize any value for a span. Recording must never fail a run, so values JSON cannot represent are stored as their repr."""
    try:
        return json.dumps(value, default=repr)
    except (TypeError, ValueError):
        return json.dumps(repr(value))


def messages(items: list[dict]) -> str:
    """Convert Responses API items to OpenTelemetry GenAI messages."""
    return json.dumps([_message(item) for item in items])
