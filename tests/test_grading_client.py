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
import json
import random
import socket
import ssl
import threading
import time
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import Client
from django.urls import reverse
from pydantic import ValidationError
from relate_grading_protocol import (
    ClientRunSubmission,
    ImagePreparation,
    RunnerStatus,
)

from course.page.code_run_backend import RunRequest, RunResponse
from relate import grading_client as client
from tests.factories import UserFactory


# A syntactically valid, authorized image for tests that do not exercise policy.
IMAGE = "registry.example/relate/python:1"


if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_django.fixtures import Settings


@pytest.fixture
def config(
    monkeypatch: pytest.MonkeyPatch, settings: Settings,
) -> Iterator[client.Config]:
    settings.RELATE_GRADING_ALLOWED_IMAGES = [IMAGE]
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    cfg = client.Config(
        ("https://a.example", "https://b.example"),
        context,
        0.04,
        0.01,
        0.01,
        2,
        0.001,
        0.01,
        0.01,
        1024,
    )
    monkeypatch.setattr(client.Config, "load", classmethod(lambda cls: cfg))
    monkeypatch.setattr(random, "sample", Mock(return_value=list(cfg.agents)))
    client._status_cache.clear()
    yield cfg
    client._status_cache.clear()


def status(
    *,
    images: tuple[str, ...] | list[str] = (),
    running: int = 0,
    capacity: int = 4,
    draining: bool = False,
) -> dict[str, Any]:
    return {
        "images": list(images),
        "running": running,
        "capacity": capacity,
        "draining": draining,
    }


