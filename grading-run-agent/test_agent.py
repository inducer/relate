"""Run with python -m unittest discover -s grading-run-agent -v (no Django)."""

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

# unittest deliberately initializes fixtures in setUp rather than __init__.
# No typing.override: also checked against the parent's Python 3.11 target.
# pyright: reportUninitializedInstanceVariable=false, reportImplicitOverride=false
import contextlib
import hashlib
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, final
from unittest.mock import Mock, patch


if sys.platform != "linux":
    raise unittest.SkipTest("the Podman grading agent requires Linux")

import agent  # pyright: ignore[reportImplicitRelativeImport]
import tomllib


if TYPE_CHECKING:
    from collections.abc import Callable


REF = "registry.example/relate/python@sha256:" + "a" * 64
OTHER = "registry.example/relate/other@sha256:" + "b" * 64
THIRD = "another.example/course/grader:latest"


def replace_config(config: agent.Config, **updates: Any) -> agent.Config:
    return agent.Config.model_validate(config.model_dump() | updates)


def wait_for(predicate: Callable[[], Any], timeout: float = 5) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition not reached before deadline")


@final
class FakeAgent(agent.Agent):
    """Podman adapter; production scheduling/SQLite/locking are not mocked."""

    def __init__(self, config: agent.Config):
        self.local_images: dict[str, str] = {}
        self.containers: set[str] = set()
        self.calls: list[list[str]] = []
        self.fake_lock = threading.Lock()
        self.run_gate = threading.Event()
        self.pull_gate = threading.Event()
        self.run_gate.set()
        self.pull_gate.set()
        self.run_result: dict[str, Any] | bytes = {"result": "success", "points": 1}
        self.warm_script = (
            "import sys,json; "
            "sys.stdout.write('RELATE-RUNCODE-READY\\n'); sys.stdout.flush(); "
            "request=json.load(sys.stdin); "
            "print(json.dumps({'result':'success','stdout':request.get('user_code','')}))"
        )
        self.warm_processes: list[subprocess.Popen[bytes]] = []
        self.fail_cleanup = False
        self.level: tuple[bool, bool, bool] = (False, False, False)
        # CI may run as root, unlike production. Only bypass the euid guard.
        with (
            patch("agent.os.geteuid", return_value=1000),
            patch("agent.os.getuid", return_value=os.stat(config.state_dir).st_uid),
        ):
            super().__init__(config)

    def spawn_warm(self, args: list[str]) -> subprocess.Popen[bytes]:
        with self.fake_lock:
            self.calls.append(args)
            self.containers.add(args[args.index("--name") + 1])
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", self.warm_script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self.warm_processes.append(proc)
        return proc

    def verify_mounts_config(self) -> None:
        pass

    def pressure_level(self) -> tuple[bool, bool, bool]:
        return self.level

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
        with self.fake_lock:
            self.calls.append(args)
        if args[0] == "info":
            return agent.encode({
                "host": {
                    "security": {"rootless": True},
                    "cgroupVersion": "v2",
                    "cgroupControllers": ["cpu", "memory", "pids"],
                },
                "store": {
                    "graphRoot": self.config.state_dir,
                    "runRoot": self.config.state_dir,
                },
            })
        if args[0] == "ps":
            return b""
        if args[0] == "images":
            return self.local_images.get(args[-1], "").encode()
        if args[0] == "pull":
            self.wait_gate(self.pull_gate, deadline, cancel)
            self.local_images[args[-1]] = hashlib.sha256(args[-1].encode()).hexdigest()
            return b""
        if args[:2] == ["image", "inspect"]:
            if args[-1] not in self.local_images:
                raise agent.CommandExitError(125)
            return agent.encode([{"Id": self.local_images[args[-1]]}])
        if args[:2] == ["image", "exists"]:
            if args[-1] not in self.local_images:
                raise agent.CommandExitError(1)
            return b""
        if args[:2] == ["image", "rm"]:
            self.local_images.pop(args[-1], None)
            return b""
        if args[0] == "run":
            name = args[args.index("--name") + 1]
            self.containers.add(name)
            self.wait_gate(self.run_gate, deadline, self.stop)
            if isinstance(self.run_result, bytes):
                return self.run_result
            return agent.encode(self.run_result)
        if args[0] == "rm":
            if self.fail_cleanup:
                raise agent.CommandError("injected cleanup failure")
            self.containers.discard(args[-1])
            return b""
        raise AssertionError(args)

    @staticmethod
    def wait_gate(
        gate: threading.Event, deadline: float | None, cancel: threading.Event | None
    ) -> None:
        while not gate.wait(0.01):
            if (deadline is not None and time.monotonic() >= deadline) or (
                cancel is not None and cancel.is_set()
            ):
                raise agent.DeadlineError("injected deadline")


@final
class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = agent.Config(state_dir="/state", insecure_localhost=True)

    def test_unknown_fields_and_strict_types(self):
        for updates in (
            {"unexpected": 1},
            {"capacity": True}, {"capacity": "2"}, {"capacity": 2.0},
            {"cpus": True}, {"cpus": "1"},
            {"warm_enabled": 1}, {"warm_enabled": "false"},
            {"state_dir": 1}, {"state_dir": None},
            {"client_ca": None}, {"memory": 512},
        ):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                replace_config(self.config, **updates)

    def test_numeric_limits_are_finite_and_positive(self):
        for name in (
            "port", "capacity", "max_connections", "max_pulls",
            "max_request_bytes", "max_output_bytes", "command_output_bytes",
            "max_timeout", "pull_timeout", "command_timeout", "http_timeout",
            "maintenance_interval", "retention_seconds", "max_results",
            "max_images", "cpus", "pids_limit", "low_free_bytes",
            "high_free_bytes", "critical_free_bytes", "low_free_inodes",
            "high_free_inodes", "critical_free_inodes", "warm_image_count",
            "warm_startup_timeout", "warm_idle_timeout",
        ):
            for value in (0, -1, float("inf"), float("-inf"), float("nan")):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaises(ValueError),
                ):
                    replace_config(self.config, **{name: value})
        with self.assertRaises(ValueError):
            replace_config(self.config, port=65536)

    def test_frozen_and_replacement_revalidates(self):
        with self.assertRaises(ValueError):
            self.config.capacity = 8
        updated = replace_config(self.config, capacity=8)
        self.assertEqual(updated.capacity, 8)
        self.assertEqual(self.config.capacity, 4)
        with self.assertRaises(ValueError):
            replace_config(self.config, capacity=self.config.max_results + 1)

    def test_load_validates_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            invalid_configs: list[object] = [
                [], self.config.model_dump() | {"unexpected": 1},
                self.config.model_dump() | {"capacity": "2"},
                {"state_dir": "/state"},
            ]
            for value in invalid_configs:
                path.write_bytes(agent.encode(value))
                with self.subTest(value=value), self.assertRaises(ValueError):
                    agent.Config.load(str(path))
            path.write_bytes(agent.encode(self.config.model_dump()))
            self.assertEqual(agent.Config.load(str(path)), self.config)


