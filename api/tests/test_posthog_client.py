from api.services import posthog_client


class FakePostHog:
    def __init__(self):
        self.group_identify_calls = []

    def group_identify(self, *args, **kwargs):
        self.group_identify_calls.append((args, kwargs))


def test_group_identify_uses_stable_server_distinct_id(monkeypatch):
    fake_posthog = FakePostHog()
    monkeypatch.setattr(posthog_client, "get_posthog", lambda: fake_posthog)

    posthog_client.group_identify("organization", "42", {})

    _, kwargs = fake_posthog.group_identify_calls[0]
    assert kwargs["distinct_id"] == "server-group-identify"


def test_group_identify_preserves_real_distinct_id(monkeypatch):
    fake_posthog = FakePostHog()
    monkeypatch.setattr(posthog_client, "get_posthog", lambda: fake_posthog)

    posthog_client.group_identify(
        "organization",
        "42",
        {},
        distinct_id="stack-user-1",
    )

    _, kwargs = fake_posthog.group_identify_calls[0]
    assert kwargs["distinct_id"] == "stack-user-1"


def test_group_identify_reports_whether_it_was_queued(monkeypatch):
    fake_posthog = FakePostHog()
    monkeypatch.setattr(posthog_client, "get_posthog", lambda: fake_posthog)
    assert posthog_client.group_identify("account", "team-1", {}) is True

    def broken(*args, **kwargs):
        raise RuntimeError("queue full")

    fake_posthog.group_identify = broken
    assert posthog_client.group_identify("account", "team-1", {}) is False

    monkeypatch.setattr(posthog_client, "get_posthog", lambda: None)
    assert posthog_client.group_identify("account", "team-1", {}) is False


def test_get_posthog_returns_none_when_telemetry_is_disabled(monkeypatch):
    monkeypatch.setattr(posthog_client, "_posthog_client", None)
    monkeypatch.setattr(posthog_client, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(posthog_client, "ENABLE_TELEMETRY", False)
    assert posthog_client.get_posthog() is None


def test_get_posthog_builds_a_client_when_telemetry_is_enabled(monkeypatch):
    created = []

    class FakePosthog:
        def __init__(self, api_key, host=None):
            created.append((api_key, host))

    monkeypatch.setattr(posthog_client, "_posthog_client", None)
    monkeypatch.setattr(posthog_client, "POSTHOG_API_KEY", "phc_test")
    monkeypatch.setattr(posthog_client, "ENABLE_TELEMETRY", True)
    monkeypatch.setattr(posthog_client, "Posthog", FakePosthog)

    assert isinstance(posthog_client.get_posthog(), FakePosthog)
    assert created == [("phc_test", posthog_client.POSTHOG_HOST)]
