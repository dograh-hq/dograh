"""STT milliseconds and TTS characters reach Langfuse as usage, never as cost.

Prices are applied in Langfuse; Dograh only reports the quantities, as whole
numbers (Langfuse ignores decimal usage).
"""

import json

from opentelemetry.exporter.otlp.proto.http.trace_exporter import encode_spans
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)

from api.services.pipecat import tracing_config
from api.services.pipecat.tracing_config import with_usage_details

KEY = "langfuse.observation.usage_details"


class _Collect(SpanExporter):
    def __init__(self):
        self.spans = []

    def export(self, spans):
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS


def _span(name, **attributes):
    collector = _Collect()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(collector))
    span = provider.get_tracer("test").start_span(name)
    for k, v in attributes.items():
        span.set_attribute(k.replace("__", "."), v)
    span.end()
    return collector.spans[0]


def test_stt_audio_seconds_become_whole_milliseconds():
    span = with_usage_details(_span("stt", metrics__audio_seconds=12.5))
    assert json.loads(span.attributes[KEY]) == {"audio_ms": 12500}


def test_stt_floating_point_noise_is_rounded_away():
    span = with_usage_details(_span("stt", metrics__audio_seconds=8.459999999999908))
    assert json.loads(span.attributes[KEY]) == {"audio_ms": 8460}


def test_tts_characters_become_usage():
    span = with_usage_details(_span("tts", metrics__character_count=95))
    assert json.loads(span.attributes[KEY]) == {"character_count": 95}


def test_original_attributes_are_kept_and_no_cost_is_sent():
    span = with_usage_details(
        _span("tts", metrics__character_count=95, gen_ai__request__model="bulbul")
    )
    assert span.attributes["gen_ai.request.model"] == "bulbul"
    assert span.attributes["metrics.character_count"] == 95
    assert "langfuse.observation.cost_details" not in span.attributes


def test_llm_and_plain_spans_are_untouched():
    llm = _span("llm", gen_ai__usage__input_tokens=10)
    assert with_usage_details(llm) is llm
    assert KEY not in with_usage_details(_span("conversation")).attributes


def test_existing_usage_details_win():
    existing = _span(
        "tts", metrics__character_count=95, **{KEY.replace(".", "__"): "{}"}
    )
    assert with_usage_details(existing) is existing


def test_bad_values_are_ignored():
    span = _span("tts", metrics__character_count=True)
    assert with_usage_details(span) is span


def test_encoder_exports_the_usage_attribute():
    """The OTLP encoder must see the added attribute and keep span identity."""
    original = _span("stt", metrics__audio_seconds=3.0)
    payload = encode_spans([with_usage_details(original)]).SerializeToString()
    assert KEY.encode() in payload
    assert b'{"audio_ms": 3000}' in payload
    assert original.context.trace_id.to_bytes(16, "big") in payload


def test_routing_exporter_applies_it_before_export():
    seen = _Collect()
    routing = tracing_config._OrgRoutingExporter(default_exporter=seen)
    routing.export([_span("tts", metrics__character_count=7)])
    assert json.loads(seen.spans[0].attributes[KEY]) == {"character_count": 7}
