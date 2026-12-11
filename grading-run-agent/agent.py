#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pydantic~=2.13"]
# ///
"""Standalone rootless Podman grading service, run with uv."""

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

# Avoid typing.override: the parent also type-checks this source as Python 3.11.
# pyright: reportImplicitOverride=false
import argparse
import concurrent.futures
import contextlib
import fcntl
import hashlib
import http.server
import ipaddress
import json
import logging
import math
import os
import re
import selectors
import signal
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self, cast, final

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)


if TYPE_CHECKING:
    from typing import TextIO


LOG = logging.getLogger("grading-agent")
LABEL = "org.relate.grading-agent.instance"
TERMINAL = ("completed", "failed")
# Deliberately reject short names, transport syntax, credentials and shell options.
IMAGE = re.compile(
    r"(?P<repo>(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::[0-9]+)?/"
    r"[a-z0-9]+(?:(?:[._-]|__)[a-z0-9]+)*"
    r"(?:/[a-z0-9]+(?:(?:[._-]|__)[a-z0-9]+)*)*)"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}|@sha256:[0-9a-f]{64})\Z"
)


@final
class APIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class CommandError(Exception):
    pass


@final
class CommandExitError(CommandError):
    def __init__(self, returncode: int):
        self.returncode = returncode
        super().__init__(f"Podman/runner exited with status {returncode}")


class DeadlineError(CommandError):
    pass


class PreparationDeadlineError(CommandError):
    pass


def encode(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True
    ).encode("ascii")


def decode(data: bytes) -> Any:
    # Pydantic's JSON parser accepts duplicate keys. Reject them before schema
    # validation so request identity cannot depend on which value a parser keeps.
    def bad_constant(value: str) -> object:
        raise ValueError(f"non-finite JSON number: {value}")

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    return json.loads(
        data.decode("utf-8"), parse_constant=bad_constant, object_pairs_hook=pairs
    )


def failure(message: str, *, timeout: bool = False) -> dict[str, object]:
    return {"result": "timeout" if timeout else "unknown_error", "message": message}


class StrictModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, validate_default=True,
        hide_input_in_errors=True,
    )


PositiveInt = Annotated[int, Field(gt=0)]
PositiveFloat = Annotated[float, Field(gt=0)]
NonemptyString = Annotated[str, Field(min_length=1)]


def qualified_registry(value: str) -> str:
    registry = value.split("/", 1)[0]
    if "." not in registry and ":" not in registry and registry != "localhost":
        raise ValueError("image registry must be fully qualified")
    return value


ImageReference = Annotated[
    str, Field(max_length=512, pattern=IMAGE), AfterValidator(qualified_registry),
]
IMAGE_ADAPTER = TypeAdapter(ImageReference, config=ConfigDict(strict=True))
AttemptID = Annotated[str, AfterValidator(lambda value: str(uuid.UUID(value)))]
ATTEMPT_ADAPTER = TypeAdapter(AttemptID, config=ConfigDict(strict=True))
JSON_ARRAY_ADAPTER = TypeAdapter(list[Any], config=ConfigDict(strict=True))
JSON_OBJECT_ADAPTER = TypeAdapter(dict[str, Any], config=ConfigDict(strict=True))
Figure = Annotated[
    tuple[int, str, str], Field(strict=False),
    BeforeValidator(JSON_ARRAY_ADAPTER.validate_python),
]


class RunResponse(StrictModel):
    result: Literal[
        "success", "uncaught_error", "setup_compile_error", "setup_error",
        "test_compile_error", "test_error", "timeout", "user_compile_error",
        "user_error", "unknown_error",
    ]
    points: float | None = None
    feedback: list[str] = Field(default_factory=list)
    stdout: str | None = None
    stderr: str | None = None
    figures: list[Figure] = Field(default_factory=list)
    html: list[str] = Field(default_factory=list)
    exec_host: str | None = None
    traceback: str | None = None
    message: str | None = None


def validate_response(value: Any) -> dict[str, Any]:
    try:
        RunResponse.model_validate(value)
    except ValidationError as exc:
        raise CommandError(f"invalid RunResponse: {exc}") from exc
    # Keep omitted fields omitted and retain the runner's JSON representation.
    return cast("dict[str, Any]", value)


