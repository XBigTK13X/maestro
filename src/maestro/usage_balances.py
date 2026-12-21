from __future__ import annotations

import json
import os
import sqlite3
from typing import Mapping, Sequence
import urllib.request

from pydantic import BaseModel, Field


OPENCODE_DB_PATH = os.path.expanduser("~/.local/share/opencode/opencode.db")
OPENCODE_AUTH_PATH = os.path.expanduser("~/.local/share/opencode/auth.json")
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"


class BalanceEntry(BaseModel):
    currency: str
    total: str
    granted: str
    topped_up: str


class ApiBalance(BaseModel):
    name: str
    available: bool
    summary: str
    error: str | None = None
    infos: list[BalanceEntry] = Field(default_factory=list)


def format_currency(amount: str, currency: str) -> str:
    if currency.upper() == "USD":
        return f"${amount}"
    return f"{amount} {currency}"


def format_balance(available: bool, infos: Sequence[BalanceEntry]) -> str:
    if not infos:
        return "Unavailable" if not available else "$0.00"
    parts: list[str] = []
    for entry in infos:
        text = format_currency(entry.total, entry.currency)
        try:
            granted = float(entry.granted)
            topped_up = float(entry.topped_up)
        except ValueError:
            granted = 0.0
            topped_up = 0.0
        if granted > 0 and topped_up > 0:
            text += (
                f" ({format_currency(entry.topped_up, entry.currency)} topped up, "
                f"{format_currency(entry.granted, entry.currency)} granted)"
            )
        elif granted > 0:
            text += " (granted)"
        parts.append(text)
    summary = ", ".join(parts)
    if not available:
        summary += " (unavailable)"
    return summary


def load_deepseek_key(
    db_path: str | None = None,
    auth_path: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    resolved_db = OPENCODE_DB_PATH if db_path is None else db_path
    resolved_auth = OPENCODE_AUTH_PATH if auth_path is None else auth_path
    environ = os.environ if env is None else env

    if os.path.exists(resolved_db):
        connection = sqlite3.connect(resolved_db, timeout=5)
        try:
            row = connection.execute(
                "SELECT value FROM credential "
                "WHERE integration_id = ? AND active = 1 "
                "ORDER BY time_updated DESC LIMIT 1",
                ("deepseek",),
            ).fetchone()
        except sqlite3.Error:
            row = None
        finally:
            connection.close()
        if row:
            payload = json.loads(row[0])
            if isinstance(payload, dict):
                key = payload.get("key")
                if key:
                    return str(key)

    if os.path.exists(resolved_auth):
        with open(resolved_auth, encoding="utf-8") as handle:
            auth = json.load(handle)
        entry = auth.get("deepseek") if isinstance(auth, dict) else None
        if isinstance(entry, dict) and entry.get("key"):
            return str(entry["key"])

    env_key = environ.get("DEEPSEEK_API_KEY")
    if env_key:
        return str(env_key)

    raise RuntimeError("DeepSeek API key not found in opencode credentials")


def fetch_deepseek_balance(
    db_path: str | None = None,
    auth_path: str | None = None,
    env: Mapping[str, str] | None = None,
    url: str = DEEPSEEK_BALANCE_URL,
    timeout: float = 15,
) -> ApiBalance:
    api_key = load_deepseek_key(db_path=db_path, auth_path=auth_path, env=env)
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))

    raw_infos = data.get("balance_infos", []) if isinstance(data, dict) else []
    infos = [
        BalanceEntry(
            currency=str(entry.get("currency", "")),
            total=str(entry.get("total_balance", "0.00")),
            granted=str(entry.get("granted_balance", "0.00")),
            topped_up=str(entry.get("topped_up_balance", "0.00")),
        )
        for entry in raw_infos
        if isinstance(entry, dict)
    ]
    available = bool(data.get("is_available", False)) if isinstance(data, dict) else False
    return ApiBalance(
        name="deepseek",
        available=available,
        summary=format_balance(available, infos),
        error=None,
        infos=infos,
    )


def collect_deepseek_balance(
    db_path: str | None = None,
    auth_path: str | None = None,
    env: Mapping[str, str] | None = None,
) -> ApiBalance:
    try:
        return fetch_deepseek_balance(db_path=db_path, auth_path=auth_path, env=env)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        return ApiBalance(
            name="deepseek",
            available=False,
            summary="N/A",
            error=str(error),
            infos=[],
        )
