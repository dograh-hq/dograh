import pytest

from api.services.gen_ai import parse_llm_response


@pytest.mark.parametrize(
    ("reply", "payload"),
    [
        ('  {"value": 1}\n', {"value": 1}),
        ('Resolved {{name}}: {"name": "Priya"}', {"name": "Priya"}),
        ('```json\n[{"id": 1}]\n```', [{"id": 1}]),
    ],
)
def test_expected_format_controls_recovery(reply, payload):
    assert parse_llm_response(reply) == reply
    assert parse_llm_response(reply, expected="text") == reply
    assert parse_llm_response(reply, expected="json") == payload


def test_missing_reply_respects_expected_format():
    assert parse_llm_response(None) == ""
    assert parse_llm_response(None, expected="json") == {}
    with pytest.raises(ValueError, match="Empty JSON response"):
        parse_llm_response(None, expected="json", raise_on_error=True)


def test_truncated_reply_keeps_raw_content_unless_strict():
    reply = 'Result: {"customer": {"name": "Priya"}'
    assert parse_llm_response(reply, expected="json") == {"raw": reply}
    with pytest.raises(ValueError, match="No JSON object or array"):
        parse_llm_response(reply, expected="json", raise_on_error=True)
