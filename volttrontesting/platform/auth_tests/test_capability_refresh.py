"""Tests for the capability refetch before a gated RPC is refused (#3419).

A user that has just connected is known to the auth service before the
capabilities reach the agent that hosts the gated method. The gate asks the
auth service again before it refuses.
"""
import types
from unittest.mock import MagicMock

import gevent
import pytest

from volttron.platform import jsonrpc
from volttron.platform.vip.agent.subsystems import auth as auth_module
from volttron.platform.vip.agent.subsystems.auth import Auth
from volttron.platform.vip.agent.subsystems.rpc import RPC

CAP = "edit_config_store"
NEW = {"new.agent": {CAP: {"identity": "new.agent"}}}


class _AuthService:
    """Stands in for the auth service end of the get_user_to_capabilities call."""

    def __init__(self, *maps):
        self.maps = list(maps)
        self.calls = 0

    def call(self, peer, method):
        self.calls += 1
        result = self.maps[min(self.calls, len(self.maps)) - 1]
        reply = MagicMock()
        reply.get.side_effect = lambda timeout=None: result
        return reply


def _auth(service):
    rpc = MagicMock()
    rpc.call = service.call
    # the subsystem holds weak references to core and rpc, so the test keeps them alive
    core = MagicMock()
    auth = Auth(MagicMock(), core, rpc)
    auth._keep = core, rpc
    return auth


@pytest.fixture
def clock(monkeypatch):
    now = types.SimpleNamespace(value=1000.0)
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now.value)
    return now


def test_refresh_returns_capabilities_the_cache_does_not_have_yet():
    service = _AuthService({}, NEW)
    auth = _auth(service)
    assert auth.get_capabilities("new.agent") == []

    assert auth.refresh_capabilities("new.agent") == NEW["new.agent"]
    assert service.calls == 2


def test_refresh_is_limited_for_each_user(clock):
    service = _AuthService({}, NEW)
    auth = _auth(service)
    auth.get_capabilities("someone")

    auth.refresh_capabilities("denied.agent")
    auth.refresh_capabilities("denied.agent")
    assert service.calls == 2, "the second refresh of the same user must use the cache"

    auth.refresh_capabilities("another.agent")
    assert service.calls == 3, "another user is not limited by the first"

    clock.value += auth_module._REFRESH_INTERVAL + 0.1
    auth.refresh_capabilities("denied.agent")
    assert service.calls == 4, "the limit lapses after the interval"


def test_refreshed_users_are_bounded(clock, monkeypatch):
    monkeypatch.setattr(auth_module, "_REFRESHED_USERS_LIMIT", 2)
    service = _AuthService({})
    auth = _auth(service)
    auth.get_capabilities("someone")
    calls = service.calls

    for user in ("a", "b", "c"):
        auth.refresh_capabilities(user)
    assert service.calls == calls + 2, "no new user is refreshed once the limit is reached"
    assert len(auth._last_refresh) == 2

    clock.value += auth_module._REFRESH_INTERVAL + 0.1
    auth.refresh_capabilities("c")
    assert service.calls == calls + 3, "expired users make room"


def test_a_caller_waits_for_a_fetch_that_is_under_way():
    release = gevent.event.Event()
    maps = [{}, NEW]
    calls = []

    def call(peer, method):
        calls.append(method)
        result = maps[len(calls) - 1]
        reply = MagicMock()

        def get(timeout=None):
            release.wait(5)
            return result
        reply.get.side_effect = get
        return reply

    rpc = MagicMock()
    rpc.call = call
    keep = MagicMock()
    auth = Auth(MagicMock(), keep, rpc)
    release.set()
    auth.get_capabilities("x")
    release.clear()

    refresher = gevent.spawn(auth.refresh_capabilities, "new.agent")
    gevent.sleep(0.05)    # the fetch is now waiting for the reply
    other = gevent.spawn(auth.get_capabilities, "new.agent")
    gevent.sleep(0.05)
    assert not other.ready(), "the second caller must wait, not read the stale cache"

    release.set()
    gevent.joinall([refresher, other], timeout=5)
    assert other.value == NEW["new.agent"]
    assert len(calls) == 2


def _gate(get_caps, refresh_caps, required=frozenset({CAP})):
    owner = MagicMock()
    owner.vip.auth.get_capabilities.side_effect = get_caps
    owner.vip.auth.refresh_capabilities.side_effect = refresh_caps
    rpc = object.__new__(RPC)
    rpc._enable_auth = True
    rpc._message_bus = "zmq"
    rpc._owner = owner
    rpc.context = types.SimpleNamespace(vip_message=types.SimpleNamespace(user="new.agent"))
    return rpc._add_auth_check(lambda: "ran", set(required)), owner.vip.auth


def test_gate_allows_a_user_whose_capabilities_arrive_with_the_refresh():
    checked, auth = _gate(lambda user: {}, lambda user: {CAP: None})
    assert checked() == "ran"
    auth.refresh_capabilities.assert_called_once_with("new.agent")


def test_gate_still_refuses_when_the_refresh_does_not_grant_the_capability():
    checked, auth = _gate(lambda user: {}, lambda user: {})
    with pytest.raises(jsonrpc.Error):
        checked()
    auth.refresh_capabilities.assert_called_once_with("new.agent")


def test_gate_does_not_refresh_when_the_cache_already_grants_the_capability():
    checked, auth = _gate(lambda user: {CAP: None}, lambda user: pytest.fail("refreshed"))
    assert checked() == "ran"
    auth.refresh_capabilities.assert_not_called()


def test_gate_does_not_refresh_for_a_method_that_needs_no_capability():
    checked, auth = _gate(lambda user: {}, lambda user: pytest.fail("refreshed"), required={""})
    assert checked() == "ran"
    auth.refresh_capabilities.assert_not_called()