class Config(StrictModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    state_dir: NonemptyString
    client_ca: str = ""
    server_cert: str = ""
    server_key: str = ""
    insecure_localhost: bool = False
    host: NonemptyString = "127.0.0.1"
    port: Annotated[PositiveInt, Field(le=65535)] = 9443
    podman: NonemptyString = "/usr/bin/podman"
    capacity: PositiveInt = 4
    max_connections: PositiveInt = 32
    max_pulls: PositiveInt = 2
    max_request_bytes: PositiveInt = 4 * 1024 * 1024
    max_output_bytes: PositiveInt = 8 * 1024 * 1024
    command_output_bytes: PositiveInt = 1024 * 1024
    max_timeout: PositiveFloat = 300.0
    pull_timeout: PositiveFloat = 180.0
    command_timeout: PositiveFloat = 20.0
    http_timeout: PositiveFloat = 10.0
    maintenance_interval: PositiveFloat = 10.0
    retention_seconds: PositiveFloat = 86400.0
    max_results: PositiveInt = 10000
    max_images: PositiveInt = 16
    memory: Annotated[str, Field(pattern=r"^[1-9][0-9]*[kmgKMG]?\z")] = "512m"
    cpus: PositiveFloat = 1.0
    pids_limit: PositiveInt = 128
    low_free_bytes: PositiveInt = 4 * 1024**3
    high_free_bytes: PositiveInt = 8 * 1024**3
    critical_free_bytes: PositiveInt = 1024**3
    low_free_inodes: PositiveInt = 20000
    high_free_inodes: PositiveInt = 40000
    critical_free_inodes: PositiveInt = 5000
    warm_enabled: bool = True
    warm_image_count: PositiveInt = 1
    warm_startup_timeout: PositiveFloat = 30.0
    warm_idle_timeout: PositiveFloat = 300.0

    @classmethod
    def load(cls, path: str) -> Config:
        return cls.model_validate(decode(Path(path).read_bytes()))

    @field_validator("state_dir", "podman")
    @classmethod
    def absolute_path(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("path must be absolute")
        return value

    @model_validator(mode="after")
    def check_configuration(self) -> Self:
        for name in ("client_ca", "server_cert", "server_key"):
            value = getattr(self, name)
            if self.insecure_localhost and not value:
                continue
            if not Path(value).is_absolute():
                raise ValueError(f"{name} must be absolute")
        if self.insecure_localhost and self.host not in (
            "localhost", "127.0.0.1", "::1"
        ):
            raise ValueError("insecure_localhost requires an exact loopback host")
        if self.max_results < self.capacity:
            raise ValueError("max_results must cover capacity")
        for suffix in ("bytes", "inodes"):
            if not (
                getattr(self, f"critical_free_{suffix}")
                < getattr(self, f"low_free_{suffix}")
                < getattr(self, f"high_free_{suffix}")
            ):
                raise ValueError(
                    "storage thresholds must satisfy critical < low < high"
                )
        return self


class RunSubmission(StrictModel):
    attempt_id: AttemptID
    image: ImageReference
    timeout: PositiveFloat
    preparation_timeout: Annotated[float, Field(ge=0)]
    # RunRequest is deliberately opaque to the host; its schema belongs to the
    # selected grading image, not to this transport service.
    request: dict[str, Any]

    @field_validator("timeout", "preparation_timeout")
    @classmethod
    def timeout_limit(cls, value: float, info: ValidationInfo) -> float:
        config = cast("Config", info.context)
        limit = (
            config.max_timeout if info.field_name == "timeout" else config.pull_timeout
        )
        if value > limit:
            raise ValueError(f"{info.field_name} must be <= {limit}")
        return value


class ImagePreparation(StrictModel):
    image: ImageReference


def command(
    argv: list[str],
    deadline: float,
    limit: int,
    data: bytes = b"",
    stop: threading.Event | None = None,
    env: dict[str, str] | None = None,
    proc: subprocess.Popen[bytes] | None = None,
    initial_output_bytes: int = 0,
) -> bytes:
    """Drain bounded I/O; take ownership of and always reap a supplied process."""
    if proc is None and time.monotonic() >= deadline:
        raise DeadlineError("command deadline exceeded")
    with proc if proc is not None else subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env=env,
    ) as child:
        output = bytearray()
        total = initial_output_bytes
        offset = 0
        try:
            # A checked-out process is already live, even if its execution budget
            # expired before this call. Check only inside its cleanup scope.
            if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
                raise DeadlineError("command deadline exceeded or agent stopping")
            assert child.stdin is not None and child.stdout is not None
            assert child.stderr is not None
            if total > limit:
                raise CommandError("subprocess output limit exceeded")
            with selectors.DefaultSelector() as selector:
                for stream in (child.stdout, child.stderr):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ)
                if data:
                    os.set_blocking(child.stdin.fileno(), False)
                    selector.register(child.stdin, selectors.EVENT_WRITE)
                else:
                    child.stdin.close()
                while selector.get_map() or child.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or (stop is not None and stop.is_set()):
                        raise DeadlineError(
                            "command deadline exceeded or agent stopping"
                        )
                    for key, _ in selector.select(min(remaining, 0.1)):
                        stream = key.fileobj
                        if stream is child.stdin:
                            try:
                                offset += os.write(
                                    child.stdin.fileno(), data[offset : offset + 65536]
                                )
                            except BrokenPipeError:
                                offset = len(data)
                            if offset == len(data):
                                selector.unregister(stream)
                                child.stdin.close()
                        else:
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(stream)
                                continue
                            total += len(chunk)
                            if total > limit:
                                raise CommandError("subprocess output limit exceeded")
                            if stream is child.stdout:
                                output.extend(chunk)
                if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
                    raise DeadlineError("command deadline exceeded or agent stopping")
                returncode = child.wait(timeout=max(0.01, deadline - time.monotonic()))
                # The native container timeout may win the race with our final
                # poll/wait. Deadline expiry still takes precedence over a
                # generic nonzero-exit error at this boundary.
                if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
                    raise DeadlineError("command deadline exceeded or agent stopping")
                if returncode:
                    # Do not expose stderr: registry authentication and runner details
                    # should not leak into the client-facing infrastructure error.
                    raise CommandExitError(returncode)
                return bytes(output)
        finally:
            # A child may have inherited pipes even after the CLI exited.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()


READY = b"RELATE-RUNCODE-READY\n"


@dataclass
class Warm:
    image: str
    image_id: str
    name: str
    proc: subprocess.Popen[bytes]
    expires: float
    stderr_bytes: int = 0


@dataclass
class Pull:
    done: threading.Event
    cancel: threading.Event
    error: str | None = None


