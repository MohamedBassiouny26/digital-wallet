# Tests

Two layers, matching the two things that can break in this service: the ledger
arithmetic, and the durable-execution behaviour around it.

| Layer | Marker | Needs | What it covers |
|---|---|---|---|
| `tests/db/` | `db` | Postgres | the postings and queries, called directly: entries, balances, fees, idempotency, constraint failures |
| `tests/restate/` | `e2e` | Postgres + Docker | the real ingress, journal and retry loop: replay safety, idempotency keys, terminal vs retryable errors, commit-then-die |

## Running them

```bash
docker compose up -d postgres          # the test DB lives on the same server
pip install -r requirements-dev.txt

pytest -m db                           # fast, no Docker beyond Postgres
pytest -m e2e                          # pulls restatedev/restate:1.8 on first run
pytest                                 # everything
```

The suite uses its own database (`wallet_test` by default) and creates it on
first run, so it never touches the dev ledger. Point it elsewhere with
`TEST_DATABASE_URL`.

The e2e layer boots a Restate container per harness fixture via
`restate.create_test_harness`, serves the ASGI app on a random local port and
registers it. Three harnesses exist because the interesting behaviour is
server configuration: the default one, one with `always_replay=True` (forces a
journal replay at every suspension point), and one with `disable_retries=True`
(so a retryable failure surfaces instead of hanging).

## Pinned behaviour

Per the brief, these tests encode what the code does **today**, so the suite is
green and regressions get caught. Several of those behaviours disagree with the
product README. Each has a test with a `PINNED QUIRK` comment naming the
divergence, so they are documented rather than silently frozen.

| # | Behaviour | Where | Pinned by |
|---|---|---|---|
| 1 | No overdraft check anywhere — a transfer or withdrawal happily drives a wallet negative (README invariant 3) | `app/db/postings.py` | `test_transfer.py::test_transfer_from_an_empty_wallet_succeeds`, `test_withdraw.py::test_withdrawal_exceeding_the_balance_succeeds` |
| 2 | `post_withdraw` charges `DEPOSIT_FEE_PERCENT` (2%); `WITHDRAWAL_FEE_PERCENT` (1%) is declared and never used | `app/db/postings.py:215` | `test_withdraw.py::test_withdraw_returns_the_net_amount_and_the_fee` |
| 3 | The withdrawal fee is deducted (debit 100 → 98 out, 2 revenue), not charged on top as the README table shows | `app/db/postings.py` | `test_withdraw.py::test_fee_is_deducted_from_the_withdrawal_not_added_on_top` |
| 4 | `post_withdraw`'s already-posted branch returns the gross amount and `fees=0`, disagreeing with the first run's `(net, fee)` | `app/db/postings.py:238` | `test_withdraw.py::test_rerun_response_reports_gross_and_a_zero_fee`, `test_retries.py::test_a_committed_withdrawal_that_dies_is_not_posted_twice` |
| 5 | An amount below 50 makes the fee 0, which violates `ck_entries_amount_positive` and rolls the whole posting back | `app/db/postings.py`, `app/db/models.py:79` | `test_deposit.py::test_amount_below_fifty_rolls_the_whole_posting_back` |
| 6 | Amounts have no validation; zero and negative reach the DB and fail as a **retryable** error, so the invocation retries forever instead of failing the caller | `app/models/transactions.py` | `test_errors.py::test_zero_amount_retries_instead_of_failing` |
| 7 | `get_user_balance` ends in `.one()`, so a user with no wallet raises `NoResultFound` — retryable, not terminal | `app/db/repo.py:130` | `test_balance.py::test_user_without_an_account_raises_a_retryable_error` |
| 8 | A self-transfer posts a debit and a credit to the same wallet and nets to zero | `app/db/postings.py` | `test_transfer.py::test_self_transfer_posts_two_entries_and_nets_to_zero` |
| 9 | No `SELECT ... FOR UPDATE`, so concurrent transfers from one wallet both commit and overdraw it | `app/db/postings.py` | `test_transfer.py::test_concurrent_transfers_from_one_wallet_both_commit` |
| 10 | `_idempotency_key` reads an `idempotency-key` request header that never arrives — Restate claims that header at the ingress and does not forward it, in either casing, so the handler always falls back to `ctx.uuid()` | `app/transaction_service.py:16` | `test_idempotency.py::test_the_key_header_is_consumed_by_restate_not_the_handler` |

Quirk 10 is worth reading twice: the fallback is not a bug in itself, because
`ctx.uuid()` is journaled and therefore stable across the retries of one
invocation — which is exactly what the ON CONFLICT dedup needs. But a caller
cannot supply its own ledger key through that header, as the code suggests.

## The tests that matter most

`tests/restate/test_retries.py::test_a_committed_step_that_dies_before_journaling_does_not_post_twice`
is the one the whole design rests on. `ctx.run` is at-least-once: a step can
commit its DB transaction and still be re-run, because the process may die
after the commit but before Restate journals the result. The test forces
exactly that — commit, then raise — and asserts the retry finds the existing
row and posts nothing new. Transfer and withdrawal have the same test.

## Notes

- `tests/conftest.py` hands out one SQLAlchemy sessionmaker per event loop. The
  harness serves the app on its own thread and loop, and the `lru_cache`d
  engine in `app.db.session` would otherwise be shared across loops, which
  asyncpg does not allow.
- Ryuk, testcontainers' reaper, is disabled: it bind-mounts the docker socket,
  which Docker Desktop's per-user socket path refuses. The harness stops its own
  container on exit.
- `DockerClient.port` is wrapped with a short retry, because Docker Desktop
  publishes a port mapping a beat after the container starts and testcontainers
  asks for it immediately.
