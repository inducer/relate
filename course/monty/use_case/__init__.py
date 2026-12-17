from __future__ import annotations


__copyright__ = "Copyright (C) 2025 University of Illinois Board of Trustees"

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

from typing import TYPE_CHECKING

from course.monty.module import validate_rule
from course.validation import get_validation_context


if TYPE_CHECKING:
    from pydantic import ValidationInfo

    from course.monty.use_case.rules import (
        FlowPageAccessRulesUseCase,
        FlowSessionAccessRulesUseCase,
        FlowStartRulesUseCase,
    )


def validate_monty_code(
            use_case: FlowStartRulesUseCase | FlowSessionAccessRulesUseCase
                | FlowPageAccessRulesUseCase,
            code: str,
            info: ValidationInfo,
        ) -> str:
    context = get_validation_context(info).with_location(use_case.location)
    location = context._location  # pyright: ignore[reportPrivateUsage]
    return validate_rule(code, location or use_case.location,
                         use_case.args_type, use_case.result_type(),
                         repo=context.repo, commit_sha=context.commit_sha)
