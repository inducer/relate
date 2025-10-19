# pyright: reportUnannotatedClassAttribute=false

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

from datetime import datetime, timezone
from ipaddress import ip_address
from textwrap import dedent
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo as DulwichRepo
from pydantic import TypeAdapter, ValidationError
from pydantic_monty import MontyRuntimeError

from course.constants import FlowSessionExpirationMode
from course.content import FlowRulesDesc, StartRuleCode
from course.monty.data import FlowSessionStartRuleArgs, Participation
from course.monty.module import run_rule
from course.monty.use_case.rules import FlowStartRulesUseCase
from course.repo import (
    FileSystemFakeRepo,
    GitRepo,
    NoRevisionNeeded,
    SubdirRepoWrapper,
    serialize_revision,
)
from course.utils import get_session_access_mode, get_session_start_mode
from course.validation import ValidationContext
from tests import factories


if TYPE_CHECKING:
    from pathlib import Path


START_RULE = dedent("""
    from relate_rules import FlowSessionStartRuleArgs, FlowSessionStartMode

    def rule(args: FlowSessionStartRuleArgs) -> FlowSessionStartMode:
        participant = args.participation
        return FlowSessionStartMode(
            may_start_new_session=(
                participant is not None and "student" in participant.roles),
            session_list_ids=[session.id for session in args.sessions],
            default_expiration_mode="roll_over",
        )
""")
SESSION_RULE = dedent("""
    from relate_rules import FlowSessionAccessRuleArgs, FlowSessionAccessMode

    def rule(args: FlowSessionAccessRuleArgs) -> FlowSessionAccessMode:
        return FlowSessionAccessMode(
            may_view=args.session.expiration_mode == "end",
            may_end=args.now >= args.session.start_time,
            show_flow_grade=False,
            may_set_rollover_expiration_mode=False,
            lock_down_as_exam_session=False,
            show_session_time=True,
        )
""")
PAGE_RULE = dedent("""
    from relate_rules import FlowPageAccessRuleArgs, FlowPageAccessMode

    def rule(args: FlowPageAccessRuleArgs) -> FlowPageAccessMode:
        return FlowPageAccessMode(
            may_view=args.page_id.page_id == "TestPageId",
            may_submit=len(args.attempts) == 1 and args.attempts[0].time <= args.now,
            will_receive_feedback=True,
            show_correctness=False,
            show_feedback=False,
            show_answer=False,
            may_send_email=False,
            show_point_count=True,
        )
""")


@pytest.fixture
def vctx(tmp_path: Path) -> ValidationContext:
    return ValidationContext(FileSystemFakeRepo(tmp_path), NoRevisionNeeded)


@pytest.mark.parametrize(("original", "replacement", "diagnostic"), [
    ("participant.roles", "participant.unknown_field", "unresolved-attribute"),
    ("args: FlowSessionStartRuleArgs", "args: int", "invalid-argument-type"),
    ("session_list_ids=[session.id for session in args.sessions]",
     'session_list_ids=["not an ID"]', "invalid-argument-type"),
    ("-> FlowSessionStartMode", "-> int", "invalid-return-type"),
    ("args: FlowSessionStartRuleArgs", "args", "Annotate the single argument"),
    ("def rule", "def not_a_rule", "top-level function"),
])
def test_invalid_rule(
            original: str, replacement: str, diagnostic: str, vctx: ValidationContext,
        ) -> None:
    with pytest.raises(ValidationError, match=diagnostic):
        TypeAdapter(StartRuleCode).validate_python(
            START_RULE.replace(original, replacement), context=vctx)


@pytest.mark.django_db
def test_flow_rules(vctx: ValidationContext, tmp_path: Path) -> None:
    (tmp_path / "visibility.py").write_text(
        "def matches(value: str | None, expected: str) -> bool:\n"
        "    return value == expected\n", encoding="utf-8")
    rules = TypeAdapter(FlowRulesDesc).validate_python({
        "start": {"code": START_RULE},
        "access": {
            "session": "from visibility import matches\n" + SESSION_RULE.replace(
                'args.session.expiration_mode == "end"',
                'matches(args.session.expiration_mode, "end")'),
            "page": "from visibility import matches\n" + PAGE_RULE.replace(
                'args.page_id.page_id == "TestPageId"',
                'matches(args.page_id.page_id, "TestPageId")'),
        },
    }, context=vctx)
    course = factories.CourseFactory(
        active_git_commit_sha=serialize_revision(NoRevisionNeeded))
    participation = factories.ParticipationFactory(course=course)
    session = factories.FlowSessionFactory(
        participation=participation, in_progress=True)
    page = factories.FlowPageDataFactory(flow_session=session)
    factories.FlowPageVisitFactory(
        page_data=page, answer="draft", is_submitted_answer=False)
    factories.FlowPageVisitFactory(
        page_data=page, answer="final", is_submitted_answer=True)
    now = datetime.now(timezone.utc)

    with patch("course.utils.get_course_repo", return_value=vctx.repo):
        start = get_session_start_mode(
            vctx.repo, vctx.commit_sha, course, participation, session.flow_id,
            rules, now)
        session_mode = get_session_access_mode(
            vctx.repo, vctx.commit_sha, session, rules, now, page_data=None)
        session_mode_with_page, page_mode = get_session_access_mode(
            vctx.repo, vctx.commit_sha, session, rules, now, page_data=page,
            permission_modifier=lambda perms: perms)

    assert start.may_start_new_session
    assert start.session_list_ids == [session.id]
    assert start.default_expiration_mode is FlowSessionExpirationMode.roll_over
    assert session_mode == session_mode_with_page
    assert session_mode.may_view
    assert session_mode.may_end
    assert page_mode.may_view
    assert page_mode.may_submit


