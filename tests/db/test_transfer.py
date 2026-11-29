"""`post_transfer`: moving balance between two wallets.

A transfer is the simplest posting — two entries, no fee, no house account.
It is also where the README's application rules are least implemented: there
is no overdraft check and no `SELECT ... FOR UPDATE`, and the tests below pin
that down rather than assert the rule.
"""

import asyncio

import pytest
from restate import TerminalError
from sqlalchemy.exc import IntegrityError

from app.db.postings import post_deposit, post_transfer
from app.models.transactions import DepositCreate, TransferCreate
from tests.conftest import (
    UNSEEDED_USER,
    account_id_of,
    assert_accounting_equation,
    assert_balanced,
    balance_of,
    count_rows,
    entries_of,
    entry_for_account,
    wallet_name,
)

pytestmark = pytest.mark.db


async def fund(user_id: int, amount: int, key) -> None:
    await post_deposit(DepositCreate(amount=amount, user_id=user_id), key())


async def test_transfer_returns_both_accounts(key):
    await fund(1, 1000, key)
    result = await post_transfer(
        TransferCreate(amount=100, from_user_id=1, to_user_id=2), key()
    )

    assert result.transaction_id > 0
    assert result.from_user_account_id == await account_id_of(1)
    assert result.to_user_account_id == await account_id_of(2)
    assert result.amount == 100


async def test_transfer_debits_the_sender_and_credits_the_recipient(key):
    await fund(1, 1000, key)
    result = await post_transfer(
        TransferCreate(amount=100, from_user_id=1, to_user_id=2), key()
    )

    entries = await entries_of(result.transaction_id)
    assert len(entries) == 2

    sender = await entry_for_account(result.transaction_id, await account_id_of(1))
    recipient = await entry_for_account(result.transaction_id, await account_id_of(2))
    # Wallets are credit-normal: debiting reduces what we owe the sender.
    assert (sender.direction.value, sender.amount) == ("debit", 100)
    assert (recipient.direction.value, recipient.amount) == ("credit", 100)

    await assert_balanced(result.transaction_id)


async def test_transfer_moves_the_balance(key):
    await fund(1, 1000, key)
    await post_transfer(TransferCreate(amount=100, from_user_id=1, to_user_id=2), key())

    assert await balance_of(1) == 900
    assert await balance_of(2) == 100
    # No cash left the company, so the equation still holds.
    await assert_accounting_equation()


# --- idempotency ------------------------------------------------------------


async def test_rerunning_the_step_does_not_transfer_twice(key):
    await fund(1, 1000, key)
    idempotency_key = key()

    first = await post_transfer(
        TransferCreate(amount=100, from_user_id=1, to_user_id=2), idempotency_key
    )
    second = await post_transfer(
        TransferCreate(amount=100, from_user_id=1, to_user_id=2), idempotency_key
    )

    assert second == first
    assert await count_rows("transactions") == 2  # the funding deposit + this one
    assert await balance_of(1) == 900
    assert await balance_of(2) == 100


# --- pinned behaviour that contradicts the README ---------------------------


async def test_transfer_from_an_empty_wallet_succeeds(key):
    # PINNED QUIRK: README invariant 3 says no user wallet goes negative, but
    # `post_transfer` never reads the sender's balance.
    result = await post_transfer(
        TransferCreate(amount=100, from_user_id=1, to_user_id=2), key()
    )

    assert result.amount == 100
    assert await balance_of(1) == -100
    assert await balance_of(2) == 100


async def test_transfer_exceeding_the_balance_succeeds(key):
    # PINNED QUIRK: same missing overdraft check, with funds partially present.
    await fund(1, 100, key)
    await post_transfer(TransferCreate(amount=500, from_user_id=1, to_user_id=2), key())

    assert await balance_of(1) == -400


async def test_self_transfer_posts_two_entries_and_nets_to_zero(key):
    # PINNED QUIRK: nothing rejects from == to. `get_users_accounts` returns a
    # single row and both lookups resolve it, so the wallet is debited and
    # credited the same amount.
    await fund(1, 1000, key)
    result = await post_transfer(
        TransferCreate(amount=100, from_user_id=1, to_user_id=1), key()
    )

    assert result.from_user_account_id == result.to_user_account_id
    assert len(await entries_of(result.transaction_id)) == 2
    assert await balance_of(1) == 1000
    await assert_balanced(result.transaction_id)


async def test_concurrent_transfers_from_one_wallet_both_commit(key):
    # PINNED QUIRK: the README calls for `SELECT ... FOR UPDATE` on the
    # sender's wallet. Without it, two concurrent transfers of the full
    # balance both succeed and overdraw the account.
    await fund(1, 100, key)

    results = await asyncio.gather(
        post_transfer(TransferCreate(amount=100, from_user_id=1, to_user_id=2), key()),
        post_transfer(TransferCreate(amount=100, from_user_id=1, to_user_id=3), key()),
    )

    assert all(r.amount == 100 for r in results)
    assert await balance_of(1) == -100
    assert await balance_of(2) == 100
    assert await balance_of(3) == 100


# --- failures ---------------------------------------------------------------


async def test_unknown_sender_is_terminal(key):
    with pytest.raises(TerminalError) as exc:
        await post_transfer(
            TransferCreate(amount=100, from_user_id=UNSEEDED_USER, to_user_id=2), key()
        )

    assert wallet_name(UNSEEDED_USER) in str(exc.value)
    assert await count_rows("transactions") == 0


async def test_unknown_recipient_is_terminal(key):
    await fund(1, 1000, key)
    with pytest.raises(TerminalError) as exc:
        await post_transfer(
            TransferCreate(amount=100, from_user_id=1, to_user_id=UNSEEDED_USER), key()
        )

    assert wallet_name(UNSEEDED_USER) in str(exc.value)
    assert await balance_of(1) == 1000


@pytest.mark.parametrize("amount", [0, -100])
async def test_non_positive_amounts_fail_on_the_check_constraint(key, amount):
    # PINNED QUIRK: retryable IntegrityError, not TerminalError — Restate will
    # retry this invocation indefinitely.
    await fund(1, 1000, key)
    with pytest.raises(IntegrityError) as exc:
        await post_transfer(
            TransferCreate(amount=amount, from_user_id=1, to_user_id=2), key()
        )

    assert not isinstance(exc.value, TerminalError)
    assert await balance_of(1) == 1000
    assert await balance_of(2) == 0
