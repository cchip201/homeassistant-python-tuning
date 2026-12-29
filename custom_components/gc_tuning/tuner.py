"""Pure-Python core of gc_tuning (no Home Assistant imports, unit-testable).

Why this exists (2026-11-18): Home Assistant Core 2026.11 runs on Python 3.14, whose cyclic
garbage collector is the generational one again. A full (generation 2) collection walks every tracked
object; on a large instance that is a pause of the whole process of 2-3 s, every few minutes, with no fixed
period. The event loop stops, no state is written, every API call waits.

Two separate jobs:
- OBSERVE (always): gc.callbacks records every collection. The callback does arithmetic and a few small
  list/deque appends only; every collection of log_min_ms or more is logged once at WARNING, every shorter
  generation-2 collection once at INFO (1.2.0: one line per collection, no longer an INFO line and a WARNING
  line for the same pause). No I/O beyond the log line.
- TUNE EARLY (1.2.0, raise_early(), when the entry is set up): gc.set_threshold() only. Nothing is collected or
  frozen, so it costs nothing, and the heap that grows during start-up is no longer walked by a full collection
  every 200,000 net allocations. cancel_early() undoes it.
- TUNE (only apply(), by service or after the start-up delay): one full collection, gc.freeze() so later
  full collections skip the start-up heap, gc.set_threshold() so collections run less often. restore()
  undoes both. The apply after the start-up delay also logs the start-up report (one INFO line).
- UPKEEP (1.1.0, driven by the runtime's schedules): maintain() = unfreeze + collect + freeze, freeze() = collect +
  freeze (the periodic re-freeze), collect() = one full collection. Every operation is recorded as an Operation
  and handed to `on_operation` (the runtime fires the bus event from there).

gc.get_freeze_count() walks the whole permanent generation (O(frozen objects), GIL held). It is read after
an operation that changes the frozen set and otherwise reused for up to FROZEN_COUNT_MAX_AGE_SECONDS.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import gc
import logging
import threading
import time
from typing import Any

from .const import (
    ACTION_APPLY_SERVICE,
    ACTION_COLLECT_SERVICE,
    ACTION_FREEZE_SERVICE,
    ACTION_MAINTAIN_SERVICE,
    ACTION_RESTORE,
    ACTION_RETUNE,
    ACTION_STARTUP_APPLY,
    ACTION_UNFREEZE_SERVICE,
    BOUNDS,
    CONF_THRESHOLD0,
    DEFAULT_OPTIONS,
    FROZEN_COUNT_MAX_AGE_SECONDS,
    LONG_PAUSE_SECONDS,
    MAINTENANCE_ACTIONS,
    PLANNED_ACTIONS,
    PLANNED_PAUSE_WARN_SECONDS,
)

DEFAULT_THRESHOLDS = (
    int(DEFAULT_OPTIONS["threshold0"]),
    int(DEFAULT_OPTIONS["threshold1"]),
    int(DEFAULT_OPTIONS["threshold2"]),
)
MIN_THRESHOLD0, MAX_THRESHOLD0 = BOUNDS[CONF_THRESHOLD0]

HOUR_SECONDS = 3600.0
BUCKET_SECONDS = 10.0  # the longest-pause window is kept in 10 s buckets: one deque append per 10 s at most

# Read through a module attribute so tests can replace the clock the callback uses.
perf_counter = time.perf_counter


@dataclass(frozen=True, slots=True)
class Operation:
    """One thing this integration did to the collector: what the bus event and the "Last operation" sensor carry."""

    action: str
    collected: int
    frozen_before: int
    frozen_after: int
    duration_ms: float
    at: datetime

    def as_dict(self) -> dict[str, Any]:
        """JSON-friendly form (the event data, the sensor attributes, diagnostics)."""
        return {
            "action": self.action,
            "collected": self.collected,
            "frozen_before": self.frozen_before,
            "frozen_after": self.frozen_after,
            "duration_ms": self.duration_ms,
            "at": self.at.isoformat(),
        }


def _clock() -> str:
    """Local wall-clock time with milliseconds, for the log line and the stats `at` field."""
    t = time.time()
    return time.strftime("%H:%M:%S", time.localtime(t)) + f".{int((t % 1) * 1000):03d}"


def _stamp(ts: float) -> str:
    """Local wall-clock time of an epoch second, with milliseconds."""
    return time.strftime("%H:%M:%S", time.localtime(ts)) + f".{int((ts % 1) * 1000):03d}"


class GcTuner:
    """Observe and (on command) tune CPython's cyclic garbage collector."""

    def __init__(
        self,
        logger: logging.Logger,
        *,
        freeze: bool = True,
        thresholds: tuple[int, int, int] = DEFAULT_THRESHOLDS,
        log_min_ms: float = 500.0,
        keep: int = 200,
    ) -> None:
        """Validate the settings; nothing is applied yet."""
        self._log = logger
        self.freeze_on_apply = bool(freeze)
        self.thresholds = self._validated(thresholds)
        self._log_min = [float(log_min_ms) / 1000.0]  # one-element list: the callback reads it, reconfigure() changes it
        # (epoch start, gen, seconds, collected); gen 1 and 2 and any slow gen 0 (what stats() shows as `recent`)
        self.recent: deque[tuple[float, int, float, int]] = deque(maxlen=keep)
        self.count = [0, 0, 0]
        self.seconds = [0.0, 0.0, 0.0]
        self.slowest = [0.0, 0.0, 0.0]
        # Last-hour book-keeping for the sensors. Full (generation 2) collections are rare, so they are kept exactly.
        self._fulls: deque[tuple[float, float]] = deque(maxlen=4096)  # (perf end, seconds)
        # Every collection folds into a 10 s bucket [bucket index, longest seconds]: a bounded ring, never grows.
        self._buckets: deque[list[float]] = deque(maxlen=int(HOUR_SECONDS / BUCKET_SECONDS) + 8)
        self.last_full_seconds: float | None = None
        self.last_full_started: float | None = None  # epoch seconds
        self.applied: dict[str, Any] | None = None
        self.applied_at: datetime | None = None
        self._froze = False  # True while a freeze made by this object is in force
        # 1.1.0 upkeep book-keeping (perf-counter seconds unless noted)
        self.on_operation: Callable[[Operation], None] | None = None
        self.last_operation: Operation | None = None
        self.last_maintenance_at: datetime | None = None
        self.peak_auto_full: float = 0.0  # longest AUTOMATIC full collection since the last freeze (ours do not count)
        self.last_full_end: float | None = None  # end of the newest full collection, automatic or ours
        self.last_freeze_at: float | None = None  # end of the last freeze of this object
        self.last_reset_at: float | None = None  # end of the last apply or maintenance (a freeze of a freshly collected heap)
        self._forcing_tid: int | None = None  # thread of our own collect in flight
        self._planned_tid: int | None = None  # the same, while that collect belongs to a planned action
        self._frozen_cache: tuple[float, int] | None = None  # (perf time, count)
        self._t0: float = 0.0
        self._wall0: float = 0.0
        self._cb: Callable[[str, dict[str, Any]], None] | None = None
        # 1.2.0: thresholds raised ahead of the apply, and what the start-up report is made of
        self.early_active = False  # True while the thresholds were raised by raise_early() and apply() has not run
        self.early_before: tuple[int, int, int] | None = None  # what gc.get_threshold() was before raise_early()
        self.long_full = 0  # full collections of LONG_PAUSE_SECONDS or more since the observer was installed
        self.installed_at: float | None = None  # perf-counter seconds when the observer was installed
        self.startup_report: dict[str, Any] | None = None  # what the last start-up report held
        self._threshold_history: list[tuple[float, tuple[int, int, int]]] = []  # (perf time, thresholds from then on)

    @property
    def frozen_by_us(self) -> bool:
        """True while a freeze made by this object is in force."""
        return self._froze

    @staticmethod
    def _validated(thresholds: tuple[int, int, int] | list[int]) -> tuple[int, int, int]:
        t0, t1, t2 = (int(x) for x in thresholds)
        if not (MIN_THRESHOLD0 <= t0 <= MAX_THRESHOLD0) or t1 < 1 or t2 < 1:
            raise ValueError(f"bad gc thresholds {tuple(thresholds)!r}")
        return t0, t1, t2

    # ---- configuration (no gc call) -----------------------------------------------------------
    def configure(self, *, freeze: bool, thresholds: tuple[int, int, int], log_min_ms: float) -> None:
        """Take new settings; the collector itself is not touched until apply() or retune()."""
        self.thresholds = self._validated(thresholds)
        self.freeze_on_apply = bool(freeze)
        self._log_min[0] = float(log_min_ms) / 1000.0

    # ---- observation -------------------------------------------------------------------------
    def install_callback(self) -> None:
        """Hook gc.callbacks (idempotent). Touches nothing else."""
        if self._cb is not None:
            return
        self.installed_at = perf_counter()
        self._note_thresholds()
        count, seconds, slowest, recent = self.count, self.seconds, self.slowest, self.recent
        fulls, buckets, log_min = self._fulls, self._buckets, self._log_min
        log = self._log
        perf, wall = perf_counter, time.time

        def _cb(phase: str, info: dict[str, Any]) -> None:
            if phase == "start":
                self._t0 = perf()
                self._wall0 = wall()
                return
            t0 = self._t0
            if not t0:
                return
            end = perf()
            dur = end - t0
            self._t0 = 0.0
            gen = info["generation"]
            if gen > 2:
                gen = 2
            count[gen] += 1
            seconds[gen] += dur
            if dur > slowest[gen]:
                slowest[gen] = dur
            # last-hour book-keeping: one list append per 10 s, one tuple append per full collection
            index = end // BUCKET_SECONDS
            if buckets and buckets[-1][0] == index:
                if dur > buckets[-1][1]:
                    buckets[-1][1] = dur
            else:
                buckets.append([index, dur])
            if gen == 2:
                fulls.append((end, dur))
                self.last_full_seconds = dur
                self.last_full_started = self._wall0
                self.last_full_end = end
                if self._forcing_tid != threading.get_ident() and dur > self.peak_auto_full:
                    self.peak_auto_full = dur
                if dur >= LONG_PAUSE_SECONDS:
                    self.long_full += 1
            log_min_s = log_min[0]
            if gen == 0 and dur < log_min_s:
                return
            collected = info["collected"]
            recent.append((self._wall0, gen, dur, collected))
            # one line per collection (1.2.0): WARNING at or over the limit, INFO for a shorter full collection
            # and for the expected pause of our own planned upkeep
            planned = self._planned_tid == threading.get_ident() and dur < PLANNED_PAUSE_WARN_SECONDS
            if dur >= log_min_s and not planned:
                # the frozen count is the last one read: counting it here would walk the permanent generation
                # (tens to hundreds of ms) right after a pause that was already too long
                cache = self._frozen_cache
                log.warning(
                    "gc generation %d collection took %.3f s (started %s, collected %d, frozen %d, thresholds %s)",
                    gen,
                    dur,
                    _stamp(self._wall0),
                    collected,
                    cache[1] if cache is not None else 0,
                    gc.get_threshold(),
                )
            elif gen == 2:
                log.info("gc generation 2 collection took %.3f s, started %s, collected %d", dur, _stamp(self._wall0), collected)

        self._cb = _cb
        gc.callbacks.append(_cb)

    def remove_callback(self) -> None:
        """Unhook gc.callbacks."""
        if self._cb is not None and self._cb in gc.callbacks:
            gc.callbacks.remove(self._cb)
        self._cb = None

    def last_hour(self, now: float | None = None) -> dict[str, Any]:
        """Full collections and the longest pause of any generation in the last hour (counter reads only)."""
        now = perf_counter() if now is None else now
        cutoff = now - HOUR_SECONDS
        # list(deque) copies in one C call under the GIL: gc callbacks run in whichever thread triggers a
        # collection, so iterating the live deque from the event loop could see it change mid-walk
        fulls = list(self._fulls)
        buckets = list(self._buckets)
        full = sum(1 for end, _ in fulls if end >= cutoff)
        # a bucket counts while any part of it is inside the window: the longest pause is exact to 10 s
        first_index = cutoff // BUCKET_SECONDS
        longest = max((b[1] for b in buckets if b[0] >= first_index), default=0.0)
        return {"full_collections": full, "longest_pause_seconds": longest}

    # ---- thresholds in force, and the start-up report (1.2.0) -------------------------------------
    def _note_thresholds(self) -> None:
        """Remember the thresholds in force from now on, when they differ from the last ones noted."""
        current = gc.get_threshold()
        history = self._threshold_history
        if not history or history[-1][1] != current:
            history.append((perf_counter(), current))

    def startup_window(self) -> dict[str, Any]:
        """What the collector did since the observer was installed: counters and the thresholds in force, no heap walk."""
        self._note_thresholds()  # thresholds changed by something else since the last note count from now on
        now = perf_counter()
        start = self.installed_at if self.installed_at is not None else self._threshold_history[0][0]
        history = list(self._threshold_history)
        segments = [
            {
                "thresholds": list(thresholds),
                "from_seconds": round(max(at - start, 0.0), 1),
                "to_seconds": round(max((history[i + 1][0] if i + 1 < len(history) else now) - start, 0.0), 1),
            }
            for i, (at, thresholds) in enumerate(history)
        ]
        return {
            "window_seconds": round(max(now - start, 0.0), 1),
            "full_since_process_start": int(gc.get_stats()[2]["collections"]),
            "full_observed": self.count[2],
            "full_long": self.long_full,
            "longest_full_seconds": round(self.slowest[2], 3),
            "longest_any_seconds": round(max(self.slowest), 3),
            "full_pause_seconds": round(self.seconds[2], 3),
            "all_pause_seconds": round(sum(self.seconds), 3),
            "thresholds": segments,
        }

    def _log_startup_report(self, window: dict[str, Any]) -> None:
        """The one INFO line of the start-up report: what the main loop paid for garbage collection until the apply."""
        self.startup_report = window
        self._log.info(
            "gc start-up report: window_s=%.0f, full_since_process_start=%d, full_observed=%d, full_1s_or_more=%d, "
            "longest_full_s=%.3f, longest_any_s=%.3f, full_pause_s=%.3f, all_pause_s=%.3f, thresholds=%s",
            window["window_seconds"],
            window["full_since_process_start"],
            window["full_observed"],
            window["full_long"],
            window["longest_full_seconds"],
            window["longest_any_seconds"],
            window["full_pause_seconds"],
            window["all_pause_seconds"],
            "; ".join(
                "{} {:.0f}-{:.0f} s".format(tuple(seg["thresholds"]), seg["from_seconds"], seg["to_seconds"]) for seg in window["thresholds"]
            ),
        )

    # ---- the frozen-object count (O(frozen objects): read it sparingly) ---------------------------
    def frozen_read(self) -> int:
        """A fresh read of gc.get_freeze_count(); it also refreshes the reuse cache."""
        count = gc.get_freeze_count()
        self._frozen_cache = (perf_counter(), count)
        return count

    def frozen_count(self, max_age: float = FROZEN_COUNT_MAX_AGE_SECONDS) -> int:
        """The frozen-object count, reused while the last read is younger than `max_age` seconds."""
        cache = self._frozen_cache
        if cache is None or perf_counter() - cache[0] > max_age:
            return self.frozen_read()
        return cache[1]

    def _set_frozen_known(self, count: int) -> None:
        self._frozen_cache = (perf_counter(), count)

    # ---- operations ------------------------------------------------------------------------------
    def _forced_collect(self, action: str) -> tuple[int, float]:
        """gc.collect() made by us: its pause does not count towards `peak_auto_full`."""
        self._forcing_tid = threading.get_ident()
        self._planned_tid = self._forcing_tid if action in PLANNED_ACTIONS else None
        started = perf_counter()
        try:
            collected = gc.collect()
        finally:
            self._forcing_tid = None
            self._planned_tid = None
        return collected, perf_counter() - started

    @staticmethod
    def _level(action: str, seconds: float) -> int:
        """INFO for a planned action whose pause is as expected, WARNING for everything else."""
        if action in PLANNED_ACTIONS and seconds < PLANNED_PAUSE_WARN_SECONDS:
            return logging.INFO
        return logging.WARNING

    def _mark_frozen(self, *, reset: bool) -> None:
        """Bookkeeping after one of our gc.freeze() calls."""
        self._froze = True
        self.peak_auto_full = 0.0
        now = perf_counter()
        self.last_freeze_at = now
        if reset:
            self.last_reset_at = now

    def _finish(self, action: str, collected: int, before: int, after: int, seconds: float, level: int | None = None) -> Operation:
        """Record the operation, log it (when `level` is given), and tell the listener (the runtime fires the event)."""
        op = Operation(action, collected, before, after, round(seconds * 1000.0, 1), datetime.now(UTC))
        self.last_operation = op
        if action in MAINTENANCE_ACTIONS:
            self.last_maintenance_at = op.at
        if level is not None:
            self._log.log(
                level,
                "gc operation %s: took %.3f s, collected %d, frozen %d -> %d",
                action,
                seconds,
                collected,
                before,
                after,
            )
        listener = self.on_operation
        if listener is not None:
            try:
                listener(op)
            except Exception:  # noqa: BLE001 - a failing listener must not fail the operation that already happened
                self._log.exception("gc_tuning operation listener failed")
        return op

    # ---- tuning (never runs on its own) --------------------------------------------------------
    def apply(self, action: str = ACTION_APPLY_SERVICE) -> dict[str, Any]:
        """One full collection, then (if configured) freeze the heap, then set the thresholds.

        After the start-up delay (`startup_apply`) it also logs the start-up report, made from the counters as they were
        before this apply's own full collection.
        """
        before = self.early_before if self.early_active and self.early_before is not None else gc.get_threshold()
        window = self.startup_window() if action == ACTION_STARTUP_APPLY else None
        frozen_before = self.frozen_count()
        started = perf_counter()
        collected, collect_s = self._forced_collect(action)
        frozen = 0
        if self.freeze_on_apply:
            gc.freeze()
            self._mark_frozen(reset=True)
            frozen = self.frozen_read()
        gc.set_threshold(*self.thresholds)
        self.early_active = False
        self.early_before = None
        self._note_thresholds()
        self.applied = {
            "collected": collected,
            "collect_seconds": round(collect_s, 3),
            "frozen": frozen,
            "thresholds_before": list(before),
            "thresholds": list(gc.get_threshold()),
            "at": _clock(),
        }
        self.applied_at = datetime.now(UTC)
        self._log.log(
            self._level(action, collect_s),
            "gc tuning applied: full collection %.3f s collected %d; frozen %d objects; thresholds %s -> %s",
            collect_s,
            collected,
            frozen,
            before,
            gc.get_threshold(),
        )
        if window is not None:
            self._log_startup_report(window)
        self._finish(action, collected, frozen_before, frozen, perf_counter() - started)
        return dict(self.applied)

    def raise_early(self) -> bool:
        """Set the configured thresholds now, ahead of apply(): no collection, no freeze. True when the thresholds changed.

        The thresholds found are kept as `early_before` (apply() reports them as `thresholds_before`). Calling it again
        with the same settings does nothing; with new settings it sets them.
        """
        current = gc.get_threshold()
        if self.early_active and current == self.thresholds:
            return False
        gc.set_threshold(*self.thresholds)
        if not self.early_active:
            self.early_before = current
            self.early_active = True
        self._note_thresholds()
        if current == gc.get_threshold():
            return False  # the collector already had these thresholds: nothing changed, nothing to say
        self._log.info(
            "gc thresholds raised early: %s -> %s; the freeze waits for the start-up delay", current, gc.get_threshold()
        )
        return True

    def cancel_early(self, original: tuple[int, int, int]) -> bool:
        """Undo raise_early(): put `original` back. True when it did something; nothing happens when no early raise is in force."""
        if not self.early_active:
            return False
        before = gc.get_threshold()
        gc.set_threshold(*original)
        self.early_active = False
        self.early_before = None
        self._note_thresholds()
        self._log.warning("gc early thresholds withdrawn: %s -> %s", before, gc.get_threshold())
        return True

    def retune(self) -> dict[str, Any]:
        """After apply(): follow new settings without a second heap-wide freeze.

        New thresholds are set at once. A freeze setting turned off unfreezes; turned on after apply()
        left the heap unfrozen it freezes now. The recorded apply time and apply-time facts stay as they were.
        """
        before = gc.get_threshold()
        started = perf_counter()
        frozen_before = self.frozen_count()
        frozen_after = frozen_before
        collected = 0
        action = "thresholds"
        if self.freeze_on_apply and not self._froze:
            collected, _ = self._forced_collect(ACTION_RETUNE)
            gc.freeze()
            self._mark_frozen(reset=True)
            frozen_after = self.frozen_read()
            action = "thresholds and freeze"
        elif not self.freeze_on_apply and self._froze:
            gc.unfreeze()
            self._froze = False
            frozen_after = 0
            self._set_frozen_known(0)
            action = "thresholds and unfreeze"
        gc.set_threshold(*self.thresholds)
        if self.applied is not None:
            self.applied["thresholds"] = list(gc.get_threshold())
            self.applied["frozen"] = frozen_after
        self._log.warning("gc tuning retuned (%s): thresholds %s -> %s; frozen %d", action, before, gc.get_threshold(), frozen_after)
        self._finish(ACTION_RETUNE, collected, frozen_before, frozen_after, perf_counter() - started)
        return {"thresholds_before": list(before), "thresholds": list(gc.get_threshold()), "frozen": frozen_after}

    def restore(self, thresholds: tuple[int, int, int]) -> dict[str, Any]:
        """Undo apply(): unfreeze what this object froze and put the original thresholds back."""
        before = gc.get_threshold()
        started = perf_counter()
        unfrozen = 0
        if self._froze:
            unfrozen = self.frozen_count()
            gc.unfreeze()
            self._froze = False
            self._set_frozen_known(0)
        gc.set_threshold(*thresholds)
        self.early_active = False
        self.early_before = None
        self._note_thresholds()
        self.applied = None
        self.applied_at = None
        res = {"unfrozen": unfrozen, "thresholds_before": list(before), "thresholds": list(gc.get_threshold())}
        self._log.warning("gc tuning restored: thresholds %s -> %s; %d objects back in generation 2", before, gc.get_threshold(), unfrozen)
        self._finish(ACTION_RESTORE, 0, unfrozen, 0, perf_counter() - started)
        return res

    def freeze(self, action: str = ACTION_FREEZE_SERVICE) -> dict[str, Any]:
        """Collect once, then move every tracked object into the permanent generation (also the periodic re-freeze)."""
        frozen_before = self.frozen_count()
        started = perf_counter()
        collected, collect_s = self._forced_collect(action)
        gc.freeze()
        self._mark_frozen(reset=False)
        frozen = self.frozen_read()
        res = {"collected": collected, "collect_seconds": round(collect_s, 3), "frozen": frozen}
        self._log.log(self._level(action, collect_s), "gc freeze: full collection %.3f s collected %d; frozen now %d", collect_s, collected, frozen)
        self._finish(action, collected, frozen_before, frozen, perf_counter() - started)
        return res

    def unfreeze(self, action: str = ACTION_UNFREEZE_SERVICE) -> dict[str, Any]:
        """Move the permanent generation back into the oldest generation (undo freeze)."""
        started = perf_counter()
        before = self.frozen_read()
        gc.unfreeze()
        self._froze = False
        self._set_frozen_known(0)
        res = {"unfrozen": before, "frozen": 0}
        self._log.warning("gc unfreeze: %d objects back in generation 2", before)
        self._finish(action, 0, before, 0, perf_counter() - started)
        return res

    def collect(self, action: str = ACTION_COLLECT_SERVICE, *, log: bool = True) -> dict[str, Any]:
        """Time one full collection (the pause the event loop sees)."""
        collected, dur = self._forced_collect(action)
        frozen = self.frozen_count()
        res = {"collected": collected, "seconds": round(dur, 3), "frozen": frozen}
        if log:
            self._log.warning("gc collect: %.3f s, collected %d, frozen %d", dur, collected, frozen)
        self._finish(action, collected, frozen, frozen, dur, level=None if log else logging.INFO)
        return res

    def maintain(self, action: str = ACTION_MAINTAIN_SERVICE) -> dict[str, Any]:
        """Unfreeze, collect, freeze: a full reset. Reclaims what was frozen and has died since, then freezes the live set."""
        frozen_before = self.frozen_count()
        started = perf_counter()
        gc.unfreeze()
        self._froze = False
        try:
            collected, collect_s = self._forced_collect(action)
        finally:
            gc.freeze()
            self._mark_frozen(reset=True)
        frozen = self.frozen_read()
        res = {"collected": collected, "collect_seconds": round(collect_s, 3), "frozen_before": frozen_before, "frozen": frozen}
        seconds = perf_counter() - started
        self._finish(action, collected, frozen_before, frozen, seconds, level=self._level(action, seconds))
        return res

    def stats(self, recent: int = 20) -> dict[str, Any]:
        """Counters since start plus the newest generation 1 and 2 collections (one frozen-set walk, no heap walk)."""
        return {
            "thresholds": list(gc.get_threshold()),
            "count_pending": list(gc.get_count()),
            "frozen": self.frozen_read(),
            "enabled": gc.isenabled(),
            "python_gc_stats": gc.get_stats(),
            "observed": [
                {"generation": g, "collections": self.count[g], "seconds": round(self.seconds[g], 3), "slowest_s": round(self.slowest[g], 3)}
                for g in range(3)
            ],
            "recent": [
                {"started": _stamp(ts), "generation": g, "seconds": round(d, 3), "collected": c}
                for ts, g, d, c in list(self.recent)[-recent:]
            ],
            "applied": self.applied,
        }
