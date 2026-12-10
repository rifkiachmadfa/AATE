"""Watchlist lifecycle (M9e, ADR-032): turns each raw scan into a STABLE watchlist.

Rules, in order, on every COMPLETE scan:

1. Dead coin (volume collapse, trend lost, spread widened, pair stopped trading) or a hard
   blocker (pump-and-dump, cost too high): removed at once; not limited by min stay or churn.
2. Hysteresis: a member stays while its score is >= ``retain_score_threshold``; a non-member
   needs ``entry_score_threshold`` (``[scanner]``). Below retain a member leaves only after
   ``min_stay_scans``, and at most ``max_churn_per_scan`` such voluntary removals per scan
   (worst score first). A member with no score this scan cannot be ranked and is removed.
3. Additions: best scores first, not on cooldown, up to the free slots, at most
   ``max_churn_per_scan`` per scan (unlimited while the list is empty, e.g. first scan).
4. Every removal starts a cooldown; a stop-out starts a longer one (``record_stop_out``).

An INCOMPLETE scan changes nothing (members and cooldowns are kept) and allows no new
entries. SAFETY RULE: ``monitored`` always includes every pair in ``held`` (open position or
open order), whatever the watchlist says. The lifecycle never sends orders.
"""

import hashlib
import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from aate.config.models import ScannerConfig, WatchlistConfig
from aate.domain.base import DomainModel
from aate.domain.market import Pair
from aate.domain.types import NonNegDec, UtcDatetime
from aate.scanner.models import PairScore, RejectCode, Watchlist, WatchlistEntry

_DEAD_REJECTS = {
    RejectCode.NOT_TRADABLE: "pair stopped trading",
    RejectCode.NO_SUMMARY_DATA: "pair stopped trading (no summary data)",
    RejectCode.LOW_VOLUME: "volume collapsed below the universe minimum",
    RejectCode.WIDE_SPREAD: "spread widened beyond the universe maximum",
}


