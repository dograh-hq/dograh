from loguru import logger
from pydantic import ValidationError

from api.db import db_client
from api.enums import UserConfigurationKey
from api.schemas.onboarding_state import OnboardingState, OnboardingStateUpdate
from api.schemas.product_updates import ProductUpdateAcknowledgement


async def get_onboarding_state(user_id: int) -> OnboardingState:
    value = await db_client.get_user_configuration_value(
        user_id, UserConfigurationKey.ONBOARDING.value
    )
    return _parse_state(value, user_id)


async def _merge_state(
    user_id: int, update: OnboardingStateUpdate | ProductUpdateAcknowledgement
) -> OnboardingState:
    def merge(value: dict) -> dict:
        state = update.apply_to(_parse_state(value, user_id))
        return state.model_dump(mode="json", exclude_none=True)

    current = await db_client.merge_user_configuration_value(
        user_id, UserConfigurationKey.ONBOARDING.value, merge
    )
    return OnboardingState.model_validate(current)


async def update_onboarding_state(
    user_id: int, update: OnboardingStateUpdate
) -> OnboardingState:
    return await _merge_state(user_id, update)


async def record_product_updates(
    user_id: int, update: ProductUpdateAcknowledgement
) -> OnboardingState | None:
    # Showing the popup is read-only. Only a dismissal or a seen action
    # advances the user's history, and neither can hide future publications.
    if not await db_client.product_update_exists(update.through_id):
        return None
    return await _merge_state(user_id, update)


def _parse_state(value, user_id: int) -> OnboardingState:
    if not value or not isinstance(value, dict):
        return OnboardingState()
    try:
        return OnboardingState.model_validate(value)
    except ValidationError as exc:
        logger.warning(
            f"Invalid onboarding state for user {user_id}: {exc}. Returning defaults."
        )
        return OnboardingState()