@pytest.fixture
def args() -> FlowSessionStartRuleArgs:
    return FlowSessionStartRuleArgs(
        now=datetime.now(timezone.utc),
        participation=Participation(
            id=1, username="student", email="student@example.com",
            institutional_id="123", roles=["student"], tags=[],
        ),
        flow_id="quiz", sessions=[], facilities=[], has_matching_exam_ticket=False,
    )


@pytest.mark.parametrize(("body", "error", "diagnostic"), [
    ('raise ValueError("rule broke")', MontyRuntimeError, "rule broke"),
    ("while True:\n        pass", MontyRuntimeError, "TimeoutError"),
    (('return FlowSessionStartMode(may_start_new_session=True, session_list_ids=[], '
      'tag_session="invalid tag!")'), ValidationError, "tag_session"),
])
def test_rule_runtime_failure(
            body: str, error: type[Exception], diagnostic: str,
            args: FlowSessionStartRuleArgs, vctx: ValidationContext,
        ) -> None:
    code = START_RULE.split("    participant =")[0] + "    " + body
    TypeAdapter(StartRuleCode).validate_python(code, context=vctx)
    with pytest.raises(error, match=diagnostic):
        run_rule(code, "start.py", args, FlowStartRulesUseCase.result_type(),
                 None, None, repo=vctx.repo, commit_sha=vctx.commit_sha)


def test_contextual_helpers(
            args: FlowSessionStartRuleArgs, vctx: ValidationContext,
        ) -> None:
    code = dedent("""
        from relate_rules import (
            FlowSessionStartRuleArgs, FlowSessionStartMode,
            has_prairietest_access, parse_date_spec,
        )

        def rule(args: FlowSessionStartRuleArgs) -> FlowSessionStartMode:
            deadline = parse_date_spec("exam-end")
            return FlowSessionStartMode(
                may_start_new_session=deadline is not None and args.now <= deadline
                    and has_prairietest_access("12345678-1234-1234-1234-123456789abc"),
                session_list_ids=[],
            )
    """)
    course = factories.CourseFactory.build()
    address = ip_address("192.0.2.1")
    with (
        patch("course.datespec.parse_date_spec_or_none",
              return_value=args.now) as parse,
        patch("prairietest.utils.has_access_to_exam", return_value=object()) as access,
    ):
        TypeAdapter(StartRuleCode).validate_python(code, context=vctx)
        parse.assert_not_called()
        access.assert_not_called()
        result = run_rule(code, "start.py", args, FlowStartRulesUseCase.result_type(),
                          course, address, repo=vctx.repo, commit_sha=vctx.commit_sha)

    assert result.may_start_new_session
    parse.assert_called_once_with(course, "exam-end")
    access.assert_called_once_with(
        course, "student@example.com", "123", "12345678-1234-1234-1234-123456789abc",
        args.now, address)


def test_runtime_error_notification(
            args: FlowSessionStartRuleArgs, vctx: ValidationContext,
        ) -> None:
    code = START_RULE.split("    participant =")[0] + (
        '    raise ValueError("rule broke")')
    course = factories.CourseFactory.build()
    with (
        patch("relate.utils.get_outbound_mail_connection") as get_mailer,
        pytest.raises(MontyRuntimeError, match="rule broke"),
    ):
        run_rule(code, "start.py", args, FlowStartRulesUseCase.result_type(),
                 course, None, repo=vctx.repo, commit_sha=vctx.commit_sha)

    get_mailer.assert_called_once_with("robot")
    send = get_mailer.return_value.send_messages
    send.assert_called_once()
    (message,), = send.call_args.args
    assert message.to == [course.notify_email]
    assert "Monty code failed" in message.subject
    assert "start.py" in message.body
    assert "rule broke" in message.body
    assert "student@example.com" not in message.body


