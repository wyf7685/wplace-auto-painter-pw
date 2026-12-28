"""Collect only confirmed album facts; context is inherited by GUI runtime tasks, never CLI runs."""

import re
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4
lazy import json

lazy import anyio
lazy from playwright.async_api import Error as PlaywrightError
lazy from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.exception import TokenExpired
lazy from app.version import get_app_version, get_commit_hash

from ..progress import STICKER_RARITY
from .model import Action, Event, Kind, Mode, Pack, Reason, Resources, Settings

if TYPE_CHECKING:
    from ..config import AlbumConfig
    from ..model import AlbumResponse, PurchasePhase
    from ..purchase import Purchase
    from .recorder import Feedback


def _capture_opens(opens: Sequence[object]) -> tuple[Pack, ...]:
    return tuple(Pack.capture(pack) for pack in opens if isinstance(pack, dict))


def _click_counts(body: bytes | None) -> tuple[int | None, int | None]:
    if not body:
        return None, None
    try:
        payload = json.loads(body)
    except ValueError, RecursionError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    clicks, fever = payload.get("clicks"), payload.get("fever")
    return (
        clicks if type(clicks) is int and clicks >= 0 else None,
        fever if type(fever) is int and fever >= 0 else None,
    )


def milliseconds(start: float) -> int:
    return round((monotonic() - start) * 1000)


# Bump when the purchase or production policy changes, independently of the wire schema.
_STRATEGY_VERSION = 2


class Run:
    def __init__(self, sink: Feedback, mode: Mode) -> None:
        self.sink = sink
        self.mode = mode
        self.accounts = 0
        self.generation = -1
        self.participants: set[str] = set()
        self.cycles = 0
        self.failed = False
        self.cancelled = False

    def start(self, accounts: int) -> bool:
        self.accounts = accounts
        generation = self.sink.active_generation()
        if generation is None:
            return False
        if self.generation != generation:
            self.generation = generation
            self.id = uuid4()
            self.started_at = monotonic()
            self.participants.clear()
            self.cycles = 0
            try:
                commit = get_commit_hash()
                self.sink.record(
                    Event(
                        event="run_started",
                        run_id=self.id,
                        seq=0,
                        elapsed_ms=0,
                        run_elapsed_ms=0,
                        app_commit=commit if commit and re.fullmatch(r"[0-9a-f]{40}", commit) else None,
                        strategy_version=_STRATEGY_VERSION,
                        mode=self.mode,
                        accounts=accounts,
                        app_version=get_app_version(),
                    ),
                    self.generation,
                )
            except ValueError, OSError:
                self.sink.drop()
        return True

    def finish(self) -> None:
        if self.generation != self.sink.active_generation():
            return
        elapsed = milliseconds(self.started_at)
        self.sink.record(
            Event(
                event="run_failed" if self.failed else "run_cancelled" if self.cancelled else "run_finished",
                run_id=self.id,
                seq=1,
                mode=self.mode,
                accounts=len(self.participants),
                cycles=self.cycles,
                elapsed_ms=elapsed,
                run_elapsed_ms=elapsed,
                duration_ms=elapsed,
            ),
            self.generation,
        )


