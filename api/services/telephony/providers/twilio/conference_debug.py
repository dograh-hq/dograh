"""Conference participant-event instrumentation.

Subscribes the ``<Conference>`` verb to Twilio's start/end/join/leave status
callbacks, so each leg's join/leave timing -- otherwise absent from our logs --
is recorded for diagnosing transfer failures. Injected on every conference
TwiML (plain destination and caller legs, and both introduction legs); Twilio
POSTs the events to ``twilio/routes.conference_status``.
"""

# "join"/"leave" carry the per-participant CallSid + Timestamp; "start"/"end"
# bound the conference and carry ReasonConferenceEnded.
CONFERENCE_STATUS_EVENTS = "start end join leave"


def conference_status_url(backend: str, transfer_id: str) -> str:
    """Endpoint Twilio POSTs conference events to, keyed by transfer_id."""
    return f"{backend}/api/v1/telephony/twilio/conference-status/{transfer_id}"


def conference_status_attrs(backend: str, transfer_id: str) -> str:
    """Attribute fragment to splice into an f-string ``<Conference ...>`` tag."""
    url = conference_status_url(backend, transfer_id)
    return (
        f' statusCallback="{url}"'
        f' statusCallbackEvent="{CONFERENCE_STATUS_EVENTS}"'
        f' statusCallbackMethod="POST"'
    )
