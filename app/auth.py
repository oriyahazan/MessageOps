from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field, SecretStr, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import AuthSettings
from app.database import DatabaseSession
from app.models import User
from app.security import (
    authentication_failed,
    create_access_token,
    dummy_password_hash,
    get_auth_settings,
    password_hasher,
    verify_password,
)
from app.users import PublicUser

router = APIRouter(prefix="/api/auth", tags=["authentication"])


class LoginCredentials(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_]+$")
    password: SecretStr = Field(min_length=1, max_length=128)

    @field_validator("password")
    @classmethod
    def validate_password_encoding(cls, password: SecretStr) -> SecretStr:
        try:
            password.get_secret_value().encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Password must contain valid Unicode characters") from None
        return password


class RegistrationCredentials(LoginCredentials):
    password: SecretStr = Field(min_length=12, max_length=128)


class AccessToken(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


@router.post("/register", status_code=201, response_model=PublicUser)
def register(
    credentials: RegistrationCredentials, session: DatabaseSession
) -> User:
    user = User(
        username=credentials.username,
        password_hash=password_hasher.hash(credentials.password.get_secret_value()),
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError as error:
        session.rollback()
        if (
            isinstance(error.orig, UniqueViolation)
            and error.orig.diag.constraint_name == "uq_users_username"
        ):
            raise HTTPException(409, "Registration could not be completed") from None
        raise
    return user


@router.post("/login", response_model=AccessToken)
def login(
    credentials: LoginCredentials,
    session: DatabaseSession,
    settings: Annotated[AuthSettings, Depends(get_auth_settings)],
    response: Response,
) -> AccessToken:
    user = session.scalar(select(User).where(User.username == credentials.username))
    password_hash = user.password_hash if user else dummy_password_hash
    password_matches = verify_password(
        password_hash, credentials.password.get_secret_value()
    )
    if user is None or not password_matches:
        raise authentication_failed()

    response.headers["Cache-Control"] = "no-store"
    return AccessToken(access_token=create_access_token(user.id, settings))
