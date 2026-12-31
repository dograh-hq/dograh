import csv
import hashlib
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Optional

import aiofiles
from loguru import logger

from api.db import db_client
from api.services.campaign.source_sync import (
    CampaignSourceSyncService,
    ValidationError,
    ValidationResult,
)
from api.services.filesystem.errors import storage_error_details
from api.services.storage import storage_fs
from api.utils.storage_keys import CAMPAIGNS_PREFIX, is_organization_storage_key


class CSVSyncService(CampaignSourceSyncService):
    """Implementation for CSV file synchronization"""

    @classmethod
    def _build_context_variables(
        cls, headers: List[str], row_values: List[str]
    ) -> Dict[str, Any]:
        """Convert a flat CSV row into the initial context used by a campaign call."""
        padded_row = row_values + [""] * (len(headers) - len(row_values))
        context_vars: Dict[str, Any] = dict(zip(headers, padded_row))

        override_type = (
            context_vars.pop(cls.GREETING_OVERRIDE_TYPE_COLUMN, "").strip().lower()
        )
        override_text = context_vars.pop(cls.GREETING_OVERRIDE_TEXT_COLUMN, "")
        recording_id = context_vars.pop(
            cls.GREETING_OVERRIDE_RECORDING_ID_COLUMN, ""
        ).strip()

        if override_type == "text" and override_text.strip():
            context_vars["greeting_override"] = {
                "type": "text",
                "text": override_text,
            }
        elif override_type == "audio" and recording_id:
            context_vars["greeting_override"] = {
                "type": "audio",
                "recording_id": recording_id,
            }

        return context_vars

    async def _fetch_csv_data(self, file_key: str) -> List[List[str]]:
        """Download and parse CSV file from storage. Returns all rows including header."""
        # Use the authenticated storage client. A presigned URL can otherwise
        # wind up in HTTP request logs, exceptions and validation responses.
        try:
            with TemporaryDirectory() as folder:
                path = str(Path(folder) / "contacts.csv")
                if not await storage_fs.adownload_file(file_key, path):
                    raise OSError("CSV download failed")
                # Match the previous httpx response.text decoder for CSVs
                # exported with non-UTF-8 bytes and tolerate a UTF-8 BOM.
                async with aiofiles.open(
                    path, encoding="utf-8-sig", errors="replace", newline=""
                ) as f:
                    csv_content = await f.read()
        except Exception as exc:
            logger.error(
                "Campaign CSV download failed ({})", storage_error_details(exc)
            )
            raise ValueError("Failed to download CSV file from storage") from None

        return self._parse_csv(csv_content)

    async def validate_source(
        self,
        source_id: str,
        organization_id: Optional[int] = None,
        *,
        require_e164: bool = True,
    ) -> ValidationResult:
        """Validate a CSV source file for campaign creation."""
        try:
            if organization_id is None or not is_organization_storage_key(
                source_id, organization_id, CAMPAIGNS_PREFIX
            ):
                raise ValueError("CSV file not found")
            csv_data = await self._fetch_csv_data(source_id)
        except ValueError as e:
            return ValidationResult(
                is_valid=False,
                error=ValidationError(message=str(e)),
            )

        if not csv_data or len(csv_data) < 2:
            return ValidationResult(
                is_valid=False,
                error=ValidationError(
                    message="CSV file must have a header row and at least one data row"
                ),
            )

        headers = csv_data[0]
        data_rows = csv_data[1:]

        return self.validate_source_data(headers, data_rows, require_e164=require_e164)

    async def sync_source_data(self, campaign_id: int) -> int:
        """
        Fetches data from CSV file in S3/MinIO and creates queued_runs
        """
        # Get campaign
        campaign = await db_client.get_campaign_by_id(campaign_id)
        if not campaign:
            raise ValueError(f"Campaign {campaign_id} not found")

        file_key = campaign.source_id
        if not is_organization_storage_key(
            file_key, campaign.organization_id, CAMPAIGNS_PREFIX
        ):
            raise ValueError("CSV file not found")
        csv_data = await self._fetch_csv_data(file_key)

        if not csv_data or len(csv_data) < 2:
            logger.warning(f"No data found in CSV for campaign {campaign_id}")
            return 0

        headers = self.normalize_headers(csv_data[0])
        rows = csv_data[1:]

        # Create hash of file_key for consistent source_uuid prefix
        file_hash = hashlib.md5(file_key.encode()).hexdigest()[:8]

        # Convert to queued_runs
        queued_runs = []
        for idx, row_values in enumerate(rows, 1):
            context_vars = self._build_context_variables(headers, row_values)

            # Validation strips the phone number, so dial the stripped value.
            phone_number = context_vars.get("phone_number", "").strip()
            if not phone_number:
                logger.debug(f"Skipping row {idx}: no phone_number")
                continue
            context_vars["phone_number"] = phone_number

            # Generate unique source UUID: csv_{hash(source_id)}_row_{idx}
            source_uuid = f"csv_{file_hash}_row_{idx}"

            queued_runs.append(
                {
                    "campaign_id": campaign_id,
                    "source_uuid": source_uuid,
                    "context_variables": context_vars,
                    "state": "queued",
                }
            )

        # Bulk insert
        if queued_runs:
            await db_client.bulk_create_queued_runs(queued_runs)
            logger.info(
                f"Created {len(queued_runs)} queued runs for campaign {campaign_id}"
            )

        # Update campaign total_rows
        await db_client.update_campaign(
            campaign_id=campaign_id,
            total_rows=len(queued_runs),
            source_sync_status="completed",
        )

        return len(queued_runs)

    def _parse_csv(self, csv_content: str) -> List[List[str]]:
        """Parse CSV content into rows"""
        try:
            csv_file = StringIO(csv_content.removeprefix("\ufeff"))
            reader = csv.reader(csv_file)
            return list(reader)
        except Exception as e:
            logger.error(f"Failed to parse CSV: {e}")
            raise ValueError(f"Invalid CSV format: {str(e)}")
