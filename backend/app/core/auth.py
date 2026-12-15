"""API & WebSocket Bearer Token Authentication (Phase 0.1).

Ensures API_AUTH_TOKEN exists in settings / .env without ever logging its value,
enforces Authorization: Bearer <token> on all protected /api/* routes, and
authenticates /ws/live via query param or initial AUTH message.
"""

import asyncio
import json
import logging
import os
import secrets
from pathlib import Path
from typing import Optional

from fastapi import Depends, HTTPException, WebSocket, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.app.core.config import BASE_DIR, settings

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)


def _persist_token_to_env(token: str) -> None:
    """Append API_AUTH_TOKEN to .env only if not already defined. Never log or echo values."""
    env_path = Path(BASE_DIR) / ".env"
    try:
        has_key = False
        if env_path.exists():
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("API_AUTH_TOKEN="):
                        val = stripped.split("=", 1)[1].strip()
                        if val:
                            has_key = True
                            break
        if not has_key:
            prefix = ""
            if env_path.exists() and env_path.stat().st_size > 0:
                with open(env_path, "rb") as f:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) not in (b"\n", b"\r"):
                        prefix = "\n"
            with open(env_path, "a", encoding="utf-8") as f:
                f.write(f"{prefix}API_AUTH_TOKEN={token}\n")
    except Exception as e:
        logger.warning(f"Could not persist generated API_AUTH_TOKEN to .env: {type(e).__name__}")


def ensure_api_auth_token() -> str:
    """Return active API_AUTH_TOKEN, generating and persisting one on first startup if unset."""
    env_override = os.environ.get("API_AUTH_TOKEN", "").strip()
    if env_override:
        settings.API_AUTH_TOKEN = env_override
        return env_override

    current = (settings.API_AUTH_TOKEN or "").strip()
    if current:
        return current

    # Check if already present in .env (e.g. written by another worker)
    env_path = Path(BASE_DIR) / ".env"
    if env_path.exists():
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("API_AUTH_TOKEN="):
                        val = stripped.split("=", 1)[1].strip()
                        if val:
                            settings.API_AUTH_TOKEN = val
                            return val
        except Exception:
            pass

    generated = secrets.token_urlsafe(32)
    settings.API_AUTH_TOKEN = generated
    _persist_token_to_env(generated)
    logger.info("Generated new API_AUTH_TOKEN and persisted to .env (value redacted).")
    return generated


def verify_token_string(candidate: Optional[str]) -> bool:
    """Constant-time token comparison against active API_AUTH_TOKEN."""
    if not candidate:
        return False
    expected = ensure_api_auth_token()
    return secrets.compare_digest(candidate.strip(), expected)


async def require_api_auth(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
) -> str:
    """FastAPI dependency enforcing Authorization: Bearer <API_AUTH_TOKEN>."""
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization Bearer token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not verify_token_string(credentials.credentials):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API authentication token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return "authenticated"


async def authenticate_websocket(websocket: WebSocket) -> bool:
    """
    Authenticate /ws/live connection via either:
      1. Query parameter ?token=<API_AUTH_TOKEN>, OR
      2. First JSON message {"type": "AUTH", "token": "<API_AUTH_TOKEN>"} (or {"token": "..."}) within 5 seconds.
    Accepts the socket if valid; closes with 4401 if invalid.
    """
    query_token = websocket.query_params.get("token")
    if query_token is not None:
        if verify_token_string(query_token):
            await websocket.accept()
            return True
        await websocket.close(code=4401, reason="Unauthorized")
        return False

    # Accept temporarily and require first message to be AUTH frame
    await websocket.accept()
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
        msg = json.loads(raw)
        if isinstance(msg, dict) and verify_token_string(msg.get("token")):
            return True
    except Exception:
        pass

    try:
        await websocket.close(code=4401, reason="Unauthorized")
    except Exception:
        pass
    return False
