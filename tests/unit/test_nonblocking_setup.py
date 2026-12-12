"""Tests for the non-blocking (deferred) first refresh."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hydroqc import async_setup_entry, async_unload_entry
from custom_components.hydroqc.const import DOMAIN
from custom_components.hydroqc.coordinator import HydroQcDataCoordinator


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let HA load the hydroqc custom integration."""


def _entry_loaded(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    """Return True when the config entry reached the loaded state."""
    return hass.config_entries.async_get_entry(entry.entry_id).state is ConfigEntryState.LOADED


class _SetupPatches:
    """Context manager patching the portal away around coordinator setup."""

    def __enter__(self) -> None:
        webuser = MagicMock()
        webuser.close_session = AsyncMock()
        public_client = MagicMock()
        public_client.close_session = AsyncMock()
        self._cm = (
            patch(
                "custom_components.hydroqc.coordinator.base.WebUser",
                return_value=webuser,
            ),
            patch(
                "custom_components.hydroqc.coordinator.base.PublicDataClient",
                return_value=public_client,
            ),
            patch("custom_components.hydroqc.coordinator.base.async_track_time_change"),
            patch(
                "custom_components.hydroqc.HydroQcDataCoordinator.async_restore_session",
                AsyncMock(),
            ),
        )
        for c in self._cm:
            c.start()

    def __exit__(self, *args: object) -> None:
        for c in self._cm:
            c.stop()


async def _setup_loaded(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    refresh: AsyncMock,
    contract: MagicMock | None = None,
    history_days: int | None = None,
) -> None:
    """Drive the entry through HA's own setup with the refresh stubbed."""
    entry.add_to_hass(hass)
    if history_days is not None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "history_days": history_days}
        )
    with _SetupPatches(), patch.object(HydroQcDataCoordinator, "async_refresh", refresh):
        if contract is not None:
            # Pre-seed a fetched contract before setup runs
            orig_init = HydroQcDataCoordinator.__init__

            def seeded_init(self, hass, entry, *args, **kwargs):  # type: ignore[no-untyped-def]
                orig_init(self, hass, entry, *args, **kwargs)
                self._contract = contract
                self._customer = MagicMock()

            with patch.object(HydroQcDataCoordinator, "__init__", seeded_init):
                await hass.config_entries.async_setup(entry.entry_id)
        else:
            await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def test_setup_completes_with_refresh_pending(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Setup returns and the entry is loaded while the refresh is pending."""
    release = asyncio.Event()

    async def hanging_refresh(self=None) -> None:
        await release.wait()

    entry = mock_config_entry
    entry.add_to_hass(hass)
    # Bypass the platform forward (entities need data); only the integration
    # module's own setup behaviour is under test here.
    entry.async_on_unload = lambda *a: MagicMock()

    with (
        _SetupPatches(),
        patch.object(HydroQcDataCoordinator, "async_refresh", side_effect=hanging_refresh),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
    ):
        # Direct call: proves setup itself never awaits the refresh
        result = await async_setup_entry(hass, entry)
        assert result is True
        coordinator: HydroQcDataCoordinator = hass.data[DOMAIN][entry.entry_id]
        assert coordinator._initial_refresh_task is not None
        assert not coordinator._initial_refresh_task.done()

        # Let the task finish so the test does not leak it
        release.set()
        await coordinator._initial_refresh_task


async def test_deferred_refresh_runs_after_setup(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """The deferred task calls async_refresh once after setup."""
    refresh = AsyncMock(return_value=None)
    await _setup_loaded(hass, mock_config_entry, refresh)
    assert refresh.await_count == 1
    assert _entry_loaded(hass, mock_config_entry)


async def test_history_import_runs_after_fetch(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """history_days is consumed once, after the first successful fetch."""
    refresh = AsyncMock(return_value=None)
    # async_sync_consumption_history is sync (it schedules a background task)
    sync = MagicMock()
    contract = MagicMock()

    with (
        patch.object(HydroQcDataCoordinator, "async_sync_consumption_history", sync),
        patch.object(HydroQcDataCoordinator, "async_shutdown", AsyncMock()),
    ):
        await _setup_loaded(hass, mock_config_entry, refresh, contract=contract, history_days=731)

    assert "history_days" not in mock_config_entry.data
    assert sync.call_count == 1
    sync.assert_called_once_with(days_back=731)


async def test_failed_refresh_leaves_entry_loaded(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A failing first refresh logs and leaves the entry loaded."""
    refresh = AsyncMock(side_effect=RuntimeError("portal down"))
    await _setup_loaded(hass, mock_config_entry, refresh)
    assert _entry_loaded(hass, mock_config_entry)


async def test_unload_cancels_in_flight_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Unloading cancels the deferred task instead of destroying it pending."""
    release = asyncio.Event()

    async def hanging_refresh(self=None) -> None:
        await release.wait()

    entry = mock_config_entry
    entry.add_to_hass(hass)
    with (
        _SetupPatches(),
        patch.object(HydroQcDataCoordinator, "async_refresh", side_effect=hanging_refresh),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        coordinator: HydroQcDataCoordinator = hass.data[DOMAIN][entry.entry_id]
        task = coordinator._initial_refresh_task
        assert task is not None and not task.done()

        unload_ok = await async_unload_entry(hass, entry)
        assert unload_ok is True
        assert task.cancelled() or task.done()
