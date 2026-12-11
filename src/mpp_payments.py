"""Machine Payments Protocol (MPP) rail beside x402: a Tempo stablecoin charge.

Two phases on purpose. ``validate`` runs before the paid handler and moves no
money; ``settle`` broadcasts the payer's signed transaction only after the
handler produced a response. An MPP payer is therefore charged only for
delivered data, exactly as on the x402 rail.
"""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mpp import Credential, Receipt
from mpp.methods.tempo import default_currency_for_chain
from mpp.methods.tempo import server as tempo
from mpp.server import InternalPaymentError, Mpp, PaymentError
from mpp.server import Request as MppRequest
from mpp.stores import SQLiteStore

from src.config import settings
from src.public_metadata import PUBLIC_BASE_URL

CHALLENGE_HEADER = "WWW-Authenticate"
CREDENTIAL_HEADER = "Authorization"
RECEIPT_HEADER = "Payment-Receipt"

_engine: Mpp | None = None
_store: SQLiteStore | None = None
_engine_lock = asyncio.Lock()


def enabled() -> bool:
    return settings.mpp.operational


def currency() -> str:
    cfg = settings.mpp
    return cfg.tempo_currency or default_currency_for_chain(cfg.tempo_chain_id)


def credential_from_headers(headers: Any) -> str | None:
    """Return the ``Payment ...`` credential of a request, if it carries one."""
    # shortcut: reads a lone Payment scheme only, not one comma-joined with
    # another scheme; upgrade if a client sends Bearer and Payment together.
    value = str(headers.get(CREDENTIAL_HEADER) or "").strip()
    return value if value[:8].lower() == "payment " else None


def payment_id(credential: str) -> str:
    """Ledger identity of a credential: the server-issued, single-use challenge ID."""
    return f"mpp:{Credential.from_authorization(credential).challenge.id}"


async def _get_engine() -> Mpp:
    global _engine, _store
    async with _engine_lock:
        if _engine is None:
            cfg = settings.mpp
            store_path = cfg.store_path or str(
                Path(os.environ.get("CREDIT_DB_PATH", "credits.db")).with_name("mpp_replay.db")
            )
            _store = await SQLiteStore.create(store_path)
            _engine = Mpp(
                methods=tempo.charge(
                    recipient=cfg.tempo_recipient,
                    chain_id=cfg.tempo_chain_id,
                    currencies=[currency()],
                    # Pull only: the server broadcasts after delivery. A push
                    # payer would already have paid before the handler ran.
                    supported_modes=["pull"],
                    store=_store,
                ),
                realm=urlsplit(PUBLIC_BASE_URL).netloc,
                secret_key=cfg.secret_key,
            )
        return _engine


async def close() -> None:
    """Close the replay store; its worker thread otherwise blocks interpreter exit."""
    global _engine, _store
    async with _engine_lock:
        if _store is not None:
            await _store.close()
        _engine = _store = None


def _route(price: Decimal) -> dict[str, Any]:
    return {"amount": format(price, "f")}


async def challenge(*, method: str, url: str, body: bytes, price: Decimal) -> str:
    """Issue a fresh challenge bound to this method, URL, body and price."""
    engine = await _get_engine()
    handler = engine.charge(**_route(price), description="Blocksize market data", digest=True)
    result = await handler(MppRequest(method, url, body=body or None))
    return result.challenge.headers[CHALLENGE_HEADER]


async def validate(
    credential: str, *, method: str, url: str, body: bytes, price: Decimal
) -> str | None:
    """Check a credential without moving money; return the verified payer.

    Raises ``mpp.server.PaymentError`` when the credential is not acceptable.
    """
    engine = await _get_engine()
    validation = await engine.validate_credential(
        credential,
        intent="charge",
        request=_route(price),
        body=body or None,
        http_request=MppRequest(method, url, body=body or None),
    )
    return validation.payer


async def settle(
    credential: str, *, method: str, url: str, body: bytes, price: Decimal
) -> Receipt:
    """Broadcast the payer's transaction. Raises ``PaymentError`` on failure."""
    engine = await _get_engine()
    return await engine.broadcast_credential(
        credential,
        intent="charge",
        request=_route(price),
        body=body or None,
        http_request=MppRequest(method, url, body=body or None),
    )


__all__ = [
    "CHALLENGE_HEADER",
    "CREDENTIAL_HEADER",
    "InternalPaymentError",
    "RECEIPT_HEADER",
    "PaymentError",
    "challenge",
    "close",
    "credential_from_headers",
    "currency",
    "enabled",
    "payment_id",
    "settle",
    "validate",
]
