"""Bounded grading client: mutual TLS, or opt-in loopback-only test HTTP."""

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
import math
import random
import socket
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, fields, replace
from fnmatch import fnmatchcase
from typing import Annotated, Any, ClassVar, Literal, cast, final
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.dataclasses import dataclass as validated_dataclass
from relate_grading_protocol import (
    API_ERROR_CODES,
    ClientRunSubmission,
    RunnerStatus,
)
from typing_extensions import override

from course.page.code_run_backend import RunRequest, RunResponse


class AgentError(Exception):
    pass


PositiveFloat = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
NonnegativeFloat = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


def get_grading_image(image: str | None = None) -> str:
    """Resolve and authorize an image before discovery, preparation or execution."""
    if image is None:
        image = getattr(settings, "RELATE_GRADING_IMAGE", None)
        if not isinstance(image, str) or not image.strip():
            raise ImproperlyConfigured(
                "RELATE_GRADING_IMAGE must be configured with a nonempty image "
                "reference unless the question supplies docker_image"
            )
    if not isinstance(image, str) or not image.strip():
        raise ImproperlyConfigured("docker_image must be a nonempty image reference")

    allowed = getattr(settings, "RELATE_GRADING_ALLOWED_IMAGES", [])
    if (
        not isinstance(allowed, (list, tuple))
        or not all(
            isinstance(pattern, str) and pattern.strip()
            for pattern in cast("list[Any]", allowed)
        )
    ):
        raise ImproperlyConfigured(
            "RELATE_GRADING_ALLOWED_IMAGES must be a list or tuple of nonempty "
            "fnmatch patterns"
        )
    if not any(fnmatchcase(image, pattern) for pattern in cast("list[str]", allowed)):
        raise ImproperlyConfigured(
            f"Grading image {image!r} is not permitted by "
            "RELATE_GRADING_ALLOWED_IMAGES (empty or unset denies all images)"
        )
    return image


