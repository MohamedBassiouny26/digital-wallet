"""Restate harness fixtures.

`create_test_harness` boots a `restatedev/restate` container, serves
`app.__main__.app` on a random local port, registers it as a deployment, and
hands back a typed ingress client. These tests therefore exercise the real
thing: the journal, retries, suspensions and the ingress HTTP contract.

Three harnesses, because the interesting behaviour lives in the server config:

- `harness`        — defaults; what production looks like.
- `replay_harness` — `always_replay=True`: the handler is torn down and
                     replayed from its journal at every suspension point, which
                     is how `ctx.run_typed` memoization gets proven.
- `noretry_harness`— `disable_retries=True`: a retryable failure kills the
                     invocation on the first attempt instead of hanging while
                     Restate backs off.
"""

import os
import time
from collections.abc import AsyncIterator

import pytest

# Ryuk, testcontainers' reaper sidecar, bind-mounts the docker socket, which
# Docker Desktop's per-user socket path refuses. The harness stops its own
# container on exit, so the reaper is not needed here.
os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

import restate
from testcontainers.core.docker_client import DockerClient

from app.__main__ import app

# Match the version docker-compose pins, so tests and `docker compose up` agree.
RESTATE_IMAGE = "docker.io/restatedev/restate:1.8"


def _port_with_retry(original):
    """Docker Desktop publishes a port mapping a beat after the container runs.

    testcontainers asks for it immediately and raises `ConnectionError` when it
    is not there yet, which makes every harness startup a coin flip. Retry for
    a few seconds instead.
    """

    def port(self, container_id: str, port_number: int) -> str:
        deadline = time.monotonic() + 15
        while True:
            try:
                return original(self, container_id, port_number)
            except ConnectionError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.25)

    return port


DockerClient.port = _port_with_retry(DockerClient.port)  # type: ignore[method-assign]

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="session")
async def harness(seeded_accounts: None) -> AsyncIterator[restate.HarnessEnvironment]:
    async with restate.create_test_harness(app, restate_image=RESTATE_IMAGE) as env:
        yield env


@pytest.fixture(scope="session")
async def replay_harness(
    seeded_accounts: None,
) -> AsyncIterator[restate.HarnessEnvironment]:
    async with restate.create_test_harness(
        app, restate_image=RESTATE_IMAGE, always_replay=True
    ) as env:
        yield env


@pytest.fixture(scope="session")
async def noretry_harness(
    seeded_accounts: None,
) -> AsyncIterator[restate.HarnessEnvironment]:
    async with restate.create_test_harness(
        app, restate_image=RESTATE_IMAGE, disable_retries=True
    ) as env:
        yield env


async def invocation_status(
    harness: restate.HarnessEnvironment, invocation_id: str
) -> int:
    """HTTP status of an invocation's output: 470 while it is still running."""
    import httpx

    async with httpx.AsyncClient(base_url=harness.ingress_url) as client:
        response = await client.get(
            f"/restate/invocation/{invocation_id}/output", timeout=30
        )
    return response.status_code


async def kill_invocation(
    harness: restate.HarnessEnvironment, invocation_id: str
) -> None:
    """Stop an invocation that would otherwise retry for the rest of the session.

    A retryable failure never gives up on its own, and a handler left looping
    keeps calling the posting function — which would corrupt the attempt
    counters in `test_retries.py`.
    """
    import httpx

    async with httpx.AsyncClient(base_url=harness.admin_api_url) as client:
        response = await client.delete(
            f"/invocations/{invocation_id}?mode=kill", timeout=30
        )
    assert response.status_code in (200, 202), response.text