@final
class AgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = agent.Config(
            state_dir=self.temp.name,
            client_ca="/unused/ca",
            server_cert="/unused/cert",
            server_key="/unused/key",
            capacity=2,
            max_pulls=1,
            max_images=2,
            max_results=4,
            maintenance_interval=3600,
            warm_enabled=False,
        )
        self.runner = FakeAgent(self.config)

        def close_current_runner():
            self.runner.close()

        self.addCleanup(close_current_runner)

    def body(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "attempt_id": str(uuid.uuid4()),
            "image": REF,
            "timeout": 3,
            "request": {"user_code": "print(42)"},
            **kwargs,
        }

    def terminal(self, body: dict[str, Any]) -> dict[str, Any]:
        return wait_for(
            lambda: (
                result
                if (result := self.runner.lookup(body["attempt_id"]))["state"]
                in agent.TERMINAL
                else None
            )
        )

    def assert_api(
        self, status: int, operation: Callable[..., Any], *args: Any
    ) -> None:
        with self.assertRaises(agent.APIError) as caught:
            operation(*args)
        self.assertEqual(caught.exception.status, status)

    def test_success_and_restrictive_flags(self):
        body = self.body()
        self.assertEqual(self.runner.admit(body)["state"], "preparing")
        self.assertEqual(
            self.terminal(body),
            {"state": "completed", "result": {"result": "success", "points": 1}},
        )
        self.assertFalse(self.runner.containers)
        args = next(c for c in self.runner.calls if c[0] == "run")
        for flag in (
            "--network=none",
            "--cap-drop=all",
            "--log-driver=none",
            "--security-opt=no-new-privileges",
            "--pull=never",
            "--read-only",
            "--image-volume=ignore",
            "--unsetenv-all",
            "--http-proxy=false",
        ):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--user") + 1], "runcode")
        self.assertEqual(args[-1], "--stdio")
        self.assertIn("/opt/runcode/runcode", args)
        self.assertNotIn("--privileged", args)
        self.assertNotIn("--volume", args)
        self.assertEqual(self.runner.status()["images"], [REF])

    def test_dedup_and_conflict_even_when_full_or_draining(self):
        self.runner.run_gate.clear()
        body = self.body()
        self.runner.admit(body)
        self.runner.admit(self.body())
        wait_for(lambda: sum(c[0] == "run" for c in self.runner.calls) == 2)
        self.assert_api(429, self.runner.admit, self.body())
        with self.runner.lock:
            self.runner.draining = True
        self.assertEqual(self.runner.admit(body)["attempt_id"], body["attempt_id"])
        self.assert_api(
            409, self.runner.admit, dict(body, request={"user_code": "different"})
        )
        self.assert_api(503, self.runner.admit, self.body())
        self.runner.run_gate.set()
        self.terminal(body)
        self.assertEqual(self.runner.admit(body)["state"], "completed")

    def test_admission_is_atomic(self):
        self.runner.run_gate.clear()
        barrier = threading.Barrier(20)
        results: list[int] = []

        def submit():
            barrier.wait()
            try:
                self.runner.admit(self.body())
                results.append(202)
            except agent.APIError as exc:
                results.append(exc.status)

        threads = [threading.Thread(target=submit) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count(202), 2)
        self.assertEqual(results.count(429), 18)
        self.assertEqual(self.runner.status()["running"], 2)
        self.runner.run_gate.set()

    def test_pull_dedup_and_bound(self):
        self.runner.pull_gate.clear()
        self.runner.prepare({"image": REF})
        wait_for(lambda: any(c[0] == "pull" for c in self.runner.calls))
        for _ in range(10):
            self.runner.prepare({"image": REF})
        self.assert_api(429, self.runner.prepare, {"image": OTHER})
        body = self.body()
        self.runner.admit(body)
        self.assertEqual(self.runner.status()["images"], [])
        self.runner.pull_gate.set()
        self.terminal(body)
        self.assertEqual(sum(c[0] == "pull" for c in self.runner.calls), 1)

    def test_timeout_cleans_up_without_polling_client(self):
        self.runner.run_gate.clear()
        body = self.body(timeout=0.15)
        self.runner.admit(body)
        result = self.terminal(body)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["result"]["result"], "timeout")
        self.assertFalse(self.runner.containers)
        self.assertEqual(self.runner.status()["running"], 0)

    def test_native_nonzero_exit_at_execution_deadline_is_timeout(self):
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            if args[0] == "run":
                self.runner.containers.add(args[args.index("--name") + 1])
                time.sleep(max(0, kwargs["deadline"] - time.monotonic()) + 0.01)
                raise agent.CommandExitError(137)
            return original(args, **kwargs)

        self.runner.podman = podman
        body = self.body(timeout=0.05)
        self.runner.admit(body)
        result = self.terminal(body)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["result"]["result"], "timeout")
        self.assertFalse(self.runner.containers)
        self.assertTrue(any(c[0] == "rm" for c in self.runner.calls))

    def test_early_nonzero_exit_is_not_assumed_to_be_native_timeout(self):
        original = self.runner.podman
        for code in (1, 137):
            with self.subTest(code=code):

                def podman(
                    args: list[str], *, code: int = code, **kwargs: Any
                ) -> bytes:
                    if args[0] == "run":
                        raise agent.CommandExitError(code)
                    return original(args, **kwargs)

                self.runner.podman = podman
                body = self.body(timeout=3)
                self.runner.admit(body)
                self.assertEqual(
                    self.terminal(body)["result"]["result"], "unknown_error"
                )

    def test_native_exit_during_shutdown_remains_infrastructure_failure(self):
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            if args[0] == "run":
                with self.runner.lock:
                    self.runner.draining = True
                self.runner.stop.set()
                raise agent.CommandExitError(137)
            return original(args, **kwargs)

        self.runner.podman = podman
        body = self.body()
        self.runner.admit(body)
        result = self.terminal(body)
        self.assertEqual(result["result"]["result"], "unknown_error")
        self.assertIn("shutting down", result["result"]["message"])

    def test_serialized_result_retention_limit(self):
        self.runner.config = replace_config(self.config, max_output_bytes=1000)
        self.runner.run_result = json.dumps(
            {"result": "success", "stdout": "é" * 400}, ensure_ascii=False
        ).encode()
        body = self.body()
        self.runner.admit(body)
        result = self.terminal(body)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["result"]["result"], "unknown_error")
        self.assertLessEqual(len(agent.encode(result["result"])), 1000)

    def test_preparation_expiry_is_infrastructure_failure(self):
        self.runner.pull_gate.clear()
        body = self.body(timeout=3, preparation_timeout=0.1)
        self.runner.admit(body)
        result = self.terminal(body)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["result"]["result"], "uncaught_error")
        self.assertIn("preparation", result["result"]["message"])
        self.assertFalse(any(c[0] == "run" for c in self.runner.calls))
        self.runner.pull_gate.set()

    def test_preparation_and_execution_budgets_are_independent(self):
        self.runner.pull_gate.clear()
        self.runner.run_gate.clear()
        remaining: list[float] = []
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            if args[0] == "run":
                remaining.append(kwargs["deadline"] - time.monotonic())
                self.assertEqual(args[args.index("--timeout") + 1], "1")
            return original(args, **kwargs)

        self.runner.podman = podman
        body = self.body(timeout=0.2, preparation_timeout=1)
        start = time.monotonic()
        self.runner.admit(body)
        wait_for(lambda: any(c[0] == "pull" for c in self.runner.calls))
        # Preparation takes longer than the entire execution budget. It must
        # neither consume that budget nor add its unused allowance to it.
        time.sleep(0.25)
        self.runner.pull_gate.set()
        result = self.terminal(body)
        self.assertEqual(result["result"]["result"], "timeout")
        self.assertEqual(len(remaining), 1)
        self.assertGreater(remaining[0], 0.1)
        self.assertLessEqual(remaining[0], 0.2)
        self.assertGreaterEqual(time.monotonic() - start, 0.4)
        self.assertFalse(self.runner.containers)

    def test_unused_preparation_allowance_never_extends_cached_execution(self):
        self.runner.prepare({"image": REF})
        wait_for(lambda: REF in self.runner.status()["images"])
        self.runner.run_gate.clear()
        remaining: list[float] = []
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            if args[0] == "run":
                remaining.append(kwargs["deadline"] - time.monotonic())
            return original(args, **kwargs)

        self.runner.podman = podman
        body = self.body(timeout=0.1, preparation_timeout=100)
        self.runner.admit(body)
        self.assertEqual(self.terminal(body)["result"]["result"], "timeout")
        self.assertEqual(len(remaining), 1)
        self.assertGreater(remaining[0], 0)
        self.assertLessEqual(remaining[0], 0.1)

    def test_preparation_expiry_does_not_cancel_shared_pull(self):
        self.runner.pull_gate.clear()
        short = self.body(preparation_timeout=0.05)
        longer = self.body(preparation_timeout=1)
        self.runner.admit(short)
        self.runner.admit(longer)
        self.assertEqual(self.terminal(short)["result"]["result"], "uncaught_error")
        self.runner.pull_gate.set()
        self.assertEqual(self.terminal(longer)["state"], "completed")
        self.assertEqual(sum(c[0] == "pull" for c in self.runner.calls), 1)
        self.assertEqual(sum(c[0] == "run" for c in self.runner.calls), 1)

    def test_omitted_preparation_allowance_defaults_to_pull_timeout(self):
        self.runner.config = replace_config(self.config, pull_timeout=0.1)
        self.runner.pull_gate.clear()
        body = self.body(timeout=3)
        self.runner.admit(body)
        self.assertEqual(self.terminal(body)["result"]["result"], "uncaught_error")
        self.assertFalse(any(c[0] == "run" for c in self.runner.calls))
        self.runner.pull_gate.set()

    def test_zero_preparation_allowance_is_cache_only(self):
        cold = self.body(preparation_timeout=0)
        self.runner.admit(cold)
        self.assertEqual(self.terminal(cold)["result"]["result"], "uncaught_error")
        self.assertFalse(any(c[0] in ("run", "pull") for c in self.runner.calls))
        self.runner.prepare({"image": REF})
        wait_for(lambda: REF in self.runner.status()["images"])
        warm = self.body(preparation_timeout=0)
        self.runner.admit(warm)
        self.assertEqual(self.terminal(warm)["state"], "completed")
        with self.runner.lock:
            self.runner.deleting[REF] = threading.Event()
        try:
            evicting = self.body(preparation_timeout=0)
            self.runner.admit(evicting)
            self.assertEqual(
                self.terminal(evicting)["result"]["result"], "uncaught_error"
            )
        finally:
            with self.runner.lock:
                del self.runner.deleting[REF]

    def test_preparation_deadline_starts_at_admission_not_worker_start(self):
        self.runner.prepare({"image": REF})
        wait_for(lambda: REF in self.runner.status()["images"])
        barrier = threading.Barrier(self.config.capacity + 1)
        release = threading.Event()
        self.addCleanup(release.set)

        def occupy_worker():
            barrier.wait(timeout=3)
            release.wait(3)

        for _ in range(self.config.capacity):
            self.runner.workers.submit(occupy_worker)
        barrier.wait(timeout=3)
        body = self.body(preparation_timeout=0.05)
        self.runner.admit(body)
        time.sleep(0.1)
        release.set()
        self.assertEqual(self.terminal(body)["result"]["result"], "uncaught_error")
        self.assertFalse(any(c[0] == "run" for c in self.runner.calls))

    def test_preparation_allowance_is_hashed_and_normalized(self):
        body = self.body(preparation_timeout=1)
        self.runner.admit(body)
        self.terminal(body)
        self.assertEqual(
            self.runner.admit(dict(body, preparation_timeout=1.0))["state"], "completed"
        )
        self.assert_api(409, self.runner.admit, dict(body, preparation_timeout=2))
        omitted = dict(body)
        del omitted["preparation_timeout"]
        self.assert_api(409, self.runner.admit, omitted)

    def test_four_field_requests_keep_legacy_dedup_hash(self):
        body = self.body()
        self.runner.admit(body)
        self.terminal(body)
        expected = hashlib.sha256(
            agent.encode(dict(body, timeout=float(body["timeout"])))
        )
        row = self.runner.db.execute(
            "SELECT hash FROM runs WHERE id=?", (body["attempt_id"],)
        ).fetchone()
        self.assertEqual(row[0], expected.hexdigest())
        self.assert_api(
            409,
            self.runner.admit,
            dict(body, preparation_timeout=self.config.pull_timeout),
        )

    def test_bad_runner_response_and_cleanup_failure(self):
        self.runner.run_result = b'{"result":"success"} trailing'
        body = self.body()
        self.runner.admit(body)
        self.assertEqual(self.terminal(body)["result"]["result"], "unknown_error")
        self.runner.fail_cleanup = True
        body = self.body()
        self.runner.admit(body)
        self.assertEqual(self.terminal(body)["state"], "failed")
        self.assertTrue(self.runner.status()["draining"])
        self.assert_api(503, self.runner.admit, self.body())

    def test_pressure_hysteresis_and_critical_pull_cancel(self):
        self.runner.level = (True, True, False)
        self.assert_api(503, self.runner.admit, self.body())
        self.runner.level = (False, True, False)
        self.assertTrue(self.runner.status()["draining"])
        self.runner.level = (False, False, False)
        self.assertFalse(self.runner.status()["draining"])
        self.runner.pull_gate.clear()
        self.runner.prepare({"image": REF})
        wait_for(lambda: any(c[0] == "pull" for c in self.runner.calls))
        self.runner.level = (True, True, True)
        self.runner.maintain()
        wait_for(lambda: not self.runner.pulls)
        self.assertEqual(self.runner.status()["images"], [])

    def test_storage_checks_graphroot_and_state(self):
        self.runner.storage = Path(self.temp.name) / "actual-graphroot"
        seen: list[Path] = []

        def stat(path: Path) -> os.statvfs_result:
            seen.append(path)
            return os.statvfs_result((
                4096,
                4096,
                10**8,
                10**8,
                10**8,
                10**8,
                10**8,
                1,
                0,
                255,
            ))

        with patch("agent.os.statvfs", side_effect=stat):
            self.assertEqual(
                agent.Agent.pressure_level(self.runner), (True, True, True)
            )
        self.assertIn(Path(self.config.state_dir), seen)
        self.assertIn(self.runner.storage, seen)

    def test_lru_pins_and_no_broad_prune(self):
        for ref in (REF, OTHER):
            self.runner.prepare({"image": ref})
            wait_for(lambda ref=ref: ref in self.runner.status()["images"])
            wait_for(lambda: not self.runner.pulls)
        with self.runner.lock:
            self.runner.pins[REF] = 1
        self.assertTrue(self.runner.evict_one())
        self.assertEqual(self.runner.status()["images"], [REF])
        self.assertFalse(self.runner.evict_one())
        with self.runner.lock:
            self.runner.unpin(REF)
        self.assertTrue(self.runner.evict_one())
        removals = [c for c in self.runner.calls if c[:2] == ["image", "rm"]]
        self.assertEqual([c[-1] for c in removals], [OTHER, REF])
        self.assertTrue(all(c[2] == "--no-prune" for c in removals))
        self.assertFalse(any("prune" in c for c in self.runner.calls))

    def test_alias_of_reserved_image_is_not_evicted(self):
        self.runner.prepare({"image": REF})
        wait_for(lambda: REF in self.runner.status()["images"])
        wait_for(lambda: not self.runner.pulls)
        with self.runner.lock:
            row = self.runner.db.execute(
                "SELECT * FROM images WHERE ref=?", (REF,)
            ).fetchone()
            self.runner.db.execute(
                "INSERT INTO images VALUES (?,?,1,0)", (OTHER, row["image_id"])
            )
            self.runner.pins[REF] = 1
        self.assertFalse(self.runner.evict_one())
        with self.runner.lock:
            self.runner.unpin(REF)

    def cache_aliases(self) -> str:
        image_id = "a" * 64
        with self.runner.lock:
            for used, ref in enumerate((REF, OTHER)):
                self.runner.local_images[ref] = image_id
                self.runner.db.execute(
                    "INSERT INTO images VALUES (?,?,1,?)", (ref, image_id, used)
                )
        return image_id

    def test_eviction_rechecks_all_aliases_after_underlying_image_removal(self):
        self.cache_aliases()
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            result = original(args, **kwargs)
            if args[:2] == ["image", "rm"]:
                # Digest removal can invalidate more than the requested ref.
                self.runner.local_images.pop(OTHER, None)
            return result

        self.runner.podman = podman
        self.assertTrue(self.runner.evict_one())
        self.assertEqual(self.runner.status()["images"], [])
        self.assertEqual(
            self.runner.db.execute("SELECT COUNT(*) FROM images").fetchone()[0], 0
        )
        index = next(
            i for i, args in enumerate(self.runner.calls) if args[:2] == ["image", "rm"]
        )
        after = self.runner.calls[index + 1 :]
        for ref in (REF, OTHER):
            self.assertIn(["image", "inspect", ref], after)
            self.assertIn(["image", "exists", ref], after)
        self.assertEqual(
            [c for c in self.runner.calls if c[:2] == ["image", "rm"]],
            [["image", "rm", "--no-prune", REF]],
        )
        body = self.body(image=OTHER, preparation_timeout=0)
        self.runner.admit(body)
        self.assertEqual(self.terminal(body)["result"]["result"], "uncaught_error")
        self.assertFalse(any(c[0] == "run" for c in self.runner.calls))

    def test_eviction_preserves_individually_verified_live_alias(self):
        image_id = self.cache_aliases()
        with self.runner.lock:
            self.runner.db.execute("UPDATE images SET managed=0 WHERE ref=?", (OTHER,))
        self.assertTrue(self.runner.evict_one())
        self.assertEqual(self.runner.status()["images"], [OTHER])
        row = self.runner.db.execute(
            "SELECT * FROM images WHERE ref=?", (OTHER,)
        ).fetchone()
        self.assertEqual(row["image_id"], image_id)
        self.assertEqual(row["managed"], 0)
        self.assertIn(["image", "inspect", OTHER], self.runner.calls)
        body = self.body(image=OTHER, preparation_timeout=0)
        self.runner.admit(body)
        self.assertEqual(self.terminal(body)["state"], "completed")
        args = next(c for c in self.runner.calls if c[0] == "run")
        self.assertEqual(args[-2], image_id)

    def test_eviction_updates_changed_live_alias_without_adopting_ownership(self):
        self.cache_aliases()
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            result = original(args, **kwargs)
            if args[:2] == ["image", "rm"]:
                self.runner.local_images[OTHER] = "b" * 64
            return result

        self.runner.podman = podman
        self.assertTrue(self.runner.evict_one())
        row = self.runner.db.execute(
            "SELECT * FROM images WHERE ref=?", (OTHER,)
        ).fetchone()
        self.assertEqual(row["image_id"], "b" * 64)
        self.assertEqual(row["managed"], 0)
        self.assertEqual(self.runner.status()["images"], [OTHER])
        self.assertTrue(self.runner.evict_one())  # forget, do not remove replacement
        self.assertEqual(self.runner.local_images[OTHER], "b" * 64)
        self.assertEqual(sum(c[:2] == ["image", "rm"] for c in self.runner.calls), 1)

    def test_alias_remains_reserved_until_post_removal_inspection_finishes(self):
        self.cache_aliases()
        inspecting = threading.Event()
        release = threading.Event()
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            if args == ["image", "inspect", OTHER]:
                inspecting.set()
                release.wait(3)
            result = original(args, **kwargs)
            if args[:2] == ["image", "rm"]:
                self.runner.local_images[OTHER] = "b" * 64
            return result

        self.runner.podman = podman
        thread = threading.Thread(target=self.runner.evict_one)

        def stop_eviction():
            release.set()
            thread.join(3)

        self.addCleanup(stop_eviction)
        thread.start()
        self.assertTrue(inspecting.wait(3))
        self.assertEqual(self.runner.status()["images"], [])
        body = self.body(image=OTHER, preparation_timeout=1)
        self.runner.admit(body)
        time.sleep(0.05)
        self.assertEqual(self.runner.lookup(body["attempt_id"])["state"], "preparing")
        self.assertFalse(any(c[0] == "run" for c in self.runner.calls))
        release.set()
        thread.join(3)
        self.assertEqual(self.terminal(body)["state"], "completed")
        args = next(c for c in self.runner.calls if c[0] == "run")
        self.assertEqual(args[-2], "b" * 64)

    def test_eviction_quarantines_alias_when_inspection_is_indeterminate(self):
        for exists_status in (0, 125):
            with self.subTest(exists_status=exists_status):
                with self.runner.lock:
                    self.runner.db.execute("DELETE FROM images")
                    self.runner.unhealthy = False
                self.cache_aliases()
                original = FakeAgent.podman.__get__(self.runner, FakeAgent)

                def podman(
                    args: list[str],
                    *,
                    exists_status: int = exists_status,
                    original: Callable[..., bytes] = original,
                    **kwargs: Any,
                ) -> bytes:
                    if args == ["image", "inspect", OTHER]:
                        raise agent.CommandExitError(125)
                    if args == ["image", "exists", OTHER] and exists_status:
                        raise agent.CommandExitError(exists_status)
                    return original(args, **kwargs)

                self.runner.podman = podman
                self.assertFalse(self.runner.evict_one())
                row = self.runner.db.execute(
                    "SELECT * FROM images WHERE ref=?", (OTHER,)
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["image_id"], "")
                self.assertEqual(row["managed"], 1)
                self.assertEqual(self.runner.local_images[OTHER], "a" * 64)
                self.assertEqual(self.runner.status()["images"], [])
                self.assertTrue(self.runner.status()["draining"])
                self.assertFalse(self.runner.evict_one())
                self.assert_api(503, self.runner.admit, self.body(image=OTHER))

    def test_eviction_reconciles_even_after_partially_failed_removal(self):
        self.cache_aliases()
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            result = original(args, **kwargs)
            if args[:2] == ["image", "rm"]:
                raise agent.CommandExitError(125)
            return result

        self.runner.podman = podman
        self.assertTrue(self.runner.evict_one())
        self.assertEqual(self.runner.status()["images"], [OTHER])
        self.assertFalse(self.runner.status()["draining"])
        self.assertIn(["image", "inspect", OTHER], self.runner.calls)

    def test_eviction_failure_restores_live_aliases(self):
        image_id = self.cache_aliases()
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            if args[:2] == ["image", "rm"]:
                raise agent.CommandExitError(125)
            return original(args, **kwargs)

        self.runner.podman = podman
        self.assertFalse(self.runner.evict_one())
        self.assertEqual(self.runner.status()["images"], sorted([REF, OTHER]))
        self.assertTrue(
            all(
                r[0] == image_id
                for r in self.runner.db.execute("SELECT image_id FROM images")
            )
        )
        self.assertFalse(self.runner.status()["draining"])

    def test_eviction_discovers_pinned_alias_of_interrupted_pull_intent(self):
        self.cache_aliases()
        with self.runner.lock:
            self.runner.db.execute("UPDATE images SET image_id='' WHERE ref=?", (REF,))
            self.runner.pins[OTHER] = 1
        self.assertFalse(self.runner.evict_one())
        self.assertFalse(any(c[:2] == ["image", "rm"] for c in self.runner.calls))
        self.assertEqual(set(self.runner.local_images), {REF, OTHER})
        with self.runner.lock:
            self.runner.unpin(OTHER)
        self.assertTrue(self.runner.evict_one())
        self.assertEqual(self.runner.status()["images"], [OTHER])

    def test_preexisting_image_not_removed(self):
        self.runner.local_images[REF] = "a" * 64
        self.runner.prepare({"image": REF})
        wait_for(lambda: REF in self.runner.status()["images"])
        # Cache visibility precedes release of the preparation worker's pin.
        wait_for(lambda: not self.runner.pulls)
        self.assertTrue(self.runner.evict_one())
        self.assertIn(REF, self.runner.local_images)
        self.assertFalse(any(c[:2] == ["image", "rm"] for c in self.runner.calls))

    def test_result_retention_count_and_expiry(self):
        bodies = [self.body() for _ in range(6)]
        for body in bodies:
            self.runner.admit(body)
            self.terminal(body)
        self.assert_api(404, self.runner.lookup, bodies[0]["attempt_id"])
        self.assertEqual(
            self.runner.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 4
        )
        with self.runner.lock:
            self.runner.db.execute("UPDATE runs SET updated=0")
        self.runner.maintain()
        self.assert_api(404, self.runner.lookup, bodies[-1]["attempt_id"])

    def test_restart_orphans_and_persisted_results(self):
        body = self.body()
        self.runner.admit(body)
        self.terminal(body)
        orphan = str(uuid.uuid4())
        with self.runner.lock:
            self.runner.db.execute(
                "INSERT INTO runs VALUES (?,'hash','running',NULL,0)", (orphan,)
            )
        instance = self.runner.instance
        self.runner.close()
        self.runner = FakeAgent(self.config)
        self.assertEqual(self.runner.instance, instance)
        self.assertEqual(self.runner.lookup(body["attempt_id"])["state"], "completed")
        self.assertEqual(self.runner.lookup(orphan)["state"], "failed")
        self.assertIn(
            ["ps", "-aq", "--filter", f"label={agent.LABEL}={instance}"],
            self.runner.calls,
        )
        # Missing cached images are reconciled on restart.
        self.assertEqual(self.runner.status()["images"], [])

    def test_duplicate_admission_is_single_execution_under_concurrency(self):
        body = self.body()
        self.runner.run_gate.clear()
        barrier = threading.Barrier(12)
        responses: list[dict[str, Any]] = []

        def submit():
            barrier.wait()
            responses.append(self.runner.admit(body))

        threads = [threading.Thread(target=submit) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(responses), 12)
        self.assertEqual(self.runner.status()["running"], 1)
        self.runner.run_gate.set()
        self.terminal(body)
        self.assertEqual(sum(c[0] == "run" for c in self.runner.calls), 1)

    def test_cache_has_hard_slot_bound_and_lru_replacement(self):
        third = "registry.example/relate/third@sha256:" + "c" * 64
        for ref in (REF, OTHER, third):
            self.runner.prepare({"image": ref})
            wait_for(lambda ref=ref: ref in self.runner.status()["images"])
            wait_for(lambda: not self.runner.pulls)
            self.assertLessEqual(
                self.runner.db.execute("SELECT COUNT(*) FROM images").fetchone()[0], 2
            )
        self.assertEqual(self.runner.status()["images"], sorted([OTHER, third]))
        self.assertNotIn(REF, self.runner.local_images)

    def test_admission_reservation_waits_for_eviction(self):
        self.runner.prepare({"image": REF})
        wait_for(lambda: REF in self.runner.status()["images"])
        wait_for(lambda: not self.runner.pulls)
        removing = threading.Event()
        release = threading.Event()
        original = self.runner.podman

        def podman(args: list[str], **kwargs: Any) -> bytes:
            if args[:2] == ["image", "rm"]:
                removing.set()
                release.wait(3)
            return original(args, **kwargs)

        self.runner.podman = podman
        thread = threading.Thread(target=self.runner.evict_one)
        thread.start()
        self.assertTrue(removing.wait(3))
        body = self.body()
        self.runner.admit(body)
        time.sleep(0.05)
        self.assertEqual(self.runner.lookup(body["attempt_id"])["state"], "preparing")
        release.set()
        thread.join()
        self.assertEqual(self.terminal(body)["state"], "completed")
        self.assertEqual(sum(c[0] == "pull" for c in self.runner.calls), 2)

    def test_scoped_orphan_removal(self):
        cid = "d" * 64
        calls: list[list[str]] = []

        def podman(args: list[str]) -> bytes:
            calls.append(args)
            return cid.encode() if args[0] == "ps" else b""

        with patch.object(self.runner, "podman", side_effect=podman):
            self.runner.cleanup_orphans()
        self.assertEqual(
            calls,
            [
                [
                    "ps",
                    "-aq",
                    "--filter",
                    f"label={agent.LABEL}={self.runner.instance}",
                ],
                ["rm", "--force", "--time=0", cid],
            ],
        )

    def test_mount_configuration_fails_closed(self):
        config_home = Path(self.temp.name) / "config"
        mounts = config_home / "containers" / "mounts.conf"
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config_home)}):
            with self.assertRaisesRegex(RuntimeError, "empty rootless mounts"):
                agent.Agent.verify_mounts_config(self.runner)
            mounts.parent.mkdir(parents=True)
            mounts.write_text("/host/secret:/run/secret\n")
            with self.assertRaisesRegex(RuntimeError, "automatic mounts are forbidden"):
                agent.Agent.verify_mounts_config(self.runner)
            mounts.write_text("# Deliberately no automatic mounts.\n\n")
            agent.Agent.verify_mounts_config(self.runner)
        override = Path(self.runner.podman_env["CONTAINERS_CONF_OVERRIDE"])
        config = tomllib.loads(override.read_text())
        for section, keys in (
            ("containers", ("volumes", "devices", "env")),
            ("engine", ("hooks_dir",)),
        ):
            for key in keys:
                self.assertEqual(config[section][key], [{"append": False}])
        with patch("agent.command", return_value=b"{}") as invoke:
            agent.Agent.podman(self.runner, ["info", "--format=json"])
        self.assertEqual(
            invoke.call_args.args[0][:2], [self.config.podman, "--remote=false"]
        )
        self.assertEqual(
            invoke.call_args.kwargs["env"]["CONTAINERS_CONF_OVERRIDE"], str(override)
        )

    def test_image_validation_is_syntax_only(self):
        for ref in (
            REF, OTHER, THIRD,
            "registry.example/relate-evil/python:tag",
            "evil.example/relate/python:tag",
            "localhost:5000/arbitrary/grader:v2",
        ):
            with self.subTest(ref=ref):
                self.assertEqual(agent.IMAGE_ADAPTER.validate_python(ref), ref)
                body = self.body(image=ref)
                self.runner.admit(body)
                self.assertEqual(self.terminal(body)["state"], "completed")

    def test_run_submission_requires_exact_fields_and_types(self):
        for name in ("attempt_id", "image", "timeout", "request"):
            body = self.body()
            del body[name]
            with self.subTest(missing=name):
                self.assert_api(400, self.runner.admit, body)
        invalid_updates: list[dict[str, Any]] = [
            {"unexpected": 1},
            {"attempt_id": None}, {"attempt_id": 1},
            {"image": None}, {"image": 1}, {"image": True},
            {"timeout": None}, {"timeout": False},
            {"request": None}, {"request": "{}"}, {"request": []},
            {"request": True},
        ]
        for updates in invalid_updates:
            with self.subTest(updates=updates):
                self.assert_api(400, self.runner.admit, self.body(**updates))
        self.assertEqual(self.runner.status()["running"], 0)
        self.assertFalse(any(c[0] in ("pull", "run") for c in self.runner.calls))

    def test_image_and_timeout_validation(self):
        for ref in (
            "ubuntu:latest",
            "registry.example/relate/python",
            "registry.example/relate/python@sha256:abc",
            "--help",
            REF + "\n",
        ):
            self.assert_api(400, self.runner.admit, self.body(image=ref))
        for timeout in (True, 0, -1, float("inf"), float("nan"), "1", 301):
            self.assert_api(400, self.runner.admit, self.body(timeout=timeout))
        for preparation_timeout in (
            True,
            False,
            -1,
            float("inf"),
            float("nan"),
            "1",
            None,
            self.config.pull_timeout + 1,
        ):
            self.assert_api(
                400,
                self.runner.admit,
                self.body(preparation_timeout=preparation_timeout),
            )
        self.assert_api(400, self.runner.admit, self.body(unexpected=1))
        self.assert_api(400, self.runner.admit, self.body(request=[]))
        self.assert_api(400, self.runner.admit, self.body(attempt_id="nope"))
        with self.assertRaises(ValueError):
            replace_config(self.config, max_results=1)
        with self.assertRaises(ValueError):
            replace_config(self.config, cpus=float("inf"))


