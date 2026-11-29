"""`post_deposit`: the happy path, the fee split, step re-runs, and failures.

Deposit posts three entries in one DB transaction: the user's wallet is
credited the gross amount, `Card Processing Fees` is debited the fee, and
`Cash` is debited the rest. The fee is absorbed by the house, so the user is
credited the full amount they deposited.
"""

import pytest
from restate import TerminalError
from sqlalchemy.exc import IntegrityError

from app.db.postings import DEPOSIT_FEE_PERCENT, post_deposit
from app.models.transactions import DepositCreate
from tests.conftest import (
    CARD_FEES,
    CASH,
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


async def test_deposit_returns_the_posted_transaction(key):
    result = await post_deposit(DepositCreate(amount=300, user_id=1), key())

    assert result.transaction_id > 0
    assert result.user_account_id == await account_id_of(1)
    # The response carries the gross amount, not the net that reached Cash.
    assert result.amount == 300


async def test_deposit_splits_into_wallet_fee_and_cash(key):
    result = await post_deposit(DepositCreate(amount=300, user_id=1), key())

    entries = await entries_of(result.transaction_id)
    assert len(entries) == 3

    wallet = await entry_for_account(result.transaction_id, await account_id_of(1))
    fees = await entry_for_account(result.transaction_id, await house_account_id(CARD_FEES))
    cash = await entry_for_account(result.transaction_id, await house_account_id(CASH))

    # Wallet is a liability (credit-normal): crediting it increases what we owe.
    assert (wallet.direction.value, wallet.amount) == ("credit", 300)
    assert (fees.direction.value, fees.amount) == ("debit", 6)
    assert (cash.direction.value, cash.amount) == ("debit", 294)

    await assert_balanced(result.transaction_id)
    await assert_accounting_equation()


async def test_deposit_records_kind_and_idempotency_key(key):
    idempotency_key = key()
    result = await post_deposit(DepositCreate(amount=300, user_id=1), idempotency_key)

    from sqlalchemy import select

    from app.db.models import Transaction
    from app.db.session import session_scope

    async with session_scope() as session:
        row = (
            await session.execute(
                select(Transaction).where(Transaction.id == result.transaction_id)
            )
        ).scalar_one()
    assert row.kind.value == "deposit"
    assert row.idempotency_key == idempotency_key


async def test_deposit_credits_the_full_gross_amount(key):
    await post_deposit(DepositCreate(amount=300, user_id=1), key())
    # The 2% fee is the house's expense, so the user still sees 300.
    assert await balance_of(1) == 300


async def test_separate_deposits_accumulate(key):
    await post_deposit(DepositCreate(amount=300, user_id=1), key())
    await post_deposit(DepositCreate(amount=500, user_id=1), key())

    assert await balance_of(1) == 800
    assert await count_rows("transactions") == 2
    assert await count_rows("entries") == 6


@pytest.mark.parametrize(
    ("amount", "expected_fee", "expected_cash"),
    [
        (300, 6, 294),
        (150, 3, 147),
        (99, 1, 98),
        (50, 1, 49),  # the smallest amount that still produces a non-zero fee
        (10**15, 2 * 10**13, 10**15 - 2 * 10**13),  # BigInteger range
    ],
)
async def test_fee_is_floor_of_two_percent(key, amount, expected_fee, expected_cash):
    assert DEPOSIT_FEE_PERCENT == 2
    result = await post_deposit(DepositCreate(amount=amount, user_id=1), key())

    fees = await entry_for_account(result.transaction_id, await house_account_id(CARD_FEES))
    cash = await entry_for_account(result.transaction_id, await house_account_id(CASH))
    assert fees.amount == expected_fee
    assert cash.amount == expected_cash
    await assert_balanced(result.transaction_id)


# --- idempotency: a re-run of the `ctx.run_typed` step ----------------------


async def test_rerunning_the_step_does_not_post_twice(key):
    idempotency_key = key()
    first = await post_deposit(DepositCreate(amount=300, user_id=1), idempotency_key)
    second = await post_deposit(DepositCreate(amount=300, user_id=1), idempotency_key)

    assert second.transaction_id == first.transaction_id
    assert await count_rows("transactions") == 1
    assert await count_rows("entries") == 3
    assert await balance_of(1) == 300


async def test_rerun_response_matches_the_first(key):
    idempotency_key = key()
    first = await post_deposit(DepositCreate(amount=300, user_id=1), idempotency_key)
    second = await post_deposit(DepositCreate(amount=300, user_id=1), idempotency_key)

    # Unlike `post_withdraw`, deposit's replay path reconstructs the same
    # response the first run returned.
    assert second == first


async def test_different_keys_post_separately(key):
    first = await post_deposit(DepositCreate(amount=300, user_id=1), key())
    second = await post_deposit(DepositCreate(amount=300, user_id=1), key())

    assert first.transaction_id != second.transaction_id
    assert await balance_of(1) == 600


# --- failures ---------------------------------------------------------------


async def test_user_without_a_wallet_is_terminal(key):
    # A missing chart-of-accounts row cannot be fixed by retrying, so the
    # posting raises TerminalError and Restate fails the invocation.
    with pytest.raises(TerminalError) as exc:
        await post_deposit(DepositCreate(amount=300, user_id=UNSEEDED_USER), key())

    assert wallet_name(UNSEEDED_USER) in str(exc.value)
    assert await count_rows("transactions") == 0
    assert await count_rows("entries") == 0


@pytest.mark.parametrize("amount", [0, -100])
async def test_non_positive_amounts_fail_on_the_check_constraint(key, amount):
    # PINNED QUIRK: `DepositCreate.amount` has no `gt=0` validation, so the
    # amount reaches the DB and trips `ck_entries_amount_positive`. That is an
    # IntegrityError, *not* a TerminalError, so Restate retries it forever.
    with pytest.raises(IntegrityError) as exc:
        await post_deposit(DepositCreate(amount=amount, user_id=1), key())

    assert not isinstance(exc.value, TerminalError)
    assert "ck_entries_amount_positive" in str(exc.value)


async def test_amount_below_fifty_rolls_the_whole_posting_back(key):
    # PINNED QUIRK: 49 * 2 // 100 == 0, so the fee entry would be a zero-amount
    # row. The CHECK rejects it and the whole posting — transaction row
    # included — rolls back, which is also why the key stays reusable.
    idempotency_key = key()
    with pytest.raises(IntegrityError):
        await post_deposit(DepositCreate(amount=49, user_id=1), idempotency_key)

    assert await count_rows("transactions") == 0
    assert await count_rows("entries") == 0

    # The failed attempt left no trace, so the same key can be retried with a
    # workable amount.
    result = await post_deposit(DepositCreate(amount=50, user_id=1), idempotency_key)
    assert result.amount == 50
