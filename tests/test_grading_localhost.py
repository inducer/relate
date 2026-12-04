from __future__ import annotations


__copyright__ = "Copyright (C) 2026 University of Illinois Board of Trustees"

__license__ = """
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
"""

import http.client
import socket
import ssl
import time
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from django.core.exceptions import ImproperlyConfigured

from relate import grading_client as client


if TYPE_CHECKING:
    from pytest_django.fixtures import Settings


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_loopback_http_needs_explicit_opt_in(host: str, settings: Settings) -> None:
    settings.RELATE_GRADING_AGENTS = [f"http://{host}:9443"]
    settings.RELATE_GRADING_INSECURE_LOCALHOST = False
    with pytest.raises(ImproperlyConfigured):
        client.Config.load()
    settings.RELATE_GRADING_INSECURE_LOCALHOST = True
    settings.RELATE_GRADING_CA_CERT = None
    settings.RELATE_GRADING_CLIENT_CERT = None
    settings.RELATE_GRADING_CLIENT_KEY = None
    config = client.Config.load()
    assert config.context is None
    assert config.insecure_localhost


@pytest.mark.parametrize("host", [
    "example.edu", "0.0.0.0", "[::]", "192.168.1.1", "127.0.0.2",
    "localhost.example.edu", "localhost.", "127.1", "2130706433",
    "[::ffff:127.0.0.1]", "localhost@evil.example", "localhost/path",
    "localhost?query", "localhost#fragment", "user@localhost",
])
def test_http_rejects_other_addresses_even_with_opt_in(host: str) -> None:
    with pytest.raises(ImproperlyConfigured):
        client._agent_url(f"http://{host}", insecure_localhost=True)


@pytest.mark.parametrize("flag", [1, "true", None])
def test_insecure_setting_must_be_boolean(flag: object, settings: Settings) -> None:
    settings.RELATE_GRADING_AGENTS = ["http://localhost:9443"]
    settings.RELATE_GRADING_INSECURE_LOCALHOST = flag
    with pytest.raises(ImproperlyConfigured):
        client.Config.load()


def test_mixed_agents_still_require_tls_credentials(settings: Settings) -> None:
    settings.RELATE_GRADING_AGENTS = ["http://localhost:9443", "https://agent.example"]
    settings.RELATE_GRADING_INSECURE_LOCALHOST = True
    settings.RELATE_GRADING_CLIENT_KEY = None
    with pytest.raises(ImproperlyConfigured, match="certificate and key"):
        client.Config.load()


def test_http_localhost_is_pinned_without_dns(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.RELATE_GRADING_AGENTS = ["http://localhost:9443"]
    settings.RELATE_GRADING_INSECURE_LOCALHOST = True
    config = client.Config.load()
    connection = Mock()
    connection.getresponse.return_value.status = 200
    connection.getresponse.return_value.read.return_value = b"{}"
    constructor = Mock(return_value=connection)
    monkeypatch.setattr(client, "_DeadlineHTTPSConnection", constructor)
    client._http(config, config.agents[0], "GET", "/v1/status", time.monotonic() + 1)
    assert constructor.call_args.args == ("127.0.0.1", 9443)
    assert constructor.call_args.kwargs["context"] is None


def test_http_connection_skips_tls_and_defaults_to_port_80(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = Mock(spec=socket.socket)
    connect = Mock()
    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    wrap = Mock()
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    connection = client._DeadlineHTTPSConnection(
        "127.0.0.1", None, timeout=1, context=None, deadline=time.monotonic() + 1)
    connection.sock = sock
    connection.connect()
    assert connection.port == 80
    connect.assert_called_once()
    wrap.assert_not_called()


def test_https_connection_defaults_to_port_443() -> None:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = client._DeadlineHTTPSConnection(
        "agent.example", None, timeout=1, context=context,
        deadline=time.monotonic() + 1)
    assert connection.port == 443
