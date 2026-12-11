from types import SimpleNamespace

from api.services.pipecat.run_pipeline import call_trace_attributes


def test_campaign_call_sets_langfuse_session_and_workflow():
    run = SimpleNamespace(id=254, workflow_id=7, campaign_id=42)
    assert call_trace_attributes(run) == {
        "langfuse.trace.metadata.workflow_run_id": "254",
        "langfuse.trace.metadata.workflow_id": "7",
        "langfuse.session.id": "campaign-42",
        "langfuse.trace.metadata.campaign_id": "42",
    }


def test_non_campaign_call_has_workflow_but_no_session():
    run = SimpleNamespace(id=254, workflow_id=7, campaign_id=None)
    assert call_trace_attributes(run) == {
        "langfuse.trace.metadata.workflow_run_id": "254",
        "langfuse.trace.metadata.workflow_id": "7",
    }