@pytest.mark.django_db
def test_runner_status_view(
    config: client.Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = Client()
    browser.force_login(UserFactory.create(is_staff=True, is_superuser=False))
    url = reverse("relate-grading_runner_status")
    http = Mock(return_value=(200, status(images=[IMAGE], running=2, draining=True)))
    monkeypatch.setattr(client, "_http", http)
    assert client._rank(config, IMAGE, time.monotonic() + 1) == []
    first, second = config.agents
    client._status_cache[first] = replace(
        client._status_cache[first],
        fetched_at=time.monotonic() - config.status_cache_seconds - 1,
    )
    del client._status_cache[second]
    http.reset_mock()

    response = browser.get(url)
    assert response.status_code == 200
    content = response.content.decode()
    assert f'href="{url}"' in content
    assert first in content
    assert second in content
    assert IMAGE in content
    assert "Draining" in content
    assert "2 / 4" in content
    assert "Stale" in content
    assert "Unknown (no cached status)" in content
    assert "no-store" in response.headers["Cache-Control"]
    http.assert_not_called()


@pytest.mark.django_db
def test_runner_status_view_requires_staff() -> None:
    browser = Client()
    url = reverse("relate-grading_runner_status")
    assert browser.get(url).status_code == 403

    browser.force_login(UserFactory.create(is_staff=False, is_superuser=False))
    assert browser.get(url).status_code == 403
    response = browser.get(reverse("relate-home"))
    assert response.status_code == 200
    assert f'href="{url}"' not in response.content.decode()


@pytest.mark.django_db
def test_runner_status_view_unconfigured(settings: Settings) -> None:
    settings.RELATE_GRADING_AGENTS = []
    browser = Client()
    browser.force_login(UserFactory.create(is_staff=True))
    response = browser.get(reverse("relate-grading_runner_status"))
    assert response.status_code == 200
    assert "Grading runners are not configured" in response.content.decode()


def test_shared_submission_round_trip(config: client.Config) -> None:
    req = RunRequest(user_code="print(42)")
    image = (
        "registry.example/relate/python@sha256:" + "a" * 64
    )
    payload = ClientRunSubmission[RunRequest](
        attempt_id=str(uuid.uuid4()),
        image=image,
        timeout=0.5,
        preparation_timeout=config.preparation_timeout,
        request=req,
    ).model_dump(mode="json")
    assert payload["request"] == req.model_dump(mode="json")
    assert set(payload) == {
        "attempt_id", "image", "timeout", "preparation_timeout", "request"
    }
    # The shared schema rejects values the client must never put on the wire.
    for update in (
        {"timeout": 0}, {"timeout": float("inf")}, {"preparation_timeout": -1},
        {"image": "short-name"}, {"attempt_id": "not-a-uuid"},
    ):
        with pytest.raises(ValidationError):
            ClientRunSubmission[RunRequest].model_validate({**payload, **update})
    assert ImagePreparation.model_validate({"image": image}).image == image


def test_rank_cache_and_utilization(
    config: client.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = {
        "https://a.example": status(images=["image"], running=3),
        "https://b.example": status(running=0),
    }

    def http_status(
        _cfg: client.Config,
        agent: str,
        _method: str,
        _path: str,
        _deadline: float,
        *,
        status: bool,
    ) -> tuple[int, dict[str, Any]]:
        assert status
        return 200, states[agent]

    http = Mock(side_effect=http_status)
    monkeypatch.setattr(client, "_http", http)
    deadline = time.monotonic() + 1
    assert client._rank(config, "image", deadline) == list(config.agents)
    assert client._rank(config, "image", deadline) == list(config.agents)
    assert http.call_count == 2
    client._status_cache.clear()
    states["https://a.example"] = status(running=3)
    assert client._rank(config, "image", deadline) == list(reversed(config.agents))


@pytest.mark.parametrize(
    "field,value",
    [
        ("capacity", True), ("capacity", "4"), ("capacity", 4.0), ("capacity", 0),
        ("running", False), ("running", "0"), ("running", -1),
        ("draining", 0), ("draining", "false"),
        ("images", "image"), ("images", [1]), ("images", None),
    ],
)
def test_rank_rejects_invalid_status(
    config: client.Config, monkeypatch: pytest.MonkeyPatch,
    field: str, value: object,
) -> None:
    body = {**status(), field: value}
    monkeypatch.setattr(client, "_http", Mock(return_value=(200, body)))
    assert client._rank(config, "image", time.monotonic() + 1) == []
    assert not client._status_cache


@pytest.mark.parametrize("field", ["capacity", "running", "draining", "images"])
def test_rank_requires_status_fields(
    config: client.Config, monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    body = status()
    del body[field]
    monkeypatch.setattr(client, "_http", Mock(return_value=(200, body)))
    assert client._rank(config, "image", time.monotonic() + 1) == []
    assert not client._status_cache


def test_rank_excludes_unavailable(
    config: client.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        client,
        "_http",
        Mock(
            side_effect=[
                (200, status(draining=True)),
                (200, status(running=4)),
            ]
        ),
    )
    assert client._rank(config, "image", time.monotonic() + 1) == []


@pytest.mark.parametrize(
    "rejection",
    [
        (429, {"error": "all execution slots are occupied"}),
        *[
            (503, {"code": code, "error": "arbitrary diagnostic", "extra": True})
            for code in ("agent_draining", "storage_pressure", "agent_unhealthy")
        ],
    ],
)
def test_busy_fails_over_and_serializes(
    config: client.Config,
    monkeypatch: pytest.MonkeyPatch,
    rejection: tuple[int, dict[str, Any]],
) -> None:
    monkeypatch.setattr(client, "_rank", Mock(return_value=list(config.agents)))
    posts = []

    def http(
        _cfg: client.Config,
        agent: str,
        method: str,
        _path: str,
        _deadline: float,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if method == "POST":
            posts.append((agent, body))
            return rejection if agent == config.agents[0] else (202, {})
        return 200, {"state": "completed", "result": {"result": "success", "points": 1}}

    monkeypatch.setattr(client, "_http", http)
    req = RunRequest(user_code="print(42)")
    result = client.request_run(req, 0.02, IMAGE)
    assert result.result == "success"
    assert result.exec_host == config.agents[1]
    assert len(posts) == 2
    assert posts[0][1] == posts[1][1]
    assert posts[0][1]["request"] == req.model_dump(mode="json")
    assert posts[0][1]["timeout"] == pytest.approx(0.02)
    assert posts[0][1]["preparation_timeout"] == config.preparation_timeout
    assert str(uuid.UUID(posts[0][1]["attempt_id"])) == posts[0][1]["attempt_id"]


@pytest.mark.parametrize(
    "post_result",
    [
        "disconnect",
        "malformed",
        "generic_503",
        "invalid_503",
        "unknown_code",
        "invalid_code",
        "legacy_message",
        503,
        500,
        202,
    ],
)
def test_ambiguous_post_never_replaced(
    config: client.Config, monkeypatch: pytest.MonkeyPatch, post_result: str | int
) -> None:
    monkeypatch.setattr(client, "_rank", Mock(return_value=list(config.agents)))
    calls = []

    def http(
        _cfg: client.Config,
        agent: str,
        method: str,
        path: str,
        _deadline: float,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        calls.append((agent, method, path, body))
        if method == "POST":
            if post_result == "disconnect":
                raise OSError("lost response")
            if post_result == "malformed":
                raise ValueError("bad JSON")
            if post_result == "generic_503":
                return 503, {"error": "agent temporarily unavailable"}
            if post_result == "invalid_503":
                return 503, {"error": 123}
            if post_result == "unknown_code":
                return 503, {"code": "unknown_reason"}
            if post_result == "invalid_code":
                return 503, {"code": ["agent_draining"]}
            if post_result == "legacy_message":
                return 503, {
                    "error": "agent is draining or under storage/cleanup pressure"
                }
            assert isinstance(post_result, int)
            return post_result, {}
        return 404, {"error": "unknown or expired"}

    monkeypatch.setattr(client, "_http", http)
    result = client.request_run(RunRequest(user_code="pass"), 0.001, IMAGE)
    assert result.result == "uncaught_error"
    assert {call[0] for call in calls} == {config.agents[0]}
    posts = [call for call in calls if call[1] == "POST"]
    assert len(posts) == 1
    assert all(
        call[2] == f"/v1/runs/{posts[0][3]['attempt_id']}"
        for call in calls
        if call[1] == "GET"
    )


def test_lost_post_response_recovers_result(
    config: client.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "_rank", Mock(return_value=list(config.agents)))
    responses = Mock(
        side_effect=[
            OSError("lost"),
            (200, {"state": "running"}),
            (200, {"state": "completed", "result": {"result": "success"}}),
        ]
    )
    monkeypatch.setattr(client, "_http", responses)
    assert (
        client.request_run(RunRequest(user_code="pass"), 1, IMAGE).result
        == "success"
    )
    assert responses.call_count == 3


@pytest.mark.parametrize(
    "body",
    [
        {"state": "completed"},
        {"state": "failed", "result": None},
        {"state": "completed", "result": {"result": "invalid"}},
        {"state": "completed", "result": {"result": "success", "points": "x"}},
        {"state": "completed", "result": {"result": "success", "surprise": 1}},
    ],
)
def test_poll_fails_fast_on_malformed_result(
    config: client.Config, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any],
) -> None:
    # The agent relays runner output unvalidated; a finished attempt's result
    # does not change, so polling again cannot help.
    http = Mock(return_value=(200, body))
    monkeypatch.setattr(client, "_http", http)
    result = client._poll(config, config.agents[0], "id", time.monotonic() + 30)
    assert result.result == "uncaught_error"
    assert result.message is not None
    assert result.message.startswith("Invalid grading result")
    assert result.exec_host == config.agents[0]
    assert http.call_count == 1


@pytest.mark.parametrize(
    "state,result_type,expected",
    [
        ("failed", "timeout", "timeout"),
        ("completed", "timeout", "timeout"),
        ("failed", "uncaught_error", "uncaught_error"),
        ("failed", "unknown_error", "uncaught_error"),
    ],
)
def test_terminal_result_classification(
    config: client.Config,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    result_type: str,
    expected: str,
) -> None:
    monkeypatch.setattr(
        client,
        "_http",
        Mock(
            return_value=(
                200,
                {
                    "state": state,
                    "result": {"result": result_type, "message": "deadline"},
                },
            )
        ),
    )
    result = client._poll(config, config.agents[0], "id", time.monotonic() + 1)
    assert result.result == expected
    assert result.message == "deadline"
    assert result.exec_host == config.agents[0]


def test_poll_deadline_covers_both_phases_and_cleanup(
    config: client.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        client, "time", Mock(wraps=time, monotonic=Mock(return_value=100.0))
    )
    monkeypatch.setattr(client, "_rank", Mock(return_value=list(config.agents)))
    http = Mock(return_value=(202, {}))
    monkeypatch.setattr(client, "_http", http)
    poll = Mock(return_value=RunResponse(result="success"))
    monkeypatch.setattr(client, "_poll", poll)
    client.request_run(RunRequest(user_code="pass"), 30, IMAGE)
    assert http.call_args is not None
    assert http.call_args.args[5]["timeout"] == 30
    assert http.call_args.args[5]["preparation_timeout"] == config.preparation_timeout
    assert poll.call_args is not None
    assert poll.call_args.args[3] == pytest.approx(
        100 + 30 + config.preparation_timeout + config.cleanup_timeout
    )


@pytest.mark.usefixtures("config")
def test_admission_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_rank", Mock(return_value=[]))
    result = client.request_run(RunRequest(user_code="pass"), 1, IMAGE)
    assert result.result == "uncaught_error"
    assert result.message is not None
    assert "admission deadline" in result.message


@pytest.mark.parametrize(
    "url",
    [
        "http://host",
        "https://u:p@host",
        "https://host/path",
        "https://host?q",
        "https://host#f",
        "https://host?",
        "https://host#",
        "https://",
        "https://host:bad",
        "https://host:0",
        "https://host:99999",
        "https://ho st",
        "https://host\\other",
    ],
)
def test_invalid_url(url: str) -> None:
    with pytest.raises(ImproperlyConfigured):
        client._agent_url(url)


@pytest.mark.parametrize(
    "url", ["https://host", "https://host:8443/", "https://[::1]:8443"]
)
def test_valid_url(url: str) -> None:
    assert client._agent_url(url) == url.rstrip("/")


def test_tls_configuration(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    settings.RELATE_GRADING_AGENTS = ["https://agent.example"]
    settings.RELATE_GRADING_CA_CERT = "ca.pem"
    settings.RELATE_GRADING_CLIENT_CERT = "client.pem"
    settings.RELATE_GRADING_CLIENT_KEY = "key.pem"
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    load_chain = Mock()
    monkeypatch.setattr(context, "load_cert_chain", load_chain)
    create = Mock(return_value=context)
    monkeypatch.setattr(ssl, "create_default_context", create)
    cfg = client.Config.load()
    create.assert_called_once_with(cafile="ca.pem")
    load_chain.assert_called_once_with("client.pem", "key.pem")
    assert cfg.context.check_hostname
    assert cfg.context.verify_mode == ssl.CERT_REQUIRED
    assert cfg.context.minimum_version == ssl.TLSVersion.TLSv1_2


@pytest.mark.parametrize(
    "name,value",
    [
        ("RELATE_GRADING_AGENTS", []),
        ("RELATE_GRADING_AGENTS", "https://agent"),
        ("RELATE_GRADING_CLIENT_KEY", None),
        ("RELATE_GRADING_HTTP_TIMEOUT", 0),
        ("RELATE_GRADING_STATUS_TIMEOUT", float("nan")),
        ("RELATE_GRADING_MAX_RESULT_BYTES", 1.5),
        ("RELATE_GRADING_PREPARATION_TIMEOUT", -1),
        ("RELATE_GRADING_PREPARATION_TIMEOUT", float("inf")),
        ("RELATE_GRADING_PREPARATION_TIMEOUT", True),
    ],
)
def test_invalid_configuration(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, name: str, value: object
) -> None:
    settings.RELATE_GRADING_AGENTS = ["https://agent"]
    settings.RELATE_GRADING_CA_CERT = "ca"
    settings.RELATE_GRADING_CLIENT_CERT = "cert"
    settings.RELATE_GRADING_CLIENT_KEY = "key"
    monkeypatch.setattr(
        ssl, "create_default_context", Mock(return_value=Mock(spec=ssl.SSLContext))
    )
    setattr(settings, name, value)
    with pytest.raises(ImproperlyConfigured):
        client.Config.load()


@pytest.mark.parametrize(
    "field,value",
    [
        ("http_timeout", True), ("http_timeout", "1"), ("http_timeout", 0),
        ("status_timeout", float("nan")), ("poll_interval", float("inf")),
        ("preparation_timeout", -1), ("insecure_localhost", 1),
        ("max_result_bytes", True), ("max_result_bytes", "1024"),
        ("max_result_bytes", 1.5), ("max_result_bytes", 0),
        ("agents", []), ("agents", "https://agent"), ("agents", [1]),
        ("agents", ["http://remote.example"]),
    ],
)
def test_config_validates_direct_construction(
    config: client.Config, field: str, value: Any,
) -> None:
    with pytest.raises(ValidationError):
        replace(config, **{field: value})


def test_config_normalizes_agents(config: client.Config) -> None:
    cfg = replace(config, agents=("https://agent/", "https://agent"))
    assert cfg.agents == ("https://agent",)
    assert replace(config, max_result_bytes=1024.0).max_result_bytes == 1024


def test_result_size_bound(
    config: client.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = Mock()
    response = connection.getresponse.return_value
    response.read.return_value = b"x" * 33
    monkeypatch.setattr(
        client, "_DeadlineHTTPSConnection", Mock(return_value=connection)
    )
    with pytest.raises(client.AgentError, match="byte limit"):
        client._http(
            replace(config, max_result_bytes=32),
            config.agents[0],
            "GET",
            "/v1/runs/id",
            time.monotonic() + 1,
        )
    response.read.assert_called_once_with(33)
    connection.close.assert_called_once()


def test_http_protocol(config: client.Config, monkeypatch: pytest.MonkeyPatch) -> None:
    connection = Mock()
    connection.getresponse.return_value.status = 202
    connection.getresponse.return_value.read.return_value = b'{"state":"preparing"}'
    constructor = Mock(return_value=connection)
    monkeypatch.setattr(client, "_DeadlineHTTPSConnection", constructor)
    code, _ = client._http(
        config,
        config.agents[0],
        "POST",
        "/v1/runs",
        time.monotonic() + 1,
        {"attempt_id": "id"},
    )
    assert code == 202
    assert constructor.call_args is not None
    assert constructor.call_args.kwargs["context"] is config.context
    assert connection.request.call_args is not None
    args, kwargs = connection.request.call_args
    assert args == ("POST", "/v1/runs")
    assert json.loads(kwargs["body"]) == {"attempt_id": "id"}
    assert kwargs["headers"]["Content-Type"] == "application/json"


def test_cache_only_preparation(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.RELATE_GRADING_AGENTS = ["https://agent"]
    settings.RELATE_GRADING_CA_CERT = "ca"
    settings.RELATE_GRADING_CLIENT_CERT = "cert"
    settings.RELATE_GRADING_CLIENT_KEY = "key"
    settings.RELATE_GRADING_PREPARATION_TIMEOUT = 0
    monkeypatch.setattr(
        ssl, "create_default_context", Mock(return_value=Mock(spec=ssl.SSLContext))
    )
    assert client.Config.load().preparation_timeout == 0


@pytest.mark.parametrize("image", [None, "", "   "])
@pytest.mark.usefixtures("config")
def test_missing_default_image(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, image: str | None
) -> None:
    if image is None:
        if hasattr(settings, "RELATE_GRADING_IMAGE"):
            del settings.RELATE_GRADING_IMAGE
    else:
        settings.RELATE_GRADING_IMAGE = image
    http = Mock()
    monkeypatch.setattr(client, "_http", http)
    result = client.request_run(RunRequest(user_code="pass"), 1)
    assert result.result == "uncaught_error"
    assert result.message is not None
    assert "RELATE_GRADING_IMAGE must be configured" in result.message
    http.assert_not_called()


def test_configured_image_and_question_override(settings: Settings) -> None:
    image = "registry.example.edu/graders/python@sha256:" + "a" * 64
    settings.RELATE_GRADING_IMAGE = image
    settings.RELATE_GRADING_ALLOWED_IMAGES = [image, "override"]
    assert client.get_grading_image() == image
    assert client.get_grading_image("override") == "override"
    del settings.RELATE_GRADING_IMAGE
    assert client.get_grading_image("override") == "override"
    with pytest.raises(ImproperlyConfigured, match="RELATE_GRADING_IMAGE"):
        client.get_grading_image()


@pytest.mark.parametrize(
    "patterns,image,permitted",
    [
        (["registry.example/python:3"], "registry.example/python:3", True),
        (["registry.example/python:3"], "registry.example/python:30", False),
        (["registry.example/*"], "registry.example/team/python:3", True),
        (["registry.example/*"], "other.example/python:3", False),
        (["registry.example/*"], "Registry.example/python:3", False),
        (["*/python:3.?"], "registry.example/python:3.9", True),
        (["*/python:3.?"], "registry.example/python:3.10", False),
        (["*/python:[34]"], "registry.example/python:4", True),
        (["*/python:[34]"], "registry.example/python:5", False),
        (("other", "image"), "image", True),
        (["image"], " image ", False),
        (["*"], "image:mutable-tag", True),
    ],
)
@pytest.mark.parametrize("use_default", [False, True], ids=["page", "default"])
def test_image_allowlist_patterns(
    settings: Settings, patterns: object, image: str,
    permitted: bool, use_default: bool,
) -> None:
    settings.RELATE_GRADING_ALLOWED_IMAGES = patterns
    settings.RELATE_GRADING_IMAGE = image
    selected = None if use_default else image
    if permitted:
        assert client.get_grading_image(selected) == image
    else:
        with pytest.raises(ImproperlyConfigured, match="RELATE_GRADING_ALLOWED_IMAGES"):
            client.get_grading_image(selected)


@pytest.mark.parametrize("allowed", [None, "image", {"image"}, {}, [None], [1],
                                          [""], ["   "], ["image", False]])
def test_invalid_image_allowlist(settings: Settings, allowed: object) -> None:
    settings.RELATE_GRADING_ALLOWED_IMAGES = allowed
    with pytest.raises(ImproperlyConfigured, match="list or tuple of nonempty"):
        client.get_grading_image("image")


@pytest.mark.parametrize("image", ["", "   ", 42, False])
def test_invalid_question_image(settings: Settings, image: Any) -> None:
    settings.RELATE_GRADING_IMAGE = "default"
    settings.RELATE_GRADING_ALLOWED_IMAGES = ["*"]
    with pytest.raises(ImproperlyConfigured, match="docker_image must be a nonempty"):
        client.get_grading_image(image)


@pytest.mark.parametrize("allowed", [None, [], (), ["other"]],
                         ids=["unset", "empty-list", "empty-tuple", "no-match"])
@pytest.mark.parametrize("use_default", [False, True], ids=["page", "default"])
@pytest.mark.parametrize("preparation_timeout", [0, 60], ids=["cache-only", "pull"])
@pytest.mark.parametrize("retry_wrapper", [False, True], ids=["direct", "wrapper"])
def test_denied_image_never_contacts_agent(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, allowed: object,
    use_default: bool, preparation_timeout: int, retry_wrapper: bool,
) -> None:
    settings.RELATE_GRADING_IMAGE = "image"
    settings.RELATE_GRADING_PREPARATION_TIMEOUT = preparation_timeout
    if allowed is None:
        if hasattr(settings, "RELATE_GRADING_ALLOWED_IMAGES"):
            del settings.RELATE_GRADING_ALLOWED_IMAGES
    else:
        settings.RELATE_GRADING_ALLOWED_IMAGES = allowed
    http = Mock()
    rank = Mock()
    load_config = Mock()
    monkeypatch.setattr(client, "_http", http)
    monkeypatch.setattr(client, "_rank", rank)
    monkeypatch.setattr(client.Config, "load", load_config)
    with pytest.raises(ImproperlyConfigured, match="RELATE_GRADING_ALLOWED_IMAGES"):
        client.get_grading_image(None if use_default else "image")
    request = client.request_run_with_retries if retry_wrapper else client.request_run
    result = request(RunRequest(user_code="pass"), 1,
                     image=None if use_default else "image")
    assert result.result == "uncaught_error"
    assert result.exec_host is None
    assert result.message is not None
    assert "'image' is not permitted by RELATE_GRADING_ALLOWED_IMAGES" in result.message
    http.assert_not_called()
    rank.assert_not_called()
    load_config.assert_not_called()


@pytest.mark.parametrize("cached_healthy", [False, True])
def test_discovery_reserves_admission_after_healthy_and_slow_agents(
    config: client.Config,
    monkeypatch: pytest.MonkeyPatch,
    cached_healthy: bool,
) -> None:
    cfg = replace(
        config,
        agents=(*config.agents, "https://c.example"),
        admission_timeout=1,
        status_timeout=1,
    )
    monkeypatch.setattr(client.Config, "load", Mock(return_value=cfg))
    monkeypatch.setattr(random, "sample", Mock(return_value=list(cfg.agents)))
    now = [100.0]
    probes: list[str] = []
    posts: list[str] = []

    def monotonic() -> float:
        return now[0]

    monkeypatch.setattr(client, "time", Mock(wraps=time, monotonic=monotonic))
    if cached_healthy:
        client._status_cache[cfg.agents[0]] = client._CachedStatus(
            100.0, RunnerStatus.model_validate(status(images=["image"]))
        )

    def http(
        _cfg: client.Config,
        agent: str,
        method: str,
        _path: str,
        deadline: float,
        _body: dict[str, Any] | None = None,
        *,
        status: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        if status:
            probes.append(agent)
            assert deadline == pytest.approx(100.5)
            if agent != cfg.agents[0]:
                now[0] = deadline
                raise TimeoutError("slow status probe")
            return 200, {
                "images": ["image"],
                "running": 0,
                "capacity": 4,
                "draining": False,
            }
        if method == "POST":
            assert deadline - now[0] == pytest.approx(0.5)
            posts.append(agent)
            return 202, {}
        return 200, {"state": "completed", "result": {"result": "success"}}

    monkeypatch.setattr(client, "_http", http)
    assert (
        client.request_run(RunRequest(user_code="pass"), 1, IMAGE).result
        == "success"
    )
    assert posts == [cfg.agents[0]]
    assert probes == ([cfg.agents[1]] if cached_healthy else list(cfg.agents[:2]))


def test_discovery_shares_status_timeout_across_many_agents(
    config: client.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]

    def monotonic() -> float:
        return now[0]

    def slow_status(
        _cfg: client.Config,
        _agent: str,
        _method: str,
        _path: str,
        deadline: float,
        *,
        status: bool,
    ) -> tuple[int, dict[str, Any]]:
        assert status
        assert deadline == pytest.approx(100.01)
        now[0] = deadline
        raise TimeoutError("slow status probe")

    monkeypatch.setattr(client, "time", Mock(wraps=time, monotonic=monotonic))
    probe = Mock(side_effect=slow_status)
    monkeypatch.setattr(client, "_http", probe)
    assert client._rank(config, "image", 101.0) == []
    assert probe.call_count == 1


def test_watchdog_starts_before_connect(
    config: client.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = Mock()
    timer = Mock()
    events: list[str] = []

    def start() -> None:
        events.append("timer")

    def connect() -> None:
        events.append("connect")
        raise TimeoutError("connect expired")

    timer.start.side_effect = start
    connection.connect.side_effect = connect
    monkeypatch.setattr(
        client, "_DeadlineHTTPSConnection", Mock(return_value=connection)
    )
    monkeypatch.setattr(threading, "Timer", Mock(return_value=timer))
    with pytest.raises(TimeoutError):
        client._http(
            config, config.agents[0], "GET", "/v1/status", time.monotonic() + 1
        )
    assert events == ["timer", "connect"]
    timer.cancel.assert_called_once()
    connection.close.assert_called_once()
    connection.request.assert_not_called()


@pytest.mark.parametrize("expire_during", ["tcp", "tls_wrap", "handshake"])
def test_connect_closes_late_sockets_without_sending_request(
    monkeypatch: pytest.MonkeyPatch,
    expire_during: str,
) -> None:
    context = Mock(spec=ssl.SSLContext)
    raw = Mock(spec=socket.socket)
    tls = Mock(spec=ssl.SSLSocket)
    connection = client._DeadlineHTTPSConnection(
        "agent.example", 443, timeout=1, context=context, deadline=time.monotonic() + 1
    )

    def tcp(conn: http.client.HTTPConnection) -> None:
        if expire_during == "tcp":
            connection.expire()
        conn.sock = raw

    def wrap(
        _sock: socket.socket,
        *,
        server_hostname: str,
        do_handshake_on_connect: bool,
    ) -> ssl.SSLSocket:
        assert server_hostname == "agent.example"
        assert not do_handshake_on_connect
        if expire_during == "tls_wrap":
            connection.expire()
        return tls

    def handshake() -> None:
        if expire_during == "handshake":
            connection.expire()

    context.wrap_socket.side_effect = wrap
    tls.do_handshake.side_effect = handshake
    monkeypatch.setattr(http.client.HTTPConnection, "connect", tcp)
    with pytest.raises(client.AgentError, match="deadline exceeded"):
        connection.connect()
    if expire_during == "tcp":
        raw.close.assert_called()
        context.wrap_socket.assert_not_called()
    else:
        tls.close.assert_called()
    connection.close()