@final
class WarmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = agent.Config(
            state_dir=self.temp.name,
            insecure_localhost=True, maintenance_interval=3600,
            warm_startup_timeout=0.5, warm_idle_timeout=5,
            command_output_bytes=1024, capacity=2,
        )
        self.runner = FakeAgent(self.config)

        def close_current_runner():
            self.runner.close()

        self.addCleanup(close_current_runner)

    def ready(self, image: str = REF) -> agent.Warm:
        def get() -> agent.Warm | None:
            with self.runner.lock:
                return self.runner.warm.get(image)
        return wait_for(get)

    def prepare(self, image: str = REF) -> agent.Warm:
        self.runner.prepare({"image": image})
        return self.ready(image)

    def run_job(self, image: str = REF, timeout: float = 2) -> dict[str, Any]:
        body: dict[str, Any] = {
            "attempt_id": str(uuid.uuid4()), "image": image, "timeout": timeout,
            "request": {"user_code": "one job only"},
        }
        self.runner.admit(body)
        return wait_for(lambda: (
            result if (result := self.runner.lookup(body["attempt_id"]))["state"]
            in agent.TERMINAL else None
        ))

    def test_no_known_image_waits_and_reserve_does_not_consume_slots(self):
        time.sleep(0.15)
        self.assertFalse(self.runner.warm_processes)
        warm = self.prepare()
        self.assertIsNone(warm.proc.poll())
        self.assertIsNotNone(warm.proc.stdin)
        assert warm.proc.stdin is not None
        self.assertFalse(warm.proc.stdin.closed)
        self.assertEqual(self.runner.status()["running"], 0)
        self.assertEqual(self.runner.status()["capacity"], 2)
        self.assertEqual(
            set(self.runner.status()), {"capacity", "running", "images", "draining"}
        )
        self.assertEqual(self.runner.pins, {REF: 1})

    def test_claim_once_and_immediate_refill(self):
        first = self.prepare()
        self.assertEqual(self.run_job()["result"]["stdout"], "one job only")
        second = self.ready()
        self.assertNotEqual(first.proc.pid, second.proc.pid)
        self.assertIsNotNone(first.proc.poll())
        self.assertNotIn(first.name, self.runner.containers)
        self.assertEqual(self.run_job()["result"]["stdout"], "one job only")
        third = self.ready()
        self.assertNotEqual(second.proc.pid, third.proc.pid)
        self.assertEqual(self.runner.pins, {REF: 1})
        self.assertTrue(all(
            c[-1] == "--stdio-ready" for c in self.runner.calls if c[0] == "run"
        ))

    def test_checkout_wakes_refill_while_job_still_running(self):
        release = Path(self.temp.name) / "release"
        self.runner.warm_script = (
            "import sys,json,time,pathlib; "
            "print('RELATE-RUNCODE-READY',flush=True); json.load(sys.stdin)\n"
            f"while not pathlib.Path({str(release)!r}).exists(): time.sleep(.01)\n"
            "print('{\"result\":\"success\"}')"
        )
        first = self.prepare()
        body: dict[str, Any] = {
            "attempt_id": str(uuid.uuid4()), "image": REF, "timeout": 3, "request": {}
        }
        self.runner.admit(body)
        replacement = wait_for(lambda: (
            w if (w := self.runner.warm.get(REF)) is not None
            and w is not first else None
        ))
        self.assertNotEqual(first.proc.pid, replacement.proc.pid)
        self.assertIsNone(first.proc.poll())
        self.assertEqual(self.runner.active_count(), 1)
        release.touch()
        wait_for(lambda: self.runner.lookup(body["attempt_id"])["state"] == "completed")

    def test_all_admission_slots_remain_usable_with_reserves(self):
        self.runner.close()
        self.runner = FakeAgent(replace_config(self.config, warm_image_count=2))
        release = Path(self.temp.name) / "release"
        self.runner.warm_script = (
            "import sys,json,time,pathlib; "
            "print('RELATE-RUNCODE-READY',flush=True); json.load(sys.stdin)\n"
            f"while not pathlib.Path({str(release)!r}).exists(): time.sleep(.01)\n"
            "print('{\"result\":\"success\"}')"
        )
        self.prepare()
        self.prepare(OTHER)
        bodies: list[dict[str, Any]] = [
            {"attempt_id": str(uuid.uuid4()), "image": image,
             "timeout": 3, "request": {}}
            for image in (REF, OTHER)
        ]
        for body in bodies:
            self.runner.admit(body)
        wait_for(lambda: self.runner.active_count() == self.config.capacity)
        self.ready()
        self.ready(OTHER)
        self.assertEqual(self.runner.status()["running"], self.config.capacity)
        with self.assertRaises(agent.APIError) as caught:
            self.runner.admit(dict(bodies[0], attempt_id=str(uuid.uuid4())))
        self.assertEqual(caught.exception.status, 429)
        release.touch()
        for body in bodies:
            wait_for(lambda body=body: self.runner.lookup(body["attempt_id"])["state"]
                     == "completed")

    def test_claim_rejects_expired_and_dead_processes_before_worker_checks(self):
        warm = self.prepare()
        with self.runner.lock:
            warm.expires = time.monotonic() - 1
            self.assertIsNone(self.runner.claim_warm(REF, warm.image_id))
        replacement = wait_for(lambda: (
            w if (w := self.runner.warm.get(REF)) is not None
            and w is not warm else None
        ))
        with self.runner.lock:
            replacement.proc.kill()
            replacement.proc.wait()
            self.assertIsNone(self.runner.claim_warm(REF, replacement.image_id))
        self.assertFalse(self.runner.unhealthy)

    def test_checkout_health_errors_fall_back_cold_and_latch_cleanup(self):
        for error in (OSError("broken pipe probe"), agent.CommandError("bad output")):
            with self.subTest(error=error):
                warm = self.prepare()
                original = self.runner.claim_warm

                def claim(
                    image: str, image_id: str, error: Exception = error,
                    original: Callable[[str, str], agent.Warm | None] = original,
                ) -> agent.Warm | None:
                    # execute holds the lock, excluding background probes. The
                    # error is transient, so cleanup must not rely on a repeat.
                    with patch.object(self.runner, "read_warm", side_effect=error):
                        result = original(image, image_id)
                    self.assertIsNone(result)
                    self.assertTrue(self.runner.warm_event.is_set())
                    self.assertIsNone(original(image, image_id))
                    return result

                with patch.object(self.runner, "claim_warm", side_effect=claim):
                    result = self.run_job()
                self.assertEqual(result["state"], "completed")
                self.assertEqual(result["result"], self.runner.run_result)
                wait_for(lambda warm=warm: warm.proc.poll() is not None)
                self.assertNotIn(warm.name, self.runner.containers)
                self.ready()
                with self.runner.lock:
                    self.assertEqual(self.runner.pins, {REF: 1})
                self.assertFalse(self.runner.unhealthy)

                self.assertTrue(any(
                    c[0] == "run" and c[-1] == "--stdio"
                    for c in self.runner.calls
                ))

    def test_expiry_at_warm_command_entry_reaps_and_refills(self):
        warm = self.prepare()
        original = agent.command

        def expired_command(*_args: Any, **kwargs: Any) -> bytes:
            self.assertIs(kwargs["proc"], warm.proc)
            return original([], time.monotonic() - 1, 4096, proc=warm.proc)

        with patch("agent.command", side_effect=expired_command):
            result = self.run_job()
        self.assertEqual(result["result"]["result"], "timeout")
        self.assertIsNotNone(warm.proc.returncode)
        self.assertNotIn(warm.name, self.runner.containers)
        self.assertIsNot(self.ready(), warm)
        with self.runner.lock:
            self.assertEqual(self.runner.pins, {REF: 1})
        self.assertFalse(self.runner.unhealthy)

    def test_admitted_image_replaces_least_recent_reserve(self):
        first = self.prepare()
        self.assertEqual(self.run_job(OTHER)["state"], "completed")
        second = self.ready(OTHER)
        self.assertEqual(self.runner.warm_targets, [OTHER])
        self.assertEqual(self.runner.warm, {OTHER: second})
        wait_for(lambda: first.proc.poll() is not None)
        self.assertNotIn(first.name, self.runner.containers)
        self.assertEqual(self.runner.pins, {OTHER: 1})

    def test_new_target_supersedes_single_reserve(self):
        first = self.prepare()
        second = self.prepare(OTHER)
        self.assertIsNotNone(first.proc.poll())
        self.assertNotIn(first.name, self.runner.containers)
        self.assertEqual(second.image, OTHER)
        self.assertEqual(self.runner.pins, {OTHER: 1})
        self.assertEqual(len(self.runner.containers), 1)

    def test_two_image_lru_hits_evict_oldest_and_clean_pins(self):
        self.runner.close()
        self.runner = FakeAgent(replace_config(self.config, warm_image_count=2))
        first = self.prepare()
        oldest = self.prepare(OTHER)
        self.assertEqual(self.runner.warm_targets, [REF, OTHER])

        # A cache hit refreshes recency without replacing an idle reserve.
        self.assertIs(self.prepare(), first)
        self.assertEqual(self.runner.warm_targets, [OTHER, REF])
        third = self.prepare(THIRD)
        self.assertEqual(self.runner.warm_targets, [REF, THIRD])
        self.assertEqual(self.runner.warm, {REF: first, THIRD: third})
        wait_for(lambda: oldest.proc.poll() is not None)
        self.assertNotIn(oldest.name, self.runner.containers)
        self.assertEqual(self.runner.pins, {REF: 1, THIRD: 1})
        self.assertEqual(self.runner.containers, {first.name, third.name})

        # Admission hits also refresh the LRU and refill only the checked-out ref.
        self.assertEqual(self.run_job()["result"]["stdout"], "one job only")
        replacement = self.ready()
        self.assertIsNot(replacement, first)
        self.assertEqual(self.runner.warm_targets, [THIRD, REF])
        self.assertIs(self.ready(THIRD), third)
        self.assertIsNotNone(first.proc.poll())
        self.assertNotIn(first.name, self.runner.containers)
        self.assertEqual(self.run_job(THIRD)["result"]["stdout"], "one job only")
        third_replacement = self.ready(THIRD)
        self.assertIsNot(third_replacement, third)
        self.assertIs(self.ready(), replacement)
        self.assertEqual(self.runner.warm_targets, [REF, THIRD])
        self.assertEqual(self.runner.pins, {REF: 1, THIRD: 1})
        self.assertEqual(self.runner.containers,
                         {replacement.name, third_replacement.name})
        self.assertTrue(all(
            c[-1] == "--stdio-ready" for c in self.runner.calls if c[0] == "run"
        ))

    def test_builds_are_serial_and_failure_backoff_is_per_image(self):
        self.runner.close()
        self.runner = FakeAgent(replace_config(
            self.config, warm_image_count=2, warm_startup_timeout=1,
        ))
        original = self.runner.spawn_warm
        failed: list[subprocess.Popen[bytes]] = []
        healthy: list[subprocess.Popen[bytes]] = []

        def spawn(args: list[str]) -> subprocess.Popen[bytes]:
            # The second build must not start before the first has been reaped.
            if args[-2] == hashlib.sha256(REF.encode()).hexdigest():
                self.runner.warm_script = "import time; time.sleep(30)"
                proc = original(args)
                failed.append(proc)
            else:
                self.assertTrue(failed)
                self.assertIsNotNone(failed[0].poll())
                self.runner.warm_script = (
                    "import sys; print('RELATE-RUNCODE-READY',flush=True); "
                    "sys.stdin.read(); print('{\"result\":\"success\"}')"
                )
                proc = original(args)
                healthy.append(proc)
            self.assertLessEqual(sum(p.poll() is None
                                     for p in self.runner.warm_processes), 2)
            return proc

        with patch.object(self.runner, "spawn_warm", side_effect=spawn):
            self.runner.prepare({"image": REF})
            wait_for(lambda: failed)
            self.runner.prepare({"image": OTHER})
            time.sleep(0.1)
            self.assertFalse(healthy)
            reserve = self.ready(OTHER)
            self.assertIs(reserve.proc, healthy[0])
            self.assertNotIn(REF, self.runner.warm)
            self.assertEqual(self.runner.warm_targets, [REF, OTHER])
            # Repeated hits on the failing target must not bypass its backoff.
            count = len(failed)
            for _ in range(3):
                self.runner.prepare({"image": REF})
            time.sleep(0.1)
            self.assertEqual(len(failed), count)
            self.assertIs(self.ready(OTHER), reserve)
            self.assertFalse(self.runner.unhealthy)

    def test_starting_target_can_be_superseded_without_waiting_for_deadline(self):
        self.runner.warm_script = "import time; time.sleep(30)"
        self.runner.prepare({"image": REF})
        wait_for(lambda: self.runner.warm_processes)
        first = self.runner.warm_processes[0]
        self.runner.warm_script = (
            "import sys; print('RELATE-RUNCODE-READY',flush=True); "
            "sys.stdin.read(); print('{\"result\":\"success\"}')"
        )
        self.prepare(OTHER)
        self.assertIsNotNone(first.poll())
        self.assertEqual(self.runner.pins, {OTHER: 1})

    def test_dead_and_expired_reserves_are_replaced(self):
        first = self.prepare()
        first.proc.kill()
        first.proc.wait()
        second = wait_for(lambda: (
            w if (w := self.runner.warm.get(REF)) is not None
            and w is not first else None
        ))
        with self.runner.lock:
            second.expires = time.monotonic() - 1
            self.runner.warm_event.set()
        third = wait_for(lambda: (
            w if (w := self.runner.warm.get(REF)) is not None
            and w is not second else None
        ))
        self.assertIsNotNone(second.proc.poll())
        self.assertEqual(third.image, REF)
        self.assertFalse(self.runner.unhealthy)

    def test_idle_does_not_consume_execution_budget_and_native_timeout_covers_it(self):
        first = self.prepare()
        time.sleep(0.3)
        self.assertEqual(self.run_job(timeout=0.2)["state"], "completed")
        args = next(c for c in self.runner.calls if c[0] == "run")
        lifetime = int(args[args.index("--timeout") + 1])
        self.assertGreaterEqual(
            lifetime, self.config.warm_idle_timeout + self.config.max_timeout
        )
        cold_args = self.runner.run_args("name", first.image_id, 1)
        # All isolation flags are shared; only identity, lifetime and mode vary.
        warm_args = self.runner.run_args("name", first.image_id, 1, warm=True)
        self.assertEqual(cold_args[:-1], warm_args[:-1])
        self.assertEqual(warm_args[-1], "--stdio-ready")
        self.assertIn(f"{agent.LABEL}={self.runner.instance}", args)

    def test_warm_execution_timeout_and_output_bound_cleanup(self):
        for tail, expected in (
            ("import time; time.sleep(30)", "timeout"),
            ("print('x'*10000)", "unknown_error"),
        ):
            with self.subTest(tail=tail):
                self.runner.warm_script = (
                    "import sys; print('RELATE-RUNCODE-READY',flush=True); "
                    "sys.stdin.read(); " + tail
                )
                # Stop background refills while selecting the new script.
                with self.runner.lock:
                    self.runner.draining = True
                    self.runner.warm_event.set()
                wait_for(lambda: not self.runner.warm and not self.runner.pins)
                with self.runner.lock:
                    self.runner.draining = False
                    self.runner.config = replace_config(
                        self.runner.config, max_output_bytes=2048
                    )
                    self.runner.warm_event.set()
                first = self.prepare()
                result = self.run_job(timeout=0.3)
                self.assertEqual(result["result"]["result"], expected)
                self.assertIsNotNone(first.proc.poll())
                self.assertNotIn(first.name, self.runner.containers)

    def test_readiness_failures_are_bounded_backed_off_and_cold_still_works(self):
        scripts = (
            "import time; time.sleep(30)",
            "print('wrong marker')",
            "import os,time; os.write(2,b'x'*10000); time.sleep(30)",
            "raise SystemExit(2)",
        )
        for script in scripts:
            with self.subTest(script=script):
                self.runner.close()
                self.runner = FakeAgent(self.config)
                self.runner.warm_script = script
                self.runner.prepare({"image": REF})
                wait_for(lambda: self.runner.warm_processes)
                first = self.runner.warm_processes[0]
                wait_for(lambda first=first: first.poll() is not None)
                self.assertEqual(self.runner.warm, {})
                self.assertFalse(self.runner.unhealthy)
                count = len(self.runner.warm_processes)
                time.sleep(0.1)
                self.assertEqual(len(self.runner.warm_processes), count)
                self.assertEqual(self.run_job()["state"], "completed")

    def test_fragmented_marker_and_idle_protocol_noise(self):
        self.runner.warm_script = (
            "import os,time,sys; os.write(1,b'RELATE-'); time.sleep(.05); "
            "os.write(1,b'RUNCODE-READY\\n'); sys.stdin.read(); "
            "print('{\"result\":\"success\"}')"
        )
        self.prepare()
        self.assertEqual(self.run_job()["state"], "completed")
        for stream in (1, 2):
            with self.subTest(stream=stream):
                with self.runner.lock:
                    self.runner.draining = True
                wait_for(lambda: not self.runner.warm and not self.runner.pins)
                self.runner.warm_script = (
                    "import os,time; print('RELATE-RUNCODE-READY',flush=True); "
                    f"time.sleep(.2); os.write({stream},b'x'*10000); time.sleep(30)"
                )
                with self.runner.lock:
                    self.runner.draining = False
                    self.runner.warm_event.set()
                first = self.ready()
                wait_for(lambda first=first: first.proc.poll() is not None)
                self.assertFalse(self.runner.unhealthy)

    def test_eviction_pin_pressure_and_shutdown_cleanup(self):
        first = self.prepare()
        self.assertFalse(self.runner.evict_one())
        self.assertEqual(self.runner.pins, {REF: 1})
        self.runner.level = (True, True, False)
        self.runner.status()
        wait_for(lambda: first.proc.poll() is not None and not self.runner.pins)
        self.assertNotIn(first.name, self.runner.containers)
        self.assertTrue(self.runner.evict_one())
        self.runner.level = (False, False, False)
        self.runner.status()
        second = self.ready()
        self.runner.close()
        self.assertIsNotNone(second.proc.poll())
        self.assertFalse(self.runner.containers)
        self.assertFalse(self.runner.pins)
        # Fixture cleanup still needs a live agent.
        self.runner = FakeAgent(replace_config(self.config, warm_enabled=False))

    def test_cleanup_failure_disables_admission(self):
        self.prepare()
        self.runner.fail_cleanup = True
        with self.runner.lock:
            self.runner.draining = True
            self.runner.warm_event.set()
        wait_for(lambda: self.runner.unhealthy)
        self.assertTrue(self.runner.status()["draining"])
        self.runner.fail_cleanup = False

    def test_persisted_cache_restores_most_recent_n_targets(self):
        self.runner.close()
        self.config = replace_config(self.config, warm_image_count=2)
        self.runner = FakeAgent(self.config)
        self.prepare()
        self.prepare(OTHER)
        self.prepare(THIRD)
        # Touch an older cached ref so restoration must use usage, not insertion.
        self.prepare()
        self.assertEqual(self.runner.warm_targets, [THIRD, REF])
        local_images = dict(self.runner.local_images)
        old_processes = list(self.runner.warm_processes)
        self.runner.close()
        self.assertTrue(all(p.poll() is not None for p in old_processes))
        self.assertFalse(self.runner.pins)
        self.assertFalse(self.runner.containers)
        # Fake Podman storage is per object; model persistent external storage.
        original = FakeAgent.podman

        def podman(runner: FakeAgent, args: list[str], **kwargs: Any) -> bytes:
            runner.local_images.update(local_images)
            return original(runner, args, **kwargs)
        with patch.object(FakeAgent, "podman", podman):
            self.runner = FakeAgent(self.config)
            first = self.ready(THIRD)
            second = self.ready()
            self.assertEqual(self.runner.warm_targets, [THIRD, REF])
            self.assertEqual(self.runner.warm, {THIRD: first, REF: second})
            self.assertEqual(self.runner.pins, {THIRD: 1, REF: 1})
            self.assertEqual(len(self.runner.containers), 2)
            self.assertFalse(any(c[0] == "pull" for c in self.runner.calls))

    def test_config_validation(self):
        self.assertTrue(self.config.warm_enabled)
        self.assertEqual(self.config.warm_image_count, 1)
        for change in (
            {"warm_image_count": 0}, {"warm_image_count": -1},
            {"warm_image_count": True}, {"warm_image_count": 1.5},
            {"warm_image_count": "2"}, {"warm_image_count": None},
            {"warm_enabled": 1}, {"warm_startup_timeout": 0},
            {"warm_idle_timeout": float("inf")},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace_config(self.config, **change)


@final
class CommandTests(unittest.TestCase):
    def run_python(
        self, code: str, *, data: bytes = b"", limit: int = 4096, timeout: float = 2
    ) -> bytes:
        return agent.command(
            [sys.executable, "-c", code], time.monotonic() + timeout, limit, data
        )

    def test_concurrent_io(self):
        code = (
            "import sys; sys.stdout.write('x'*1024); sys.stdout.flush(); "
            "data=sys.stdin.buffer.read(); sys.stdout.write(str(len(data)))"
        )
        result = self.run_python(code, data=b"a" * 1048576)
        self.assertTrue(result.endswith(b"1048576"))

    def test_stdout_and_stderr_limit(self):
        for stream in ("stdout", "stderr"):
            with self.assertRaisesRegex(agent.CommandError, "output limit"):
                self.run_python(f"import sys; sys.{stream}.write('x'*1000000)")

    def test_deadline_blocked_stdin(self):
        start = time.monotonic()
        with self.assertRaises(agent.DeadlineError):
            self.run_python(
                "import time; time.sleep(20)", data=b"x" * 1048576, timeout=0.15
            )
        self.assertLess(time.monotonic() - start, 2)

    def test_existing_process_is_reaped_on_expired_or_stopped_entry(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, start_new_session=True,
                )

                def cleanup(proc: subprocess.Popen[bytes] = proc) -> None:
                    with proc:
                        if proc.poll() is None:
                            proc.kill()

                self.addCleanup(cleanup)
                stop = threading.Event()
                if stopped:
                    stop.set()
                deadline = time.monotonic() + (5 if stopped else -1)
                start = time.monotonic()
                with (
                    patch("agent.os.set_blocking") as set_blocking,
                    self.assertRaises(agent.DeadlineError),
                ):
                    agent.command([], deadline, 4096, b"request", stop, proc=proc)
                set_blocking.assert_not_called()
                self.assertLess(time.monotonic() - start, 2)
                self.assertIsNotNone(proc.returncode)
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    assert stream is not None
                    self.assertTrue(stream.closed)

    def test_deadline_inherited_pipes(self):
        with self.assertRaises(agent.DeadlineError):
            self.run_python(
                "import os,time; pid=os.fork(); time.sleep(20) if pid == 0 else None",
                timeout=0.15,
            )

    def test_nonzero_wait_crossing_deadline_is_deadline_error(self):
        # Force the exact poll/wait race without a timing-sensitive child process.
        with (
            patch("agent.subprocess.Popen") as popen,
            patch("agent.selectors.DefaultSelector") as selector,
            patch("agent.os.set_blocking"),
            patch("agent.os.killpg"),
            patch("agent.time.monotonic", side_effect=[0, 0.5, 1, 2, 3]),
        ):
            proc = popen.return_value.__enter__.return_value
            proc.poll.return_value = 137
            proc.wait.return_value = 137
            selector.return_value.__enter__.return_value.get_map.return_value = {}
            with self.assertRaises(agent.DeadlineError):
                agent.command(["unused"], deadline=2.5, limit=4096)
        self.assertEqual(proc.wait.call_count, 2)  # exit observation and final reap

    def test_early_exit_keeps_its_numeric_status(self):
        with self.assertRaises(agent.CommandExitError) as caught:
            self.run_python("raise SystemExit(137)")
        self.assertEqual(caught.exception.returncode, 137)

    def test_response_preserves_fields_without_injecting_defaults(self):
        for response in (
            {"result": "success"},
            {"result": "timeout", "message": "deadline"},
            {
                "result": "success", "points": 0.5,
                "feedback": ["feedback"], "html": ["<p>feedback</p>"],
                "figures": [[1, "image/png", "encoded-data"]],
                "stdout": "out", "stderr": "err", "exec_host": "runner",
                "traceback": "trace", "message": "message",
            },
            {"result": "success", "points": None, "stdout": None},
        ):
            with self.subTest(response=response):
                self.assertEqual(agent.validate_response(response), response)

    def test_response_rejects_invalid_shapes_and_types(self):
        invalid_responses: list[object] = [None, [], "success", {}, {"result": True}]
        for response in invalid_responses:
            with self.subTest(response=response), self.assertRaises(agent.CommandError):
                agent.validate_response(response)
        invalid_fields: list[tuple[str, tuple[object, ...]]] = [
            ("points", (True, "1", float("inf"), float("nan"))),
            ("feedback", (None, "feedback", [1])),
            ("html", (None, "<p>html</p>", [False])),
            ("figures", (
                None, {}, [1], [[1, "png"]], [[1, "png", "data", "extra"]],
                [[True, "png", "data"]], [["1", "png", "data"]],
                [[1.0, "png", "data"]], [[1, 2, "data"]], [[1, "png", None]],
                [(1, "png", "data")],
            )),
        ]
        for name, values in invalid_fields:
            for value in values:
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaises(agent.CommandError),
                ):
                    agent.validate_response({"result": "success", name: value})
        for name in ("stdout", "stderr", "exec_host", "traceback", "message"):
            with self.subTest(name=name), self.assertRaises(agent.CommandError):
                agent.validate_response({"result": "success", name: 1})

    def test_canonical_uuid_wrapper(self):
        value = uuid.uuid4()
        self.assertEqual(agent.canonical_uuid(str(value).upper()), str(value))
        for invalid in (None, True, 1, value, "not-a-uuid"):
            with (
                self.subTest(value=invalid),
                self.assertRaises(agent.APIError) as caught,
            ):
                agent.canonical_uuid(invalid)
            self.assertEqual(caught.exception.status, 400)

    def test_failure_and_invalid_json(self):
        with self.assertRaises(agent.CommandError):
            self.run_python("raise SystemExit(1)")
        for data in (
            b'{"x":1,"x":2}',
            b'{"x":NaN}',
            b"{} {}",
            '{"x": 1}'.encode("utf-16"),
        ):
            with self.assertRaises(ValueError):
                agent.decode(data)
        for response in (
            {"result": "invalid"},
            {"result": "success", "points": True},
            {"result": "success", "surprise": 1},
            {"result": "success", "figures": [[True, "x", "y"]]},
        ):
            with self.assertRaises(agent.CommandError):
                agent.validate_response(response)


