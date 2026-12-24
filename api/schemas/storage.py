"""Fields shared by all browser-to-storage uploads."""

from pydantic import BaseModel, Field


class UploadForm(BaseModel):
    upload_url: str = Field(description="POST the multipart form to this URL.")
    upload_fields: dict[str, str] = Field(
        repr=False,
        description="Submit every field unchanged, then append the file as the last field named file.",
    )
    expires_in: int = Field(description="Form lifetime in seconds.")