class Agent:
    def __init__(self, config: Config):
        self.config: Config = config
        if os.geteuid() == 0:
            raise RuntimeError(
                "the agent must run as an unprivileged rootless Podman user"
            )
        state = Path(config.state_dir)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
            raise RuntimeError("state_dir must be owned by this user and mode 0700")
        self.file_lock: TextIO = (state / "agent.lock").open("a")
        fcntl.flock(self.file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.lock: threading.RLock = threading.RLock()
        self.image_lock: threading.RLock = threading.RLock()
        self.stop: threading.Event = threading.Event()
        self.draining: bool = False
        self.pressure: bool = False
        self.unhealthy: bool = False
        self.warm: dict[str, Warm] = {}
        self.warm_targets: list[str] = []
        self.warm_event: threading.Event = threading.Event()
        self.pins: dict[str, int] = {}
        self.pulls: dict[str, Pull] = {}
        self.deleting: dict[str, threading.Event] = {}
        self.db: sqlite3.Connection = sqlite3.connect(
            state / "agent.sqlite3", check_same_thread=False, isolation_level=None
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, hash TEXT NOT NULL, state TEXT NOT NULL,
                result BLOB, updated REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS runs_updated ON runs(updated);
            CREATE TABLE IF NOT EXISTS images (
                ref TEXT PRIMARY KEY, image_id TEXT NOT NULL,
                managed INTEGER NOT NULL, used REAL NOT NULL);
        """)
        row = self.db.execute("SELECT value FROM meta WHERE key='instance'").fetchone()
        self.instance: str = row[0] if row else str(uuid.uuid4())
        self.db.execute(
            "INSERT OR IGNORE INTO meta VALUES ('instance', ?)", (self.instance,)
        )
        self.verify_mounts_config()
        override_config = state / "podman-override.conf"
        override_config.write_text(
            "[containers]\nvolumes=[{append=false}]\ndevices=[{append=false}]\n"
            "env=[{append=false}]\nenv_host=false\nhttp_proxy=false\n"
            "[engine]\nhooks_dir=[{append=false}]\n",
            encoding="utf-8",
        )
        self.podman_env: dict[str, str] = dict(os.environ)
        self.podman_env["CONTAINERS_CONF_OVERRIDE"] = str(override_config)
        info = decode(self.podman(["info", "--format=json"]))
        if (
            not isinstance(info, dict)
            or info["host"]["security"]["rootless"] is not True
        ):
            raise RuntimeError("Podman must report rootless=true")
        info = cast("dict[str, Any]", info)
        if info["host"].get("cgroupVersion") != "v2" or not {
            "cpu",
            "memory",
            "pids",
        }.issubset(info["host"].get("cgroupControllers", [])):
            raise RuntimeError("cgroup v2 with delegated cpu, memory, pids is required")
        self.storage: Path = Path(info["store"]["graphRoot"])
        if not self.storage.is_absolute() or not self.storage.is_dir():
            raise RuntimeError(
                "Podman graphRoot must be an existing absolute directory"
            )
        self.runroot: Path = Path(info["store"]["runRoot"])
        if not self.runroot.is_dir():
            raise RuntimeError("Podman runRoot must exist")
        self.cleanup_orphans()
        self.reconcile_images()
        self.db.execute(
            "UPDATE runs SET state='failed', result=?, updated=? "
            "WHERE state NOT IN ('completed','failed')",
            (
                encode(failure("agent restarted before result was committed")),
                time.time(),
            ),
        )
        self.workers: concurrent.futures.ThreadPoolExecutor = (
            concurrent.futures.ThreadPoolExecutor(
                max_workers=config.capacity, thread_name_prefix="run"
            )
        )
        self.pull_workers: concurrent.futures.ThreadPoolExecutor = (
            concurrent.futures.ThreadPoolExecutor(
                max_workers=config.max_pulls, thread_name_prefix="pull"
            )
        )
        self.maintain()
        self.maintenance: threading.Thread = threading.Thread(
            target=self.maintenance_loop, name="maintenance", daemon=True
        )
        for row in self.db.execute(
            "SELECT ref FROM images WHERE image_id != '' ORDER BY used DESC"
        ):
            try:
                self.warm_targets.insert(0, IMAGE_ADAPTER.validate_python(row[0]))
            except ValidationError:
                continue
            if len(self.warm_targets) == config.warm_image_count:
                break
        self.warm_worker: threading.Thread = threading.Thread(
            target=self.warm_loop, name="warm-reserve", daemon=True
        )
        self.maintenance.start()
        self.warm_worker.start()

    def podman(
        self,
        args: list[str],
        *,
        deadline: float | None = None,
        data: bytes = b"",
        limit: int | None = None,
        stopping: bool = False,
        cancel: threading.Event | None = None,
    ) -> bytes:
        return command(
            [self.config.podman, "--remote=false", *args],
            deadline
            if deadline is not None
            else time.monotonic() + self.config.command_timeout,
            limit if limit is not None else self.config.command_output_bytes,
            data,
            cancel if cancel is not None else self.stop if stopping else None,
            env=self.podman_env,
        )

    def verify_mounts_config(self) -> None:
        # Rootless mounts.conf overrides the distribution's automatic secret
        # mounts. Require an explicit empty file rather than trusting absence of
        # CLI -v/--secret flags to mean no host credentials enter the container.
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        mounts = config_home / "containers" / "mounts.conf"
        if not config_home.is_absolute() or not mounts.is_file():
            raise RuntimeError(f"create an empty rootless mounts override at {mounts}")
        if any(
            line.strip() and not line.lstrip().startswith("#")
            for line in mounts.read_text(encoding="utf-8").splitlines()
        ):
            raise RuntimeError(
                f"automatic mounts are forbidden: {mounts} must be empty"
            )

    def cleanup_orphans(self) -> None:
        ids = (
            self
            .podman(["ps", "-aq", "--filter", f"label={LABEL}={self.instance}"])
            .decode()
            .split()
        )
        for cid in ids:
            if not re.fullmatch(r"[0-9a-f]{12,64}", cid):
                raise RuntimeError("invalid container ID from Podman")
            self.podman(["rm", "--force", "--time=0", cid])

    def reconcile_images(self) -> None:
        # A durable intent row precedes each pull. Recover completed pulls even
        # if the process died between downloading and committing the image ID.
        for row in self.db.execute("SELECT ref FROM images").fetchall():
            image = row["ref"]
            exists = self.podman(["images", "--no-trunc", "--quiet", image]).strip()
            if not exists:
                self.db.execute("DELETE FROM images WHERE ref=?", (image,))
                continue
            details = decode(self.podman(["image", "inspect", image]))
            image_id = details[0]["Id"]
            if not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", image_id):
                raise RuntimeError("invalid cached image ID")
            self.db.execute(
                "UPDATE images SET image_id=? WHERE ref=?", (image_id, image)
            )

    def pressure_level(self) -> tuple[bool, bool, bool]:
        low = high = critical = False
        # Check the real container storage and SQLite filesystems, not cwd.
        # runRoot is usually a small tmpfs, so these disk thresholds do not
        # apply there; runtime allocation failures instead fail closed.
        for path in {self.storage, Path(self.config.state_dir)}:
            stat = os.statvfs(path)
            free_bytes = stat.f_bavail * stat.f_frsize
            free_inodes = stat.f_favail
            low |= (
                free_bytes < self.config.low_free_bytes
                or free_inodes < self.config.low_free_inodes
            )
            high |= (
                free_bytes < self.config.high_free_bytes
                or free_inodes < self.config.high_free_inodes
            )
            critical |= (
                free_bytes < self.config.critical_free_bytes
                or free_inodes < self.config.critical_free_inodes
            )
        return low, high, critical

    def refresh_pressure(self) -> bool:
        low, high, critical = self.pressure_level()
        previous = self.pressure
        self.pressure = low or (self.pressure and high)
        if self.pressure != previous:
            self.warm_event.set()
        return critical

    def prune_results(self, *, reserve: bool = False) -> None:
        self.db.execute(
            "DELETE FROM runs WHERE state IN ('completed','failed') AND updated < ?",
            (time.time() - self.config.retention_seconds,),
        )
        count = self.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        excess = count - self.config.max_results + int(reserve)
        if excess > 0:
            self.db.execute(
                "DELETE FROM runs WHERE id IN (SELECT id FROM runs "
                "WHERE state IN ('completed','failed') "
                "ORDER BY updated LIMIT ?)",
                (excess,),
            )

    def status(self) -> dict[str, Any]:
        with self.lock:
            self.refresh_pressure()
            return {
                "capacity": self.config.capacity,
                "running": self.active_count(),
                "images": [
                    r[0]
                    for r in self.db.execute(
                        "SELECT ref FROM images WHERE image_id != '' ORDER BY ref"
                    )
                    if r[0] not in self.deleting
                ],
                "draining": self.draining or self.pressure or self.unhealthy,
            }

    def active_count(self) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM runs WHERE state NOT IN ('completed','failed')"
        ).fetchone()[0]

    def available(self) -> None:
        self.refresh_pressure()
        if self.draining or self.pressure or self.unhealthy:
            raise APIError(503, "agent is draining or under storage/cleanup pressure")

    def lookup(self, attempt: str) -> dict[str, Any]:
        with self.lock:
            row = self.db.execute(
                "SELECT state,result FROM runs WHERE id=?", (attempt,)
            ).fetchone()
            if row is None:
                raise APIError(404, "attempt not found (or retention expired)")
            result = {"state": row["state"]}
            if row["result"] is not None:
                result["result"] = decode(row["result"])
            return result

    def admit(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            submission = RunSubmission.model_validate(
                {"preparation_timeout": self.config.pull_timeout, **body},
                context=self.config,
            )
        except ValidationError as exc:
            raise APIError(400, str(exc)) from exc
        attempt = submission.attempt_id
        timeout = submission.timeout
        preparation_timeout = submission.preparation_timeout
        canonical = dict(body, attempt_id=attempt, timeout=float(timeout))
        # Preserve retained legacy four-field hashes; explicit preparation
        # allowances are part of payload identity, even when equal to the default.
        if "preparation_timeout" in body:
            canonical["preparation_timeout"] = float(preparation_timeout)
        payload_hash = hashlib.sha256(encode(canonical)).hexdigest()
        with self.lock:
            row = self.db.execute(
                "SELECT hash,state FROM runs WHERE id=?", (attempt,)
            ).fetchone()
            if row:
                if row["hash"] != payload_hash:
                    raise APIError(
                        409, "attempt_id already used for a different payload"
                    )
                return {"attempt_id": attempt, "state": row["state"]}
            image = submission.image
            self.available()
            if self.active_count() >= self.config.capacity:
                raise APIError(429, "all execution slots are occupied")
            # One transaction is the durability boundary for acceptance. The lock
            # also serializes reservations against maintenance and image eviction.
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.prune_results(reserve=True)
                self.db.execute(
                    "INSERT INTO runs VALUES (?,?,'preparing',NULL,?)",
                    (attempt, payload_hash, time.time()),
                )
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.request_warm(image)
            self.pins[image] = self.pins.get(image, 0) + 1
            preparation_deadline = time.monotonic() + preparation_timeout
            try:
                self.workers.submit(
                    self.execute,
                    attempt,
                    image,
                    encode(submission.request),
                    preparation_deadline,
                    float(timeout),
                    preparation_timeout == 0,
                )
            except Exception:
                self.unpin(image)
                self.finish(
                    attempt, failure("could not schedule accepted attempt"), False
                )
                raise
            return {"attempt_id": attempt, "state": "preparing"}

    def unpin(self, image: str) -> None:
        self.pins[image] -= 1
        if not self.pins[image]:
            del self.pins[image]

    def start_pull(self, image: str) -> Pull:
        # Caller holds lock; the bounded map prevents an unbounded executor queue.
        if image in self.pulls:
            return self.pulls[image]
        if len(self.pulls) >= self.config.max_pulls:
            raise APIError(429, "all image preparation slots are occupied")
        pull = Pull(threading.Event(), threading.Event())
        self.pulls[image] = pull
        self.pins[image] = self.pins.get(image, 0) + 1
        try:
            self.pull_workers.submit(self.pull_image, image, pull)
        except Exception:
            del self.pulls[image]
            self.unpin(image)
            raise
        return pull

    def prepare(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            image = ImagePreparation.model_validate(body).image
        except ValidationError as exc:
            raise APIError(400, str(exc)) from exc
        with self.lock:
            self.available()
            self.request_warm(image)
            if image in self.deleting:
                raise APIError(503, "image is being evicted; retry later")
            row = self.db.execute(
                "SELECT 1 FROM images WHERE ref=? AND image_id != ''", (image,)
            ).fetchone()
            if row:
                self.db.execute(
                    "UPDATE images SET used=? WHERE ref=?", (time.time(), image)
                )
                return {"image": image, "state": "ready"}
            self.start_pull(image)
            return {"image": image, "state": "preparing"}

    def image_id(self, image: str, deadline: float, *, cache_only: bool = False) -> str:
        while not self.stop.is_set():
            with self.lock:
                if not cache_only and time.monotonic() >= deadline:
                    raise PreparationDeadlineError(
                        "image preparation deadline exceeded"
                    )
                if image in self.deleting:
                    if cache_only:
                        raise PreparationDeadlineError(
                            "image not ready with zero preparation allowance"
                        )
                    wait = self.deleting[image]
                    pull = None
                else:
                    row = self.db.execute(
                        "SELECT image_id FROM images WHERE ref=? AND image_id != ''",
                        (image,),
                    ).fetchone()
                    if row:
                        self.db.execute(
                            "UPDATE images SET used=? WHERE ref=?", (time.time(), image)
                        )
                        if not cache_only and time.monotonic() >= deadline:
                            raise PreparationDeadlineError(
                                "image preparation deadline exceeded"
                            )
                        return row[0]
                    if cache_only:
                        raise PreparationDeadlineError(
                            "image not ready with zero preparation allowance"
                        )
                    self.available()
                    try:
                        pull = self.start_pull(image)
                    except APIError as exc:
                        if exc.status != 429:
                            raise
                        pull = None
                    wait = pull.done if pull else self.stop
            wait.wait(min(0.1, max(0, deadline - time.monotonic())))
            if time.monotonic() >= deadline:
                raise PreparationDeadlineError("image preparation deadline exceeded")
            if pull is not None and pull.done.is_set() and pull.error:
                raise CommandError(pull.error)
        raise DeadlineError("agent stopping while preparing image")

    def pull_image(self, image: str, pull: Pull) -> None:
        try:
            deadline = time.monotonic() + self.config.pull_timeout
            while True:
                with self.lock:
                    present = self.db.execute(
                        "SELECT 1 FROM images WHERE ref=?", (image,)
                    ).fetchone()
                    count = self.db.execute("SELECT COUNT(*) FROM images").fetchone()[0]
                    if present or count < self.config.max_images:
                        # Reserve a cache slot before dropping the lock. managed=0
                        # until absence is established, so a crash cannot adopt
                        # a pre-existing external image for deletion.
                        self.db.execute(
                            "INSERT OR IGNORE INTO images VALUES (?,'',0,?)",
                            (image, time.time()),
                        )
                        break
                if not self.evict_one():
                    raise CommandError("image cache is fully reserved")
            # A pre-existing image is usable, but is never adopted for deletion.
            with self.image_lock:
                exists = self.podman(
                    ["images", "--no-trunc", "--quiet", image],
                    deadline=deadline,
                    stopping=True,
                ).strip()
                with self.lock:
                    previous = self.db.execute(
                        "SELECT managed FROM images WHERE ref=?", (image,)
                    ).fetchone()
                    managed = int(not exists) or (previous[0] if previous else 0)
                    # Persist ownership before the first storage-mutating command.
                    self.db.execute(
                        "UPDATE images SET managed=? WHERE ref=?", (managed, image)
                    )
                if exists:
                    self.record_image(image, managed, deadline)
                    return
            self.podman(
                ["pull", "--quiet", image], deadline=deadline, cancel=pull.cancel
            )
            with self.image_lock:
                self.record_image(image, managed, deadline)
        except Exception:
            LOG.exception("image preparation failed for %s", image)
            pull.error = "image preparation failed"
        finally:
            with self.lock:
                self.unpin(image)
                del self.pulls[image]
                pull.done.set()

    def inspect_image(
        self, image: str, deadline: float, *, stopping: bool = False
    ) -> str | None:
        try:
            details = decode(
                self.podman(
                    ["image", "inspect", image], deadline=deadline, stopping=stopping
                )
            )
        except CommandExitError:
            # inspect's generic failure code does not distinguish absence from
            # engine/storage errors. image exists explicitly documents 1=absent,
            # 125=error; never delete a cache row merely because inspect failed.
            try:
                self.podman(
                    ["image", "exists", image], deadline=deadline, stopping=stopping
                )
            except CommandExitError as exc:
                if exc.returncode == 1:
                    return None
                raise
            raise
        image_id = details[0]["Id"]
        if not isinstance(image_id, str) or not re.fullmatch(
            r"(?:sha256:)?[0-9a-f]{64}", image_id
        ):
            raise CommandError("invalid image ID from Podman")
        return image_id

    def record_image(self, image: str, managed: int, deadline: float) -> None:
        image_id = self.inspect_image(image, deadline, stopping=True)
        if image_id is None:
            raise CommandError("image disappeared during preparation")
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO images VALUES (?,?,?,?)",
                (image, image_id, managed, time.time()),
            )
            self.warm_event.set()

    def request_warm(self, image: str) -> None:
        # Caller holds lock. Keep distinct references in least-recently-used order.
        if image in self.warm_targets:
            self.warm_targets.remove(image)
        self.warm_targets.append(image)
        del self.warm_targets[:-self.config.warm_image_count]
        self.warm_event.set()

    def warm_allowed(self, image: str) -> bool:
        return (
            self.config.warm_enabled and image in self.warm_targets
            and not self.stop.is_set() and not self.draining
            and not self.pressure and not self.unhealthy
        )

    def spawn_warm(self, args: list[str]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [self.config.podman, "--remote=false", *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, env=self.podman_env,
        )

    def dispose_warm(self, warm: Warm, *, release_pin: bool = True) -> None:
        # Only the reserve worker owns disposal. A checked-out process instead
        # belongs exclusively to execute(), including its explicit Podman rm.
        try:
            with warm.proc:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(warm.proc.pid, signal.SIGKILL)
                warm.proc.wait()
            # A failed Podman launch may never have created the named container.
            self.podman(["rm", "--ignore", "--force", "--time=0", warm.name])
        except Exception:
            LOG.exception("warm container cleanup failed for %s", warm.name)
            with self.lock:
                self.unhealthy = True
        finally:
            if release_pin:
                with self.lock:
                    self.unpin(warm.image)

    def read_warm(self, warm: Warm, marker: bytearray | None = None) -> bool:
        """Nonblocking bounded reads; called under lock once a reserve is public."""
        assert warm.proc.stdout is not None and warm.proc.stderr is not None
        with selectors.DefaultSelector() as selector:
            for stream in (warm.proc.stdout, warm.proc.stderr):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ)
            for key, _ in selector.select(0):
                is_stdout = key.fileobj is warm.proc.stdout
                size = (
                    len(READY) - len(marker)
                    if is_stdout and marker is not None else 65536
                )
                chunk = os.read(key.fd, size)
                if not chunk:
                    raise CommandError("warm runner closed its protocol pipes")
                if is_stdout:
                    if marker is None:
                        raise CommandError("warm runner emitted output before input")
                    marker.extend(chunk)
                    if not READY.startswith(marker):
                        raise CommandError("warm runner readiness marker is invalid")
                else:
                    warm.stderr_bytes += len(chunk)
                    if warm.stderr_bytes > self.config.command_output_bytes:
                        raise CommandError("warm runner stderr limit exceeded")
        if warm.proc.poll() is not None:
            raise CommandError("warm runner exited before checkout")
        return marker is not None and bytes(marker) == READY

    def build_warm(self, image: str) -> Warm:
        # The worker reserved this reference under lock before any waiting.
        preparation_deadline = time.monotonic() + self.config.pull_timeout
        pull: Pull | None = None
        while True:
            with self.lock:
                if not self.warm_allowed(image):
                    raise CommandError("warm target superseded or agent draining")
                if time.monotonic() >= preparation_deadline:
                    raise CommandError("warm image preparation timed out")
                row = self.db.execute(
                    "SELECT image_id FROM images WHERE ref=? AND image_id != ''",
                    (image,),
                ).fetchone()
                if image not in self.deleting:
                    if row:
                        image_id = row[0]
                        break
                    try:
                        if pull is not None and pull.done.is_set() and pull.error:
                            raise CommandError(pull.error)
                        pull = self.start_pull(image)
                    except APIError as exc:
                        if exc.status != 429:
                            raise
            self.warm_event.wait(0.1)
            self.warm_event.clear()
        name = f"relate-{self.instance}-warm-{uuid.uuid4()}"
        # Native timeout starts at container creation, not checkout. Include the
        # entire startup + idle allowances and a full maximum execution budget.
        lifetime = (self.config.warm_startup_timeout + self.config.warm_idle_timeout
                    + self.config.max_timeout + self.config.command_timeout + 5)
        warm = Warm(image, image_id, name, self.spawn_warm(
            self.run_args(name, image_id, lifetime)
        ), 0)
        try:
            deadline = time.monotonic() + self.config.warm_startup_timeout
            marker = bytearray()
            while True:
                with self.lock:
                    if not self.warm_allowed(image):
                        raise CommandError("warm target superseded or agent draining")
                if time.monotonic() >= deadline:
                    raise CommandError("warm runner readiness deadline exceeded")
                if self.read_warm(warm, marker):
                    warm.expires = time.monotonic() + self.config.warm_idle_timeout
                    return warm
                self.warm_event.wait(0.05)
                self.warm_event.clear()
        except BaseException:
            # The outer worker releases the preparation pin on failure.
            self.dispose_warm(warm, release_pin=False)
            raise

    def claim_warm(self, image: str, image_id: str) -> Warm | None:
        # Caller holds lock, as does the worker while inspecting public pipes.
        warm = self.warm.get(image)
        if (warm is None or warm.image_id != image_id
                or not self.warm_allowed(image)
                or time.monotonic() >= warm.expires):
            self.warm_event.set()
            return None
        try:
            self.read_warm(warm)
        except (CommandError, OSError) as exc:
            LOG.warning("warm checkout rejected for %s: %s", image, exc)
            # Latch invalidation: a later probe might succeed after this one
            # consumed bad output or encountered a transient OS error. Keep the
            # pin until the worker disposes it, but never offer it again.
            warm.expires = 0
            self.warm_event.set()
            return None
        del self.warm[image]
        # Admission already holds an execution pin through explicit cleanup.
        self.unpin(image)
        self.warm_event.set()
        return warm

    def warm_loop(self) -> None:
        retries: dict[str, tuple[float, float]] = {}
        while True:
            self.warm_event.clear()
            discard: list[Warm] = []
            image = ""
            with self.lock:
                for ref in list(retries):
                    if ref not in self.warm_targets:
                        del retries[ref]
                for ref, warm in list(self.warm.items()):
                    invalid = (not self.warm_allowed(ref)
                               or time.monotonic() >= warm.expires)
                    if not invalid:
                        try:
                            self.read_warm(warm)
                        except (CommandError, OSError) as exc:
                            LOG.warning("warm reserve lost for %s: %s", ref, exc)
                            invalid = True
                            _, backoff = retries.get(ref, (0.0, 0.25))
                            retries[ref] = (time.monotonic() + backoff,
                                            min(30.0, backoff * 2))
                    if invalid:
                        discard.append(self.warm.pop(ref))
                if self.stop.is_set() and not discard:
                    return
                # Dispose superseded containers before creating replacements, so
                # starting and idle reserves together never exceed the bound.
                if not discard:
                    for target in reversed(self.warm_targets):
                        retry_at, _ = retries.get(target, (0.0, 0.25))
                        if (target not in self.warm and self.warm_allowed(target)
                                and time.monotonic() >= retry_at):
                            image = target
                            self.pins[image] = self.pins.get(image, 0) + 1
                            break
            if discard:
                for warm in discard:
                    self.dispose_warm(warm)
                continue
            if image:
                try:
                    warm = self.build_warm(image)
                except Exception as exc:
                    with self.lock:
                        if self.warm_allowed(image):
                            LOG.warning(
                                "warm startup failed for %s: %s; using cold execution",
                                image, exc,
                            )
                        self.unpin(image)
                    _, backoff = retries.get(image, (0.0, 0.25))
                    retries[image] = (time.monotonic() + backoff,
                                      min(30.0, backoff * 2))
                else:
                    with self.lock:
                        if self.warm_allowed(image):
                            self.warm[image] = warm
                            warm = None
                    if warm is not None:
                        self.dispose_warm(warm)
                    retries.pop(image, None)
                continue
            self.warm_event.wait(0.1)

    def run_args(self, name: str, image_id: str, lifetime: float) -> list[str]:
        return [
            "run",
            "--name",
            name,
            "--label",
            f"{LABEL}={self.instance}",
            "--network=none",
            "--cgroups=enabled",
            "--cgroupns=private",
            "--privileged=false",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--memory",
            self.config.memory,
            "--memory-swap",
            self.config.memory,
            "--pids-limit",
            str(self.config.pids_limit),
            "--cpus",
            str(self.config.cpus),
            "--pull=never",
            "--log-driver=none",
            "--read-only",
            "--read-only-tmpfs=false",
            "--ulimit",
            "core=0:0",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
            "--ipc=private",
            "--pid=private",
            "--uts=private",
            "--user",
            "runcode",
            "--workdir",
            "/tmp",
            "--http-proxy=false",
            "--env-host=false",
            "--unsetenv-all",
            "--image-volume=ignore",
            "--stop-timeout=0",
            "--timeout",
            str(max(1, math.ceil(lifetime))),
            "-i",
            "--entrypoint",
            "/opt/runcode/runcode",
            image_id,
        ]

    def execute(
        self,
        attempt: str,
        image: str,
        request: bytes,
        preparation_deadline: float,
        timeout: float,
        cache_only: bool = False,
    ) -> None:
        name = f"relate-{self.instance}-{attempt}"
        started = False
        ok = False
        deadline: float | None = None
        result = failure("agent execution failed")
        warm: Warm | None = None
        warm_command_started = False
        try:
            image_id = self.image_id(image, preparation_deadline, cache_only=cache_only)
            deadline = time.monotonic() + timeout
            with self.lock:
                if self.refresh_pressure():
                    raise CommandError("critical storage pressure")
                warm = self.claim_warm(image, image_id)
                if warm is not None:
                    # Cold startup consumes execution time; warm startup/idle
                    # never does. Checkout gets an entirely fresh budget.
                    deadline = time.monotonic() + timeout
                    name = warm.name
                    started = True
                self.db.execute(
                    "UPDATE runs SET state='running', updated=? WHERE id=?",
                    (time.time(), attempt),
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DeadlineError("execution deadline exceeded")
            args = self.run_args(name, image_id, remaining)
            started = True
            if warm is None:
                output = self.podman(
                    args,
                    deadline=deadline,
                    data=request,
                    limit=self.config.max_output_bytes + len(READY),
                    stopping=True,
                )
                if not output.startswith(READY):
                    raise CommandError("runner readiness marker is invalid")
                output = output[len(READY):]
            else:
                warm_command_started = True
                output = command(
                    [], deadline, self.config.max_output_bytes, request,
                    self.stop, proc=warm.proc,
                    initial_output_bytes=warm.stderr_bytes,
                )
            result = validate_response(decode(output))
            if len(encode(result)) > self.config.max_output_bytes:
                raise CommandError("serialized result exceeds output limit")
            ok = True
        except PreparationDeadlineError as exc:
            result = {"result": "uncaught_error", "message": str(exc)}
        except DeadlineError:
            if self.stop.is_set():
                result = failure("agent shutting down before attempt completed")
            else:
                result = failure(
                    "execution deadline exceeded",
                    timeout=True,
                )
        except CommandExitError as exc:
            if self.stop.is_set():
                result = failure("agent shutting down before attempt completed")
            elif started and deadline is not None and time.monotonic() >= deadline:
                result = failure("execution deadline exceeded", timeout=True)
            else:
                result = failure(str(exc))
            LOG.warning("attempt %s failed: %s", attempt, result["message"])
        except (CommandError, APIError) as exc:
            result = failure(str(exc))
            LOG.warning("attempt %s failed: %s", attempt, exc)
        except Exception:
            result = failure("agent execution failed")
            LOG.exception("attempt %s failed", attempt)
        finally:
            if warm is not None and not warm_command_started:
                # Cover failures after checkout but before command owns it.
                with warm.proc:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(warm.proc.pid, signal.SIGKILL)
                    warm.proc.wait()
            if started:
                try:
                    # Do not use --rm: explicit removal is confirmed before the slot
                    # is released; the persistent instance label covers crash recovery.
                    self.podman(["rm", "--force", "--time=0", name])
                except Exception:
                    LOG.exception("container cleanup failed for %s", attempt)
                    with self.lock:
                        self.unhealthy = True
                    ok = False
                    result = failure("container cleanup failed; agent is draining")
            with self.lock:
                try:
                    self.finish(attempt, result, ok)
                except Exception:
                    self.unhealthy = True
                    LOG.exception("result persistence failed for %s", attempt)
                finally:
                    try:
                        self.db.execute(
                            "UPDATE images SET used=? WHERE ref=?", (time.time(), image)
                        )
                    except sqlite3.Error:
                        self.unhealthy = True
                        LOG.exception("could not persist image last-used time")
                    self.unpin(image)

    def finish(self, attempt: str, result: dict[str, Any], ok: bool) -> None:
        self.db.execute(
            "UPDATE runs SET state=?,result=?,updated=? WHERE id=?",
            ("completed" if ok else "failed", encode(result), time.time(), attempt),
        )

    def evict_one(self) -> bool:
        with self.image_lock:
            return self._evict_one()

    def _evict_one(self) -> bool:
        deadline = time.monotonic() + self.config.command_timeout
        with self.lock:
            if self.unhealthy:
                return False
            pinned_ids = {
                r["image_id"]
                for r in self.db.execute("SELECT ref,image_id FROM images")
                if r["ref"] in self.pins
            }
            row = next(
                (
                    r
                    for r in self.db.execute(
                        "SELECT ref,image_id,managed FROM images ORDER BY used"
                    )
                    if r["ref"] not in self.pins
                    and r["ref"] not in self.deleting
                    and (not r["image_id"] or r["image_id"] not in pinned_ids)
                ),
                None,
            )
            if row is None:
                return False
            image = row["ref"]
            done = threading.Event()
            aliases = [image]
            if row["image_id"]:
                aliases = [
                    r[0]
                    for r in self.db.execute(
                        "SELECT ref FROM images WHERE image_id=?", (row["image_id"],)
                    )
                ]
            for alias in aliases:
                self.deleting[alias] = done
        try:
            if not row["managed"]:
                # Forgetting an unmanaged cache entry never mutates Podman.
                with self.lock:
                    self.db.execute("DELETE FROM images WHERE ref=?", (image,))
                return True
            actual_id = self.inspect_image(image, deadline)
            with self.lock:
                if actual_id and row["image_id"] and actual_id != row["image_id"]:
                    # External retagging is unsupported, but must not transfer
                    # ownership of somebody else's replacement image to us.
                    self.db.execute(
                        "UPDATE images SET image_id=?,managed=0 WHERE ref=?",
                        (actual_id, image),
                    )
                    return False
                if actual_id:
                    # An interrupted pull may have an empty image_id intent row.
                    # Discover its aliases and reservations before any removal.
                    extra = [
                        r[0]
                        for r in self.db.execute(
                            "SELECT ref FROM images WHERE image_id=?", (actual_id,)
                        )
                        if r[0] not in aliases
                    ]
                    if any(alias in self.pins for alias in extra):
                        return False
                    aliases.extend(extra)
                    for alias in extra:
                        self.deleting[alias] = done
                # Never trust the old IDs after an image-store mutation, even if
                # later inspection fails. Keep ownership/refs durable for recovery.
                self.db.executemany(
                    "UPDATE images SET image_id='' WHERE ref=?",
                    [(alias,) for alias in aliases],
                )
            removal_failed = False
            if actual_id:
                try:
                    # No force/prune. Even reference removal can invalidate digest
                    # aliases: revalidate every related ref, not just this one.
                    self.podman(["image", "rm", "--no-prune", image], deadline=deadline)
                except Exception:
                    removal_failed = True
                    LOG.exception(
                        "image removal failed; reconciling aliases for %s", image
                    )
            unverified = False
            for alias in aliases:
                try:
                    live_id = self.inspect_image(alias, deadline)
                    with self.lock:
                        if live_id is None or (alias == image and not removal_failed):
                            self.db.execute("DELETE FROM images WHERE ref=?", (alias,))
                        else:
                            self.db.execute(
                                "UPDATE images SET image_id=?,managed=CASE WHEN ? "
                                "THEN managed ELSE 0 END WHERE ref=?",
                                (
                                    live_id,
                                    live_id == (actual_id or row["image_id"]),
                                    alias,
                                ),
                            )
                except Exception:
                    unverified = True
                    LOG.exception("could not revalidate image alias %s", alias)
            with self.lock:
                if unverified:
                    self.unhealthy = True
                    return False
                return (
                    self.db.execute(
                        "SELECT 1 FROM images WHERE ref=?", (image,)
                    ).fetchone()
                    is None
                )
        except Exception:
            LOG.exception("could not evict/revalidate image %s", image)
            with self.lock:
                self.unhealthy = True
                with contextlib.suppress(sqlite3.Error):
                    self.db.executemany(
                        "UPDATE images SET image_id='' WHERE ref=?",
                        [(alias,) for alias in aliases],
                    )
            return False
        finally:
            with self.lock:
                for alias in aliases:
                    self.deleting.pop(alias, None)
                done.set()

    def maintain(self) -> None:
        with self.lock:
            critical = self.refresh_pressure()
            if critical:
                for pull in self.pulls.values():
                    pull.cancel.set()
            self.prune_results()
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        while not self.stop.is_set():
            with self.lock:
                self.refresh_pressure()
                count = self.db.execute("SELECT COUNT(*) FROM images").fetchone()[0]
                needed = self.pressure or count > self.config.max_images
            if not needed or not self.evict_one():
                break
        if critical:
            LOG.error("critical storage pressure: admission disabled")

    def maintenance_loop(self) -> None:
        while not self.stop.wait(self.config.maintenance_interval):
            try:
                self.maintain()
            except Exception:
                LOG.exception("maintenance failed; disabling admission")
                with self.lock:
                    self.unhealthy = True

    def close(self) -> None:
        with self.lock:
            self.draining = True
        self.stop.set()
        self.warm_event.set()
        self.warm_worker.join()
        with self.lock:
            for pull in self.pulls.values():
                pull.cancel.set()
        self.workers.shutdown(wait=True)
        self.pull_workers.shutdown(wait=True)
        self.maintenance.join()
        with self.lock:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.close()
            self.file_lock.close()


def canonical_uuid(value: object) -> str:
    try:
        return ATTEMPT_ADAPTER.validate_python(value)
    except ValidationError as exc:
        raise APIError(400, "attempt_id must be a UUID") from exc


@final
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def agent(self) -> Agent:
        return cast("Server", self.server).agent

    def log_message(self, format: str, *args: object) -> None:
        # No request bodies, certificate contents or query strings in access logs.
        LOG.debug("HTTP protocol message from %s", self.client_address[0])

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        LOG.info("HTTP client=%s status=%s", self.client_address[0], code)

    def handle_expect_100(self) -> bool:
        self.send_error(417)
        return False

    def do_GET(self) -> None:
        self.dispatch(False)

    def do_POST(self) -> None:
        self.dispatch(True)

    def dispatch(self, post: bool) -> None:
        self.close_connection = True  # one request per connection; no pipelining
        try:
            if post:
                body = self.read_body()
                if self.path == "/v1/runs":
                    status, result = 202, self.agent.admit(body)
                elif self.path == "/v1/images/prepare":
                    status, result = 202, self.agent.prepare(body)
                else:
                    raise APIError(404, "unknown endpoint")
            elif self.path == "/v1/status":
                status, result = 200, self.agent.status()
            elif self.path.startswith("/v1/runs/"):
                attempt = canonical_uuid(self.path.removeprefix("/v1/runs/"))
                status, result = 200, self.agent.lookup(attempt)
            else:
                raise APIError(404, "unknown endpoint")
        except APIError as exc:
            status, result = exc.status, {"error": str(exc)}
        except (ValueError, UnicodeError, RecursionError, OverflowError):
            status, result = 400, {"error": "invalid JSON request"}
        except (TimeoutError, ConnectionError):
            return
        except Exception:
            LOG.exception("HTTP request failed")
            status, result = 503, {"error": "agent temporarily unavailable"}
        data = encode(result)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        if status in (429, 503):
            self.send_header("Retry-After", "5")
        self.end_headers()
        self.wfile.write(data)

    def read_body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding") is not None:
            raise APIError(400, "Transfer-Encoding is not supported")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise APIError(411, "a single Content-Length is required")
        length = int(lengths[0])
        if length > self.agent.config.max_request_bytes:
            raise APIError(413, "request body too large")
        if (
            self.headers.get("Content-Type", "").split(";", 1)[0].strip()
            != "application/json"
        ):
            raise APIError(415, "Content-Type must be application/json")
        data = self.rfile.read(length)
        if len(data) != length:
            raise APIError(400, "truncated request body")
        try:
            return JSON_OBJECT_ADAPTER.validate_python(decode(data))
        except ValidationError as exc:
            raise APIError(400, "request must be a JSON object") from exc


@final
class Server(http.server.HTTPServer):
    """Bound accept/handshake/request work; TLS handshake never blocks accept()."""

    def __init__(self, agent: Agent, tls: ssl.SSLContext | None):
        host = agent.config.host
        if tls is None and (
            agent.config.insecure_localhost is not True
            or host not in ("localhost", "127.0.0.1", "::1")
        ):
            raise ValueError(
                "plaintext requires insecure_localhost and an exact loopback host"
            )
        if agent.config.insecure_localhost and host == "localhost":
            host = "127.0.0.1"  # Never resolve the plaintext bind through DNS.
        if host == "::1":
            self.address_family = socket.AF_INET6
        self.agent = agent
        self.tls = tls
        self.slots = threading.BoundedSemaphore(agent.config.max_connections)
        self.threads: set[threading.Thread] = set()
        self.thread_lock = threading.Lock()
        super().__init__((host, agent.config.port), Handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if self.tls is None:
            try:
                loopback = ipaddress.ip_address(request.getpeername()[0]).is_loopback
            except (OSError, ValueError):
                loopback = False
            if not loopback:
                request.close()
                return
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        thread = threading.Thread(
            target=self.serve_connection, args=(request, client_address), daemon=True
        )
        with self.thread_lock:
            self.threads.add(thread)
        try:
            thread.start()
        except RuntimeError:
            with self.thread_lock:
                self.threads.discard(thread)
            self.slots.release()
            self.shutdown_request(request)
            LOG.exception("could not start HTTP worker")

    def serve_connection(self, request: socket.socket, address: Any) -> None:
        # A socket timeout alone is insufficient against slow trickle senders.
        # This timer closes the FD at an absolute handshake+HTTP deadline.
        def expire() -> None:
            with contextlib.suppress(OSError):
                request.shutdown(socket.SHUT_RDWR)

        timer = threading.Timer(self.agent.config.http_timeout, expire)
        timer.daemon = True
        timer_started = False
        try:
            timer.start()
            timer_started = True
            request.settimeout(self.agent.config.http_timeout)
            if self.tls is not None:
                request = self.tls.wrap_socket(
                    request, server_side=True, do_handshake_on_connect=False
                )
                request.do_handshake()
            self.finish_request(request, address)
        except (OSError, ValueError):
            pass
        finally:
            timer.cancel()
            if timer_started:
                timer.join()
            self.shutdown_request(request)
            self.slots.release()
            with self.thread_lock:
                self.threads.discard(threading.current_thread())

    def server_close(self) -> None:
        super().server_close()
        with self.thread_lock:
            threads = list(self.threads)
        for thread in threads:
            thread.join()


def tls_context(config: Config) -> ssl.SSLContext | None:
    if config.insecure_localhost:
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    # Do not load system CAs: only this dedicated client CA is trusted.
    context.load_verify_locations(cafile=config.client_ca)
    context.load_cert_chain(config.server_cert, config.server_key)
    context.set_alpn_protocols(["http/1.1"])
    return context


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
    )
    os.umask(0o077)
    config = Config.load(args.config)
    tls = tls_context(config)
    if config.insecure_localhost:
        LOG.warning(
            "INSECURE localhost testing: plaintext HTTP, no authentication; "
            "all local users may submit grading work. Do not expose through "
            "public forwards, tunnels, or proxies."
        )
    agent = Agent(config)
    try:
        server = Server(agent, tls)

        def shutdown(_signum: int, _frame: object) -> None:
            with agent.lock:
                agent.draining = True
            # shutdown() must not run in the serve_forever thread.
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        try:
            LOG.info(
                "listening on %s:%s; instance %s",
                config.host,
                config.port,
                agent.instance,
            )
            server.serve_forever(poll_interval=0.2)
        finally:
            server.server_close()
    finally:
        agent.close()


if __name__ == "__main__":
    main()
