"""How failures surface at the ingress.

Restate splits errors in two. A `TerminalError` fails the invocation and the
caller gets an HTTP error straight away. Anything else is retryable: the call
simply does not return while the server retries with backoff. The distinction
is the whole reason `_account_by_name` raises `TerminalError` and a DB
constraint violation does not.
"""

import asyncio

import httpx
import pytest
import restate

from app.accounts_service import get_balance
from app.models.transactions import DepositCreate
from app.transaction_service import deposit
from tests.conftest import UNSEEDED_USER, count_rows, wallet_name
from tests.restate.conftest import invocation_status, kill_invocation

pytestmark = pytest.mark.e2e


async def test_missing_wallet_fails_the_invocation(harness, key):
    with pytest.raises(restate.HttpError) as exc:
        await harness.client.service_call(
            deposit,
            arg=DepositCreate(amount=300, user_id=UNSEEDED_USER),
            idempotency_key=key(),
        )

    assert exc.value.status_code >= 400
    assert await count_rows("transactions") == 0


async def test_terminal_error_names_the_missing_account(harness):
    # Through raw HTTP, so the response headers are visible: Restate marks an
    # invocation-originated failure, as opposed to one raised by the ingress
    # before the handler ran.
    async with httpx.AsyncClient(base_url=harness.ingress_url) as client:
        response = await client.post(
            "/transaction_service/deposit",
            json={"amount": 300, "user_id": UNSEEDED_USER},
            timeout=30,
        )

    assert response.status_code >= 400
    assert response.headers.get("x-restate-error-source") == "invocation"
    assert wallet_name(UNSEEDED_USER) in response.text


async def test_terminal_error_is_not_retried(harness, key):
    # A chart-of-accounts problem cannot be fixed by trying again, so the step
    # must run exactly once.
    import app.transaction_service as service

    attempts = 0
    real = service.post_deposit

    async def counting(deposit, idempotency_key: str):
        nonlocal attempts
        attempts += 1
        return await real(deposit=deposit, idempotency_key=idempotency_key)

    counting.__annotations__ = dict(real.__annotations__)
    service.post_deposit = counting  # type: ignore[assignment]
    try:
        with pytest.raises(restate.HttpError):
            await harness.client.service_call(
                deposit,
                arg=DepositCreate(amount=300, user_id=UNSEEDED_USER),
                idempotency_key=key(),
            )
    finally:
        service.post_deposit = real  # type: ignore[assignment]

    assert attempts == 1


async def test_zero_amount_retries_instead_of_failing(harness, key):
    # PINNED QUIRK: no validation rejects a zero amount, so it reaches the DB
    # and trips `ck_entries_amount_positive`. That is a retryable failure, so
    # the invocation keeps retrying rather than returning an error — a caller
    # doing a plain request/response call would simply hang.
    handle = await harness.client.service_send(
        deposit, arg=DepositCreate(amount=0, user_id=1), idempotency_key=key()
    )
    await asyncio.sleep(2)

    # 470: "the invocation exists but has not completed yet".
    assert await invocation_status(harness, handle.invocation_id) == 470
    assert await count_rows("transactions") == 0

    # Left alone it would retry for the rest of the session.
    await kill_invocation(harness, handle.invocation_id)
    assert await invocation_status(harness, handle.invocation_id) == 409


async def test_zero_amount_fails_fast_when_retries_are_disabled(noretry_harness, key):
    # The same request against a server configured to kill an invocation on
    # its first failure: now the error surfaces instead of hanging.
    with pytest.raises(restate.HttpError) as exc:
        await asyncio.wait_for(
            noretry_harness.client.service_call(
                deposit, arg=DepositCreate(amount=0, user_id=1), idempotency_key=key()
            ),
            timeout=30,
        )

    assert exc.value.status_code >= 400
    assert await count_rows("transactions") == 0


async def test_balance_of_an_unknown_user_is_retryable(noretry_harness):
    # PINNED QUIRK: `get_user_balance` ends in `.one()`, so a user with no
    # account raises NoResultFound — retryable, not terminal. Against the
    # default server this invocation would retry forever.
    with pytest.raises(restate.HttpError):
        await asyncio.wait_for(
            noretry_harness.client.service_call(get_balance, arg=UNSEEDED_USER),
            timeout=30,
        )


async def test_malformed_body_is_rejected_before_the_handler_runs(harness):
    async with httpx.AsyncClient(base_url=harness.ingress_url) as client:
        response = await client.post(
            "/transaction_service/deposit", json={"amount": 300}, timeout=30
        )

    assert response.status_code >= 400
    assert await count_rows("transactions") == 0
