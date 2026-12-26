"""
Campaign service exceptions.
"""


class ConcurrentSlotAcquisitionError(Exception):
    """Raised when a concurrent call slot cannot be acquired within the timeout period."""

    def __init__(self, organization_id: int, campaign_id: int, wait_time: float):
        self.organization_id = organization_id
        self.campaign_id = campaign_id
        self.wait_time = wait_time
        super().__init__(
            f"Failed to acquire concurrent slot for org {organization_id}, "
            f"campaign {campaign_id} after waiting {wait_time:.1f}s"
        )


class CampaignRateLimitTimeout(Exception):
    """Temporary dial-rate contention; return the undispatched contact to the queue."""


class CampaignAdmissionDeferred(CampaignRateLimitTimeout):
    """Retry after the hosted admission window rather than immediately."""

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


class CampaignDispatchPaused(Exception):
    """Campaign stopped before dialing; keep the contact queued for resume."""
