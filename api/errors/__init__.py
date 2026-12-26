"""
Errors package for the Dograh API.
Contains centralized error definitions and messages for various domains.
"""


class BlockedOutboundDestination(ValueError):
    """A user-configured endpoint was rejected by the hosted egress policy."""


class BlockedOutboundHeader(BlockedOutboundDestination):
    """An outbound request supplied a transport-controlled header."""