@final
class LocalhostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.config = agent.Config(
            state_dir=self.state.name,
            insecure_localhost=True,
            host="localhost",
            warm_enabled=False,
            http_timeout=0.3,
            max_connections=2,
        )

    def start_server(self, host: str = "localhost") -> agent.Server:
        config = replace_config(self.config, host=host)
        self.runner = FakeAgent(config)
        self.addCleanup(self.runner.close)
        # Only the test listener may bypass the positive-port constraint.
        self.runner.config = config.model_copy(update={"port": 0})
        server = agent.Server(self.runner, agent.tls_context(config))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def close() -> None:
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(close)
        self.server = server
        return server

    def request(self, method: str, path: str, body: object = None) -> tuple[int, Any]:
        conn = http.client.HTTPConnection(
            str(self.server.server_address[0]), self.server.server_address[1], timeout=2
        )
        try:
            conn.request(
                method, path,
                body=agent.encode(body) if body is not None else None,
                headers={"Content-Type": "application/json"},
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_config_omitted_and_empty_certificates(self) -> None:
        path = Path(self.state.name) / "config.json"
        path.write_bytes(agent.encode({
            "state_dir": self.state.name,
            "insecure_localhost": True,
        }))
        config = agent.Config.load(str(path))
        self.assertEqual((config.client_ca, config.server_cert, config.server_key),
                         ("", "", ""))
        self.assertIsNone(agent.tls_context(config))
        for host in ("localhost", "127.0.0.1", "::1"):
            with self.subTest(host=host):
                replace_config(config, host=host)

    def test_config_rejects_nonexact_hosts(self) -> None:
        for host in (
            "0.0.0.0", "::", "", "*", "192.0.2.1", "127.0.0.2",
            "localhost.", "LOCALHOST", "localhost.example", "localtest.me",
            "127.1", "2130706433", "::ffff:127.0.0.1", "[::1]",
        ):
            with self.subTest(host=host), self.assertRaises(ValueError):
                agent.tls_context(replace_config(self.config, host=host))
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace_config(self.config, insecure_localhost=value)

    def test_default_tls_requires_absolute_certificates(self) -> None:
        with self.assertRaises(ValueError):
            agent.Config(state_dir=self.state.name)
        config = agent.Config(
            state_dir=self.state.name,
            client_ca="/ca", server_cert="/cert", server_key="/key",
        )
        self.assertFalse(config.insecure_localhost)
        for name in ("client_ca", "server_cert", "server_key"):
            missing = config.model_dump()
            del missing[name]
            with self.subTest(missing=name), self.assertRaises(ValueError):
                agent.Config.model_validate(missing)
            for value in ("", "relative.pem"):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaises(ValueError),
                ):
                    replace_config(config, **{name: value})

    def test_server_cannot_bypass_tls_or_bind_guard(self) -> None:
        runner = Mock()
        # Deliberately bypass model validation to exercise Server's own guards.
        configs = [self.config.model_copy(update={"insecure_localhost": False})]
        configs.extend(self.config.model_copy(update={"host": host})
                       for host in ("0.0.0.0", "::", "localhost.example", "127.0.0.2"))
        for config in configs:
            runner.config = config
            with self.subTest(config=config), self.assertRaises(ValueError):
                agent.Server(runner, None)

    def test_localhost_is_pinned_without_dns(self) -> None:
        with patch("agent.socket.getaddrinfo", side_effect=AssertionError("DNS used")):
            server = self.start_server()
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.assertEqual(self.request("GET", "/v1/status")[0], 200)

    def test_http_status_and_run_roundtrip(self) -> None:
        self.start_server()
        status, result = self.request("GET", "/v1/status")
        self.assertEqual(status, 200)
        self.assertEqual(set(result), {"capacity", "running", "images", "draining"})
        body: dict[str, Any] = {
            "attempt_id": str(uuid.uuid4()), "image": REF, "timeout": 3,
            "request": {"user_code": "pass"},
        }
        self.assertEqual(self.request("POST", "/v1/runs", body)[0], 202)

        def completed() -> Any:
            status, result = self.request("GET", "/v1/runs/" + body["attempt_id"])
            self.assertEqual(status, 200)
            return result if result["state"] == "completed" else None

        self.assertEqual(
            wait_for(completed)["result"], {"result": "success", "points": 1}
        )

    @unittest.skipUnless(socket.has_ipv6, "IPv6 unavailable")
    def test_ipv6_loopback(self) -> None:
        probe = socket.socket(socket.AF_INET6)
        try:
            probe.bind(("::1", 0))
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        finally:
            probe.close()
        server = self.start_server("::1")
        self.assertEqual(server.address_family, socket.AF_INET6)
        self.assertEqual(self.request("GET", "/v1/status")[0], 200)

    def test_plaintext_peer_must_be_loopback(self) -> None:
        self.start_server()
        for peer in ("192.0.2.1", "::ffff:192.0.2.1", "not-an-ip"):
            request = Mock()
            request.getpeername.return_value = (peer, 1234)
            with (
                self.subTest(peer=peer),
                patch.object(self.server, "finish_request") as finish,
            ):
                self.server.process_request(request, ("127.0.0.1", 1234))
                request.close.assert_called_once()
                finish.assert_not_called()

    def test_plaintext_deadline_and_connection_bound(self) -> None:
        server = self.start_server()
        address = (str(server.server_address[0]), server.server_address[1])
        raw = socket.create_connection(address, timeout=2)
        self.addCleanup(raw.close)
        raw.sendall(b"POST /v1/runs HTTP/1.1\r\nHost: localhost\r\n"
                    b"Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n{")
        self.assertEqual(self.request("GET", "/v1/status")[0], 200)
        for _ in range(5):
            time.sleep(0.1)
            with contextlib.suppress(OSError):
                raw.sendall(b" ")
        self.assertEqual(raw.recv(1), b"")
        wait_for(lambda: not server.threads)
        self.assertTrue(server.slots.acquire(blocking=False))
        self.assertTrue(server.slots.acquire(blocking=False))
        try:
            extra = socket.create_connection(address, timeout=2)
            self.addCleanup(extra.close)
            self.assertEqual(extra.recv(1), b"")
        finally:
            server.slots.release()
            server.slots.release()


