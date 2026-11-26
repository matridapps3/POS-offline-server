"""The online/offline decision, and one real check against a fake Railway."""

import asyncio

import httpx

from offline_server.health import HealthMonitor, check_once


def test_first_result_sets_the_mode_at_once():
    assert HealthMonitor(switch_after=2).record(False) == "offline"
    assert HealthMonitor(switch_after=2).record(True) == "online"


def test_one_miss_is_a_blip():
    m = HealthMonitor(switch_after=2)
    m.record(True)
    assert m.record(False) == "online"
    assert m.record(True) == "online"
    assert m.record(False) == "online"


def test_two_misses_in_a_row_go_offline():
    m = HealthMonitor(switch_after=2)
    m.record(True)
    m.record(False)
    assert m.record(False) == "offline"


def test_coming_back_also_needs_two_in_a_row():
    m = HealthMonitor(switch_after=2)
    m.record(False)
    assert m.record(True) == "offline"
    assert m.record(False) == "offline"
    assert m.record(True) == "offline"
    assert m.record(True) == "online"


def test_switch_time_and_last_ok_are_kept():
    m = HealthMonitor(switch_after=2)
    m.record(True)
    first_switch = m.mode_since
    m.record(False)
    m.record(False)
    assert m.mode_since is not None and m.mode_since >= first_switch
    assert m.last_ok_at is not None and m.last_ok_at < m.last_check_at


def check_with(handler) -> bool:
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await check_once(client, "https://main.test", timeout=1)

    return asyncio.run(run())


def test_check_once_wants_a_200_that_says_ok():
    assert check_with(lambda r: httpx.Response(200, json={"ok": True})) is True
    assert check_with(lambda r: httpx.Response(503, json={"ok": False})) is False
    assert check_with(lambda r: httpx.Response(200, json={"ok": False})) is False
    assert check_with(lambda r: httpx.Response(200, text="<html>captive wifi page</html>")) is False


def test_check_once_counts_no_network_as_a_miss():
    def down(request):
        raise httpx.ConnectError("no route", request=request)

    assert check_with(down) is False


def test_check_once_asks_the_health_route():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    check_with(handler)
    assert seen == ["https://main.test/healthz"]
