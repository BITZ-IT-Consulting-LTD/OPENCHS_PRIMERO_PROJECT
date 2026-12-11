"""Structured JSON logs (System Design Document, 14.1)."""

import json
import logging
import sys

from primero.audit.redaction import RedactingFilter
from primero.observability.logging import JsonFormatter, RequestContextMiddleware, build_logging, request_id_var


def emit(message, *args, exc_info=None, **extra):
    record = logging.LogRecord("primero.test", logging.INFO, __file__, 1, message, args or None, exc_info)
    for key, value in extra.items():
        setattr(record, key, value)
    RedactingFilter().filter(record)  # the handler's filter runs before the formatter
    return json.loads(JsonFormatter().format(record))


def test_basic_fields_and_absent_ids_are_omitted():
    entry = emit("delivered")
    assert {"ts", "level", "logger", "msg"} <= set(entry)
    assert entry["level"] == "INFO" and entry["logger"] == "primero.test"
    for name in ("operation_id", "referral_ref", "request_id", "exc"):
        assert name not in entry


def test_ids_appear_only_when_present():
    entry = emit("step done", operation_id="0b1d", referral_ref="LSR-01TEST", step="refer", http_status=200)
    assert entry["operation_id"] == "0b1d"
    assert entry["referral_ref"] == "LSR-01TEST"
    assert entry["step"] == "refer" and entry["http_status"] == 200


def test_request_id_comes_from_the_request_context():
    token = request_id_var.set("req-12345678")
    try:
        assert emit("x")["request_id"] == "req-12345678"
    finally:
        request_id_var.reset(token)


def test_payload_like_dict_in_the_message_is_redacted():
    payload = {"name": "Synthetic Child", "narrative": "synthetic story", "phone": "000"}
    out = json.dumps(emit("sending %s", payload))
    assert "Synthetic Child" not in out and "synthetic story" not in out


def test_payload_like_dict_in_an_extra_field_is_dropped():
    entry = emit("x", operation_id={"name": "Synthetic Child"}, step=["narrative"])
    assert "operation_id" not in entry and "step" not in entry


def test_secrets_in_messages_and_extras_are_masked():
    entry = emit("login failed password=hunter2 Bearer abc.def", error_class="token=zzz")
    text = json.dumps(entry)
    assert "hunter2" not in text and "abc.def" not in text and "zzz" not in text


def test_exception_is_class_and_frames_only():
    leaked = "Synthetic " + "Child narrative"  # frames show source lines, never the runtime message
    try:
        raise ValueError(leaked)
    except ValueError:
        entry = emit("failed", exc_info=sys.exc_info())
    assert "ValueError" in entry["exc"]
    assert "Synthetic Child" not in json.dumps(entry)


def test_output_is_one_line():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "a\nb", None, None)
    assert "\n" not in JsonFormatter().format(record)


def test_build_logging_selects_the_formatter():
    assert build_logging("INFO", "json")["formatters"]["main"]["()"].endswith("JsonFormatter")
    assert build_logging("INFO", "text")["formatters"]["main"]["()"].endswith("RedactingFormatter")


def test_middleware_sets_and_resets_the_request_id(rf):
    seen = []

    def view(request):
        seen.append(request_id_var.get())
        return object()

    request = rf.get("/")
    request.request_id = "abcdef123456"
    RequestContextMiddleware(view)(request)
    assert seen == ["abcdef123456"] and request_id_var.get() == ""
