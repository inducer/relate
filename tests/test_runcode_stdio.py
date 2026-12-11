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

import json
import selectors
import subprocess
import sys
from pathlib import Path

import pytest

from course.page.code_run_backend import RunRequest, RunResponse


RUNNER = Path(__file__).resolve().parent.parent / "docker-image-run-py" / "runcode"


def run(request: RunRequest) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, str(RUNNER)],
        input=request.model_dump_json(), capture_output=True, text=True,
        timeout=15, check=False,
    )
    marker, result.stdout = result.stdout.split("\n", 1)
    assert marker == "RELATE-RUNCODE-READY"
    return result


def test_stdio_success_and_output() -> None:
    result = run(RunRequest(
        user_code="print('hello'); import sys; print('warning', file=sys.stderr)",
        test_code="feedback.set_points(0.75)",
    ))
    assert result.returncode == 0
    response = RunResponse.model_validate_json(result.stdout)
    assert response.result == "success"
    assert response.points == pytest.approx(0.75)
    assert response.stdout == "hello\n"
    assert response.stderr == "warning\n"


@pytest.mark.parametrize("length", [0, 8192, 16384, 16385, 1000000])
def test_bounded_output(length: int) -> None:
    result = run(RunRequest(user_code=f"print('x'*{length}, end='')"))
    response = RunResponse.model_validate_json(result.stdout)
    assert response.result == "success"
    assert response.stdout is not None
    if length <= 16384:
        assert response.stdout == "x" * length
    else:
        assert response.stdout == (
            "x" * 8192 + "\n[... TOO MUCH OUTPUT, SKIPPING ...]\n" + "x" * 8192)


def test_native_stdout_does_not_corrupt_protocol() -> None:
    result = run(RunRequest(
        user_code="import os; os.write(1, b'native output'); print('python output')"))
    response = RunResponse.model_validate_json(result.stdout)
    assert response.result == "success"
    assert response.stdout == "python output\n"


def test_direct_stdout_exit_does_not_forge_result() -> None:
    result = run(RunRequest(user_code=(
        "import os; os.write(1, b'{\"result\":\"success\",\"points\":1}'); "
        "os._exit(0)")))
    assert result.stdout == ""


def test_stdio_error() -> None:
    result = run(RunRequest(user_code="raise ValueError('bad code')"))
    response = RunResponse.model_validate_json(result.stdout)
    assert response.result == "user_error"
    assert response.traceback is not None
    assert "bad code" in response.traceback


def test_malformed_request_is_structured_error() -> None:
    result = subprocess.run(
        [sys.executable, str(RUNNER)], input="{bad json",
        capture_output=True, text=True, timeout=15, check=True,
    )
    marker, response = result.stdout.split("\n", 1)
    assert marker == "RELATE-RUNCODE-READY"
    assert json.loads(response)["result"] == "uncaught_error"


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows selectors do not support subprocess pipes")
def test_runner_is_ready_before_receiving_input() -> None:
    with subprocess.Popen(
        [sys.executable, str(RUNNER)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=10), "runner never became ready"
            assert process.stdout.readline() == b"RELATE-RUNCODE-READY\n"
            assert process.poll() is None
            request = RunRequest(
                user_code="answer = 42; print('warm submission')",
                names_from_user=["answer"],
                test_code="feedback.set_points(1 if answer == 42 else 0)",
            )
            stdout, stderr = process.communicate(
                input=request.model_dump_json().encode(), timeout=15)
            assert process.returncode == 0, stderr
            response = RunResponse.model_validate_json(stdout)
            assert response.result == "success"
            assert response.points == pytest.approx(1)
            assert response.stdout == "warm submission\n"
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
