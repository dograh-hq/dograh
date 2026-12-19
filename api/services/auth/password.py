import asyncio

from fastapi import HTTPException

from api.db import db_client
from api.db.models import UserModel
from api.schemas.auth import MIN_PASSWORD_LENGTH
from api.utils.auth import hash_password, verify_password

# bcrypt limits the encoded input, which may be longer than the character count.
MAX_PASSWORD_BYTES = 72


async def change_local_password(
    user: UserModel, current_password: str, new_password: str
) -> int:
    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Use at least {MIN_PASSWORD_LENGTH} characters for your new password.",
        )
    if len(new_password.encode()) > MAX_PASSWORD_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Your new password must be at most {MAX_PASSWORD_BYTES} bytes.",
        )
    if (
        not user.password_hash
        or not current_password
        or len(current_password.encode()) > MAX_PASSWORD_BYTES
        or not await asyncio.to_thread(
            verify_password, current_password, user.password_hash
        )
    ):
        raise HTTPException(
            status_code=400, detail="The current password is incorrect."
        )
    if current_password == new_password:
        raise HTTPException(status_code=400, detail="Choose a different new password.")

    password_hash = await asyncio.to_thread(hash_password, new_password)
    version = await db_client.change_user_password(
        user.id, user.password_version, password_hash
    )
    if version is None:
        raise HTTPException(
            status_code=409, detail="Your password already changed. Sign in again."
        )
    return version
