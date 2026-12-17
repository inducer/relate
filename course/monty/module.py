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

import ast
import logging
from dataclasses import MISSING, fields
from datetime import datetime, timezone
from enum import StrEnum
from types import NoneType, UnionType
from typing import (
    TYPE_CHECKING,
    TypeVar,
    Union,  # pyright: ignore[reportDeprecated]
    cast,
    get_args,
    get_origin,
    get_type_hints,
)

from django.utils.translation import gettext as _
from pydantic import TypeAdapter
from pydantic_monty import ClassInstance, ClassType, ExternalModule, Monty, MontyError
from typing_extensions import override

from course.monty.data import (
    FlowPageAccessRuleArgs,
    FlowPageAttempt,
    FlowPageId,
    FlowSession,
    FlowSessionAccessRuleArgs,
    FlowSessionStartRuleArgs,
    Participation,
)
from course.monty.imports import RuleImports
from relate.utils import format_datetime_local, local_now


if TYPE_CHECKING:
    from ipaddress import IPv4Address, IPv6Address

    from _typeshed import DataclassInstance
    from pydantic_monty import ResourceLimits

    from course.models import Course
    from course.repo import Repo, RevisionID_ish


logger = logging.getLogger(__name__)

RuleArgs = FlowSessionStartRuleArgs | FlowSessionAccessRuleArgs | FlowPageAccessRuleArgs
ResultT = TypeVar("ResultT", bound="DataclassInstance")

_INPUT_TYPES: tuple[type[DataclassInstance], ...] = (
    Participation, FlowSession, FlowPageId, FlowPageAttempt,
    FlowSessionStartRuleArgs, FlowSessionAccessRuleArgs, FlowPageAccessRuleArgs,
)

_LIMITS: ResourceLimits = {
    "max_feed_duration_secs": 0.2,
    "max_memory": 64 * 1024 * 1024,
    "max_recursion_depth": 100,
    "max_suspensions": 100,
    "max_total_sleep_secs": 0,
}


def _stub_type(annotation: object) -> str:
    origin = get_origin(annotation)
    if origin in (UnionType, Union):  # pyright: ignore[reportDeprecated]
        return " | ".join(_stub_type(arg) for arg in get_args(annotation))
    if origin is list:
        (item_type,) = get_args(annotation)
        return f"list[{_stub_type(item_type)}]"
    if annotation is NoneType:
        return "None"
    if isinstance(annotation, type):
        if issubclass(annotation, StrEnum):
            return f"Literal[{', '.join(repr(str(member)) for member in annotation)}]"
        return annotation.__name__
    raise TypeError(f"Unsupported Monty API annotation: {annotation!r}")


def _record_stub(record: type[DataclassInstance]) -> str:
    hints = get_type_hints(record)
    lines = ["@dataclass(frozen=True, kw_only=True)", f"class {record.__name__}:"]
    for f in fields(record):
        default = " = ..." if f.default is not MISSING else ""
        lines.append(f"    {f.name}: {_stub_type(hints[f.name])}{default}")
    return "\n".join(lines)


class _RuleValue(ClassInstance):
    @override
    def convert_value(self, /, name: str, value: object) -> object:
        return _sandbox_value(value)


def _sandbox_value(value: object) -> object:
    if isinstance(value, _INPUT_TYPES):
        return _RuleValue(value, eager_attrs=[f.name for f in fields(value)])
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else value
    if isinstance(value, StrEnum):
        return str(value)
    if isinstance(value, list):
        return [_sandbox_value(item) for item in cast("list[object]", value)]
    return value


def _rule_api(
            result_type: type[DataclassInstance],
            course: Course | None,
            args: RuleArgs | None,
            ip_address: IPv4Address | IPv6Address | None,
        ) -> ExternalModule:
    def parse_date_spec(datespec: str) -> datetime | None:
        if not isinstance(datespec, str) or len(datespec) > 1024:
            raise ValueError("Expected a date specification of at most 1024 characters")
        if course is None:
            return None
        from course.datespec import parse_date_spec_or_none
        dt = parse_date_spec_or_none(course, datespec)
        return dt.astimezone(timezone.utc) if dt is not None else None

    def has_prairietest_access(exam_uuid: str) -> bool:
        if not isinstance(exam_uuid, str) or len(exam_uuid) > 36:
            raise ValueError("Expected a PrairieTest exam UUID")
        if (course is None or args is None
                or args.participation is None or ip_address is None):
            return False
        from prairietest.utils import has_access_to_exam
        return has_access_to_exam(
            course, args.participation.email, args.participation.institutional_id,
            exam_uuid, args.now, ip_address,
        ) is not None

    stubs = "\n\n".join([
        ("from dataclasses import dataclass\n"
         "from datetime import datetime\n"
         "from typing import Literal"),
        *(_record_stub(record) for record in (*_INPUT_TYPES, result_type)),
        ("def parse_date_spec(datespec: str) -> datetime | None: ...\n"
         "def has_prairietest_access(exam_uuid: str) -> bool: ..."),
    ])
    return ExternalModule({
        **{record.__name__: ClassType(record) for record in _INPUT_TYPES},
        result_type.__name__: ClassType(
            result_type, init=True, instance_eager_attrs="all"),
        "parse_date_spec": parse_date_spec,
        "has_prairietest_access": has_prairietest_access,
    }, stubs=stubs)


