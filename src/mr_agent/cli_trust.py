"""`mr-agent trust` and `mr-agent audit` commands."""
from __future__ import annotations

import json
import time

import typer

from mr_agent import config, trust
from mr_agent.cli_common import fail, known_secrets, locked, open_store, terminal_safe
from mr_agent.delivery import redact
from mr_agent.models import Category

trust_app = typer.Typer(help="Show per-category trust levels, or promote one.", invoke_without_command=True)


@trust_app.callback()
def show_trust(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is not None:
        return
    store = open_store()
    cfg = config.load()
    floor = cfg.autonomy_level if cfg else 1
    if floor > 1:
        typer.echo(f"autonomy_level = {floor} in config.toml: a category with no stored level starts at L{floor}.\n")
    typer.echo(f"{'CATEGORY':<16} {'LEVEL':<5} {'STREAK':<6} {'MRS':<4} {'AUTO':<5} {'CI GREEN':<9} MISSING FOR NEXT LEVEL")
    any_auto = False
    for category in Category:
        e = trust.eligibility(store, category.value)
        ci = e.stats.get("ci_green_rate")
        typer.echo(f"{category.value:<16} {'L' + str(trust.level(store, category.value, floor)):<5} "
                   f"{e.stats.get('streak', '-'):<6} {e.stats.get('mrs', '-'):<4} {e.stats.get('auto_delivered', '-'):<5} "
                   f"{'-' if ci is None else format(ci, '.0%'):<9} "
                   f"{'eligible: run `mr-agent trust promote ' + category.value + '`' if e.eligible else '; '.join(e.missing)}")
        any_auto = any_auto or bool(e.stats.get("auto_delivered"))
    if any_auto:
        typer.echo("\nAUTO = auto-delivered items: nobody reviewed them, so they are not counted toward promotion.")


@trust_app.command("promote")
@locked
def promote(category: str) -> None:
    """Raise a category by one level after you confirm. Only works when the evidence is sufficient."""
    try:
        cat = Category(category)
    except ValueError:
        fail(f"Unknown category {category!r}. Choose one of: {', '.join(c.value for c in Category)}")
    store = open_store()
    e = trust.eligibility(store, cat.value)
    if not e.eligible:
        fail(f"{cat.value} is not eligible for promotion: " + "; ".join(e.missing))
    typer.confirm(f"Promote {cat.value} from L{trust.level(store, cat.value)} to L{e.next_level}?", abort=True)
    try:
        new = trust.promote(store, cat.value)
    except trust.NotEligible as err:
        fail(str(err))
    typer.echo(f"{cat.value} is now L{new}.")


def audit(limit: int = typer.Option(50, "--limit", help="Number of newest entries to show.")) -> None:
    """Show the audit log, newest first, with known secrets redacted."""
    secrets = known_secrets()
    for e in reversed(open_store().audit_log()[-limit:] if limit > 0 else []):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e.pop("ts")))
        kind = e.pop("kind")
        typer.echo(redact(terminal_safe(f"{ts}  {kind:<22} {json.dumps(e, ensure_ascii=False)}"), secrets))
