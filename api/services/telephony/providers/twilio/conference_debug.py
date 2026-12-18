"""Diagnostic-only conference participant instrumentation.

Subscribes the ``<Conference>`` verb to Twilio's start/end/join/leave status
callbacks so we can observe conference membership — specifically the exact
timestamp each leg joins and leaves the conference, which is otherwise NOT
visible anywhere in our app logs (we never subscribe to conference events).

This exists to confirm/measure the "leg answers but never joins the conference,
other party left on hold music" transfer races. It is a local investigation
aid; decide separately whether to fold it into the production fix.

All three conference TwiML emission points inject these attributes:
  - plain destination leg   -> provider.transfer_call
  - plain caller redirect   -> strategies.TwilioConferenceStrategy.execute_transfer
  - introduction (both legs)-> introduction.introduction_twiml
and Twilio POSTs the events to twilio/routes.conference_status.
"""

# Twilio conference StatusCallbackEvent values we care about. "join"/"leave"
# carry the per-participant CallSid + Timestamp; "start"/"end" bound the
# conference lifetime and carry ReasonConferenceEnded.
CONFERENCE_STATUS_EVENTS = "start end join leave"


def conference_status_url(backend: str, transfer_id: str) -> str:
    """Endpoint Twilio POSTs conference events to, correlated by transfer_id."""
    return f"{backend}/api/v1/telephony/twilio/conference-status/{transfer_id}"


def conference_status_attrs(backend: str, transfer_id: str) -> str:
    """TwiML attribute string to splice into an f-string ``<Conference ...>`` tag.

    Returns a leading-space-prefixed fragment, e.g.
    ``' statusCallback="..." statusCallbackEvent="start end join leave" ...'``.
    """
    url = conference_status_url(backend, transfer_id)
    return (
        f' statusCallback="{url}"'
        f' statusCallbackEvent="{CONFERENCE_STATUS_EVENTS}"'
        f' statusCallbackMethod="POST"'
    )
