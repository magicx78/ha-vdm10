"""Regression tests from the December 2026 audit."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest

from custom_components.hikvision_access.api import (
    HikvisionResponseError,
    device_local_now,
    parse_acs_events,
    parse_door_capabilities,
    parse_users,
)
from custom_components.hikvision_access.const import (
    DOMAIN,
    ISSUE_TWO_WAY_AUDIO_DISABLED,
    OPT_TWO_WAY_AUDIO_GUARD,
    POLL_OVERLAP_SECONDS,
)

from .conftest import (
    AUDIO_OFF,
    TEST_ENTRY_DATA,
    FakeResponse,
    FakeSession,
    advance_time,
    make_api,
    make_burst,
    make_mock_api,
    resolve_entity_id,
    setup_integration,
)

REFUSED = (
    "<ResponseStatus><statusCode>4</statusCode>"
    "<statusString>Invalid Operation</statusString></ResponseStatus>"
)


def test_malformed_fields_do_not_fail_the_page() -> None:
    """Null or junk numbers fall back instead of raising."""
    events, more = parse_acs_events(
        {
            "AcsEvent": {
                "InfoList": [
                    None,
                    {"time": "2026-12-28 10:00:00", "minor": None, "doorNo": ""},
                    {"time": "2026-12-28 10:00:01", "minor": 1, "cardNo": "77"},
                ]
            }
        }
    )
    assert [event.minor for event in events] == [0, 1]
    assert events[0].door_no == 1
    assert more is False

    users, _ = parse_users(
        {"UserInfoSearch": {"UserInfo": [{"employeeNo": "1", "numOfCard": None}]}}
    )
    assert users[0].num_cards == 0

    caps = parse_door_capabilities('<Cap><doorNo min="" max="x"/></Cap>')
    assert (caps.door_min, caps.door_max) == (1, 1)


@pytest.mark.parametrize("command", ["door", "reboot"])
async def test_refused_command_raises(command: str) -> None:
    """HTTP 200 with a failing ResponseStatus is not a success."""
    api = make_api(FakeSession([FakeResponse(200, {}, REFUSED)]))
    with pytest.raises(HikvisionResponseError, match="Invalid Operation"):
        await (api.async_open_door(1) if command == "door" else api.async_reboot())


async def test_failed_door_open_is_a_home_assistant_error(hass: HomeAssistant) -> None:
    """The service call reports the reason instead of an unknown error."""
    api = make_mock_api([])
    entry = await setup_integration(hass, api)
    api.async_open_door.side_effect = HikvisionResponseError("Device refused")
    entity_id = resolve_entity_id(hass, "lock", entry, "door_1_lock")
    with pytest.raises(HomeAssistantError, match="Device refused"):
        await hass.services.async_call(
            "lock", "open", {ATTR_ENTITY_ID: entity_id}, blocking=True
        )


async def test_two_swipes_in_one_poll_are_two_state_changes(
    hass: HomeAssistant,
) -> None:
    """Automations must see every swipe, not only the last one of a poll."""
    api = make_mock_api([])
    entry = await setup_integration(hass, api)
    entity_id = resolve_entity_id(hass, "event", entry, "door_1_event")
    persons: list[str] = []

    @callback
    def _record(event: Event) -> None:
        if event.data["entity_id"] == entity_id:
            persons.append(event.data["new_state"].attributes["person"])

    hass.bus.async_listen("state_changed", _record)
    now = device_local_now().replace(microsecond=0)
    api.async_get_acs_events.return_value = [
        *make_burst(now - timedelta(seconds=5), "Alice", "1234567890"),
        *make_burst(now, "Bob", "9876543210"),
    ]
    await advance_time(hass, 3)
    assert persons == ["Alice", "Bob"]


async def test_window_never_starts_in_the_future(hass: HomeAssistant) -> None:
    """After the clocks go back, new swipes must still fall in the window."""
    api = make_mock_api([])
    entry = await setup_integration(hass, api)
    coordinator = entry.runtime_data.coordinator
    coordinator._last_device_time = device_local_now() + timedelta(minutes=55)
    await coordinator.async_refresh()
    start = api.async_get_acs_events.call_args[0][0]
    assert start <= device_local_now() - timedelta(seconds=POLL_OVERLAP_SECONDS)


async def test_backlog_after_outage_is_not_replayed(hass: HomeAssistant) -> None:
    """Old swipes update the sensors silently; fresh ones are reported."""
    api = make_mock_api([])
    entry = await setup_integration(hass, api)
    coordinator = entry.runtime_data.coordinator
    coordinator._last_poll_success = dt_util.utcnow() - timedelta(hours=2)

    now = device_local_now().replace(microsecond=0)
    old = now - timedelta(hours=1)
    fresh = now - timedelta(seconds=5)
    api.async_get_acs_events.return_value = [
        *make_burst(old, "Alice", "1234567890"),
        *make_burst(fresh, "Bob", "9876543210"),
    ]
    await coordinator.async_refresh()
    assert [event.name for event in coordinator.data.new_events] == ["Bob"]
    assert coordinator.data.last_granted == {"Alice": old, "Bob": fresh}


async def test_last_granted_survives_reload(hass: HomeAssistant) -> None:
    """The last grant is restored when the startup poll no longer covers it."""
    when = device_local_now().replace(microsecond=0) - timedelta(seconds=30)
    api = make_mock_api(make_burst(when, "Alice", "1234567890"))
    entry = await setup_integration(hass, api)
    entity_id = resolve_entity_id(hass, "sensor", entry, "person_Alice")
    before = hass.states.get(entity_id).state

    api.async_get_acs_events.return_value = []
    with patch(
        "custom_components.hikvision_access.HikvisionAccessAPI", return_value=api
    ):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.data.last_granted == {}
    assert hass.states.get(entity_id).state == before


async def test_reconfigure_reloads_once_without_deprecation(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """HA 2026.6+ rejects an update listener next to a reloading flow."""
    api = make_mock_api([])
    entry = await setup_integration(hass, api)
    result = await entry.start_reconfigure_flow(hass)
    with (
        patch(
            "custom_components.hikvision_access.HikvisionAccessAPI", return_value=api
        ),
        patch(
            "custom_components.hikvision_access.config_flow.HikvisionAccessAPI",
            return_value=make_mock_api([]),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**TEST_ENTRY_DATA, "host": "192.0.2.11"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert api.async_get_device_info.await_count == 2
    assert "update listener" not in caplog.text


async def test_repairs_issue_is_removed_on_unload(hass: HomeAssistant) -> None:
    """An unloaded entry leaves no repairs issue behind."""
    api = make_mock_api([])
    api.async_get_two_way_audio.return_value = AUDIO_OFF
    entry = await setup_integration(hass, api, {OPT_TWO_WAY_AUDIO_GUARD: True})
    coordinator = entry.runtime_data.coordinator
    for _ in range(2):
        coordinator._two_way_audio_last_check = None
        await coordinator.async_refresh()
    issue_id = f"{ISSUE_TWO_WAY_AUDIO_DISABLED}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
