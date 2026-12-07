from __future__ import annotations

import os
import sys

import pytest


@pytest.mark.parametrize(("yaml_file", "expected_returncode"), [
    ("pass.yml", 0),
    ("fail.yml", 1),
])
def test_yaml_lint(yaml_file: str, expected_returncode: int):
    from subprocess import run
    thisdir = os.path.dirname(os.path.realpath(__file__))
    result = run([sys.executable, "-m", "relate", "lint-yaml",
                  "--config-file",
                  os.path.join(thisdir, ".yamllint.yml"),
                  os.path.join(thisdir, yaml_file)],
                 capture_output=True, text=True, check=False)

    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == expected_returncode, result.stdout + result.stderr