def _agent_url(value: str, *, insecure_localhost: bool = False) -> str:
    try:
        url = urlsplit(value)
        if (
            not (
                url.scheme == "https"
                or (
                    insecure_localhost
                    and url.scheme == "http"
                    and url.hostname in ("localhost", "127.0.0.1", "::1")
                )
            )
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or "?" in value
            or "#" in value
            or any(c.isspace() for c in value)
            or "\\" in value
            or url.port == 0
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise ImproperlyConfigured(
            "RELATE_GRADING_AGENTS must contain HTTPS origins without credentials, "
            "paths, queries or fragments; HTTP requires "
            "RELATE_GRADING_INSECURE_LOCALHOST=True and localhost, 127.0.0.1 or [::1]"
        ) from None
    return value.rstrip("/")


@validated_dataclass(
    frozen=True, config=ConfigDict(arbitrary_types_allowed=True, validate_default=True)
)
class Config:
    agents: tuple[str, ...]
    context: ssl.SSLContext | None
    admission_timeout: PositiveFloat = 15
    http_timeout: PositiveFloat = 5
    status_timeout: PositiveFloat = 1
    status_cache_seconds: PositiveFloat = 2
    poll_interval: PositiveFloat = 0.25
    preparation_timeout: NonnegativeFloat = 60
    cleanup_timeout: PositiveFloat = 30
    max_result_bytes: Annotated[int, Field(gt=0)] = 16 * 1024 * 1024
    insecure_localhost: Annotated[bool, Field(strict=True)] = False

    @field_validator("agents", mode="before")
    @classmethod
    def validate_agents(cls, value: Any) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError("RELATE_GRADING_AGENTS must be a nonempty list or tuple")
        if not all(isinstance(url, str) for url in cast("list[Any]", value)):
            raise ValueError("RELATE_GRADING_AGENTS must contain strings")
        return tuple(cast("list[str]", value))

    @field_validator("max_result_bytes", mode="before")
    @classmethod
    def validate_result_limit(cls, value: Any) -> Any:
        # Keep accepting integral floats, but not booleans or numeric strings.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("RELATE_GRADING_MAX_RESULT_BYTES must be an integer")
        return value

    @model_validator(mode="after")
    def validate_urls(self) -> Config:
        try:
            urls = tuple(dict.fromkeys(
                _agent_url(url, insecure_localhost=self.insecure_localhost)
                for url in self.agents
            ))
        except ImproperlyConfigured as exc:
            raise ValueError(str(exc)) from exc
        # Normalize the frozen dataclass only during validation.
        object.__setattr__(  # ruff: ignore[unnecessary-dunder-call]
            self, "agents", urls
        )
        return self

    @classmethod
    def load(cls) -> Config:
        values: dict[str, Any] = {
            field.name: getattr(settings, f"RELATE_GRADING_{field.name.upper()}")
            for field in fields(cls)
            if field.name != "context"
            and hasattr(settings, f"RELATE_GRADING_{field.name.upper()}")
        }
        values.setdefault("agents", ())
        try:
            config = cls(**values, context=None)
        except ValidationError as exc:
            raise ImproperlyConfigured(
                f"Invalid grading client configuration: {exc}"
            ) from exc
        context: ssl.SSLContext | None = None
        if any(urlsplit(url).scheme == "https" for url in config.agents):
            paths: list[str] = []
            for name in (
                "RELATE_GRADING_CA_CERT",
                "RELATE_GRADING_CLIENT_CERT",
                "RELATE_GRADING_CLIENT_KEY",
            ):
                path = getattr(settings, name, None)
                if not isinstance(path, str) or not path:
                    raise ImproperlyConfigured(
                        "Grading CA, client certificate and key are required"
                    )
                paths.append(path)
            try:
                context = ssl.create_default_context(cafile=paths[0])
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.load_cert_chain(paths[1], paths[2])
            except (OSError, ssl.SSLError) as exc:
                raise ImproperlyConfigured(
                    f"Cannot load grading TLS credentials: {exc}"
                ) from exc
        return replace(config, context=context)


@final
class _DeadlineHTTPSConnection(http.client.HTTPConnection):
    """Expose TCP/TLS sockets to the watchdog; no context means local test HTTP."""

    def __init__(
        self,
        host: str,
        port: int | None,
        *,
        timeout: float,
        context: ssl.SSLContext | None,
        deadline: float,
    ) -> None:
        super().__init__(host, port, timeout=timeout)
        if port is None and context is not None:
            self.port = 443
        self.deadline = deadline
        self.context = context
        self.expired = threading.Event()
        self.active_socket: socket.socket | None = None

    def expire(self) -> None:
        self.expired.set()
        sock = self.active_socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def _watch_socket(self, sock: socket.socket) -> None:
        self.active_socket = sock
        remaining = self.deadline - time.monotonic()
        if self.expired.is_set() or remaining <= 0:
            self.expire()
            raise AgentError("grading request deadline exceeded")
        sock.settimeout(remaining)

    @override
    def connect(self) -> None:
        # getaddrinfo cannot be cancelled by stdlib socket timeouts. Do not move
        # it to a per-request worker: stalled DNS would leak threads/backlog.
        http.client.HTTPConnection.connect(self)
        assert self.sock is not None
        self._watch_socket(self.sock)
        if self.context is None:
            return
        # Install the TLS socket before its handshake so the watchdog can close
        # it too. A socket assigned after expiry is immediately closed.
        self.sock = self.context.wrap_socket(
            self.sock, server_hostname=self.host, do_handshake_on_connect=False
        )
        self._watch_socket(self.sock)
        self.sock.do_handshake()
        self._watch_socket(self.sock)


def _http(
    config: Config,
    agent: str,
    method: str,
    path: str,
    deadline: float,
    body: dict[str, Any] | None = None,
    *,
    status: bool = False,
) -> tuple[int, dict[str, Any]]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AgentError("grading request deadline exceeded")
    url = urlsplit(_agent_url(agent, insecure_localhost=config.insecure_localhost))
    plaintext = url.scheme == "http"
    if not plaintext and config.context is None:
        raise AgentError("HTTPS grading agent requires TLS credentials")
    timeout = min(remaining, config.status_timeout if status else config.http_timeout)
    assert url.hostname is not None  # Validated by Config.load.
    request_deadline = min(deadline, time.monotonic() + timeout)
    connection = _DeadlineHTTPSConnection(
        # Never resolve localhost through DNS in the unauthenticated test mode.
        "127.0.0.1" if plaintext and url.hostname == "localhost" else url.hostname,
        url.port,
        timeout=timeout,
        context=None if plaintext else config.context,
        deadline=request_deadline,
    )

    # One timer covers connect, TLS, headers and body, not separate per-stage
    # allowances. It holds the active socket even after Connection: close.
    timer = threading.Timer(timeout, connection.expire)
    timer.daemon = True
    try:
        timer.start()
        connection.connect()
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        connection.request(
            method, path, body=data, headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        limit = (
            min(config.max_result_bytes, 64 * 1024)
            if status
            else config.max_result_bytes
        )
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise AgentError("grading agent response exceeds configured byte limit")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise AgentError("grading agent returned a non-object response")
        return response.status, cast("dict[str, Any]", result)
    finally:
        timer.cancel()
        connection.close()


class _RunStatus(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(strict=True)

    state: Literal["preparing", "running", "completed", "failed"]
    result: RunResponse | None = None

    @model_validator(mode="after")
    def validate_result(self) -> _RunStatus:
        if self.state in ("completed", "failed") and self.result is None:
            raise ValueError("Finished grading attempts must include a result")
        return self


@dataclass(frozen=True)
class _CachedStatus:
    fetched_at: float
    status: RunnerStatus


_status_cache: dict[str, _CachedStatus] = {}
_status_lock = threading.Lock()


@dataclass(frozen=True)
class RunnerStatusSnapshot:
    agent: str
    status: RunnerStatus | None = None
    age_seconds: float | None = None
    stale: bool = False


def get_runner_status_snapshot() -> list[RunnerStatusSnapshot]:
    """Read this process's grading cache without contacting any runners."""
    config = Config.load()
    with _status_lock:
        cached_statuses = dict(_status_cache)
        now = time.monotonic()

    snapshot: list[RunnerStatusSnapshot] = []
    for agent in config.agents:
        cached = cached_statuses.get(agent)
        if cached is None:
            snapshot.append(RunnerStatusSnapshot(agent))
        else:
            age = now - cached.fetched_at
            snapshot.append(RunnerStatusSnapshot(
                agent, cached.status, age, age >= config.status_cache_seconds,
            ))
    return snapshot


def _rank(config: Config, image: str, deadline: float) -> list[str]:
    ranked: list[tuple[bool, float, float, str]] = []
    now = time.monotonic()
    # Share a short discovery budget across all probes, reserving at least half
    # the admission window for POST. Cached agents are considered first, even
    # when the probe budget has expired; ranking still uses all known statuses.
    discovery_deadline = now + min(config.status_timeout, max(0, deadline - now) / 2)
    with _status_lock:
        cached_statuses = dict(_status_cache)
    agents = random.sample(config.agents, len(config.agents))
    agents.sort(key=lambda agent: agent not in cached_statuses)
    for agent in agents:
        cached = cached_statuses.get(agent)
        if (
            cached is not None
            and time.monotonic() - cached.fetched_at < config.status_cache_seconds
        ):
            status = cached.status
        else:
            if time.monotonic() >= discovery_deadline:
                continue
            try:
                code, body = _http(
                    config, agent, "GET", "/v1/status", discovery_deadline, status=True
                )
                if code != 200:
                    continue
                status = RunnerStatus.model_validate(body)
                with _status_lock:
                    # Bound cache growth when configuration changes in a worker.
                    for old in set(_status_cache) - set(config.agents):
                        del _status_cache[old]
                    _status_cache[agent] = _CachedStatus(time.monotonic(), status)
            except (
                OSError,
                ValueError,
                KeyError,
                http.client.HTTPException,
                AgentError,
            ):
                continue
        if not status.draining and status.running < status.capacity:
            ranked.append((
                image not in status.images,
                status.running / status.capacity,
                random.random(),
                agent,
            ))
    return [entry[3] for entry in sorted(ranked)]


def _failure(message: str, agent: str | None = None) -> RunResponse:
    return RunResponse(result="uncaught_error", message=message, exec_host=agent)


def _poll(config: Config, agent: str, attempt: str, deadline: float) -> RunResponse:
    while time.monotonic() < deadline:
        try:
            code, body = _http(config, agent, "GET", f"/v1/runs/{attempt}", deadline)
            if code == 200:
                if body.get("state") not in (
                    "preparing", "running", "completed", "failed"
                ):
                    return _failure("Invalid grading agent attempt state", agent)
                try:
                    status = _RunStatus.model_validate(body)
                except ValidationError as exc:
                    # The agent relays runner output without knowing its schema,
                    # so this is the response's only validation. A malformed
                    # result is final: polling again would only return it again.
                    return _failure(f"Invalid grading result: {exc}", agent)
                if status.state in ("completed", "failed"):
                    result = status.result
                    assert result is not None
                    if status.state == "failed" and result.result != "timeout":
                        return _failure(
                            result.message or "Grading agent execution failed", agent
                        )
                    result.exec_host = agent
                    return result

            # Even 404 is not proof of non-admission: the POST may still be in
            # flight, or a completed result may already have expired. Never re-place.
        except (OSError, ValueError, KeyError, http.client.HTTPException, AgentError):
            pass
        time.sleep(min(config.poll_interval, max(0, deadline - time.monotonic())))
    return _failure(
        f"Grading agent result deadline exceeded (attempt {attempt})", agent
    )


def request_run(
    run_req: RunRequest, run_timeout: float, image: str | None = None
) -> RunResponse:
    try:
        image = get_grading_image(image)
        config = Config.load()
        if (
            isinstance(run_timeout, bool)
            or not math.isfinite(run_timeout)
            or run_timeout <= 0
        ):
            raise ValueError("run_timeout must be finite and positive")

        started = time.monotonic()
        admission_deadline = started + config.admission_timeout
        attempt_timeout = run_timeout + config.preparation_timeout
        attempt = str(uuid.uuid4())
        payload = ClientRunSubmission[RunRequest](
            attempt_id=attempt,
            image=image,
            timeout=run_timeout,
            preparation_timeout=config.preparation_timeout,
            request=run_req,
        ).model_dump(mode="json")
        # Validate before sending anything; serialization failures are not ambiguous.
        json.dumps(payload, allow_nan=False)
        while time.monotonic() < admission_deadline:
            for agent in _rank(config, image, admission_deadline):
                if time.monotonic() >= admission_deadline:
                    break
                submitted = time.monotonic()
                try:
                    code, body = _http(
                        config, agent, "POST", "/v1/runs", admission_deadline, payload
                    )
                except (OSError, ValueError, http.client.HTTPException, AgentError):
                    code, body = 0, {}
                if code == 429 or (
                    code == 503 and body.get("code") in API_ERROR_CODES
                ):
                    # These explicit rejections precede durable admission. Generic
                    # 503 errors can happen after commit (e.g. scheduling failure).
                    with _status_lock:
                        _status_cache.pop(agent, None)
                    continue
                if code in (400, 409, 411, 413, 415, 417):
                    return _failure(
                        f"Grading agent rejected request ({code}): "
                        f"{body.get('error', 'invalid request')}",
                        agent,
                    )
                # 202, transport errors, malformed responses and server errors all
                # pin this UUID to this agent, including generic structured 503s.
                return _poll(
                    config,
                    agent,
                    attempt,
                    submitted + attempt_timeout + config.cleanup_timeout,
                )
            time.sleep(
                min(config.poll_interval, max(0, admission_deadline - time.monotonic()))
            )
        return _failure(
            "No grading agent admitted the request before the admission deadline"
        )
    except (ImproperlyConfigured, OSError, ValueError, TypeError) as exc:
        return _failure(f"Grading client configuration/request error: {exc}")


def request_run_with_retries(
    run_req: RunRequest,
    run_timeout: float,
    image: str | None = None,
    retry_count: int = 3,
) -> RunResponse:
    """Compatibility entry point; admission retries are bounded inside request_run.

    retry_count is intentionally ignored: retrying a run after an uncertain
    submission can execute student code twice, even with the same UUID elsewhere.
    """
    del retry_count
    return request_run(run_req, run_timeout, image=image)
