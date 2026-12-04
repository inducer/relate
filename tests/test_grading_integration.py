"""Exercise the real grading protocol without requiring a Podman installation."""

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

import importlib.util
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from django.test import override_settings

from course.page.code_run_backend import RunRequest
from relate import grading_client


if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType


pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="the Podman grading agent requires Linux")


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IMAGE = "registry.example/relate/python@sha256:" + "a" * 64
PAGE_IMAGE = "registry.example/relate/other@sha256:" + "b" * 64


def load_module(name: str, path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def agent_helpers() -> Iterator[Any]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is needed to generate TLS fixtures")
    # FakeAgent patches 'agent.os', so preserve that module name for its lifetime.
    with pytest.MonkeyPatch.context() as monkeypatch:
        directory = ROOT / "grading-run-agent"
        monkeypatch.syspath_prepend(str(directory))
        load_module("agent", directory / "agent.py", monkeypatch)
        yield load_module(
            "_grading_integration_helpers", directory / "test_agent.py", monkeypatch
        )


@pytest.fixture(scope="module")
def tls_path(agent_helpers: Any, tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("grading-integration-tls")
    agent_helpers.generate_tls_certificates(path)
    return path


@dataclass
class GradingAgent:
    runner: Any
    url: str
    executions: list[bytes]


@pytest.fixture(params=["https", "http"], ids=["mtls", "localhost-http"])
def grading_agent(
    agent_helpers: Any, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
    tmp_path: Path, tls_path: Path,
) -> Iterator[GradingAgent]:
    plaintext = request.param == "http"
    agent = agent_helpers.agent
    config = agent.Config(
        state_dir=str(tmp_path),
        insecure_localhost=plaintext,
        host="localhost",
        client_ca="" if plaintext else str(tls_path / "ca.pem"),
        server_cert="" if plaintext else str(tls_path / "server.pem"),
        server_key="" if plaintext else str(tls_path / "server.key"),
        warm_enabled=False,
        http_timeout=0.3 if plaintext else 0.5,
        max_connections=2 if plaintext else 4,
    )
    runner = agent_helpers.FakeAgent(config)
    request.addfinalizer(runner.close)
    # Only the test listener may bypass the positive-port constraint.
    runner.config = config.model_copy(update={"port": 0})
    server = agent.Server(runner, agent.tls_context(config))
    request.addfinalizer(server.server_close)
    runner.config = agent_helpers.replace_config(
        config, port=server.server_address[1],
    )
    thread = threading.Thread(target=server.serve_forever)
    thread.start()

    def close_server() -> None:
        server.shutdown()
        thread.join()

    request.addfinalizer(close_server)
    try:
        fake_podman = runner.podman
        executions: list[bytes] = []

        def podman(
            args: list[str],
            *,
            deadline: float | None = None,
            data: bytes = b"",
            limit: int | None = None,
            stopping: bool = False,
            cancel: threading.Event | None = None,
        ) -> bytes:
            if args[0] != "run":
                return cast("bytes", fake_podman(
                    args, deadline=deadline, data=data, limit=limit,
                    stopping=stopping, cancel=cancel,
                ))
            assert deadline is not None and limit is not None
            assert args[-2] == "/opt/runcode/runcode"
            with runner.fake_lock:
                runner.calls.append(args)
                runner.containers.add(args[args.index("--name") + 1])
            executions.append(data)
            return cast("bytes", agent_helpers.agent.command(
                [sys.executable, str(ROOT / "docker-image-run-py" / "runcode")],
                deadline=deadline, limit=limit, data=data,
                stop=runner.stop if stopping else cancel,
            ))

        monkeypatch.setattr(runner, "podman", podman)
        # Isolate discovery from other tests and from ephemeral-port reuse.
        monkeypatch.setattr(grading_client, "_status_cache", {})
        port = server.server_address[1]
        url = f"{request.param}://localhost:{port}"
        with override_settings(
            RELATE_GRADING_AGENTS=[url],
            RELATE_GRADING_INSECURE_LOCALHOST=plaintext,
            RELATE_GRADING_CA_CERT=None if plaintext else str(tls_path / "ca.pem"),
            RELATE_GRADING_CLIENT_CERT=(
                None if plaintext else str(tls_path / "client.pem")),
            RELATE_GRADING_CLIENT_KEY=(
                None if plaintext else str(tls_path / "client.key")),
            RELATE_GRADING_IMAGE=DEFAULT_IMAGE,
            RELATE_GRADING_ALLOWED_IMAGES=[DEFAULT_IMAGE, PAGE_IMAGE],
            RELATE_GRADING_ADMISSION_TIMEOUT=3,
            RELATE_GRADING_HTTP_TIMEOUT=2,
            RELATE_GRADING_STATUS_TIMEOUT=1,
            RELATE_GRADING_POLL_INTERVAL=0.01,
            RELATE_GRADING_PREPARATION_TIMEOUT=3,
            RELATE_GRADING_CLEANUP_TIMEOUT=3,
        ):
            yield GradingAgent(runner, url, executions)
    finally:
        # Release even a shared pull still running after preparation expired.
        runner.pull_gate.set()


@pytest.mark.parametrize("image", [None, PAGE_IMAGE], ids=["default", "page"])
def test_grade_and_image(grading_agent: GradingAgent, image: str | None) -> None:
    request = RunRequest(
        user_code="answer = 6 * 7\nprint('student output')",
        test_code="feedback.set_points(0.75 if answer == 42 else 0)",
        names_from_user=["answer"],
    )
    response = grading_client.request_run(request, 5, image=image)

    assert response.result == "success", response
    assert response.points == pytest.approx(0.75)
    assert response.stdout == "student output\n"
    assert response.exec_host == grading_agent.url
    assert [RunRequest.model_validate_json(data) for data in
            grading_agent.executions] == [request]
    expected_image = image or DEFAULT_IMAGE
    calls = cast("list[list[str]]", grading_agent.runner.calls)
    assert [args[-1] for args in calls if args[0] == "pull"] == [expected_image]
    runs = [args for args in calls if args[0] == "run"]
    assert len(runs) == 1
    assert runs[0][-1] == grading_agent.runner.local_images[expected_image]
    assert any(args[0] == "rm" for args in calls)
    assert not grading_agent.runner.containers


def test_student_error(grading_agent: GradingAgent) -> None:
    response = grading_client.request_run(
        RunRequest(user_code="raise ValueError('integration student error')"), 5,
    )
    assert response.result == "user_error"
    assert response.traceback is not None
    assert "integration student error" in response.traceback
    assert response.exec_host == grading_agent.url
    assert len(grading_agent.executions) == 1
    assert not grading_agent.runner.containers


def test_execution_timeout_is_student_timeout(grading_agent: GradingAgent) -> None:
    response = grading_client.request_run(
        RunRequest(user_code="while True: pass"), 1,
    )
    assert response.result == "timeout"
    assert response.message == "execution deadline exceeded"
    assert response.exec_host == grading_agent.url
    assert len(grading_agent.executions) == 1
    assert not grading_agent.runner.containers


def test_preparation_timeout_is_infrastructure_failure(
    grading_agent: GradingAgent,
) -> None:
    grading_agent.runner.pull_gate.clear()
    with override_settings(RELATE_GRADING_PREPARATION_TIMEOUT=0.2):
        response = grading_client.request_run(RunRequest(user_code="pass"), 5)

    assert response.result == "uncaught_error"
    assert response.message == "image preparation deadline exceeded"
    assert response.exec_host == grading_agent.url
    assert not grading_agent.executions
    calls = cast("list[list[str]]", grading_agent.runner.calls)
    assert any(args[0] == "pull" for args in calls)
    assert not any(args[0] == "run" for args in calls)


@pytest.mark.parametrize("warm_image_count", [1, 2])
def test_warm_container_runs_once_and_is_replenished(
    grading_agent: GradingAgent, agent_helpers: Any,
    monkeypatch: pytest.MonkeyPatch, warm_image_count: int,
) -> None:
    runner = grading_agent.runner

    def spawn(args: list[str]) -> subprocess.Popen[bytes]:
        assert args[-2] == "/opt/runcode/runcode"
        with runner.fake_lock:
            runner.calls.append(args)
            runner.containers.add(args[args.index("--name") + 1])
        return subprocess.Popen(
            [sys.executable, str(ROOT / "docker-image-run-py" / "runcode")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )

    monkeypatch.setattr(runner, "spawn_warm", spawn)
    with runner.lock:
        runner.config = agent_helpers.replace_config(
            runner.config, warm_enabled=True, warm_image_count=warm_image_count,
            warm_startup_timeout=5,
        )
        runner.request_warm(DEFAULT_IMAGE)
    warm = agent_helpers.wait_for(lambda: runner.warm.get(DEFAULT_IMAGE), timeout=10)
    assert warm.proc.poll() is None
    page_warm = None
    if warm_image_count == 2:
        runner.prepare({"image": PAGE_IMAGE})
        page_warm = agent_helpers.wait_for(
            lambda: runner.warm.get(PAGE_IMAGE), timeout=10,
        )
        assert runner.warm_targets == [DEFAULT_IMAGE, PAGE_IMAGE]
    assert not grading_agent.executions

    response = grading_client.request_run(RunRequest(
        user_code="print('prestarted submission'); answer = 42",
        names_from_user=["answer"],
        test_code="feedback.set_points(1 if answer == 42 else 0)",
    ), 5)
    assert response.result == "success", response
    assert response.points == pytest.approx(1)
    assert response.stdout == "prestarted submission\n"
    # A warm execution uses its existing pipes, not the cold-run adapter.
    assert not grading_agent.executions
    assert warm.proc.poll() == 0
    assert warm.name not in runner.containers
    replacement = agent_helpers.wait_for(
        lambda: runner.warm.get(DEFAULT_IMAGE), timeout=10,
    )
    assert replacement.name != warm.name
    assert replacement.proc.poll() is None
    if page_warm is not None:
        assert runner.warm_targets == [PAGE_IMAGE, DEFAULT_IMAGE]
        assert runner.warm[PAGE_IMAGE] is page_warm
        response = grading_client.request_run(
            RunRequest(user_code="print('second image')"), 5, image=PAGE_IMAGE,
        )
        assert response.result == "success", response
        assert response.stdout == "second image\n"
        assert not grading_agent.executions
        page_replacement = agent_helpers.wait_for(
            lambda: runner.warm.get(PAGE_IMAGE), timeout=10,
        )
        assert page_replacement.name != page_warm.name
        assert page_warm.proc.poll() == 0
        assert page_warm.name not in runner.containers
        assert runner.warm[DEFAULT_IMAGE] is replacement
        assert runner.warm_targets == [DEFAULT_IMAGE, PAGE_IMAGE]
        assert runner.pins == {DEFAULT_IMAGE: 1, PAGE_IMAGE: 1}