def _type_checked_source(
            code: str,
            tree: ast.Module,
            args_type: type[RuleArgs],
            result_type: type[DataclassInstance],
        ) -> str:
    rules = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name == "rule"]
    if len(rules) != 1:
        raise ValueError("Expected one top-level function named 'rule'")
    rule, = rules
    positional = [*rule.args.posonlyargs, *rule.args.args]
    if (len(positional) != 1 or positional[0].annotation is None
            or rule.args.vararg or rule.args.kwarg or rule.args.kwonlyargs
            or rule.returns is None):
        raise ValueError("Annotate the single argument and return type of 'rule'")

    return f"""{code}

from relate_rules import {args_type.__name__} as _RelateArgs
from relate_rules import {result_type.__name__} as _RelateResult

def _relate_call(args: _RelateArgs) -> _RelateResult:
    return rule(args)
"""


def _discard_output(_stream: str, _text: str) -> None:
    pass


def _evaluate(
            location: str,
            code: str,
            args_type: type[RuleArgs],
            result_type: type[DataclassInstance],
            *,
            repo: Repo,
            commit_sha: RevisionID_ish,
            course: Course | None = None,
            args: RuleArgs | None = None,
            ip_address: IPv4Address | IPv6Address | None = None,
        ) -> object:
    tree = ast.parse(code, filename=location)
    source = _type_checked_source(code, tree, args_type, result_type)
    imports = RuleImports(repo, commit_sha, tree, location)
    api = _rule_api(result_type, course, args, ip_address)
    api_stub = api.stubs
    assert api_stub is not None

    with Monty(max_processes=1, request_timeout=5) as pool:
        def checkout(script_name: str):
            return pool.checkout(
                script_name=script_name,
                limits=_LIMITS,
                type_check=True,
                external_modules={"relate_rules": api},
            )

        if args is None:
            # Imported stubs supply signatures; check each implementation as a
            # main source file as well, without executing module initialization.
            for path, check_source in imports.type_check_sources():
                with checkout(path) as session:
                    imports.feed(session, check_source, api_stub=api_stub,
                                 print_callback=_discard_output)

        with checkout(location) as session:
            imports.feed(session, source, api_stub=api_stub,
                         print_callback=_discard_output)
            if args is None:
                return None
            # The call's signature was checked above; the injected value is host data.
            return imports.feed(
                session, "_relate_call(_relate_input)",
                api_stub=api_stub,
                inputs={"_relate_input": _sandbox_value(args)},
                skip_type_check=True,
                print_callback=_discard_output,
            )


def validate_rule(
            code: str, location: str, args_type: type[RuleArgs],
            result_type: type[DataclassInstance],
            *,
            repo: Repo,
            commit_sha: RevisionID_ish,
        ) -> str:
    try:
        _evaluate(location, code, args_type, result_type,
                  repo=repo, commit_sha=commit_sha)
    except (MontyError, SyntaxError) as exc:
        raise ValueError(f"Invalid Monty rule: {exc}") from exc
    return code


def run_rule(
            code: str,
            location: str,
            args: RuleArgs,
            result_type: type[ResultT],
            course: Course | None,
            ip_address: IPv4Address | IPv6Address | None,
            *,
            repo: Repo,
            commit_sha: RevisionID_ish,
        ) -> ResultT:
    try:
        result = _evaluate(location, code, type(args), result_type,
                           repo=repo, commit_sha=commit_sha,
                           course=course, args=args, ip_address=ip_address)
        if not isinstance(result, result_type):
            raise ValueError(f"Monty rule must return {result_type.__name__}")
        # Revalidate from fields: Pydantic may trust an existing dataclass instance.
        return TypeAdapter(result_type).validate_python(
            {f.name: getattr(result, f.name) for f in fields(result)})
    except Exception as exc:
        if course is not None:
            try:
                _notify_of_error(course, location, code, exc)
            except Exception:
                logger.exception("Failed to send Monty rule error notification")
        raise


def _notify_of_error(course: Course, location: str, code: str, exc: Exception) -> None:
    from django.conf import settings
    from django.core.mail import EmailMessage

    from relate.utils import get_outbound_mail_connection, render_email_template

    message = render_email_template(
        "course/broken-monty.txt", {
            "site": settings.RELATE_BASE_URL,
            "course": course,
            "location": location,
            "source": code,
            "error_message": f"{type(exc).__name__}: {exc}",
            "time": format_datetime_local(local_now()),
        })
    msg = EmailMessage(
        f"[{course.identifier}] {_('Monty code failed')}",
        message,
        settings.ROBOT_EMAIL_FROM,
        [course.notify_email],
    )
    get_outbound_mail_connection("robot").send_messages([msg])