class Cycle:
    def __init__(self, run: Run, config: AlbumConfig, *, initial: bool, early: bool) -> None:
        self.run = run
        run.cycles += 1
        self.run_id = run.id
        self.id = uuid4()
        self.generation = run.generation
        self.start = monotonic()
        self.seq = 0
        self.config = config
        self.initial = initial
        self.early = early
        self.account_id: str | None = None
        self.action: Action = "login"
        self.error: Reason | None = None
        self.status: int | None = None
        self.last: Resources | None = None
        self.active_fever = False
        self.order: Purchase | None = None
        self.received = False
        self.pending_snapshot: AlbumResponse | None = None
        self.previous_decision: tuple[object, ...] | None = None
        self.summary: dict[str, int] = {}
        self.reserve = 0
        self.optional_reserve = 0
        self.purchase_reason: Reason | None = None
        self.started_at = self.start
        self.sticker: str | None = None
        self.hold_started_at: float | None = None

    def emit(self, kind: Kind, **values: Any) -> None:
        if not self.run.sink.enabled:
            return
        self.seq += 1
        now = monotonic()
        try:
            self.run.sink.record(
                Event(
                    event=kind,
                    run_id=self.run_id,
                    cycle_id=self.id,
                    account_id=self.account_id,
                    seq=self.seq,
                    elapsed_ms=round((now - self.start) * 1000),
                    run_elapsed_ms=round((now - self.run.started_at) * 1000),
                    **values,
                ),
                self.generation,
            )
        except TypeError, ValueError:
            # A changed site value must not leak into diagnostics or break production.
            self.run.sink.drop()

    def bind(self, numeric_id: int) -> None:
        self.account_id = self.run.sink.anonymize(numeric_id)
        if self.account_id and self.generation == self.run.generation:
            self.run.participants.add(self.account_id)

    def begin(self, state: AlbumResponse, target: int | None) -> None:
        self.last = Resources.capture(state)
        self.active_fever = state.fever
        self.emit(
            "cycle_started",
            state=self.last,
            settings=Settings.capture(self.config),
            initial=self.initial,
            early=self.early,
            target=target,
            recharge_ms=round(state.me.recharge_seconds * 1000) if state.me else None,
        )

    def start_hold(self, waiting: float) -> None:
        self.hold_started_at = monotonic()
        self.emit("hold_started", wait_ms=milliseconds(waiting), state=self.last)

    def finish_hold(self, reason: Reason) -> None:
        if self.hold_started_at is not None:
            self.emit("hold_finished", reason=reason, state=self.last, duration_ms=milliseconds(self.hold_started_at))
            self.hold_started_at = None

    def http_status(self, status: int) -> None:
        self.status = status
        self.error = None if status == 200 else "rate_limited" if status == 429 else "http_error"

    def decision(
        self,
        state: AlbumResponse,
        phase: PurchasePhase,
        order: Purchase | None,
        *,
        hold: bool,
        unpack: bool,
        ready: bool,
        trade: bool,
    ) -> None:
        policy = self.config.auto_purchase
        player = state.me
        assert player is not None
        budget = max(0, player.gold - (policy.retain_gold if policy else 0) - self.reserve - self.optional_reserve)
        skipped = None
        reason: Reason
        if order:
            reason = self.purchase_reason or "upgrade_profitable"
            self.action = "purchase"
            if order.item == "packs":
                reason = "buy_single_pack" if order.count == 1 else "buy_bulk_packs"
            elif order.item == "mouse":
                reason = "target_mice"
        else:
            if hold:
                self.action = "hold"
                reason = "fever_priority" if state.fever else "energy_available"
            elif unpack:
                self.action, reason = "open", "pack_available"
            elif ready:
                self.action, reason = "place", "sticker_available"
            elif trade:
                self.action, reason = "trade", "duplicates_available"
            else:
                self.action, reason = "wait", "wait_for_energy"
            if policy and not state.fever:
                if policy.retain_gold and player.gold <= policy.retain_gold:
                    skipped = "retain_gold"
                elif self.purchase_reason == "capacity_too_expensive":
                    skipped = "capacity_too_expensive"
                elif self.reserve or self.optional_reserve:
                    skipped = "reserve_for_upgrade"
                elif self.purchase_reason in ("insufficient_gold", "capacity_below_target") or not budget:
                    skipped = "insufficient_gold"
        self.reserve = self.optional_reserve = 0
        self.purchase_reason = None
        self.started_at = monotonic()
        self.sticker = None
        self.order = order
        self.received = False
        self.status = None
        self.error = None
        key = (self.action, phase, order, reason, skipped)
        if self.previous_decision != key:
            self.previous_decision = key
            self.emit(
                "decision",
                action=self.action,
                phase=phase,
                reason=reason,
                purchase_skipped=skipped,
                budget=budget,
                **self._order_fields(),
            )

    def _order_fields(self) -> dict[str, Any]:
        if self.order is None:
            return {}
        return {"item": self.order.item, "count": self.order.count, "price": self.order.price}

    def transition(
        self,
        kind: Kind,
        state: AlbumResponse,
        *,
        clicks: int | None = None,
        body: bytes | None = None,
        pending: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        before = self.last
        after = Resources.capture(state)
        batch = kind == "click_batch"
        requested, fever = _click_counts(body) if batch else (None, None)
        if batch and (clicks is None or clicks <= 0):
            self.error = "click_no_progress" if clicks is not None else "unexpected_response"
            self.emit(
                "click_failed",
                action="hold",
                reason=self.error,
                status=self.status,
                before=before,
                state=after,
                clicks=clicks,
                request_clicks=requested,
                request_fever=fever,
                pending=pending,
                duration_ms=duration_ms,
            )
            return
        if after is None:
            return
        self.last = after
        result = state.result if isinstance(state.result, dict) else {}
        opens = state.opens
        if kind == "pack_opened" and not opens:
            opens = [result] if result else [{"stickers": state.result}]
        packs = _capture_opens(opens) if opens else None
        reported = result.get("gold") if kind == "click_batch" else None
        delta = after.gold - before.gold if before else None
        sticker = self.sticker
        if duration_ms is None:
            duration_ms = milliseconds(self.started_at)
        self.emit(
            kind,
            state=after,
            action=self.action,
            clicks=clicks,
            request_clicks=requested,
            request_fever=fever,
            pending=pending,
            fever_state_before=before.fever_state if batch and before else None,
            fever_energy_before=before.fever_energy if batch and before else None,
            fever_remaining_ms_before=before.fever_remaining_ms if batch and before else None,
            gold_delta=delta,
            gold_earned=delta if kind == "click_batch" and before and before.copies == after.copies else None,
            reported_gold=reported if type(reported) is int else None,
            opens=packs,
            sticker=sticker if sticker in STICKER_RARITY else None,
            duration_ms=duration_ms,
            **self._order_fields(),
        )
        if before and after.copies > before.copies:
            # A clicks batch can span a reset. Its gold field is not yet verified as gross income.
            cleared = None
            if kind == "purchase" and self.order:
                cleared = before.gold - self.order.price
            elif kind == "sticker_placed" and after.gold == 0:
                cleared = before.gold
            self.emit("album_completed", action=self.action, before=before, state=after, gold_cleared=cleared)
        if self.active_fever != state.fever:
            self.emit("fever_started" if state.fever else "fever_finished", action=self.action, state=after)
            self.active_fever = state.fever
        self.order = None
        self.pending_snapshot = None

    def failed(self, exc: BaseException) -> None:
        reason: Reason
        if isinstance(exc, anyio.get_cancelled_exc_class()):
            reason = "cancelled"
        elif isinstance(exc, TokenExpired):
            reason = "authentication_expired"
        elif self.error:
            reason = self.error
        elif isinstance(exc, (TimeoutError, PlaywrightTimeout)):
            reason = "response_timeout"
        elif isinstance(exc, PlaywrightError):
            reason = "network_error"
        elif self.order and self.received:
            reason = "purchase_unconfirmed"
        elif isinstance(exc, ValueError):
            reason = "unexpected_response"
        else:
            reason = "error"
        if self.order:
            snapshot = self.pending_snapshot
            opens = snapshot.opens if snapshot else None
            self.emit(
                "purchase_failed",
                reason=reason,
                received=self.received,
                status=self.status,
                state=Resources.capture(snapshot) if snapshot else None,
                before=self.last,
                # Keep the reported length even when malformed entries are filtered out.
                opened=len(opens) if opens is not None else None,
                opens=_capture_opens(opens) if opens is not None else None,
                **self._order_fields(),
            )
        self.finish_hold(reason)
        self.emit(
            "cycle_cancelled" if reason == "cancelled" else "cycle_failed",
            action=self.action,
            reason=reason,
            status=self.status,
            state=self.last,
        )


_run: ContextVar[Run | None] = ContextVar("feedback_run", default=None)
_cycle: ContextVar[Cycle | None] = ContextVar("feedback_cycle", default=None)


@contextmanager
def recording(sink: Feedback, mode: Mode) -> Generator[Run]:
    run = Run(sink, mode)
    with _run.set(run):
        try:
            yield run
        except BaseException:
            run.failed = True
            raise
        finally:
            run.finish()


def start_run(accounts: int) -> None:
    if run := _run.get():
        run.start(accounts)


def current() -> Cycle | None:
    cycle = _cycle.get()
    return cycle if cycle and cycle.run.sink.enabled and cycle.generation == cycle.run.sink.generation else None


@contextmanager
def trace_cycle(config: AlbumConfig, *, initial: bool, early: bool) -> Generator[Cycle | None]:
    run = _run.get()
    if run is None or not run.start(run.accounts):
        yield None
        return
    cycle = Cycle(run, config, initial=initial, early=early)
    with _cycle.set(cycle):
        try:
            yield cycle
        except BaseException as exc:
            cycle.failed(exc)
            raise
        else:
            cycle.emit("cycle_finished", state=cycle.last, **cycle.summary)
