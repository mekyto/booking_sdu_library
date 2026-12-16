import os
import re
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from .db import connection

router = APIRouter(prefix="/auth", tags=["Аккаунт"])
hasher = PasswordHasher()
dummy_hash = hasher.hash(os.urandom(32))
bearer = HTTPBearer(auto_error=False)


EMAIL_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
SDU_EMAIL = re.compile(rf"{EMAIL_ATOM}(?:\.{EMAIL_ATOM})*@sdu\.edu\.kz", re.ASCII | re.IGNORECASE)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=75, description="Почта SDU, например reader@sdu.edu.kz")
    password: SecretStr = Field(min_length=8, max_length=128)


    @field_validator("username")
    @classmethod
    def validate_sdu_email(cls, value: str) -> str:
        if not SDU_EMAIL.fullmatch(value):
            raise ValueError("Введите адрес с доменом @sdu.edu.kz")
        return value.lower()


def secret():
    key = os.environ.get("JWT_SECRET", "")
    if len(key.encode()) < 32:
        raise RuntimeError("JWT_SECRET должен содержать минимум 32 байта")
    return key


def unauthorized():
    return HTTPException(401, "Требуется действительная авторизация", headers={"WWW-Authenticate": "Bearer"})


@router.post("/register", status_code=201)
def register(data: Credentials, db=Depends(connection)):
    try:
        return db.execute(
            "INSERT INTO users (username, password_hash) VALUES (%s,%s) RETURNING id, username, coordinator",
            (data.username, hasher.hash(data.password.get_secret_value())),
        ).fetchone()
    except UniqueViolation:
        raise HTTPException(409, "Этот адрес уже зарегистрирован")


@router.post("/login")
def login(data: Credentials, db=Depends(connection)):
    user = db.execute("SELECT * FROM users WHERE username=%s", (data.username,)).fetchone()
    try:
        hasher.verify(user["password_hash"] if user else dummy_hash, data.password.get_secret_value())
    except VerifyMismatchError:
        raise unauthorized()
    if not user:
        raise unauthorized()
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    token = jwt.encode({"sub": str(user["id"]), "exp": expires}, secret(), algorithm="HS256")
    return {"access_token": token, "token_type": "bearer", "expires_in": 3600}


def current_user(auth: HTTPAuthorizationCredentials | None = Depends(bearer), db=Depends(connection)):
    if not auth:
        raise unauthorized()
    try:
        claims = jwt.decode(auth.credentials, secret(), algorithms=["HS256"], options={"require": ["exp", "sub"]})
        user_id = int(claims["sub"])
    except (jwt.InvalidTokenError, ValueError, TypeError):
        raise unauthorized()
    user = db.execute("SELECT id, username, coordinator FROM users WHERE id=%s", (user_id,)).fetchone()
    if not user or not SDU_EMAIL.fullmatch(user["username"]):
        raise unauthorized()
    user["coordinator"] = user["coordinator"] or user["username"] in coordinator_emails()
    return user


def coordinator_emails():
    return {e.strip().lower() for e in os.environ.get("COORDINATOR_EMAILS", "").split(",") if e.strip()}


@router.get("/me")
def me(user=Depends(current_user)):
    return user


def coordinator(user=Depends(current_user)):
    if not user["coordinator"]:
        raise HTTPException(403, "Требуются права координатора")
    return user
