from __future__ import annotations

from typing import Any

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_NOVEUM_ENDPOINT = "https://api.noveum.ai/api"

# The SDK's own retry policy honours Retry-After without a ceiling: a single
# throttled send once slept 6 hours per attempt inside a worker thread. Keep the
# same retryable statuses but bound the wait to a few seconds, so one send costs
# at most three request timeouts plus a short backoff.
_SEND_RETRY = Retry(
    total=2,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["POST"],
    raise_on_status=False,
    respect_retry_after_header=False,
)


def build_noveum_client(
    *,
    api_key: str,
    project: str,
    environment: str = "production",
    service_version: str | None = None,
) -> Any:
    """
    Construct a per-node ``NoveumClient`` for the completion phase.

    A ``Config`` object is passed explicitly instead of ``api_key=``/``project=``
    kwargs: the kwarg path mutates noveum-trace's process-global config, which
    would race between concurrently completing runs with different BYOK
    credentials in the same arq worker.
    """
    from noveum_trace.core.client import NoveumClient
    from noveum_trace.core.config import Config

    config = Config.create(
        api_key=api_key,
        project=project,
        environment=environment,
        endpoint=DEFAULT_NOVEUM_ENDPOINT,
        service_version=service_version,
    )
    client = NoveumClient(config=config)
    adapter = HTTPAdapter(max_retries=_SEND_RETRY)
    client.transport.session.mount("http://", adapter)
    client.transport.session.mount("https://", adapter)
    return client
