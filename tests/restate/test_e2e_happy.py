"""The services end to end: ingress -> handler -> ctx.run_typed -> Postgres."""

import pytest

from app.accounts_service import get_balance
from app.health import ping
from app.models.account import AccountBalance
from app.models.transactions import DepositCreate, TransferCreate, WithdrawCreate
from app.transaction_service import deposit, transfer, withdraw
from tests.conftest import (
    CARD_FEES,
    CASH,
    FEE_REVENUE,
    account_id_of,
    assert_accounting_equation,
    assert_balanced,
    count_rows,
    house_account_id,
    signed_balance,
)

pytestmark = pytest.mark.e2e


async def test_health_handler_is_registered(harness):
    assert await harness.client.service_call(ping, arg=None) == "ok"


async def test_deposit_through_the_ingress(harness, key):
    result = await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=key()
    )

    assert result.amount == 300
    assert result.user_account_id == await account_id_of(1)
    # The durable step really did write to Postgres.
    assert await count_rows("transactions") == 1
    assert await count_rows("entries") == 3
    await assert_balanced(result.transaction_id)


async def test_get_balance_through_the_ingress(harness, key):
    await harness.client.service_call(
        deposit, arg=DepositCreate(amount=300, user_id=1), idempotency_key=key()
    )

    result = await harness.client.service_call(get_balance, arg=1)

    assert isinstance(result, AccountBalance)
    assert result.balance == 300
    assert result.id == await account_id_of(1)


async def test_balance_of_an_untouched_wallet_is_zero(harness):
    assert (await harness.client.service_call(get_balance, arg=4)).balance == 0


async def test_full_journey_keeps_the_ledger_consistent(harness, key):
    await harness.client.service_call(
        deposit, arg=DepositCreate(amount=1000, user_id=1), idempotency_key=key()
    )
    await harness.client.service_call(
        transfer,
        arg=TransferCreate(amount=300, from_user_id=1, to_user_id=2),
        idempotency_key=key(),
    )
    result = await harness.client.service_call(
        withdraw, arg=WithdrawCreate(amount=200, user_id=1), idempotency_key=key()
    )

    assert (await harness.client.service_call(get_balance, arg=1)).balance == 500
    assert (await harness.client.service_call(get_balance, arg=2)).balance == 300

    # The house side: 980 came in (1000 less the 20 card fee we absorbed) and
    # 196 went out (200 less the 4 we kept as revenue).
    assert await signed_balance(await house_account_id(CASH)) == 980 - 196
    assert await signed_balance(await house_account_id(CARD_FEES)) == 20
    assert await signed_balance(await house_account_id(FEE_REVENUE)) == 4
    assert result.fees == 4

    await assert_accounting_equation()


async def test_full_journey_survives_forced_replay(replay_harness, key):
    # `always_replay=True` tears the handler down and replays it from the
    # journal at every suspension point. Identical results here is the real
    # proof the handlers are replay-safe.
    await replay_harness.client.service_call(
        deposit, arg=DepositCreate(amount=1000, user_id=1), idempotency_key=key()
    )
    await replay_harness.client.service_call(
        transfer,
        arg=TransferCreate(amount=300, from_user_id=1, to_user_id=2),
        idempotency_key=key(),
    )
    await replay_harness.client.service_call(
        withdraw, arg=WithdrawCreate(amount=200, user_id=1), idempotency_key=key()
    )

    assert (await replay_harness.client.service_call(get_balance, arg=1)).balance == 500
    assert await count_rows("transactions") == 3
    assert await count_rows("entries") == 8  # 3 + 2 + 3
    await assert_accounting_equation()
