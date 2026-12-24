# pyright: reportOptionalSubscript=false, reportIndexIssue=false, reportArgumentType=false, reportCallIssue=false, reportOperatorIssue=false, reportOptionalMemberAccess=false, reportTypedDictNotRequiredAccess=false, reportPrivateImportUsage=false
"""1.2.0: the thresholds are raised when the entry is set up, one log record per collection, the start-up report."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.gc_tuning.const import (
    ACTION_APPLY_SERVICE,
    ACTION_STARTUP_APPLY,
    CONF_DAILY_MAINTENANCE,
    CONF_EARLY_THRESHOLDS,
    CONF_FULL_MINUTES,
    CONF_REFREEZE_HOURS,
    DEFAULT_OPTIONS,
    DOMAIN,
)
from custom_components.gc_tuning.options import normalize_options
from custom_components.gc_tuning.tuner import GcTuner

from .conftest import EARLY_ON, FakeClock, FakeGc, setup_entry, state_of

LOG = logging.getLogger("test_gc_early")
RUNTIME_LOG = "custom_components.gc_tuning"
ORIGINAL = (2000, 10, 10)
RAISED = (50000, 10, 10)


def _tuner(fake_gc: FakeGc, **kwargs: Any) -> GcTuner:
    tuner = GcTuner(LOG, **kwargs)
    tuner.install_callback()
    return tuner


def _reports(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("gc start-up report")]


async def _advance(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def _options(hass: HomeAssistant, entry: Any, **changes: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **changes})
    await hass.async_block_till_done()


# ---- one log record per collection ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("generation", "seconds", "levels"),
    [
        (2, 0.1, [logging.INFO]),  # a short full collection: INFO, once
        (2, 0.499, [logging.INFO]),
        (2, 0.5, [logging.WARNING]),  # at the limit: WARNING, and no INFO line besides it
        (2, 2.2, [logging.WARNING]),  # over the limit: WARNING, and no INFO line besides it
        (1, 0.1, []),  # a short generation 1 collection is not logged
        (1, 0.5, [logging.WARNING]),
        (0, 0.1, []),
        (0, 0.9, [logging.WARNING]),
    ],
)
def test_one_log_record_per_collection_at_each_side_of_the_limit(
    fake_gc: FakeGc, caplog: pytest.LogCaptureFixture, generation: int, seconds: float, levels: list[int]
) -> None:
    _tuner(fake_gc, log_min_ms=500)
    with caplog.at_level(logging.DEBUG, logger="test_gc_early"):
        fake_gc.run(generation, seconds)
    assert [r.levelno for r in caplog.records] == levels
    assert all(f"gc generation {generation} collection took" in r.getMessage() for r in caplog.records)


def test_the_warning_line_keeps_the_fields_of_1_1_0(fake_gc: FakeGc, caplog: pytest.LogCaptureFixture) -> None:
    """A log query written for the 1.1.0 WARNING line still matches it."""
    _tuner(fake_gc, log_min_ms=500)
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        fake_gc.run(2, 2.2)
    (record,) = caplog.records
    message = record.getMessage()
    assert message.startswith("gc generation 2 collection took 2.200 s (started ")
    for field in ("collected 0", "frozen 0", "thresholds (2000, 10, 10)"):
        assert field in message


def test_the_limit_is_read_live_for_the_single_line(fake_gc: FakeGc, caplog: pytest.LogCaptureFixture) -> None:
    tuner = _tuner(fake_gc, log_min_ms=500)
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        fake_gc.run(2, 0.3)
        tuner.configure(freeze=True, thresholds=RAISED, log_min_ms=200)
        fake_gc.run(2, 0.3)
    assert [r.levelno for r in caplog.records] == [logging.INFO, logging.WARNING]


def test_the_event_and_the_counters_are_not_touched_by_the_single_line(fake_gc: FakeGc) -> None:
    """The slow collection still lands in `recent`, the counters and the last-hour book-keeping."""
    tuner = _tuner(fake_gc, log_min_ms=500)
    fake_gc.run(2, 2.2)
    assert tuner.count == [0, 0, 1]
    assert tuner.last_hour()["longest_pause_seconds"] == pytest.approx(2.2)
    assert len(tuner.recent) == 1


def test_full_collections_of_one_second_or_more_are_counted(fake_gc: FakeGc) -> None:
    tuner = _tuner(fake_gc)
    for seconds in (0.99, 1.0, 2.5):
        fake_gc.run(2, seconds)
    fake_gc.run(1, 3.0)  # not a full collection
    assert tuner.long_full == 2


# ---- the early raise: the pure core -------------------------------------------------------------------------------


def test_raise_early_sets_the_thresholds_and_does_nothing_else(fake_gc: FakeGc, caplog: pytest.LogCaptureFixture) -> None:
    tuner = _tuner(fake_gc, thresholds=RAISED)
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        assert tuner.raise_early() is True
        assert tuner.raise_early() is False  # the same settings again: no second change, no second line
    assert fake_gc.get_threshold() == RAISED
    assert fake_gc.collect_calls == fake_gc.freeze_calls == 0
    assert tuner.early_active and tuner.early_before == ORIGINAL
    assert tuner.applied is None and not tuner.frozen_by_us
    assert [r.getMessage() for r in caplog.records if "raised early" in r.getMessage()] == [
        "gc thresholds raised early: (2000, 10, 10) -> (50000, 10, 10); the freeze waits for the start-up delay"
    ]


def test_raise_early_follows_new_settings_and_keeps_the_first_original(fake_gc: FakeGc) -> None:
    tuner = _tuner(fake_gc, thresholds=RAISED)
    tuner.raise_early()
    tuner.configure(freeze=True, thresholds=(60000, 20, 15), log_min_ms=500)
    assert tuner.raise_early() is True
    assert fake_gc.get_threshold() == (60000, 20, 15)
    assert tuner.early_before == ORIGINAL


def test_raise_early_with_the_thresholds_already_in_force_says_nothing(fake_gc: FakeGc, caplog: pytest.LogCaptureFixture) -> None:
    """Configured thresholds equal to the collector's own: no change to report, but the state is the same as after a raise."""
    tuner = _tuner(fake_gc, thresholds=ORIGINAL)
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        assert tuner.raise_early() is False
    assert caplog.records == []
    assert fake_gc.get_threshold() == ORIGINAL
    assert tuner.early_active and tuner.early_before == ORIGINAL
    assert tuner.cancel_early(ORIGINAL) is True


