from api.services.workflow.initial_context import merge_external_initial_context


def test_external_context_cannot_replace_reserved_run_metadata():
    initial_context = {
        "workflow_run_id": 123,
        "call_id": "run-call-id",
        "provider": "twilio",
        "runtime_configuration": {"llm_model": "gpt-4.1"},
        "mps_correlation_id": "run-correlation-id",
        "customer_name": "Before",
    }

    merged = merge_external_initial_context(
        initial_context,
        {
            "workflow_run_id": 999,
            "call_id": "external-call-id",
            "provider": "external-provider",
            "runtime_configuration": {"llm_model": "external-model"},
            "mps_correlation_id": "external-correlation-id",
            "mps_capabilities": {"version": 1, "stt": {}},
            "customer_name": "After",
        },
    )

    assert merged == {
        "workflow_run_id": 123,
        "call_id": "run-call-id",
        "provider": "twilio",
        "runtime_configuration": {"llm_model": "gpt-4.1"},
        "mps_correlation_id": "run-correlation-id",
        "customer_name": "After",
    }


def test_external_context_cannot_introduce_reserved_run_metadata():
    assert merge_external_initial_context(
        {},
        {
            "workflow_run_id": 999,
            "call_id": "external-call-id",
            "provider": "external-provider",
            "runtime_configuration": {"llm_model": "external-model"},
            "mps_correlation_id": "external-correlation-id",
            "mps_capabilities": {"version": 1, "stt": {}},
            "customer_name": "Ada",
        },
    ) == {"customer_name": "Ada"}
