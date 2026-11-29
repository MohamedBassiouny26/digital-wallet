"""`post_withdraw`: moving balance out of a wallet, charging a fee.

Three entries: the wallet is debited the gross amount, `Cash` is credited what
actually leaves the company, and `Fee Revenue` is credited the fee. Unlike a
deposit, the fee here is revenue rather than expense.

Two things diverge from the README and are pinned below: the fee rate used,
and the fact that the fee is deducted from the withdrawal rather than charged
on top of it.
"""

import pytest
from restate import TerminalError
from sqlalchemy.exc import IntegrityError

from app.db.postings import (
    DEPOSIT_FEE_PERCENT,
    WITHDRAWAL_FEE_PERCENT,
    post_deposit,
    post_withdraw,
)
from app.models.transactions import DepositCreate, WithdrawCreate
from tests.conftest import (
    CASH,
    FEE_REVENUE,
    UNSEEDED_USER,
    account_id_of,
    assert_accounting_equation,
    assert_balanced,
    balance_of,
    count_rows,
    entries_of,
    entry_for_account,
    house_account_id,
    wallet_name,
)

pytestmark = pytest.mark.db


async def fund(user_id: int, amount: int, key) -> None:
    await post_deposit(DepositCreate(amount=amount, user_id=user_id), key())


async def test_withdraw_returns_the_net_amount_and_the_fee(key):
    await fund(1, 1000, key)
    result = await post_withdraw(WithdrawCreate(amount=100, user_id=1), key())

    assert result.transaction_id > 0
    # PINNED QUIRK: `post_withdraw` computes its fee with DEPOSIT_FEE_PERCENT
    # (2%). WITHDRAWAL_FEE_PERCENT (1%) is declared but never used.
    assert (DEPOSIT_FEE_PERCENT, WITHDRAWAL_FEE_PERCENT) == (2, 1)
    assert result.fees == 2
    # The response reports the net that reaches the bank, not the gross.
    assert result.amount == 98


async def test_withdraw_splits_into_wallet_cash_and_revenue(key):
    await fund(1, 1000, key)
    result = await post_withdraw(WithdrawCreate(amount=100, user_id=1), key())

    entries = await entries_of(result.transaction_id)
    assert len(entries) == 3

    wallet = await entry_for_account(result.transaction_id, await account_id_of(1))
    cash = await entry_for_account(result.transaction_id, await house_account_id(CASH))
    revenue = await entry_for_account(
        result.transaction_id, await house_account_id(FEE_REVENUE)
    )

    assert (wallet.direction.value, wallet.amount) == ("debit", 100)
    assert (cash.direction.value, cash.amount) == ("credit", 98)
    assert (revenue.direction.value, revenue.amount) == ("credit", 2)

    await assert_balanced(result.transaction_id)
    await assert_accounting_equation()


async def test_fee_is_deducted_from_the_withdrawal_not_added_on_top(key):
    # PINNED QUIRK: the README's table charges the fee on top — withdrawing
    # 100 debits the wallet 102 and sends 100 to the bank. The code does the
    # opposite: it debits 100 and sends 98.
    await fund(1, 1000, key)
    await post_withdraw(WithdrawCreate(amount=100, user_id=1), key())

    assert await balance_of(1) == 900


@pytest.mark.parametrize(
    ("amount", "expected_fee", "expected_cash"),
    [
        (100, 2, 98),
        (250, 5, 245),
        (99, 1, 98),
        (50, 1, 49),  # the smallest withdrawal that produces a non-zero fee
    ],
)
async def test_fee_is_floor_of_two_percent(key, amount, expected_fee, expected_cash):
    await fund(1, 10_000, key)
    result = await post_withdraw(WithdrawCreate(amount=amount, user_id=1), key())

    cash = await entry_for_account(result.transaction_id, await house_account_id(CASH))
    revenue = await entry_for_account(
        result.transaction_id, await house_account_id(FEE_REVENUE)
    )
    assert revenue.amount == expected_fee
    assert cash.amount == expected_cash
    assert result.fees == expected_fee
    await assert_balanced(result.transaction_id)


# --- idempotency ------------------------------------------------------------


async def test_rerunning_the_step_does_not_withdraw_twice(key):
    await fund(1, 1000, key)
    idempotency_key = key()

    first = await post_withdraw(WithdrawCreate(amount=100, user_id=1), idempotency_key)
    second = await post_withdraw(WithdrawCreate(amount=100, user_id=1), idempotency_key)

    assert second.transaction_id == first.transaction_id
    assert await count_rows("transactions") == 2  # the funding deposit + this one
    assert len(await entries_of(first.transaction_id)) == 3
    assert await balance_of(1) == 900


async def test_rerun_response_reports_gross_and_a_zero_fee(key):
    # PINNED QUIRK: the two return paths disagree. A first run reports the net
    # amount and the real fee; the already-posted path reports the gross
    # amount and fees=0. A caller that retries sees a different answer for the
    # same transaction.
    await fund(1, 1000, key)
    idempotency_key = key()

    first = await post_withdraw(WithdrawCreate(amount=100, user_id=1), idempotency_key)
    second = await post_withdraw(WithdrawCreate(amount=100, user_id=1), idempotency_key)

    assert (first.amount, first.fees) == (98, 2)
    assert (second.amount, second.fees) == (100, 0)
    assert second != first


# --- pinned behaviour that contradicts the README ---------------------------


async def test_withdrawal_exceeding_the_balance_succeeds(key):
    # PINNED QUIRK: README invariant 3 again — no balance is read before
    # posting, so the wallet simply goes negative.
    await fund(1, 100, key)
    await post_withdraw(WithdrawCreate(amount=500, user_id=1), key())

    assert await balance_of(1) == -400


async def test_withdrawal_from_an_empty_wallet_succeeds(key):
    await post_withdraw(WithdrawCreate(amount=100, user_id=1), key())

    assert await balance_of(1) == -100


# --- failures ---------------------------------------------------------------


async def test_user_without_a_wallet_is_terminal(key):
    with pytest.raises(TerminalError) as exc:
        await post_withdraw(WithdrawCreate(amount=100, user_id=UNSEEDED_USER), key())

    assert wallet_name(UNSEEDED_USER) in str(exc.value)
    assert await count_rows("transactions") == 0
    assert await count_rows("entries") == 0


async def test_amount_below_fifty_rolls_the_whole_posting_back(key):
    # PINNED QUIRK: 49 * 2 // 100 == 0, so the Fee Revenue entry is rejected by
    # `ck_entries_amount_positive` and the wallet and Cash entries roll back
    # with it. Retryable, so Restate would retry this forever.
    await fund(1, 1000, key)
    with pytest.raises(IntegrityError) as exc:
        await post_withdraw(WithdrawCreate(amount=49, user_id=1), key())

    assert not isinstance(exc.value, TerminalError)
    assert "ck_entries_amount_positive" in str(exc.value)
    assert await balance_of(1) == 1000


@pytest.mark.parametrize("amount", [0, -100])
async def test_non_positive_amounts_fail_on_the_check_constraint(key, amount):
    await fund(1, 1000, key)
    with pytest.raises(IntegrityError) as exc:
        await post_withdraw(WithdrawCreate(amount=amount, user_id=1), key())

    assert not isinstance(exc.value, TerminalError)
    assert await balance_of(1) == 1000
