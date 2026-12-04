"""Wire schema shared by the RELATE grading client and the standalone agent.

This package deliberately depends only on Pydantic and the standard library so
it stays importable from the standalone agent directory. It is not part of the
``relate`` application package. The grading request and response documents are
opaque to the agent; their schema lives in ``course.page.code_run_backend``.
"""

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

import re
import uuid
from typing import Annotated, Any, ClassVar, Generic, Literal, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
)


class StrictModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, validate_default=True,
        hide_input_in_errors=True,
    )


NonnegativeFloat = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


# Deliberately reject short names, transport syntax, credentials and shell options.
IMAGE = re.compile(
    r"(?P<repo>(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::[0-9]+)?/"
    r"[a-z0-9]+(?:(?:[._-]|__)[a-z0-9]+)*"
    r"(?:/[a-z0-9]+(?:(?:[._-]|__)[a-z0-9]+)*)*)"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}|@sha256:[0-9a-f]{64})\Z"
)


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


#: Stable codes for admission rejections that precede durable admission.
#: Clients may retry another agent only for these codes; any other 503 is
#: ambiguous because the attempt may already have been persisted.
APIErrorCode = Literal["agent_draining", "storage_pressure", "agent_unhealthy"]
API_ERROR_CODES = frozenset({"agent_draining", "storage_pressure", "agent_unhealthy"})


class APIErrorResponse(StrictModel):
    error: str
    code: APIErrorCode | None = None


class RunnerStatus(StrictModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    capacity: Annotated[int, Field(gt=0)]
    running: Annotated[int, Field(ge=0)]
    draining: bool
    images: list[str]


class _SubmissionFields(StrictModel):
    attempt_id: AttemptID
    image: ImageReference
    timeout: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    preparation_timeout: NonnegativeFloat


RequestT = TypeVar("RequestT")


class RunSubmission(_SubmissionFields):
    # The agent treats the grading request as opaque: its schema belongs to the
    # selected grading image, not to this transport service.
    request: dict[str, Any]


class ClientRunSubmission(_SubmissionFields, Generic[RequestT]):
    # The client has the concrete grading request type and validates it too.
    request: RequestT


class ImagePreparation(StrictModel):
    image: ImageReference
