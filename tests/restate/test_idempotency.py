"""Two layers of deduplication, and the difference between them.

Restate dedupes at the ingress: a repeated `Idempotency-Key` returns the
stored response and never re-enters the handler. The ledger dedupes
underneath that, on `transactions.idempotency_key`, which is what protects
against a step that commits and is then re-run. The tests below pull them
apart by driving each one separately.
"""

import uuid

import pytest

from app.models.transactions import DepositCreate, DepositResponse
from app.transaction_service import deposit
from tests.conftest import balance_of, count_rows

pytestmark = pytest.mark.e2e


async def test_repeated_idempotency_key_returns_the_stored_response(harness, key):
    idempotency_key = key()

    first = await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=idempotency_key
    )
    second = await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=idempotency_key
    )

    # The second call never reaches the handler — Restate replays the answer.
    assert second == first
    assert await count_rows("transactions") == 1
    assert await count_rows("entries") == 3
    assert await balance_of(1) == 300


async def test_distinct_keys_post_separately(harness, key):
    await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=key()
    )
    await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=key()
    )

    assert await count_rows("transactions") == 2
    assert await balance_of(1) == 600


async def test_no_key_means_a_fresh_posting_every_time(harness):
    # Without a key the handler falls back to `ctx.uuid()`, which is journaled
    # per invocation, so two calls are two different deposits.
    await harness.client.service_call(deposit, arg=DepositCreate(amount=300, user_id=1))
    await harness.client.service_call(deposit, arg=DepositCreate(amount=300, user_id=1))

    assert await count_rows("transactions") == 2
    assert await balance_of(1) == 600


async def test_the_key_header_is_consumed_by_restate_not_the_handler(harness, key):
    # PINNED QUIRK: `_idempotency_key` reads an `idempotency-key` *request
    # header*, but nothing ever arrives there. Restate treats that header as
    # its own ingress idempotency key and does not forward it to the SDK, in
    # either casing, so the handler always falls back to `ctx.uuid()`.
    import app.transaction_service as service

    seen: list[str] = []
    real = service.post_deposit

    async def spy(deposit: DepositCreate, idempotency_key: str) -> DepositResponse:
        seen.append(idempotency_key)
        return await real(deposit=deposit, idempotency_key=idempotency_key)

    service.post_deposit = spy  # type: ignore[assignment]
    try:
        await harness.client.service_call(
            deposit,
            arg=DepositCreate(amount=300, user_id=1),
            headers={"idempotency-key": key("lower")},
        )
        await harness.client.service_call(
            deposit,
            arg=DepositCreate(amount=300, user_id=2),
            headers={"Idempotency-Key": key("caps")},
        )
    finally:
        service.post_deposit = real  # type: ignore[assignment]

    assert len(seen) == 2
    assert not any(k.startswith(("lower-", "caps-")) for k in seen)
    # `ctx.uuid()` is journaled, so the fallback is still stable across the
    # retries of one invocation — which is what the ON CONFLICT path needs.
    assert all(uuid.UUID(k) for k in seen)
    assert seen[0] != seen[1]


async def test_the_key_header_still_dedupes_at_the_ingress(harness, key):
    # Because Restate claims that header, sending it twice is the same as
    # passing `idempotency_key=` — one invocation, one posting.
    headers = {"idempotency-key": key("shared")}

    first = await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), headers=headers
    )
    second = await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), headers=headers
    )

    assert second == first
    assert await count_rows("transactions") == 1
    assert await balance_of(1) == 300


async def test_send_with_a_repeated_key_reuses_the_invocation(harness, key):
    idempotency_key = key()

    first = await harness.client.service_send(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=idempotency_key
    )
    second = await harness.client.service_send(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=idempotency_key
    )

    assert first.invocation_id
    assert second.invocation_id == first.invocation_id
