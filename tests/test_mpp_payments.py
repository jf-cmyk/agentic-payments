"""Machine Payments Protocol rail on the paid HTTP gate.

Challenges and credential binding run through the real SDK offline. Only the
two steps that reach the Tempo network (validate, settle) are stubbed.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from mpp import Challenge, Credential, Receipt
from mpp.server import InternalPaymentError, VerificationError

from src import mpp_payments
from src.blocksize_client import BlocksizeAPIError
from src.config import MPPSettings, settings
from src.credit_manager import CreditManager
from src.models import VWAPData
from src.resource_server import app
from tests.test_resource_server import test_client  # noqa: F401  shared fixture

PATH = "/v1/vwap/btc-usd"
RECIPIENT = "0x742d35Cc6634c0532925a3b844bC9e7595F8fE00"
PAYER = "0x1111111111111111111111111111111111111111"
TX = "0x" + "ab" * 32


@pytest.fixture
def mpp(test_client, tmp_path, monkeypatch):  # noqa: F811
    """A client with the MPP rail on, an isolated ledger and a working handler."""
    monkeypatch.setattr(settings.mpp, "secret_key", "test-only-mpp-secret-" + "k" * 24)
    monkeypatch.setattr(settings.mpp, "tempo_recipient", RECIPIENT)
    monkeypatch.setattr(settings.mpp, "tempo_chain_id", 42431)
    monkeypatch.setattr(settings.mpp, "store_path", str(tmp_path / "mpp_replay.db"))
    manager = CreditManager(str(tmp_path / "mpp-ledger.db"))
    previous = app.state.credits
    app.state.credits = manager
    upstream = AsyncMock()
    upstream.get_vwap_latest = AsyncMock(
        return_value=VWAPData(
            pair="btc-usd",
            vwap=95_000,
            timestamp=datetime.now(timezone.utc),
            currency="USD",
        )
    )
    app.state.blocksize = upstream
    yield test_client, manager, upstream
    app.state.credits = previous


def _challenge(client, path: str = PATH):
    response = client.get(path)
    assert response.status_code == 402
    return response, Challenge.from_www_authenticate(response.headers["WWW-Authenticate"])


def _credential(client, path: str = PATH) -> str:
    """Echo a real challenge with a payload the network stubs never inspect."""
    _, challenge = _challenge(client, path)
    return Credential(
        challenge=challenge.to_echo(),
        payload={"type": "transaction", "signature": "0x00"},
    ).to_authorization()


def _stubs(*, validate=None, settle=None):
    return (
        patch.object(mpp_payments, "validate", validate or AsyncMock(return_value=PAYER)),
        patch.object(
            mpp_payments, "settle", settle or AsyncMock(return_value=Receipt.success(TX))
        ),
    )


def test_rail_is_off_until_configured(test_client):  # noqa: F811
    assert not mpp_payments.enabled()
    challenge = test_client.get(PATH)
    assert challenge.status_code == 402
    assert "WWW-Authenticate" not in challenge.headers
    assert "mpp" not in challenge.json()

    ignored = test_client.get(PATH, headers={"Authorization": "Payment abc"})
    assert ignored.status_code == 402
    assert ignored.json()["error"] == "Payment Required"


def test_settings_name_what_blocks_the_rail():
    assert MPPSettings(MPP_SECRET_KEY="short", MPP_TEMPO_RECIPIENT="0x12").blockers() == [
        "secret_key_missing_or_short",
        "recipient_malformed",
    ]
    ready = MPPSettings(MPP_SECRET_KEY="k" * 32, MPP_TEMPO_RECIPIENT=RECIPIENT)
    assert ready.operational
    assert not MPPSettings(
        MPP_SECRET_KEY="k" * 32, MPP_TEMPO_RECIPIENT=RECIPIENT, MPP_PAYMENTS_ENABLED="false"
    ).operational


def test_402_offers_mpp_beside_x402_at_the_same_price(mpp):
    client, _, _ = mpp
    response, challenge = _challenge(client)
    body = response.json()
    atomic = str(int(Decimal(body["price_usdc"]) * 1_000_000))

    assert response.headers["PAYMENT-REQUIRED"], "x402 stays on the same response"
    assert {entry["amount"] for entry in body["accepts"]} == {atomic}
    assert (challenge.method, challenge.intent) == ("tempo", "charge")
    assert challenge.request["amount"] == atomic
    assert challenge.request["recipient"] == RECIPIENT
    assert challenge.request["methodDetails"] == {"chainId": 42431, "supportedModes": ["pull"]}
    assert body["mpp"]["method"] == "tempo"
    assert "Machine Payments Protocol" in body["message"]


def test_paid_delivery_settles_after_the_handler_and_replays_without_recharging(mpp):
    client, manager, upstream = mpp
    credential = _credential(client)
    validate, settle = _stubs()

    with validate as validated, settle as settled:
        response = client.get(PATH, headers={"Authorization": credential})
        replay = client.get(PATH, headers={"Authorization": credential})

    assert response.status_code == 200
    assert Receipt.from_payment_receipt(response.headers["Payment-Receipt"]).reference == TX
    assert replay.status_code == 200
    assert replay.content == response.content
    assert replay.headers["X-Payment-Replayed"] == "true"
    assert replay.headers["Payment-Receipt"] == response.headers["Payment-Receipt"]
    assert validated.await_count == 1
    assert settled.await_count == 1, "one broadcast, however often the credential is resent"
    assert settled.await_args.kwargs["price"] == validated.await_args.kwargs["price"]
    assert upstream.get_vwap_latest.await_count == 1
    state = manager.payment_proof_state(mpp_payments.payment_id(credential))
    assert (state["state"], state["network"]) == ("finalized", "tempo:42431")


def test_unacceptable_credential_gets_a_fresh_challenge_and_no_data(mpp):
    client, manager, upstream = mpp
    credential = _credential(client)

    # Real validation: the junk payload is rejected before any network call.
    response = client.get(PATH, headers={"Authorization": credential})

    assert response.status_code == 402
    body = response.json()
    assert body["error_code"] == "MPP_CREDENTIAL_INVALID"
    assert "WWW-Authenticate challenge" in body["diagnosis"]
    fresh = Challenge.from_www_authenticate(response.headers["WWW-Authenticate"])
    assert f"mpp:{fresh.id}" != mpp_payments.payment_id(credential)
    assert upstream.get_vwap_latest.await_count == 0
    assert manager.payment_proof_state(mpp_payments.payment_id(credential)) is None


def test_credential_pays_only_the_url_it_was_issued_for(mpp):
    client, _, upstream = mpp
    credential = _credential(client, "/v1/vwap/eth-usd")

    response = client.get(PATH, headers={"Authorization": credential})

    assert response.status_code == 402
    assert "route does not match" in response.json()["details"]
    assert upstream.get_vwap_latest.await_count == 0


def test_failed_handler_never_broadcasts_the_payment(mpp):
    client, manager, upstream = mpp
    upstream.get_vwap_latest = AsyncMock(side_effect=BlocksizeAPIError(503, "upstream down"))
    credential = _credential(client)
    validate, settle = _stubs()

    with validate, settle as settled:
        response = client.get(PATH, headers={"Authorization": credential})

    assert response.status_code >= 400
    assert "Payment-Receipt" not in response.headers
    assert settled.await_count == 0
    assert manager.payment_proof_state(mpp_payments.payment_id(credential))["state"] == "released"


def test_rejected_broadcast_withholds_the_data(mpp):
    client, manager, _ = mpp
    credential = _credential(client)
    validate, settle = _stubs(settle=AsyncMock(side_effect=VerificationError("nonce too low")))

    with validate, settle:
        response = client.get(PATH, headers={"Authorization": credential})

    assert response.status_code == 502
    assert "data" not in response.json()
    assert manager.payment_proof_state(mpp_payments.payment_id(credential))["state"] == "pending"


def test_unknown_broadcast_outcome_quarantines_the_credential(mpp):
    client, manager, _ = mpp
    credential = _credential(client)
    validate, settle = _stubs(settle=AsyncMock(side_effect=InternalPaymentError()))

    with validate, settle as settled:
        response = client.get(PATH, headers={"Authorization": credential})
        again = client.get(PATH, headers={"Authorization": credential})

    assert response.status_code == 503
    assert "Authorization: Payment credential" in response.json()["retry"]
    assert "data" not in response.json()
    assert again.status_code == 402, "a quarantined credential is not retried"
    assert settled.await_count == 1
    state = manager.payment_proof_state(mpp_payments.payment_id(credential))
    assert state["state"] == "settlement_unknown"


def test_validation_outage_charges_nothing_and_asks_for_a_resend(mpp):
    client, _, upstream = mpp
    credential = _credential(client)
    validate, settle = _stubs(validate=AsyncMock(side_effect=InternalPaymentError()))

    with validate, settle as settled:
        response = client.get(PATH, headers={"Authorization": credential})

    assert response.status_code == 502
    assert "same Authorization: Payment credential" in response.json()["retry"]
    assert settled.await_count == 0
    assert upstream.get_vwap_latest.await_count == 0
