"""Database access for telephony phone numbers.

Phone numbers are first-class entities (PSTN, SIP URI, or SIP extension)
owned by a telephony configuration. They power both outbound caller-ID
selection and inbound call routing.
"""

from datetime import UTC, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from loguru import logger
from sqlalchemy import and_, delete, or_, text, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.future import select

from api.db.base_client import BaseDBClient
from api.db.models import (
    OPEN_NUMBER_RENTALS,
    OrganizationModel,
    TelephonyConfigurationModel,
    TelephonyPhoneNumberModel,
    WorkflowModel,
)
from api.utils.telephony_address import normalize_telephony_address

# The key under which provider-reported details live in
# ``telephony_phone_numbers.extra_metadata``. Everything else in that column is
# the operator's, and a provider refresh only ever replaces this one key.
PROVIDER_METADATA_KEY = "provider"


def has_open_rentals(organization_id, config_id=None):
    """A reservation blocks deletion even before MPS assigns a rental ID."""
    phone = TelephonyPhoneNumberModel
    query = select(phone.id).where(
        phone.organization_id == organization_id, text(OPEN_NUMBER_RENTALS)
    )
    if config_id is not None:
        query = query.where(phone.telephony_configuration_id == config_id)
    return query.exists()


class TelephonyPhoneNumberConflictError(Exception):
    """Raised when a phone number violates a DB constraint."""


