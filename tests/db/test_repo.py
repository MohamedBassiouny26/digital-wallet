"""`app.db.repo`: the query layer the postings are built from.

The one function worth testing on its own is `create_transaction` — its
ON CONFLICT DO NOTHING is what turns an at-least-once `ctx.run_typed` re-run
into a no-op, and every idempotency guarantee in this service rests on it.
"""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from app.db.models import Entry
from app.db.repo import (
    create_entry,
    create_transaction,
    get_deposits_processing_accounts_by_user_id,
    get_transaction_id_by_idempotency_key,
    get_users_accounts,
    get_withdrawal_accounts,
)
from app.db.seed import seed_accounts
from app.db.session import session_scope
from app.models.entry import EntryCreate
from app.models.ledger import Side
from app.models.transactions import TransactionCreate, TransactionKind
from tests.conftest import (
    CARD_FEES,
    CASH,
    FEE_REVENUE,
    SEEDED_USERS,
    UNSEEDED_USER,
    account_id_of,
    wallet_name,
)

pytestmark = pytest.mark.db


def _transaction(idempotency_key: str) -> TransactionCreate:
    return TransactionCreate(
        amount=100,
        user_id=1,
        kind=TransactionKind.DEPOSIT,
        idempotency_key=idempotency_key,
    )


async def test_create_transaction_returns_an_id(key):
    async with session_scope() as session:
        transaction_id = await create_transaction(session, _transaction(key()))

    assert isinstance(transaction_id, int)


async def test_create_transaction_returns_none_on_a_duplicate_key(key):
    idempotency_key = key()
    async with session_scope() as session:
        first = await create_transaction(session, _transaction(idempotency_key))
    async with session_scope() as session:
        second = await create_transaction(session, _transaction(idempotency_key))

    assert isinstance(first, int)
    # ON CONFLICT DO NOTHING: no row inserted, no error raised.
    assert second is None


async def test_lookup_by_idempotency_key(key):
    idempotency_key = key()
    async with session_scope() as session:
        transaction_id = await create_transaction(session, _transaction(idempotency_key))

    async with session_scope() as session:
        found = await get_transaction_id_by_idempotency_key(session, idempotency_key)

    assert found == transaction_id


async def test_lookup_of_an_unknown_key_raises(key):
    async with session_scope() as session:
        with pytest.raises(NoResultFound):
            await get_transaction_id_by_idempotency_key(session, key())


async def test_deposit_accounts_are_wallet_cash_and_card_fees():
    async with session_scope() as session:
        accounts = await get_deposits_processing_accounts_by_user_id(session, 1)

    assert {a.name for a in accounts} == {wallet_name(1), CASH, CARD_FEES}


async def test_withdrawal_accounts_are_wallet_cash_and_fee_revenue():
    async with session_scope() as session:
        accounts = await get_withdrawal_accounts(session, 1)

    assert {a.name for a in accounts} == {wallet_name(1), CASH, FEE_REVENUE}


async def test_deposit_accounts_omit_the_wallet_for_an_unknown_user():
    # This is what makes `_account_by_name` raise TerminalError upstream.
    async with session_scope() as session:
        accounts = await get_deposits_processing_accounts_by_user_id(
            session, UNSEEDED_USER
        )

    assert {a.name for a in accounts} == {CASH, CARD_FEES}


async def test_users_accounts_returns_one_row_per_user():
    async with session_scope() as session:
        both = await get_users_accounts(session, [1, 2])
        # A self-transfer passes the same id twice and gets a single account back.
        same = await get_users_accounts(session, [1, 1])

    assert {a.name for a in both} == {wallet_name(1), wallet_name(2)}
    assert len(same) == 1


async def test_create_entry_persists_the_row(key):
    async with session_scope() as session:
        transaction_id = await create_transaction(session, _transaction(key()))
        assert transaction_id is not None
        account_id = await account_id_of(1)
        response = await create_entry(
            session,
            EntryCreate(
                transaction_id=transaction_id,
                account_id=account_id,
                side=Side.CREDIT,
                amount=100,
            ),
        )

    assert response.id > 0
    assert (response.account_id, response.side, response.amount) == (
        account_id,
        Side.CREDIT,
        100,
    )

    async with session_scope() as session:
        row = (
            await session.execute(select(Entry).where(Entry.id == response.id))
        ).scalar_one()
    assert row.direction.value == "credit"
    assert row.amount == 100


async def test_seed_accounts_is_idempotent():
    async with session_scope() as session:
        added = await seed_accounts(session, first_user_id=1, last_user_id=SEEDED_USERS)

    # The session-scoped fixture already seeded these.
    assert added == []
