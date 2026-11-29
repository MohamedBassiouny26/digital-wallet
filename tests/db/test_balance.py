"""`read_user_balance` / `get_user_balance`: summing entries into a balance.

Entries are append-only, so there is no stored balance column — the balance is
recomputed from the entries each time, adding amounts on the account's normal
side and subtracting the other side.
"""

import pytest
from restate import TerminalError
from sqlalchemy.exc import NoResultFound

from app.db.postings import (
    post_deposit,
    post_transfer,
    post_withdraw,
    read_user_balance,
)
from app.models.account import AccountBalance
from app.models.transactions import DepositCreate, TransferCreate, WithdrawCreate
from tests.conftest import UNSEEDED_USER, account_id_of

pytestmark = pytest.mark.db


async def test_wallet_with_no_entries_reads_zero():
    # The outer join plus COALESCE is what keeps this 0 rather than NULL.
    result = await read_user_balance(1)

    assert isinstance(result, AccountBalance)
    assert result.balance == 0
    assert result.id == await account_id_of(1)


async def test_credits_add_and_debits_subtract(key):
    # Wallets are credit-normal, so a deposit (credit) adds and a withdrawal
    # (debit) subtracts.
    await post_deposit(DepositCreate(amount=1000, user_id=1), key())
    assert (await read_user_balance(1)).balance == 1000

    await post_withdraw(WithdrawCreate(amount=200, user_id=1), key())
    assert (await read_user_balance(1)).balance == 800


async def test_balance_after_a_full_journey(key):
    await post_deposit(DepositCreate(amount=1000, user_id=1), key())
    await post_transfer(TransferCreate(amount=300, from_user_id=1, to_user_id=2), key())
    await post_withdraw(WithdrawCreate(amount=200, user_id=1), key())

    # 1000 credited, 300 transferred out, 200 withdrawn (fee deducted from the
    # 200, so the wallet is debited the gross).
    assert (await read_user_balance(1)).balance == 500
    assert (await read_user_balance(2)).balance == 300


async def test_balance_is_stable_across_reads(key):
    await post_deposit(DepositCreate(amount=1000, user_id=1), key())

    assert await read_user_balance(1) == await read_user_balance(1)


async def test_user_without_an_account_raises_a_retryable_error():
    # PINNED QUIRK: `get_user_balance` ends in `.one()`, so a user with no
    # wallet row raises NoResultFound rather than a TerminalError. Behind
    # `ctx.run_typed("read-balance", ...)` that is a retryable failure, so the
    # invocation retries forever instead of failing the caller.
    with pytest.raises(NoResultFound) as exc:
        await read_user_balance(UNSEEDED_USER)

    assert not isinstance(exc.value, TerminalError)
