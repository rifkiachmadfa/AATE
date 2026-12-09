"""Adopt a manual close (M8f): reconcile the local ledger after the operator closed a position by
hand on the exchange.

Without this, the next start is refused (local state != exchange) and the only way out was to
archive the whole state directory. This is the narrow, audited alternative. It is a DRY RUN
unless ``confirm`` is set, and it refuses (fail-closed, changes nothing) unless ALL hold:

- the bot is not running (heartbeat missing/stale),
- the key has no withdrawal permission,
- the exchange has NO open order on any pilot pair,
- the base balance of every pilot pair is dust (below the exchange minimum order),
- there is at least one non-closed local position to adopt.

On confirm: back up ``execution.db``, mark each such position CLOSED with
``ExitReason.MANUAL`` (stop and target untouched), append ``adoptions.jsonl`` and an alert, and
HALT (``manual:adopt``) so the next start cannot open entries until the operator runs ``resume``.
It never sends an order. The PnL of the manual sale is NOT in the ledger (limitation, flagged by
the evaluator), and the re-entry lock does not know about the manual exit.
"""

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from aate.domain.errors import AateError, ExchangeError
from aate.domain.market import Pair, PairRules
from aate.exchange.private_source import PrivateReadSource, assert_no_withdraw_permission
from aate.execution.positions import ExitReason, Position, PositionState
from aate.execution.store import SqliteExecutionStore
from aate.live.guard import HaltController
from aate.live.ops import Alert, FileAlertSink, check_heartbeat


@dataclass(frozen=True)
class AdoptionResult:
    adopted: tuple[str, ...]  # position ids
    issues: tuple[str, ...]  # non-empty => nothing was changed
    applied: bool
    backup: str | None = None

    @property
    def ok(self) -> bool:
        return not self.issues


def _backup(src: Path, dest_dir: Path, now: datetime) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"execution_{now.strftime('%Y%m%dT%H%M%SZ')}.db"
    if dest.exists():
        raise FileExistsError(str(dest))
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return dest


def adopt_manual_close(
    *,
    state_dir: Path,
    reader: PrivateReadSource,
    pairs: Sequence[Pair],
    rules: Mapping[str, PairRules],
    now: datetime,
    heartbeat_stale_seconds: Decimal,
    quantity_tolerance: Decimal,
    reason: str,
    confirm: bool,
) -> AdoptionResult:
    issues: list[str] = []
    beat = check_heartbeat(state_dir / "heartbeat.json", now, heartbeat_stale_seconds)
    if beat.ok:
        return AdoptionResult((), ("the bot looks alive (fresh heartbeat): stop it first",), False)
    if not reason.strip():
        return AdoptionResult((), ("a non-empty --reason is required for the audit trail",), False)
    db = state_dir / "execution.db"
    if not db.exists():
        return AdoptionResult((), ("no execution.db in state_dir: nothing to adopt",), False)

    try:
        account = reader.get_account()
        assert_no_withdraw_permission(account)
    except (ExchangeError, AateError) as exc:
        return AdoptionResult((), (f"account check failed: {type(exc).__name__}: {exc}",), False)
    balances: dict[str, str] = {}
    for pair in pairs:
        try:
            open_orders = reader.get_open_orders(pair)
        except (ExchangeError, AateError) as exc:
            return AdoptionResult((), (f"open-order check failed for {pair.id}: {exc}",), False)
        if open_orders.orders:
            issues.append(f"{pair.id}: {len(open_orders.orders)} open order(s) on the exchange")
        bal = account.balance_of(pair.base)
        held = bal.total if bal is not None else Decimal(0)
        balances[pair.base] = str(held)
        minimum = max(rules[pair.id].min_order_base, quantity_tolerance)
        if held >= minimum:
            issues.append(f"{pair.id}: still holds {held} {pair.base} (>= minimum order {minimum})")

    store = SqliteExecutionStore(db)
    try:
        targets = [p for p in store.load_positions() if p.state is not PositionState.CLOSED]
        if not targets:
            issues.append("no open or pending local position to adopt")
        if issues or not confirm:
            return AdoptionResult(tuple(p.position_id for p in targets), tuple(issues), False)
        backup = _backup(db, state_dir / "adopt_backups", now)
        closed: list[Position] = [
            p.model_copy(
                update={
                    "state": PositionState.CLOSED,
                    "closed_at": now,
                    "exit_reason": ExitReason.MANUAL,
                }
            )
            for p in targets
        ]
        for p in closed:
            store.save_position(p)
    finally:
        store.close()

    ids = tuple(p.position_id for p in closed)
    audit = {
        "at": now.isoformat(),
        "reason": reason[:300],
        "position_ids": list(ids),
        "balances": balances,
        "backup": str(backup),
        "pnl_in_ledger": False,
    }
    with (state_dir / "adoptions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(audit) + "\n")
    FileAlertSink(state_dir / "alerts.jsonl").send(
        Alert(
            now,
            "manual_close_adopted",
            "warning",
            f"adopted {len(ids)} manual close(s): {reason[:200]}",
        )
    )
    HaltController(state_dir).halt(f"manual close adopted: {reason[:200]}", "manual:adopt", now)
    return AdoptionResult(ids, (), True, str(backup))


__all__ = ["AdoptionResult", "adopt_manual_close"]
