"""Check the Rasen settings when a person saves them."""

from fastapi import HTTPException

from api.services.configuration.registry import ServiceProviders
from api.services.pipecat.realtime.rasen_api import RasenAPI, RasenAPIError


async def check_rasen_configuration(configuration) -> None:
    """Refuse a language or a voice that Rasen would refuse at the first call.

    It changes nothing in Rasen: each workflow's agent is made by its first call.
    """
    realtime = configuration.realtime if configuration.is_realtime else None
    if realtime is None or realtime.provider != ServiceProviders.RASEN_REALTIME.value:
        return
    try:
        catalogue = await RasenAPI(realtime.api_key, realtime.base_url).request(
            "GET", "/realtime/catalogue"
        )
    except RasenAPIError as exc:
        raise HTTPException(status_code=400, detail=f"Rasen: {exc}") from None
    voices = {
        language["code"]: language.get("voices") or []
        for language in catalogue.get("languages") or []
    }
    if realtime.language not in voices:
        detail = "This Rasen workspace does not offer the chosen language."
    elif realtime.voice and realtime.voice not in voices[realtime.language]:
        detail = f"Rasen has no voice '{realtime.voice}' for this language."
    else:
        return
    raise HTTPException(status_code=400, detail=detail)