@unittest.skipUnless(
    shutil.which("openssl"), "openssl is needed to generate TLS fixtures"
)
@final
class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.temp.name)

        def openssl(*args: str) -> None:
            subprocess.run(
                ["openssl", *args],
                cwd=cls.path,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )

        openssl(
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-keyout",
            "ca.key",
            "-out",
            "ca.pem",
            "-subj",
            "/CN=Test CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        )
        for name, usage in (("server", "serverAuth"), ("client", "clientAuth")):
            openssl(
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                f"{name}.key",
                "-out",
                f"{name}.csr",
                "-subj",
                f"/CN={name}",
            )
            (cls.path / "ext").write_text(
                f"extendedKeyUsage={usage}\nsubjectAltName=DNS:localhost\n"
            )
            openssl(
                "x509",
                "-req",
                "-in",
                f"{name}.csr",
                "-CA",
                "ca.pem",
                "-CAkey",
                "ca.key",
                "-CAcreateserial",
                "-days",
                "1",
                "-extfile",
                "ext",
                "-out",
                f"{name}.pem",
            )

        openssl(
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-keyout",
            "outsider.key",
            "-out",
            "outsider.pem",
            "-subj",
            "/CN=outsider",
            "-addext",
            "extendedKeyUsage=clientAuth",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp.cleanup()

    def setUp(self) -> None:
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        config = agent.Config(
            state_dir=self.state.name,
            client_ca=str(self.path / "ca.pem"),
            server_cert=str(self.path / "server.pem"),
            server_key=str(self.path / "server.key"),
            warm_enabled=False,
            http_timeout=0.5,
            max_connections=4,
        )
        self.runner = FakeAgent(config)
        self.addCleanup(self.runner.close)
        # Bind ephemeral test port without weakening production config validation.
        self.runner.config = config.model_copy(update={"port": 0})
        self.server = agent.Server(self.runner, agent.tls_context(config))
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.port = self.server.server_address[1]

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def context(self, client: bool = True) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=str(self.path / "ca.pem"))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        # Exercise Python 3.13+'s default strict verification on older Python too.
        ctx.verify_flags |= ssl.VERIFY_X509_STRICT
        if client:
            ctx.load_cert_chain(self.path / "client.pem", self.path / "client.key")
        return ctx

    def request(self, method: str, path: str, body: object = None) -> tuple[int, Any]:
        conn = http.client.HTTPSConnection(
            "localhost", self.port, context=self.context(), timeout=3
        )
        self.addCleanup(conn.close)
        conn.request(
            method,
            path,
            body=agent.encode(body) if body is not None else None,
            headers={"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_mtls_status_and_roundtrip(self):
        status, result = self.request("GET", "/v1/status")
        self.assertEqual(status, 200)
        self.assertEqual(set(result), {"capacity", "running", "images", "draining"})
        body: dict[str, Any] = {
            "attempt_id": str(uuid.uuid4()),
            "image": REF,
            "timeout": 3,
            "preparation_timeout": 1,
            "request": {"user_code": "pass"},
        }
        self.assertEqual(self.request("POST", "/v1/runs", body)[0], 202)
        result = wait_for(
            lambda: self.request("GET", "/v1/runs/" + body["attempt_id"])[1]
        )
        self.assertIn(result["state"], {"preparing", "running", "completed"})
        self.assertEqual(
            self.request("POST", "/v1/images/prepare", {"image": REF})[0], 202
        )
        self.assertEqual(self.request("GET", "/v1/runs/" + str(uuid.uuid4()))[0], 404)
        self.assertEqual(self.request("POST", "/v1/runs", {})[0], 400)
        self.assertEqual(
            self.request("POST", "/v1/runs", dict(body, preparation_timeout=-1))[0], 400
        )

    def test_plain_http_rejected_in_default_tls_mode(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        self.addCleanup(conn.close)
        with self.assertRaises((OSError, http.client.HTTPException)):
            conn.request("GET", "/v1/status")
            conn.getresponse()

    def test_missing_client_certificate_rejected(self):
        conn = http.client.HTTPSConnection(
            "localhost", self.port, context=self.context(False), timeout=3
        )
        self.addCleanup(conn.close)
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            conn.request("GET", "/v1/status")
            conn.getresponse()

    def test_wrong_client_eku_rejected(self):
        ctx = self.context(False)
        # A trusted CA's serverAuth-only leaf must not authorize clients.
        ctx.load_cert_chain(self.path / "server.pem", self.path / "server.key")
        conn = http.client.HTTPSConnection(
            "localhost", self.port, context=ctx, timeout=3
        )
        self.addCleanup(conn.close)
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            conn.request("GET", "/v1/status")
            conn.getresponse()

    def test_untrusted_client_ca_rejected(self):
        ctx = self.context(False)
        ctx.load_cert_chain(self.path / "outsider.pem", self.path / "outsider.key")
        conn = http.client.HTTPSConnection(
            "localhost", self.port, context=ctx, timeout=3
        )
        self.addCleanup(conn.close)
        with self.assertRaises((ssl.SSLError, ConnectionError)):
            conn.request("GET", "/v1/status")
            conn.getresponse()

    def test_bounded_body_and_strict_framing(self):
        def request(headers: dict[str, str], body: bytes = b"{}") -> int:
            conn = http.client.HTTPSConnection(
                "localhost", self.port, context=self.context(), timeout=3
            )
            self.addCleanup(conn.close)
            conn.request("POST", "/v1/runs", body=body, headers=headers)
            response = conn.getresponse()
            response.read()
            return response.status

        self.assertEqual(request({"Content-Type": "text/plain"}), 415)
        self.assertEqual(
            request({
                "Content-Type": "application/json",
                "Content-Length": "999999999",
            }),
            413,
        )
        self.assertEqual(request({"Transfer-Encoding": "chunked"}), 400)
        self.assertEqual(
            request(
                {"Content-Type": "application/json"}, b'{"image":"one","image":"two"}'
            ),
            400,
        )

    def test_slow_handshake_does_not_block_other_connections(self):
        raw = socket.create_connection(("localhost", self.port), timeout=2)
        self.addCleanup(raw.close)
        self.assertEqual(self.request("GET", "/v1/status")[0], 200)
        time.sleep(0.7)
        self.assertEqual(raw.recv(1), b"")

    def test_absolute_request_deadline(self):
        raw = socket.create_connection(("localhost", self.port), timeout=2)
        tls = self.context().wrap_socket(raw, server_hostname="localhost")
        self.addCleanup(tls.close)
        tls.sendall(
            b"POST /v1/runs HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n{"
        )
        # A slow client cannot keep an HTTP worker alive with periodic bytes.
        for _ in range(8):
            time.sleep(0.1)
            with contextlib.suppress(OSError):
                tls.sendall(b" ")
        self.assertEqual(tls.recv(1), b"")


if __name__ == "__main__":
    unittest.main()
