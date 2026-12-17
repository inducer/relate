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
import os
import sys
from subprocess import run

import pytest
from django.utils.translation import override

from relate.translation import gettext, gettext_lazy
from tests.sample_repo import SAMPLE_ROOT


_RUN_STANDALONE = """\
from django.apps import apps
from django.conf import settings
from relate.bin.relate import main

try:
    main()
finally:
    assert not settings.configured
    assert not apps.apps_ready
"""

_CODE_QUESTION = str(
    SAMPLE_ROOT / "questions" / "python-complex-validation-test-code.yml")


@pytest.mark.parametrize(("args", "expected_text", "expected_code"), [
    (["validate", str(SAMPLE_ROOT)], "per-page 'access_rules' are deprecated", 0),
    (["validate-page", "--warn-error", str(SAMPLE_ROOT), _CODE_QUESTION],
     "per-page 'access_rules' are deprecated", 1),
    (["test-code", "--repo-root", str(SAMPLE_ROOT), _CODE_QUESTION], "SUCCESS", 0),
])
def test_cli_without_django_settings(
        args: list[str], expected_text: str, expected_code: int) -> None:
    result = run([sys.executable, "-c", _RUN_STANDALONE, *args],
                 env={**os.environ, "DJANGO_SETTINGS_MODULE": "missing_cli_settings"},
                 capture_output=True, text=True, check=False, timeout=30)

    assert result.stderr == ""
    assert result.returncode == expected_code, result.stdout
    assert expected_text in result.stdout


def test_translation_in_django() -> None:
    message = gettext_lazy("January")
    with override("en"):
        assert str(message) == "January"
    with override("de"):
        assert gettext("January") == str(message) == "Januar"
