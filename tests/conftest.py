from __future__ import annotations

import pytest

from mnemosyne.store import Store


@pytest.fixture
async def store(tmp_path):
    store = Store(tmp_path / "test.db")
    await store.open()
    try:
        yield store
    finally:
        await store.close()


@pytest.fixture
def broadcasts():
    """Collects everything the app would have pushed to the UI."""
    sent: list[dict] = []

    async def broadcast(message: dict) -> None:
        sent.append(message)

    broadcast.sent = sent
    return broadcast
