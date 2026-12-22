"""The engine's record types, and rebuilding its state from them (spec §5.4,
v3.14; phase PC.4b).

Two record types:

- ``engine_change``: state changes made by the engine itself -- sizing a
  target, a stop move rejected, a consumed target cleared, a budget set, a
  note -- as a list of effects.
- ``venue_event``: one numbered venue event (a fill, a stop-out, a
  rejection), the effects it had on the engine's state, and the cursor after
  it -- ONE record, so none can be saved without the others (operator,
  2026-12-22).

An effect is what `PositionBook` or `StopAccounts` reported to its journal:
the state of one symbol, ticket or order budget after a change, or a
stop-out. Rebuilding replays the effects in order into a fresh book and
fresh accounts. Nothing here is connected to the run loop yet (PC.4c).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple

from engine.core.portfolio import PortfolioView
from engine.core.positions import PositionBook
from engine.core.stop_accounts import StopAccounts
from engine.core.types import PositionMode
from engine.persistence.state_store import CorruptStoreError, Record

ENGINE_CHANGE = "engine_change"
VENUE_EVENT = "venue_event"


def engine_change(effects: Sequence[Mapping[str, Any]]) -> tuple[str, dict[str, Any]]:
    """A record of the engine's own state changes: (type, data) for append."""
    return ENGINE_CHANGE, {"effects": [dict(effect) for effect in effects]}


def venue_event(
    cursor: int, event: Mapping[str, Any], effects: Sequence[Mapping[str, Any]]
) -> tuple[str, dict[str, Any]]:
    """A venue event, its effects and the new cursor, as ONE record."""
    return VENUE_EVENT, {
        "cursor": cursor,
        "event": dict(event),
        "effects": [dict(effect) for effect in effects],
    }


class Rebuilt(NamedTuple):
    book: PositionBook
    accounts: StopAccounts
    cursor: int  # the last venue event applied; 0 if none


def rebuild(
    records: Iterable[Record],
    *,
    portfolio: PortfolioView,
    position_mode: PositionMode,
    contract_sizes: Mapping[str, Decimal],
) -> Rebuilt:
    """A book and stop accounts as the records leave them, built fresh, and
    the last venue cursor. Each venue event's cursor must be exactly one more
    than the last, starting at 1 (operator, 2026-12-22): a repeat would apply
    an event twice, a gap would skip one, and a step back means the records
    are out of order -- each halts."""
    book = PositionBook(portfolio, position_mode)
    accounts = StopAccounts(contract_sizes)
    cursor = 0
    for record in records:
        if record.type not in (ENGINE_CHANGE, VENUE_EVENT):
            raise ValueError(f"record {record.seq}: unknown record type {record.type!r}")
        if record.type == VENUE_EVENT:
            if record.data["cursor"] != cursor + 1:
                raise CorruptStoreError(
                    f"record {record.seq}: venue cursor {record.data['cursor']} after "
                    f"{cursor}; each venue event must be exactly the next one"
                )
            cursor = record.data["cursor"]
        for effect in record.data["effects"]:
            op = str(effect.get("op", ""))
            if op.startswith("book."):
                book.apply_effect(effect)
            elif op.startswith("accounts."):
                accounts.apply_effect(effect)
            else:
                raise ValueError(f"record {record.seq}: unknown effect {op!r}")
    return Rebuilt(book, accounts, cursor)