class TelephonyPhoneNumberClient(BaseDBClient):
    async def list_phone_numbers_for_config(
        self, telephony_configuration_id: int
    ) -> List[TelephonyPhoneNumberModel]:
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel)
                .where(
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == telephony_configuration_id
                )
                .order_by(TelephonyPhoneNumberModel.created_at)
            )
            return list(result.scalars().all())

    async def list_phone_numbers_with_workflow_name_for_config(
        self, telephony_configuration_id: int
    ) -> List[Tuple[TelephonyPhoneNumberModel, Optional[str]]]:
        """Same as :meth:`list_phone_numbers_for_config` but also returns the
        inbound workflow's display name (or None) for each row, fetched via a
        single LEFT JOIN so we don't load entire workflow rows."""
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel, WorkflowModel.name)
                .join(
                    WorkflowModel,
                    WorkflowModel.id == TelephonyPhoneNumberModel.inbound_workflow_id,
                    isouter=True,
                )
                .where(
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == telephony_configuration_id
                )
                .order_by(TelephonyPhoneNumberModel.created_at)
            )
            return [(row, name) for row, name in result.all()]

    async def list_phone_numbers_with_workflow_for_organization(
        self, organization_id: int
    ) -> List[Tuple[TelephonyPhoneNumberModel, Optional[str]]]:
        """Every phone number the org owns, with its inbound workflow's name.

        The workflow join is scoped to the same organization, so a number can
        never surface the name of a workflow that belongs to another tenant.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel, WorkflowModel.name)
                .join(
                    WorkflowModel,
                    and_(
                        WorkflowModel.id
                        == TelephonyPhoneNumberModel.inbound_workflow_id,
                        WorkflowModel.organization_id == organization_id,
                    ),
                    isouter=True,
                )
                .where(TelephonyPhoneNumberModel.organization_id == organization_id)
                .order_by(
                    TelephonyPhoneNumberModel.telephony_configuration_id,
                    TelephonyPhoneNumberModel.created_at,
                    TelephonyPhoneNumberModel.id,
                )
            )
            return [(row, name) for row, name in result.all()]

    async def list_active_normalized_addresses_for_config(
        self, telephony_configuration_id: int
    ) -> List[str]:
        """Active phone numbers as canonical address strings (E.164 for PSTN,
        normalized SIP otherwise) — the shape providers want in their
        ``from_numbers`` list for caller-ID and rate-limit pool keys."""
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel.address_normalized)
                .where(
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == telephony_configuration_id,
                    TelephonyPhoneNumberModel.is_active.is_(True),
                )
                .order_by(TelephonyPhoneNumberModel.created_at)
            )
            return [row[0] for row in result.all()]

    async def get_phone_number(
        self, phone_number_id: int
    ) -> Optional[TelephonyPhoneNumberModel]:
        async with self.async_session() as session:
            return await session.get(TelephonyPhoneNumberModel, phone_number_id)

    async def get_phone_number_by_address(
        self, organization_id: int, address_normalized: str
    ) -> Optional[TelephonyPhoneNumberModel]:
        """The org's row for an address, on whichever configuration holds it.

        Addresses are unique per organization, so this is at most one row.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel).where(
                    TelephonyPhoneNumberModel.organization_id == organization_id,
                    TelephonyPhoneNumberModel.address_normalized == address_normalized,
                )
            )
            return result.scalars().first()

    async def get_phone_number_for_config(
        self, phone_number_id: int, telephony_configuration_id: int
    ) -> Optional[TelephonyPhoneNumberModel]:
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel).where(
                    TelephonyPhoneNumberModel.id == phone_number_id,
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == telephony_configuration_id,
                )
            )
            return result.scalars().first()

    async def find_active_phone_number_for_inbound(
        self,
        organization_id: int,
        address: str,
        provider: str,
        country_hint: Optional[str] = None,
    ) -> Optional[TelephonyPhoneNumberModel]:
        """Inbound routing primary lookup for an active number and config."""
        normalized = normalize_telephony_address(address, country_hint=country_hint)

        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel)
                .join(
                    TelephonyConfigurationModel,
                    TelephonyConfigurationModel.id
                    == TelephonyPhoneNumberModel.telephony_configuration_id,
                )
                .where(
                    TelephonyPhoneNumberModel.organization_id == organization_id,
                    TelephonyPhoneNumberModel.address_normalized
                    == normalized.canonical,
                    TelephonyPhoneNumberModel.is_active.is_(True),
                    TelephonyConfigurationModel.provider == provider,
                    TelephonyConfigurationModel.organization_id.in_(
                        OrganizationModel.active_ids()
                    ),
                    TelephonyConfigurationModel.inactive.is_(False),
                )
            )
            return result.scalars().first()

    async def find_inbound_route_by_account(
        self,
        provider: str,
        account_id_field: str,
        account_id: str,
        to_number: str,
        country_hint: Optional[str] = None,
        organization_id: Optional[int] = None,
    ) -> Optional[Tuple[TelephonyConfigurationModel, TelephonyPhoneNumberModel]]:
        """Combined primary-path lookup for inbound dispatch.

        One SQL roundtrip that joins ``telephony_configurations`` and
        ``telephony_phone_numbers`` and matches all of:
        provider, ``credentials[account_id_field] == account_id``,
        ``phone.address_normalized == canonical(to_number)``, and
        ``phone.is_active``, and a non-parked configuration. Replaces the
        previous pattern of resolving the config and the phone number in two
        separate queries with a Python-side loop over candidate configs.

        Returns ``(config, phone_number)`` or None when the primary path
        misses (e.g. legacy non-E.164 stored addresses); the caller should
        fall back to the fuzzy ``numbers_match`` path in that case.
        """
        if not (provider and account_id_field and account_id and to_number):
            return None

        normalized = normalize_telephony_address(to_number, country_hint=country_hint)

        async with self.async_session() as session:
            stmt = (
                select(TelephonyConfigurationModel, TelephonyPhoneNumberModel)
                .join(
                    TelephonyPhoneNumberModel,
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == TelephonyConfigurationModel.id,
                )
                .where(
                    TelephonyConfigurationModel.provider == provider,
                    TelephonyConfigurationModel.organization_id.in_(
                        OrganizationModel.active_ids()
                    ),
                    TelephonyConfigurationModel.credentials.op("->>")(account_id_field)
                    == account_id,
                    TelephonyPhoneNumberModel.address_normalized
                    == normalized.canonical,
                    TelephonyPhoneNumberModel.is_active.is_(True),
                    TelephonyConfigurationModel.inactive.is_(False),
                )
            )
            if organization_id is not None:
                stmt = stmt.where(
                    TelephonyConfigurationModel.organization_id == organization_id
                )
            result = await session.execute(stmt)
            rows = result.all()

            if not rows:
                logger.info(
                    f"Inbound route lookup miss — provider={provider} "
                    f"{account_id_field}={account_id!r} "
                    f"to={to_number!r} canonical={normalized.canonical!r} "
                    f"org_scope={organization_id}"
                )
                return None

            # The (provider, account_id, address_normalized) tuple is meant
            # to be globally unique; the write paths that keep it so live in
            # ``api.services.telephony.inbound_routing``. When it isn't, the
            # call silently lands in whichever org Postgres returned first, so
            # name every candidate rather than only the winner.
            if len(rows) > 1:
                candidates = ", ".join(
                    f"config={cfg.id}/org={cfg.organization_id}/name={cfg.name!r}"
                    f"/phone={phone.id}"
                    for cfg, phone in rows
                )
                logger.error(
                    f"Ambiguous inbound route — provider={provider} "
                    f"{account_id_field}={account_id!r} "
                    f"canonical={normalized.canonical!r} matched {len(rows)} "
                    f"rows, using the first: {candidates}"
                )

            config, phone_number = rows[0][0], rows[0][1]
            logger.info(
                f"Inbound route resolved — provider={provider} "
                f"{account_id_field}={account_id!r} "
                f"canonical={normalized.canonical!r} -> config={config.id} "
                f"org={config.organization_id} name={config.name!r} "
                f"config_{account_id_field}="
                f"{(config.credentials or {}).get(account_id_field)!r} "
                f"phone={phone_number.id} address={phone_number.address!r} "
                f"inbound_workflow_id={phone_number.inbound_workflow_id}"
            )
            return config, phone_number

    async def find_inbound_route_by_called_number(
        self,
        provider: str,
        to_number: str,
        country_hint: Optional[str] = None,
    ) -> Optional[Tuple[TelephonyConfigurationModel, TelephonyPhoneNumberModel]]:
        """Inbound route lookup when the webhook omits account_id.

        Some providers (Exotel Voicebot Applet dynamic URL) POST/GET inbound
        webhooks without an account identifier. In that case we match on
        ``(provider, canonical called number)`` across all orgs. Returns a
        route only when exactly one active, non-parked config owns that
        number; returns None on zero matches or when multiple configs would
        race for the same call.
        """
        candidates = await self.list_inbound_routes_by_called_number(
            provider, to_number, country_hint, limit=2
        )
        return candidates[0] if len(candidates) == 1 else None

    async def list_inbound_routes_by_called_number(
        self,
        provider: str,
        to_number: str,
        country_hint: str | None = None,
        *,
        organization_id: int | None = None,
        limit: int | None = None,
    ) -> list[tuple[TelephonyConfigurationModel, TelephonyPhoneNumberModel]]:
        """Active routing candidates. Authenticate before using any tenant's route.

        Include numbers without a workflow. A missing workflow on the signing
        account must never divert the call to another account.
        """
        if not (provider and to_number):
            return []

        normalized = normalize_telephony_address(to_number, country_hint=country_hint)

        async with self.async_session() as session:
            stmt = (
                select(TelephonyConfigurationModel, TelephonyPhoneNumberModel)
                .join(
                    TelephonyPhoneNumberModel,
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == TelephonyConfigurationModel.id,
                )
                .where(
                    TelephonyConfigurationModel.provider == provider,
                    TelephonyPhoneNumberModel.organization_id
                    == TelephonyConfigurationModel.organization_id,
                    TelephonyConfigurationModel.organization_id.in_(
                        OrganizationModel.active_ids()
                    ),
                    TelephonyPhoneNumberModel.address_normalized
                    == normalized.canonical,
                    TelephonyPhoneNumberModel.is_active.is_(True),
                    TelephonyConfigurationModel.inactive.is_(False),
                )
            )
            if organization_id is not None:
                stmt = stmt.where(
                    TelephonyConfigurationModel.organization_id == organization_id
                )
            if limit is not None:
                stmt = stmt.limit(limit)
            result = await session.execute(stmt)
            return [(config, phone) for config, phone in result]

    async def find_inbound_routing_conflicts(
        self,
        provider: str,
        account_id_field: str,
        account_id: str,
        addresses_normalized: Sequence[str],
        exclude_configuration_id: Optional[int] = None,
    ) -> List[Tuple[TelephonyConfigurationModel, TelephonyPhoneNumberModel]]:
        """Rows that already hold one of these inbound routing keys.

        Inbound dispatch keys on (provider, credentials[account_id_field],
        address_normalized) — see ``find_inbound_route_by_account``. That tuple
        must be globally unique or two orgs race for the same call. The rule and
        the decision of when to apply it live in
        ``api.services.telephony.inbound_routing``; this is only its query.

        Returns every conflicting (config, phone_number) pair, possibly owned by
        other organizations. ``exclude_configuration_id`` drops the configuration
        being updated so it cannot conflict with itself. Addresses are matched as
        already-canonical ``address_normalized`` values — callers normalize.
        """
        if not (provider and account_id_field and account_id and addresses_normalized):
            return []

        async with self.async_session() as session:
            stmt = (
                select(TelephonyConfigurationModel, TelephonyPhoneNumberModel)
                .join(
                    TelephonyPhoneNumberModel,
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == TelephonyConfigurationModel.id,
                )
                .where(
                    TelephonyConfigurationModel.provider == provider,
                    TelephonyConfigurationModel.organization_id.in_(
                        OrganizationModel.active_ids()
                    ),
                    TelephonyConfigurationModel.credentials.op("->>")(account_id_field)
                    == account_id,
                    TelephonyPhoneNumberModel.address_normalized.in_(
                        list(addresses_normalized)
                    ),
                )
            )
            if exclude_configuration_id is not None:
                stmt = stmt.where(
                    TelephonyConfigurationModel.id != exclude_configuration_id
                )
            result = await session.execute(stmt)
            return [(row[0], row[1]) for row in result.all()]

    async def create_phone_number(
        self,
        organization_id: int,
        telephony_configuration_id: int,
        address: str,
        country_code: Optional[str] = None,
        label: Optional[str] = None,
        inbound_workflow_id: Optional[int] = None,
        telephony_trunk_id: Optional[int] = None,
        is_active: bool = True,
        is_default_caller_id: bool = False,
        extra_metadata: Optional[Dict[str, Any]] = None,
    ) -> TelephonyPhoneNumberModel:
        normalized = normalize_telephony_address(address, country_hint=country_code)

        async with self.async_session() as session:
            if is_default_caller_id:
                await self._clear_default_caller_id(session, telephony_configuration_id)

            row = TelephonyPhoneNumberModel(
                organization_id=organization_id,
                telephony_configuration_id=telephony_configuration_id,
                address=address,
                address_normalized=normalized.canonical,
                address_type=normalized.address_type,
                country_code=country_code or normalized.country_code,
                label=label,
                inbound_workflow_id=inbound_workflow_id,
                telephony_trunk_id=telephony_trunk_id,
                is_active=is_active,
                is_default_caller_id=is_default_caller_id,
                extra_metadata=extra_metadata or {},
            )
            session.add(row)
            try:
                await session.commit()
            except IntegrityError as e:
                await session.rollback()
                raise TelephonyPhoneNumberConflictError(str(e)) from e
            await session.refresh(row)
            return row

    async def update_phone_number(
        self,
        phone_number_id: int,
        telephony_configuration_id: int,
        label: Optional[str] = None,
        inbound_workflow_id: Optional[int] = None,
        telephony_trunk_id: Optional[int] = None,
        is_active: Optional[bool] = None,
        country_code: Optional[str] = None,
        extra_metadata: Optional[Dict[str, Any]] = None,
        clear_inbound_workflow: bool = False,
        clear_trunk: bool = False,
    ) -> Optional[TelephonyPhoneNumberModel]:
        """Partial update. ``address`` is intentionally immutable — create a new
        row instead. Set ``clear_inbound_workflow``/``clear_trunk`` to null out
        the respective FK.

        ``extra_metadata`` replaces the operator's keys but keeps the
        provider-owned ``PROVIDER_METADATA_KEY`` entry unless the caller sets
        one, and the row is locked while it is rewritten, so an operator save
        cannot undo a provider refresh that landed in between.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel)
                .where(
                    TelephonyPhoneNumberModel.id == phone_number_id,
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == telephony_configuration_id,
                )
                .with_for_update()
            )
            row = result.scalars().first()
            if not row:
                return None

            if label is not None:
                row.label = label
            if inbound_workflow_id is not None:
                row.inbound_workflow_id = inbound_workflow_id
            elif clear_inbound_workflow:
                row.inbound_workflow_id = None
            if telephony_trunk_id is not None:
                row.telephony_trunk_id = telephony_trunk_id
            elif clear_trunk:
                row.telephony_trunk_id = None
            rental = ((row.extra_metadata or {}).get(PROVIDER_METADATA_KEY) or {}).get(
                "rental"
            ) or {}
            if is_active is not None:
                row.is_active = is_active and (
                    not rental or rental.get("status") == "active"
                )
            if country_code is not None:
                row.country_code = country_code
            if extra_metadata is not None:
                merged = dict(extra_metadata)
                provider_details = (row.extra_metadata or {}).get(PROVIDER_METADATA_KEY)
                if provider_details is not None and PROVIDER_METADATA_KEY not in merged:
                    merged[PROVIDER_METADATA_KEY] = provider_details
                row.extra_metadata = merged

            await session.commit()
            await session.refresh(row)
            return row

    async def refresh_phone_number_from_provider(
        self,
        phone_number_id: int,
        telephony_configuration_id: int,
        *,
        provider_metadata: Dict[str, Any],
        label: Optional[str] = None,
    ) -> Optional[TelephonyPhoneNumberModel]:
        """Fold the provider's current details into a row, against its live state.

        The row is locked and re-read inside the transaction, so an operator
        edit that landed after the caller listed the row is kept: provider
        data only ever replaces the ``PROVIDER_METADATA_KEY`` entry of
        ``extra_metadata``, and ``label`` is applied only while the row still
        has none. Returns the row when something changed, ``None`` when it
        was already current or does not belong to the configuration.
        """
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel)
                .where(
                    TelephonyPhoneNumberModel.id == phone_number_id,
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == telephony_configuration_id,
                )
                .with_for_update()
            )
            row = result.scalars().first()
            if not row:
                return None

            changed = False
            current = dict(row.extra_metadata or {})
            rental = (current.get(PROVIDER_METADATA_KEY) or {}).get("rental")
            if rental:
                provider_metadata = {**provider_metadata, "rental": rental}
            if current.get(PROVIDER_METADATA_KEY) != provider_metadata:
                current[PROVIDER_METADATA_KEY] = dict(provider_metadata)
                row.extra_metadata = current
                changed = True
            if label and not row.label:
                row.label = label
                changed = True
            if not changed:
                return None

            await session.commit()
            await session.refresh(row)
            return row

    async def set_default_caller_id(
        self, phone_number_id: int, telephony_configuration_id: int
    ) -> Optional[TelephonyPhoneNumberModel]:
        async with self.async_session() as session:
            row = await session.get(
                TelephonyPhoneNumberModel, phone_number_id, with_for_update=True
            )
            if (
                not row
                or row.telephony_configuration_id != telephony_configuration_id
                or not row.is_active
            ):
                return None
            await self._clear_default_caller_id(session, telephony_configuration_id)
            row.is_default_caller_id = True
            await session.commit()
            await session.refresh(row)
            return row

    async def get_default_caller_id(
        self, telephony_configuration_id: int
    ) -> Optional[TelephonyPhoneNumberModel]:
        async with self.async_session() as session:
            result = await session.execute(
                select(TelephonyPhoneNumberModel).where(
                    TelephonyPhoneNumberModel.telephony_configuration_id
                    == telephony_configuration_id,
                    TelephonyPhoneNumberModel.is_default_caller_id.is_(True),
                )
            )
            return result.scalars().first()

    async def delete_phone_number(
        self, phone_number_id: int, telephony_configuration_id: int
    ) -> bool:
        async with self.async_session() as session:
            row = await session.get(TelephonyPhoneNumberModel, phone_number_id)
            if not row or row.telephony_configuration_id != telephony_configuration_id:
                return False
            await session.delete(row)
            await session.commit()
            return True

    @staticmethod
    async def _clear_default_caller_id(
        session, telephony_configuration_id: int
    ) -> None:
        await session.execute(
            update(TelephonyPhoneNumberModel)
            .where(
                TelephonyPhoneNumberModel.telephony_configuration_id
                == telephony_configuration_id,
                TelephonyPhoneNumberModel.is_default_caller_id.is_(True),
            )
            .values(is_default_caller_id=False)
        )

    async def reserve_number_purchase(
        self,
        organization_id: int,
        config_id: int,
        number: str,
        idempotency_key: str,
        label: str | None,
        *,
        allow_new: bool,
    ) -> TelephonyPhoneNumberModel | None:
        """Reserve the address before paying, serializing with both parent deletes.

        Commit before making any network request. The inactive row survives a
        lost response and the org/address constraint also blocks manual imports.
        """
        async with self.async_session() as session:
            parent = await session.scalar(
                select(TelephonyConfigurationModel)
                .join(
                    OrganizationModel,
                    OrganizationModel.id == TelephonyConfigurationModel.organization_id,
                )
                .where(
                    OrganizationModel.id == organization_id,
                    OrganizationModel.deleted_at.is_(None),
                    TelephonyConfigurationModel.id == config_id,
                    TelephonyConfigurationModel.credentials["managed_by"].as_string()
                    == "dograh-mps",
                )
                .with_for_update()
            )
            if parent is None:
                return None
            existing = await session.scalar(
                select(TelephonyPhoneNumberModel)
                .where(
                    TelephonyPhoneNumberModel.organization_id == organization_id,
                    TelephonyPhoneNumberModel.address_normalized == number,
                )
                .with_for_update()
            )
            if existing is not None:
                pending = (
                    existing.extra_metadata.get(PROVIDER_METADATA_KEY) or {}
                ).get("rental") or {}
                if (
                    existing.telephony_configuration_id == config_id
                    and pending.get("idempotency_key") == idempotency_key
                    and not pending.get("rental_id")
                ):
                    # Refresh the window under the same lock used by cleanup.
                    # A sweep already in flight cannot discard a fresh retry.
                    existing.updated_at = datetime.now(UTC)
                    await session.commit()
                    await session.refresh(existing)
                return existing
            if not allow_new or parent.inactive:
                return None

            row = TelephonyPhoneNumberModel(
                organization_id=organization_id,
                telephony_configuration_id=config_id,
                address=number,
                address_normalized=number,
                address_type="pstn",
                label=label,
                is_active=False,
                extra_metadata={
                    PROVIDER_METADATA_KEY: {
                        "rental": {
                            "status": "purchasing",
                            "idempotency_key": idempotency_key,
                        }
                    }
                },
            )
            session.add(row)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise TelephonyPhoneNumberConflictError(str(exc)) from exc
            await session.refresh(row)
            return row

    async def discard_number_reservation(
        self,
        organization_id: int,
        row_id: int,
        idempotency_key: str,
    ) -> None:
        """A definite refusal can only remove the same, still unconfirmed attempt."""
        async with self.async_session() as session:
            row = await session.get(
                TelephonyPhoneNumberModel, row_id, with_for_update=True
            )
            if row is None or row.organization_id != organization_id:
                return
            rental = (row.extra_metadata.get(PROVIDER_METADATA_KEY) or {}).get(
                "rental"
            ) or {}
            if rental.get("idempotency_key") == idempotency_key and not rental.get(
                "rental_id"
            ):
                await session.delete(row)
                await session.commit()

    async def clear_stale_number_reservations(
        self,
        config_id: int,
        organization_id: int,
        *,
        before: datetime,
        live_numbers: set[str],
    ) -> None:
        """Only after a complete MPS listing, discard old, unmatched attempts."""
        phone = TelephonyPhoneNumberModel
        rental = phone.extra_metadata[PROVIDER_METADATA_KEY]["rental"]
        async with self.async_session() as session:
            await session.execute(
                delete(phone).where(
                    phone.organization_id == organization_id,
                    phone.telephony_configuration_id == config_id,
                    phone.updated_at < before,
                    phone.address_normalized.not_in(live_numbers),
                    rental["idempotency_key"].as_string().is_not(None),
                    rental["rental_id"].as_string().is_(None),
                    rental["status"].as_string() == "purchasing",
                )
            )
            await session.commit()

    async def managed_rental_configurations(self, after_id=0):
        """Only poll live organizations with local rentals to reconcile."""
        # Managed accounts are provisioned for every workspace. Start with the
        # far smaller set of configurations with an outstanding rental instead.
        phone = TelephonyPhoneNumberModel
        config = TelephonyConfigurationModel
        rentals = (
            select(phone.telephony_configuration_id, phone.organization_id)
            .where(
                phone.telephony_configuration_id > after_id, text(OPEN_NUMBER_RENTALS)
            )
            .distinct()
            .subquery()
        )
        # Filter credentials only for each matching primary key. Without the
        # lateral limit PostgreSQL can parse credentials for every workspace.
        managed = (
            select(config.id, config.provider, config.organization_id)
            .where(
                config.id == rentals.c.telephony_configuration_id,
                config.organization_id == rentals.c.organization_id,
                text(
                    r"(replace(credentials::text, '\u0000', '\ufffd')::json ->> 'managed_by') = 'dograh-mps'"
                ),
            )
            .limit(1)
            .lateral()
        )
        async with self.async_session() as session:
            result = await session.execute(
                select(managed)
                .select_from(rentals.join(managed, true()))
                .where(rentals.c.organization_id.in_(OrganizationModel.active_ids()))
                .order_by(rentals.c.telephony_configuration_id)
                .limit(100)
            )
            return result.all()

    async def apply_rental_snapshot(
        self,
        config_id,
        organization_id,
        rental,
        *,
        reservation_id=None,
        observed_at=None,
    ) -> TelephonyPhoneNumberModel | None:
        """Bind a purchase response or reconcile the matching rental under lock.

        MPS lists historical rentals too. A poll may recover a lost response by
        address only for a currently active rental and a reservation that was
        already present when the poll began. Once bound, only the ID matches.
        """
        phone = TelephonyPhoneNumberModel
        stored = phone.extra_metadata[PROVIDER_METADATA_KEY]["rental"]
        match = stored["rental_id"].as_string() == rental["rental_id"]
        if reservation_id is not None:
            match = and_(
                phone.id == reservation_id,
                or_(match, stored["rental_id"].as_string().is_(None)),
            )
        elif observed_at is not None and rental["status"] == "active":
            match = or_(
                match,
                and_(
                    phone.created_at <= observed_at,
                    phone.address_normalized == rental["number"],
                    stored["rental_id"].as_string().is_(None),
                    stored["idempotency_key"].as_string().is_not(None),
                ),
            )
        async with self.async_session() as session:
            row = await session.scalar(
                select(phone)
                .where(
                    phone.telephony_configuration_id == config_id,
                    phone.organization_id == organization_id,
                    match,
                )
                .with_for_update()
            )
            if row is None:
                return None
            metadata = dict(row.extra_metadata or {})
            provider = dict(metadata.get(PROVIDER_METADATA_KEY) or {})
            previous = provider.get("rental") or {}
            status = rental["status"]
            if (
                previous.get("status") in ("released", "failed")
                or previous.get("status") == "releasing"
                and status in ("active", "purchasing")
                or previous.get("status") == "active"
                and status == "purchasing"
            ):
                return row
            provider["rental"] = {
                key: rental.get(key)
                for key in (
                    "rental_id",
                    "status",
                    "monthly_price_credits",
                    "current_period_start",
                    "current_period_end",
                )
            }
            metadata[PROVIDER_METADATA_KEY] = provider
            row.extra_metadata = metadata
            if status != "active":
                row.is_active = False
                row.is_default_caller_id = False
            elif previous.get("status") == "purchasing":
                # Preserve operator-disabled numbers on subsequent renewals.
                row.is_active = True
            if not previous.get("rental_id"):
                row.country_code = rental.get("country_iso")
            await session.commit()
            await session.refresh(row)
            return row