def test_cancel_early_puts_the_original_back(fake_gc: FakeGc) -> None:
    tuner = _tuner(fake_gc, thresholds=RAISED)
    assert tuner.cancel_early(ORIGINAL) is False  # nothing was raised: nothing to undo
    tuner.raise_early()
    assert tuner.cancel_early(ORIGINAL) is True
    assert fake_gc.get_threshold() == ORIGINAL
    assert not tuner.early_active and tuner.early_before is None


def test_the_apply_after_an_early_raise_reports_the_original_thresholds(fake_gc: FakeGc, caplog: pytest.LogCaptureFixture) -> None:
    tuner = _tuner(fake_gc, thresholds=RAISED)
    tuner.raise_early()
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        result = tuner.apply(ACTION_APPLY_SERVICE)
    assert result["thresholds_before"] == [2000, 10, 10]
    assert result["thresholds"] == [50000, 10, 10]
    assert fake_gc.freeze_calls == 1 and fake_gc.collect_calls == 1
    assert not tuner.early_active
    assert any("thresholds (2000, 10, 10) -> (50000, 10, 10)" in r.getMessage() for r in caplog.records)


def test_restore_after_an_early_raise_gives_the_original_back(fake_gc: FakeGc) -> None:
    tuner = _tuner(fake_gc, thresholds=RAISED)
    tuner.raise_early()
    tuner.restore(ORIGINAL)
    assert fake_gc.get_threshold() == ORIGINAL
    assert not tuner.early_active
    assert fake_gc.unfreeze_calls == 0  # nothing was frozen by us


# ---- the start-up report: the pure core ----------------------------------------------------------------------------


