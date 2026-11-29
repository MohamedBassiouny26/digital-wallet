"""Durability: what happens when a `ctx.run_typed` step fails or is re-run.

`ctx.run` is at-least-once. A step can commit its DB transaction and still be
re-run, because the process may die after the commit but before Restate
journals the result. `create_transaction`'s ON CONFLICT DO NOTHING is what
makes that second run a no-op, and these tests are the ones that actually
exercise it — through a real server, a real retry, and a real journal.

Each test swaps the posting function the handler calls for a wrapper. The
wrapper must carry the original's annotations: `ctx.run_typed` reads the
return type to pick a serde, and a bare wrapper would break deserialization.
"""

import asyncio
from collections.abc import Callable

import pytest
import restate

from app.models.transactions import DepositCreate, TransferCreate, WithdrawCreate
from app.transaction_service import deposit, transfer, withdraw
from tests.conftest import UNSEEDED_USER, balance_of, count_rows

pytestmark = pytest.mark.e2e


async def _dump() -> str:
    from sqlalchemy import select

    from app.db.models import Entry, Transaction
    from app.db.session import session_scope

    async with session_scope() as session:
        txs = (await session.execute(select(Transaction.id, Transaction.kind))).all()
        entries = (
            await session.execute(
                select(Entry.transaction_id, Entry.account_id, Entry.direction, Entry.amount)
            )
        ).all()
    return f"transactions={txs} entries={entries}"


class Attempts:
    """Counts how many times the real posting function was entered."""

    def __init__(self) -> None:
        self.count = 0


def _wrap(real: Callable, behaviour: Callable) -> Callable:
    async def wrapper(**kwargs):
        return await behaviour(real, kwargs)

    # `ctx.run_typed` picks its serde from the return annotation.
    wrapper.__annotations__ = dict(getattr(real, "__annotations__", {}))
    return wrapper


@pytest.fixture
def patched_posting(monkeypatch):
    """Replace `app.transaction_service.<name>` for the duration of a test."""
    import app.transaction_service as service

    def patch(name: str, behaviour: Callable) -> Attempts:
        real = getattr(service, name)
        attempts = Attempts()

        async def counting(fn, kwargs):
            attempts.count += 1
            return await behaviour(fn, kwargs, attempts)

        monkeypatch.setattr(service, name, _wrap(real, counting))
        return attempts

    return patch


# --- a step that fails transiently ------------------------------------------


async def test_transient_failures_are_retried_until_the_step_succeeds(
    harness, key, patched_posting
):
    async def fail_twice(real, kwargs, attempts):
        if attempts.count <= 2:
            # Not a TerminalError, so Restate retries the invocation.
            raise RuntimeError("simulated transient failure")
        return await real(**kwargs)

    attempts = patched_posting("post_deposit", fail_twice)

    result = await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=key()
    )

    assert result.amount == 300
    assert attempts.count == 3
    # The two failed attempts rolled back, so there is exactly one posting.
    assert await count_rows("transactions") == 1
    assert await count_rows("entries") == 3
    assert await balance_of(1) == 300


# --- a step that commits and is then re-run ---------------------------------


async def test_a_committed_step_that_dies_before_journaling_does_not_post_twice(
    harness, key, patched_posting
):
    # The failure mode `create_transaction`'s ON CONFLICT exists for: the DB
    # transaction commits, the process dies, Restate never journals the
    # result, and the step runs again with the same idempotency key.
    async def commit_then_die(real, kwargs, attempts):
        result = await real(**kwargs)
        if attempts.count == 1:
            raise RuntimeError("died after committing, before journaling")
        return result

    attempts = patched_posting("post_deposit", commit_then_die)

    result = await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=key()
    )

    assert attempts.count == 2
    # The re-run found the existing row and returned its id instead of posting.
    assert await count_rows("transactions") == 1
    assert await count_rows("entries") == 3
    assert await balance_of(1) == 300
    assert result.transaction_id > 0


async def test_a_committed_transfer_that_dies_is_not_posted_twice(
    harness, key, patched_posting
):
    async def commit_then_die(real, kwargs, attempts):
        result = await real(**kwargs)
        if attempts.count == 1:
            raise RuntimeError("died after committing, before journaling")
        return result

    await harness.client.service_call(
        deposit, arg=DepositCreate(amount=1000, user_id=1), idempotency_key=key()
    )
    attempts = patched_posting("post_transfer", commit_then_die)

    await harness.client.service_call(
        transfer,
        arg=TransferCreate(amount=300, from_user_id=1, to_user_id=2),
        idempotency_key=key(),
    )

    assert attempts.count == 2
    assert await count_rows("transactions") == 2, await _dump()
    assert await balance_of(1) == 700, await _dump()
    assert await balance_of(2) == 300


async def test_a_committed_withdrawal_that_dies_is_not_posted_twice(
    harness, key, patched_posting
):
    async def commit_then_die(real, kwargs, attempts):
        result = await real(**kwargs)
        if attempts.count == 1:
            raise RuntimeError("died after committing, before journaling")
        return result

    await harness.client.service_call(
        deposit, arg=DepositCreate(amount=1000, user_id=1), idempotency_key=key()
    )
    attempts = patched_posting("post_withdraw", commit_then_die)

    result = await harness.client.service_call(
        withdraw, arg=WithdrawCreate(amount=100, user_id=1), idempotency_key=key()
    )

    assert attempts.count == 2
    assert await balance_of(1) == 900
    # PINNED QUIRK: the re-run took `post_withdraw`'s already-posted branch,
    # which reports the gross amount and a zero fee — so a retry changes the
    # answer the caller sees, even though the ledger is correct.
    assert (result.amount, result.fees) == (100, 0)


# --- the journal ------------------------------------------------------------


async def test_the_step_result_is_replayed_not_recomputed(
    replay_harness, key, patched_posting
):
    # `always_replay=True` tears the handler down and replays it from its
    # journal at every suspension point. If `ctx.run_typed` were not memoized,
    # the posting would run again on each replay and the counter would climb.
    async def passthrough(real, kwargs, attempts):
        return await real(**kwargs)

    attempts = patched_posting("post_deposit", passthrough)

    result = await replay_harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=key()
    )

    assert result.amount == 300
    assert attempts.count == 1
    assert await count_rows("transactions") == 1
    assert await count_rows("entries") == 3


async def test_a_terminal_error_stops_the_retry_loop(harness, key, patched_posting):
    async def passthrough(real, kwargs, attempts):
        return await real(**kwargs)

    attempts = patched_posting("post_deposit", passthrough)

    with pytest.raises(restate.HttpError):
        await asyncio.wait_for(
            harness.client.service_call(
                deposit,
                arg=DepositCreate(amount=300, user_id=UNSEEDED_USER),
                idempotency_key=key(),
            ),
            timeout=30,
        )

    # `_account_by_name` raised TerminalError, so there was no second attempt.
    assert attempts.count == 1
