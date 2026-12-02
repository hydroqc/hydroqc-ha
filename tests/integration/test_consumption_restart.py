"""Regression tests for restarting an hourly consumption import."""

import datetime as dt
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.recorder import statistics
from homeassistant.components.recorder.core import Recorder
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_recorder_block_till_done,
)

from custom_components.hydroqc.coordinator import HydroQcDataCoordinator
from custom_components.hydroqc.statistics_manager import StatisticsManager
from custom_components.hydroqc.utils import TZ


@pytest.fixture
def portal_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_webuser: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    enable_custom_integrations: None,
) -> MockConfigEntry:
    """Set up a portal entry with a simulated Hydro-Québec account."""
    mock_config_entry.add_to_hass(hass)
    monkeypatch.setattr(
        "custom_components.hydroqc.coordinator.base.WebUser", MagicMock(return_value=mock_webuser)
    )
    monkeypatch.setattr(
        "custom_components.hydroqc.coordinator.base.PublicDataClient.fetch_peak_data", AsyncMock()
    )
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
    return mock_config_entry


@pytest.mark.freeze_time("2026-12-02 16:00:00+00:00", tick=True)
@pytest.mark.parametrize(
    ("stored_hours", "first_request"),
    [(24, dt.date(2026, 11, 28)), (15, dt.date(2026, 11, 27)), (120, None)],
    ids=["complete-last-day", "partial-last-day", "up-to-date"],
)
async def test_restart_hourly_consumption(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    portal_entry: MockConfigEntry,
    mock_webuser: MagicMock,
    *,
    stored_hours: int,
    first_request: dt.date | None,
) -> None:
    """Resume at the first unfinished local day and submit each requested date once."""
    start = dt.datetime(2026, 11, 27, tzinfo=TZ)
    today = dt.date(2026, 12, 2)
    series = "hydroqc:home_hourly_consumption"
    manager = StatisticsManager(hass, None, "D", lambda _: series)
    statistics.async_add_external_statistics(
        hass,
        manager.build_statistics_metadata("total"),
        [
            {"start": start + dt.timedelta(hours=h), "state": 1.0, "sum": float(h + 1)}
            for h in range(stored_hours)
        ],
    )
    await async_recorder_block_till_done(hass)

    async def hourly(day: dt.date) -> dict[str, object]:
        # Complete the preceding day's writes before the next provider response.
        await async_recorder_block_till_done(hass)
        return {
            "results": {
                "listeDonneesConsoEnergieHoraire": [
                    {"heure": f"{hour:02d}:00:00", "consoTotal": 1.0}
                    for hour in range(24)
                    if day < today
                ]
            }
        }

    contract = mock_webuser.customers[0].accounts[0].contracts[0]
    contract.get_hourly_consumption = AsyncMock(side_effect=hourly)
    assert await hass.config_entries.async_setup(portal_entry.entry_id)
    coordinator = hass.data["hydroqc"][portal_entry.entry_id]
    try:
        await hass.async_block_till_done()
        await coordinator._regular_sync_task
        await async_recorder_block_till_done(hass)
        expected = (
            [first_request + dt.timedelta(days=i) for i in range((today - first_request).days + 1)]
            if first_request
            else []
        )
        assert [
            call.args[0] for call in contract.get_hourly_consumption.await_args_list
        ] == expected

        rows = await recorder_mock.async_add_executor_job(
            statistics.statistics_during_period,
            hass,
            start,
            dt.datetime.combine(today, dt.time.min, TZ),
            {series},
            "hour",
            None,
            {"sum"},
        )
        assert [row["sum"] for row in rows[series]] == list(range(1, 121))
        assert await manager.determine_sync_start_date() == (False, None)
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("initial", "option", "expected"),
    [(True, None, 1), (False, True, 1), (True, False, 0)],
    ids=["enabled-at-setup", "enabled-later", "disabled-later"],
)
async def test_startup_schedules_consumption_once(
    hass: HomeAssistant,
    portal_entry: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    *,
    initial: bool,
    option: bool | None,
    expected: int,
) -> None:
    """Entry setup schedules consumption once when enabled in the current configuration."""
    hass.config_entries.async_update_entry(
        portal_entry,
        data={**portal_entry.data, "enable_consumption_sync": initial},
        options={} if option is None else {"enable_consumption_sync": option},
    )
    sync = AsyncMock()
    monkeypatch.setattr(HydroQcDataCoordinator, "_async_regular_consumption_sync", sync)
    assert await hass.config_entries.async_setup(portal_entry.entry_id)
    try:
        await hass.async_block_till_done()
        assert sync.await_count == expected
    finally:
        await hass.data["hydroqc"][portal_entry.entry_id].async_shutdown()
