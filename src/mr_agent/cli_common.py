"""Helpers shared by the CLI command modules."""
from __future__ import annotations

from typing import NoReturn

import typer

from mr_agent import config
from mr_agent.models import WorkItem
from mr_agent.store import Store


def fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(1)


def open_store() -> Store:
    return Store(config.home() / "state.db")


def get_item(store: Store, item_id: int) -> WorkItem:
    try:
        return store.get(item_id)
    except KeyError:
        fail(f"No item {item_id}. Run `mr-agent queue` to see the items waiting for you.")