IMPORT_START_RULE = dedent("""
    from relate_rules import FlowSessionStartRuleArgs, FlowSessionStartMode

    def rule(args: FlowSessionStartRuleArgs) -> FlowSessionStartMode:
        from permissions import can_start
        return FlowSessionStartMode(
            may_start_new_session=can_start(args.flow_id), session_list_ids=[])
""")


def _run_start(code: str, args: FlowSessionStartRuleArgs, context: ValidationContext):
    return run_rule(code, "start.py", args, FlowStartRulesUseCase.result_type(),
                    None, None, repo=context.repo, commit_sha=context.commit_sha)


def test_import_is_pinned_to_course_revision(
            tmp_path: Path, args: FlowSessionStartRuleArgs,
        ) -> None:
    with DulwichRepo.init_bare(tmp_path) as git_repo:
        context_by_commit = []
        for decision in (True, False):
            source = f"def can_start(flow_id: str) -> bool:\n    return {decision}\n"
            helper = Blob.from_string(source.encode())
            course_tree = Tree()
            course_tree.add(b"permissions.py", 0o100644, helper.id)
            root = Tree()
            root.add(b"course", 0o040000, course_tree.id)
            # Accessible in the Git repository, but not in the effective course root.
            root.add(b"outside.py", 0o100644, helper.id)
            commit = Commit()
            commit.tree = root.id
            commit.author = commit.committer = b"Test <test@example.com>"
            commit.author_time = commit.commit_time = 0
            commit.author_timezone = commit.commit_timezone = 0
            commit.message = b"Monty helpers"
            for obj in (helper, course_tree, root, commit):
                git_repo.object_store.add_object(obj)
            git_repo.refs[b"refs/heads/main"] = commit.id
            context_by_commit.append(ValidationContext(
                SubdirRepoWrapper(GitRepo(git_repo), "course"), commit.id))

        for context, expected in zip(context_by_commit, (True, False), strict=True):
            code = TypeAdapter(StartRuleCode).validate_python(IMPORT_START_RULE,
                                                             context=context)
            assert _run_start(code, args, context).may_start_new_session is expected
            with pytest.raises(ValidationError, match="Cannot resolve imported module"):
                TypeAdapter(StartRuleCode).validate_python(
                    code.replace("from permissions import", "from outside import"),
                    context=context)


def test_transitive_package_imports(tmp_path: Path, args: FlowSessionStartRuleArgs,
                                    vctx: ValidationContext) -> None:
    pkg = tmp_path / "policy"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from policy.start import can_start as can_start\n", encoding="utf-8")
    (pkg / "start.py").write_text(dedent("""
        from __future__ import annotations

        from rules_common import allowed

        def can_start(flow_id: str) -> bool:
            return allowed(flow_id)
    """), encoding="utf-8")
    (tmp_path / "rules_common.py").write_text(dedent("""
        def allowed(flow_id: str) -> bool:
            return flow_id == "quiz"
    """), encoding="utf-8")
    code = IMPORT_START_RULE.replace("from permissions", "from policy.start")
    adapter = TypeAdapter(StartRuleCode)
    for module in ("policy.start", "policy"):
        validated = adapter.validate_python(
            IMPORT_START_RULE.replace("from permissions", f"from {module}"),
            context=vctx,
        )
        assert _run_start(validated, args, vctx).may_start_new_session

    with pytest.raises(ValidationError, match="invalid-argument-type"):
        adapter.validate_python(code.replace("can_start(args.flow_id)", "can_start(1)"),
                                context=vctx)
    (tmp_path / "rules_common.py").write_text(
        'def allowed(flow_id: str) -> bool:\n    return "yes"\n', encoding="utf-8")
    with pytest.raises(ValidationError,
                       match=r"(?s)invalid-return-type.*rules_common.py"):
        adapter.validate_python(code, context=vctx)

    (pkg / "start.py").write_text("from .common import allowed\n", encoding="utf-8")
    with pytest.raises(ValidationError,
                       match=r"policy/start\.py:1: use absolute imports"):
        adapter.validate_python(code, context=vctx)


def test_module_source_is_not_a_sandbox_filesystem(tmp_path: Path,
                                                 args: FlowSessionStartRuleArgs,
                                                 vctx: ValidationContext) -> None:
    (tmp_path / "permissions.py").write_text(
        "def can_start(flow_id: str) -> bool:\n    return True\n", encoding="utf-8")
    code = IMPORT_START_RULE.replace(
        "    from permissions import can_start",
        '    from permissions import can_start\n'
        '    from pathlib import Path\n'
        '    Path("/permissions.py").read_text()',
    )
    TypeAdapter(StartRuleCode).validate_python(code, context=vctx)
    with pytest.raises(MontyRuntimeError, match="PermissionError"):
        _run_start(code, args, vctx)