def watchlist_config_hash(cfg: WatchlistConfig) -> str:
    """Stable hash of the lifecycle configuration (locked by paper_meta, with the scanner's)."""
    payload = json.dumps(cfg.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


class EventKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    DEAD = "dead"
    KEPT_MIN_STAY = "kept_min_stay"
    CHURN_DEFERRED = "churn_deferred"
    COOLDOWN_BLOCKED = "cooldown_blocked"
    SCAN_INCOMPLETE = "scan_incomplete"
    STOP_OUT = "stop_out"


class LifecycleEvent(DomainModel):
    pair: Pair | None = None
    kind: EventKind
    detail: str


class MemberState(DomainModel):
    pair: Pair
    admitted_at: UtcDatetime
    scans_in: int  # complete scans survived, counting the admission scan
    entry_volume_quote_24h: NonNegDec
    entry_spread_bps: NonNegDec


class Cooldown(DomainModel):
    pair: Pair
    until: UtcDatetime
    reason: str


class LifecycleState(DomainModel):
    members: tuple[MemberState, ...] = ()
    cooldowns: tuple[Cooldown, ...] = ()
    stop_outs_seen: tuple[str, ...] = ()  # position ids already turned into a cooldown
    last_scan_at: UtcDatetime | None = None


class LifecycleStore(Protocol):
    def load(self) -> LifecycleState: ...
    def save(self, state: LifecycleState) -> None: ...


class MemoryLifecycleStore:
    def __init__(self) -> None:
        self.state = LifecycleState()

    def load(self) -> LifecycleState:
        return self.state

    def save(self, state: LifecycleState) -> None:
        self.state = state


@dataclass(frozen=True)
class LifecycleResult:
    watchlist: Watchlist  # members only; fail-closed like any Watchlist
    monitored: tuple[Pair, ...]  # members + held pairs: market data and position management
    events: tuple[LifecycleEvent, ...]


class WatchlistManager:
    def __init__(
        self, cfg: WatchlistConfig, scanner_cfg: ScannerConfig, store: LifecycleStore
    ) -> None:
        self._cfg = cfg
        self._scfg = scanner_cfg
        self._store = store
        self._state = store.load()  # restart recovery: the state is read once, then kept in sync

    # ------------------------------------------------------------ views

    @property
    def state(self) -> LifecycleState:
        return self._state

    def members(self) -> tuple[Pair, ...]:
        return tuple(m.pair for m in self._state.members)

    def monitored(self, held: Collection[Pair]) -> tuple[Pair, ...]:
        """Members plus every held pair. A held pair is never dropped (safety rule)."""
        return tuple(sorted({*self.members(), *held}, key=lambda p: p.id))

    def in_cooldown(self, pair: Pair, now: datetime) -> bool:
        return any(c.pair == pair and c.until > now for c in self._state.cooldowns)

    # ------------------------------------------------------------ stop-outs

    def record_stop_out(self, position_id: str, pair: Pair, now: datetime) -> LifecycleEvent | None:
        """Start the stop-out cooldown once per position. Persisted, so a restart cannot lose it."""
        if position_id in self._state.stop_outs_seen:
            return None
        until = now + timedelta(seconds=self._cfg.cooldown_after_stop_out_seconds)
        cooldowns = self._with_cooldown(self._state.cooldowns, pair, until, "stop-out", now)
        self._commit(
            self._state.model_copy(
                update={
                    "cooldowns": cooldowns,
                    "stop_outs_seen": (*self._state.stop_outs_seen, position_id),
                }
            )
        )
        return LifecycleEvent(pair=pair, kind=EventKind.STOP_OUT, detail=f"cooldown until {until}")

    # ------------------------------------------------------------ the update

    def update(self, raw: Watchlist, held: Collection[Pair], now: datetime) -> LifecycleResult:
        if not raw.complete:
            event = LifecycleEvent(
                kind=EventKind.SCAN_INCOMPLETE,
                detail=raw.error or "scan incomplete; membership unchanged, no new entries",
            )
            return LifecycleResult(raw, self.monitored(held), (event,))

        scfg, cfg = self._scfg, self._cfg
        full = {s.pair: s for s in raw.scores if s.stage == "full"}
        latest: dict[Pair, PairScore] = {s.pair: s for s in raw.scores if s.stage == "prescore"}
        latest.update(full)
        rejects = {r.pair: r for r in raw.rejected}
        events: list[LifecycleEvent] = []
        removed: list[tuple[Pair, str]] = []
        kept: list[MemberState] = []
        voluntary: list[tuple[PairScore, MemberState]] = []

        for m in self._state.members:
            dead = self._dead_reason(m, latest.get(m.pair), full.get(m.pair), rejects.get(m.pair))
            score = full.get(m.pair)
            if dead is not None:
                removed.append((m.pair, f"dead: {dead}"))
                events.append(LifecycleEvent(pair=m.pair, kind=EventKind.DEAD, detail=dead))
            elif score is None:
                removed.append((m.pair, "no score this scan (cannot be ranked)"))
            elif score.blocked:
                removed.append((m.pair, f"blocked: {score.blockers[0].code.value}"))
            elif score.total >= scfg.retain_score_threshold:
                kept.append(m.model_copy(update={"scans_in": m.scans_in + 1}))
            elif m.scans_in + 1 < cfg.min_stay_scans:
                kept.append(m.model_copy(update={"scans_in": m.scans_in + 1}))
                events.append(
                    LifecycleEvent(
                        pair=m.pair,
                        kind=EventKind.KEPT_MIN_STAY,
                        detail=f"score {score.total} < retain, held by min stay",
                    )
                )
            else:
                voluntary.append((score, m))

        voluntary.sort(key=lambda t: (t[0].total, t[1].pair.id))  # worst first
        for i, (score, m) in enumerate(voluntary):
            if i < cfg.max_churn_per_scan:
                removed.append(
                    (m.pair, f"score {score.total} < retain {scfg.retain_score_threshold}")
                )
            else:
                kept.append(m.model_copy(update={"scans_in": m.scans_in + 1}))
                events.append(
                    LifecycleEvent(
                        pair=m.pair,
                        kind=EventKind.CHURN_DEFERRED,
                        detail="removal deferred (churn)",
                    )
                )

        cooldowns = self._prune(self._state.cooldowns, now)
        for pair, reason in removed:
            until = now + timedelta(seconds=cfg.cooldown_after_removal_seconds)
            cooldowns = self._with_cooldown(cooldowns, pair, until, reason, now)
            if not any(e.pair == pair and e.kind is EventKind.DEAD for e in events):
                events.append(LifecycleEvent(pair=pair, kind=EventKind.REMOVED, detail=reason))

        # additions: best first, hysteresis entry threshold, cooldown, slots, churn
        member_ids = {m.pair for m in kept}
        candidates = sorted(
            (
                s
                for s in full.values()
                if not s.blocked
                and s.pair not in member_ids
                and s.total >= scfg.entry_score_threshold
            ),
            key=lambda s: (-s.total, s.pair.id),
        )
        slots = scfg.watchlist_size - len(kept)
        add_limit = slots if not kept else min(slots, cfg.max_churn_per_scan)
        added = 0
        for s in candidates:
            if any(c.pair == s.pair and c.until > now for c in cooldowns):
                events.append(
                    LifecycleEvent(
                        pair=s.pair, kind=EventKind.COOLDOWN_BLOCKED, detail="on cooldown"
                    )
                )
            elif added >= add_limit:
                if slots > added:
                    events.append(
                        LifecycleEvent(
                            pair=s.pair, kind=EventKind.CHURN_DEFERRED, detail="addition deferred"
                        )
                    )
            else:
                kept.append(
                    MemberState(
                        pair=s.pair,
                        admitted_at=now,
                        scans_in=1,
                        entry_volume_quote_24h=s.volume_quote_24h,
                        entry_spread_bps=s.spread_bps,
                    )
                )
                events.append(
                    LifecycleEvent(pair=s.pair, kind=EventKind.ADDED, detail=f"score {s.total}")
                )
                added += 1

        self._commit(
            self._state.model_copy(
                update={
                    "members": tuple(sorted(kept, key=lambda m: m.pair.id)),
                    "cooldowns": cooldowns,
                    "last_scan_at": now,
                }
            )
        )
        ranked = sorted((full[m.pair] for m in kept), key=lambda s: (-s.total, s.pair.id))
        watchlist = raw.model_copy(
            update={
                "entries": tuple(WatchlistEntry(rank=i + 1, score=s) for i, s in enumerate(ranked))
            }
        )
        return LifecycleResult(watchlist, self.monitored(held), tuple(events))

    # ------------------------------------------------------------ internals

    def _dead_reason(
        self,
        m: MemberState,
        latest: PairScore | None,
        full: PairScore | None,
        reject: object | None,
    ) -> str | None:
        code = getattr(reject, "code", None)
        if code in _DEAD_REJECTS and full is None:
            return _DEAD_REJECTS[code]
        if latest is None and full is None and reject is None:
            return "pair absent from the market summaries (stopped trading or delisted)"
        if latest is not None:
            floor = m.entry_volume_quote_24h * self._cfg.dead_volume_fraction
            if latest.volume_quote_24h < floor:
                return f"volume collapse: {latest.volume_quote_24h} < {floor.normalize():f}"
            if m.entry_spread_bps > 0 and latest.spread_bps >= (
                m.entry_spread_bps * self._cfg.dead_spread_multiple
            ):
                return f"spread widened: {latest.spread_bps:.1f} bp vs {m.entry_spread_bps:.1f} bp"
        if full is not None and any(b.code is RejectCode.DOWNTREND for b in full.blockers):
            return "trend lost (4h downtrend)"
        return None

    @staticmethod
    def _prune(cooldowns: Sequence[Cooldown], now: datetime) -> tuple[Cooldown, ...]:
        return tuple(c for c in cooldowns if c.until > now)

    @staticmethod
    def _with_cooldown(
        cooldowns: Sequence[Cooldown], pair: Pair, until: datetime, reason: str, now: datetime
    ) -> tuple[Cooldown, ...]:
        """One cooldown per pair; a new one never shortens a longer one still running."""
        current = [c for c in cooldowns if c.until > now]
        old = next((c for c in current if c.pair == pair), None)
        if old is not None and old.until >= until:
            return tuple(current)
        return (
            *(c for c in current if c.pair != pair),
            Cooldown(pair=pair, until=until, reason=reason),
        )

    def _commit(self, state: LifecycleState) -> None:
        self._store.save(state)  # raises on failure: the caller treats it as fail-closed
        self._state = state


__all__ = [
    "Cooldown",
    "EventKind",
    "LifecycleEvent",
    "LifecycleResult",
    "LifecycleState",
    "LifecycleStore",
    "MemberState",
    "MemoryLifecycleStore",
    "WatchlistManager",
    "watchlist_config_hash",
]
