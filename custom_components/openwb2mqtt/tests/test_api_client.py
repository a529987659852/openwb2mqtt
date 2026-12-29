"""Check authentication and the one retry of the HTTP API client.

The test uses a fake aiohttp session, so it needs no running Home Assistant
and no wallbox.
"""

import asyncio
import logging
from typing import Any

import aiohttp
from custom_components.openwb2mqtt.api_client import (
    OpenWB2MqttApiClient,
    OpenWB2MqttApiClientCommunicationError,
)
import pytest

ANSWER = {"success": True}


class FakeResponse:
    """Answer of a request that worked."""

    def __init__(self, status: int = 200) -> None:
        self.status = status

    def raise_for_status(self) -> None:
        """The HTTP status is always OK."""

    async def json(self) -> dict[str, Any]:
        """Return the JSON answer."""
        return ANSWER


class FakeSession:
    """Session that raises the given exceptions, one per call, then answers."""

    def __init__(self, errors: list[Exception], status: int = 200) -> None:
        """Store the exceptions for the first calls."""
        self.errors = errors
        self.calls = 0
        self.requests: list[dict[str, Any]] = []
        self.status = status

    async def request(self, **kwargs: Any) -> FakeResponse:
        """Raise the next exception or return an answer."""
        self.calls += 1
        self.requests.append(kwargs)
        if self.errors:
            raise self.errors.pop(0)
        return FakeResponse(self.status)


def _make_client(session: FakeSession) -> OpenWB2MqttApiClient:
    """Return a client that uses the fake session."""
    return OpenWB2MqttApiClient(
        api_url="http://openwb.local/simpleapi.php",
        token=None,
        session=session,  # type: ignore[arg-type]
    )


def test_retry_after_dropped_connection() -> None:
    """A dropped connection is retried once and the answer is returned."""
    session = FakeSession([aiohttp.ServerDisconnectedError()])
    result = asyncio.run(_make_client(session).async_set_data({"chargemode": "pv"}))
    assert result == ANSWER
    assert session.calls == 2


def test_no_second_retry() -> None:
    """If the retry also fails, the error is raised."""
    session = FakeSession(
        [aiohttp.ServerDisconnectedError(), aiohttp.ServerDisconnectedError()]
    )
    with pytest.raises(OpenWB2MqttApiClientCommunicationError):
        asyncio.run(_make_client(session).async_get_data({"get_chargepoint_all": "6"}))
    assert session.calls == 2


def test_no_retry_after_timeout() -> None:
    """A timeout is not retried."""
    session = FakeSession([aiohttp.ServerTimeoutError()])
    with pytest.raises(OpenWB2MqttApiClientCommunicationError):
        asyncio.run(_make_client(session).async_get_data({"get_chargepoint_all": "6"}))
    assert session.calls == 1


def _make_auth_client(session: FakeSession) -> OpenWB2MqttApiClient:
    """Return a client authenticating with an openWB user."""
    return OpenWB2MqttApiClient(
        api_url="https://openwb.local/openWB/simpleAPI/simpleapi.php",
        token=None,
        session=session,  # type: ignore[arg-type]
        username="homeassistant",
        password="example password & +",
    )


def test_read_with_credentials(caplog: pytest.LogCaptureFixture) -> None:
    """Read parameters and credentials are form-encoded, never in the query."""
    session = FakeSession([])
    params = {"get_chargepoint_all": "6"}
    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(_make_auth_client(session).async_get_data(params)) == ANSWER
    request = session.requests[0]
    assert request["method"] == "post"
    assert request["params"] is None
    assert request["data"] == {
        "get_chargepoint_all": "6",
        "username": "homeassistant",
        "password": "example password & +",
    }
    assert request["headers"] == {}
    assert request["allow_redirects"] is False
    assert params == {"get_chargepoint_all": "6"}
    assert "example password & +" not in caplog.text
    assert "homeassistant" not in caplog.text


def test_write_with_credentials_and_retry() -> None:
    """Each retry sends the credentials and the unchanged command as form data."""
    session = FakeSession([aiohttp.ServerDisconnectedError()])
    data = {"chargemode": "pv", "chargepoint_nr": "6"}
    assert asyncio.run(_make_auth_client(session).async_set_data(data)) == ANSWER
    assert session.calls == 2
    for request in session.requests:
        assert request["method"] == "post"
        assert request["params"] is None
        assert request["data"] == {
            **data,
            "username": "homeassistant",
            "password": "example password & +",
        }
    assert data == {"chargemode": "pv", "chargepoint_nr": "6"}


@pytest.mark.parametrize("token", [None, "legacy-token"])
def test_legacy_read_unchanged(token: str | None) -> None:
    """Unauthenticated and Bearer-token clients still read using GET."""
    session = FakeSession([])
    client = OpenWB2MqttApiClient(
        api_url="http://openwb.local/simpleapi.php",
        token=token,
        session=session,  # type: ignore[arg-type]
    )
    params = {"list_components": "all"}
    assert asyncio.run(client.async_get_data(params)) == ANSWER
    request = session.requests[0]
    assert request["method"] == "get"
    assert request["params"] == params
    assert request["data"] is None
    assert request["headers"] == ({"Authorization": f"Bearer {token}"} if token else {})
    assert request["allow_redirects"] is True


@pytest.mark.parametrize("token", [None, "legacy-token"])
def test_legacy_write_unchanged(token: str | None) -> None:
    """Unauthenticated and Bearer-token clients still send ordinary POSTs."""
    session = FakeSession([])
    client = OpenWB2MqttApiClient(
        api_url="http://openwb.local/simpleapi.php",
        token=token,
        session=session,  # type: ignore[arg-type]
    )
    data = {"chargemode": "pv"}
    assert asyncio.run(client.async_set_data(data)) == ANSWER
    request = session.requests[0]
    assert request["method"] == "post"
    assert request["params"] is None
    assert request["data"] == data
    assert request["headers"] == ({"Authorization": f"Bearer {token}"} if token else {})
    assert request["allow_redirects"] is True


@pytest.mark.parametrize("username,password", [("user", None), (None, "secret")])
def test_incomplete_credentials(username: str | None, password: str | None) -> None:
    """Partial credentials are rejected before any request is sent."""
    session = FakeSession([])
    with pytest.raises(ValueError, match="Both username and password"):
        OpenWB2MqttApiClient(
            api_url="https://openwb.local/simpleapi.php",
            token=None,
            session=session,  # type: ignore[arg-type]
            username=username,
            password=password,
        )
    assert session.calls == 0


def test_https_required() -> None:
    """Credentials must not be sent over unencrypted HTTP."""
    session = FakeSession([])
    with pytest.raises(ValueError, match="requires HTTPS"):
        OpenWB2MqttApiClient(
            api_url="http://openwb.local/simpleapi.php",
            token=None,
            session=session,  # type: ignore[arg-type]
            username="user",
            password="secret",
        )
    assert session.calls == 0


def test_authenticated_redirect_is_refused() -> None:
    """Do not follow a redirect with username/password in the request body."""
    session = FakeSession([], status=307)
    with pytest.raises(
        OpenWB2MqttApiClientCommunicationError, match="Redirect refused"
    ):
        asyncio.run(
            _make_auth_client(session).async_get_data({"list_components": "all"})
        )
    assert session.calls == 1
    assert session.requests[0]["allow_redirects"] is False
