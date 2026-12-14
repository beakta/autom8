import httpx
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
import pytest

from autom8 import tracing
from autom8.server import store


@pytest.fixture
def trace_endpoint(monkeypatch):
    """Send the spans of recorded agents synchronously through the OTLP exporter to a handler of its HTTP requests."""
    def route(handler):
        exporter = tracing.OTLPExporter(tracing.DEFAULT_OTLP_ENDPOINT)
        exporter.client = httpx.Client(transport=httpx.MockTransport(handler))
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        monkeypatch.setattr(tracing, "tracer", lambda: provider.get_tracer("autom8"))
    return route


@pytest.fixture
def database(tmp_path, trace_endpoint):
    path = tmp_path / "activity" / "autom8.db"

    def receive(request):
        store.write_spans(path, request.content)
        return httpx.Response(200)

    trace_endpoint(receive)
    return path