def test_the_startup_apply_logs_one_report_made_from_the_window_before_it(
    fake_gc: FakeGc, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    tuner = _tuner(fake_gc, thresholds=RAISED)
    fake_gc.run(2, 0.4)
    fake_gc.run(2, 1.0)
    fake_gc.run(2, 2.0)
    fake_gc.run(1, 0.2)
    fake_gc.run(0, 0.01)
    clock.now += 300
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        tuner.apply(ACTION_STARTUP_APPLY)

    (record,) = _reports(caplog)
    assert record.levelno == logging.INFO
    message = record.getMessage()
    for field in (
        "window_s=304",
        "full_since_process_start=100",  # gc.get_stats() of the fake: the whole process, not only the observed part
        "full_observed=3",  # the apply's own full collection (1.5 s) is not part of the window
        "full_1s_or_more=2",
        "longest_full_s=2.000",
        "longest_any_s=2.000",
        "full_pause_s=3.400",
        "all_pause_s=3.610",
        "thresholds=(2000, 10, 10) 0-304 s",
    ):
        assert field in message, message
    assert tuner.count[2] == 4  # the apply's own collection happened and is counted from now on
    assert tuner.startup_report is not None and tuner.startup_report["full_observed"] == 3
    json.dumps(tuner.startup_report)


def test_the_report_names_the_thresholds_in_force_and_when_they_changed(
    fake_gc: FakeGc, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    tuner = _tuner(fake_gc, thresholds=RAISED)
    clock.now += 12
    tuner.raise_early()
    clock.now += 300
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        tuner.apply(ACTION_STARTUP_APPLY)
    (record,) = _reports(caplog)
    assert "thresholds=(2000, 10, 10) 0-12 s; (50000, 10, 10) 12-312 s" in record.getMessage()


def test_a_service_apply_logs_no_report(fake_gc: FakeGc, caplog: pytest.LogCaptureFixture) -> None:
    tuner = _tuner(fake_gc)
    with caplog.at_level(logging.INFO, logger="test_gc_early"):
        tuner.apply(ACTION_APPLY_SERVICE)
    assert _reports(caplog) == []
    assert tuner.startup_report is None


# ---- the early raise: in Home Assistant -----------------------------------------------------------------------------


async def test_a_1_1_0_entry_gets_the_early_raise_by_default(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    """An entry stored by 1.1.0 has no `early_thresholds`: it reads as on, nothing is migrated."""
    old = {k: v for k, v in DEFAULT_OPTIONS.items() if k != CONF_EARLY_THRESHOLDS}
    old.update({CONF_DAILY_MAINTENANCE: False, CONF_REFREEZE_HOURS: 0, CONF_FULL_MINUTES: 0})
    entry = MockConfigEntry(domain=DOMAIN, title="GC tuning", data={}, options=old)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert CONF_EARLY_THRESHOLDS not in entry.options
    assert fake_gc.get_threshold() == RAISED  # at set-up, not after 300 s
    assert fake_gc.collect_calls == 0 and fake_gc.freeze_calls == 0
    assert entry.runtime_data.tuner.applied is None


async def test_thresholds_at_set_up_freeze_after_the_delay(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    assert fake_gc.get_threshold() == RAISED
    assert fake_gc.collect_calls == 0 and fake_gc.freeze_calls == 0
    assert len(fake_gc.callbacks) == 1

    await _advance(hass, 299)
    assert fake_gc.freeze_calls == 0 and fake_gc.get_threshold() == RAISED

    await _advance(hass, 301)
    assert fake_gc.collect_calls == 1 and fake_gc.freeze_calls == 1
    assert fake_gc.get_threshold() == RAISED
    assert entry.runtime_data.tuner.applied["thresholds_before"] == [2000, 10, 10]
    assert not entry.runtime_data.tuner.early_active


async def test_early_option_off_changes_nothing_before_the_delay(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    await setup_entry(hass, {CONF_EARLY_THRESHOLDS: False})
    assert fake_gc.get_threshold() == ORIGINAL
    await _advance(hass, 299)
    assert fake_gc.get_threshold() == ORIGINAL
    await _advance(hass, 301)
    assert fake_gc.get_threshold() == RAISED and fake_gc.freeze_calls == 1


async def test_a_disabled_entry_is_not_touched_early(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, {**EARLY_ON, "enabled": False})
    assert fake_gc.get_threshold() == ORIGINAL
    await _advance(hass, 400)
    assert fake_gc.get_threshold() == ORIGINAL
    assert not entry.runtime_data.tuner.early_active


async def test_the_raise_comes_before_home_assistant_has_started(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    hass.set_state(CoreState.starting)
    await setup_entry(hass, EARLY_ON)
    assert fake_gc.get_threshold() == RAISED  # Home Assistant is still starting
    await _advance(hass, 10_000)
    assert fake_gc.freeze_calls == 0  # the freeze counts from the start, and there is none yet

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    await _advance(hass, 299)
    assert fake_gc.freeze_calls == 0
    await _advance(hass, 301)
    assert fake_gc.freeze_calls == 1 and fake_gc.get_threshold() == RAISED


async def test_unload_before_the_delay_gives_the_thresholds_back(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    assert fake_gc.get_threshold() == RAISED

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert fake_gc.get_threshold() == ORIGINAL
    assert fake_gc.freeze_calls == 0 and fake_gc.unfreeze_calls == 0
    assert fake_gc.callbacks == []
    await _advance(hass, 5000)
    assert fake_gc.freeze_calls == 0 and fake_gc.get_threshold() == ORIGINAL


async def test_unload_after_the_apply_still_gives_the_thresholds_back(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    await _advance(hass, 301)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert fake_gc.get_threshold() == ORIGINAL
    assert fake_gc.get_freeze_count() == 0


async def test_a_reload_before_the_delay_keeps_the_original_thresholds(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert fake_gc.get_threshold() == RAISED
    assert entry.runtime_data.original_thresholds == ORIGINAL  # not the raised ones the reload found in force
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert fake_gc.get_threshold() == ORIGINAL


async def test_the_option_follows_live_while_the_tuning_waits(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    assert state_of(hass, entry, "thresholds") == "50000 / 10 / 10"  # the sensor shows what is in force

    await _options(hass, entry, early_thresholds=False)
    assert fake_gc.get_threshold() == ORIGINAL
    assert state_of(hass, entry, "thresholds") == "2000 / 10 / 10"
    assert not entry.runtime_data.tuner.early_active

    await _options(hass, entry, early_thresholds=True)
    assert fake_gc.get_threshold() == RAISED
    assert state_of(hass, entry, "thresholds") == "50000 / 10 / 10"
    assert fake_gc.collect_calls == 0 and fake_gc.freeze_calls == 0

    await _advance(hass, 301)
    assert fake_gc.freeze_calls == 1


async def test_new_thresholds_while_waiting_are_in_force_at_once(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    await _options(hass, entry, threshold0=60000, threshold1=20)
    assert fake_gc.get_threshold() == (60000, 20, 10)
    await _advance(hass, 301)
    assert fake_gc.get_threshold() == (60000, 20, 10)
    assert fake_gc.freeze_calls == 1


async def test_disabling_while_waiting_gives_the_thresholds_back_and_enabling_raises_again(hass: HomeAssistant, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    await _options(hass, entry, enabled=False)
    assert fake_gc.get_threshold() == ORIGINAL
    assert not entry.runtime_data.tuner.early_active

    await _options(hass, entry, enabled=True)
    assert fake_gc.get_threshold() == RAISED
    assert fake_gc.freeze_calls == 0


async def test_an_apply_that_is_already_due_sets_the_thresholds_itself(
    hass: HomeAssistant, fake_gc: FakeGc, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=RUNTIME_LOG)
    entry = await setup_entry(hass, {**EARLY_ON, "enabled": False})
    entry.runtime_data.domain_data.started_at -= 1000  # the delay of this start is over
    await _options(hass, entry, enabled=True)

    assert fake_gc.freeze_calls == 1 and fake_gc.get_threshold() == RAISED
    assert not any("raised early" in r.getMessage() for r in caplog.records)


async def test_a_failing_early_raise_does_not_break_the_entry(hass: HomeAssistant, fake_gc: FakeGc, caplog: pytest.LogCaptureFixture) -> None:
    def boom(*args: Any) -> None:
        raise RuntimeError("collector refused")

    fake_gc.set_threshold = boom  # type: ignore[method-assign]
    entry = await setup_entry(hass, EARLY_ON)

    assert entry.state.value == "loaded"
    assert "gc early thresholds failed" in caplog.text
    assert fake_gc.get_threshold() == ORIGINAL


async def test_the_early_raise_on_the_real_collector(hass: HomeAssistant) -> None:
    """No fakes: the real thresholds move at set-up, nothing is frozen, and unload puts them back."""
    import gc

    before_threshold = gc.get_threshold()
    before_frozen = gc.get_freeze_count()
    entry = await setup_entry(hass, EARLY_ON)

    assert gc.get_threshold() == RAISED
    # Frozen objects are still freed by reference counting, so the count may fall while the
    # entry sets up; set-up froze nothing when it did not grow.
    assert gc.get_freeze_count() <= before_frozen

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert gc.get_threshold() == before_threshold


# ---- the start-up report: in Home Assistant ------------------------------------------------------------------------


async def test_one_report_after_the_delay_and_no_other_one_later(
    hass: HomeAssistant, fake_gc: FakeGc, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=RUNTIME_LOG)
    entry = await setup_entry(hass, EARLY_ON)
    fake_gc.run(2, 1.4)  # a start-up pause
    fake_gc.run(2, 0.3)

    await _advance(hass, 299)
    assert _reports(caplog) == []

    await _advance(hass, 301)
    (record,) = _reports(caplog)
    message = record.getMessage()
    assert "full_observed=2" in message and "full_1s_or_more=1" in message and "longest_full_s=1.400" in message
    assert "thresholds=(2000, 10, 10) 0-0 s; (50000, 10, 10) 0-" in message  # raised at set-up, a moment after the observer
    assert record.levelno == logging.INFO

    # more time, an options change, the apply service: no second report
    await _advance(hass, 3600)
    await _options(hass, entry, threshold0=60000)
    await hass.services.async_call(DOMAIN, "apply", {}, blocking=True, return_response=True)
    assert len(_reports(caplog)) == 1


async def test_the_report_without_the_early_raise_shows_the_original_thresholds_throughout(
    hass: HomeAssistant, fake_gc: FakeGc, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=RUNTIME_LOG)
    await setup_entry(hass, {CONF_EARLY_THRESHOLDS: False})
    await _advance(hass, 301)
    (record,) = _reports(caplog)
    assert "thresholds=(2000, 10, 10) 0-" in record.getMessage()
    assert "(50000, 10, 10)" not in record.getMessage()


async def test_diagnostics_hold_the_report(hass: HomeAssistant, hass_client: ClientSessionGenerator, fake_gc: FakeGc) -> None:
    entry = await setup_entry(hass, EARLY_ON)
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert data["runtime"]["early_thresholds_in_force"] is True
    assert data["runtime"]["startup_report"] is None

    await _advance(hass, 301)
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert data["runtime"]["early_thresholds_in_force"] is False
    assert data["runtime"]["startup_report"]["thresholds"][-1]["thresholds"] == [50000, 10, 10]


# ---- the option itself ---------------------------------------------------------------------------------------------


def test_the_option_defaults_to_on_and_old_entries_read_it_as_on() -> None:
    assert DEFAULT_OPTIONS[CONF_EARLY_THRESHOLDS] is True
    old = {"enabled": True, "start_delay": 300, "threshold0": 50000, "threshold1": 10, "threshold2": 10, "freeze": True, "log_min_ms": 500}
    assert normalize_options(old)[CONF_EARLY_THRESHOLDS] is True
    assert normalize_options({**old, CONF_EARLY_THRESHOLDS: False})[CONF_EARLY_THRESHOLDS] is False
    assert normalize_options({**old, CONF_EARLY_THRESHOLDS: 0})[CONF_EARLY_THRESHOLDS] is False
