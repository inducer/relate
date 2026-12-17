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

from typing import TYPE_CHECKING, final

from course.monty.data import (
    FlowPageAccessRuleArgs,
    FlowPageAttempt,
    FlowPageId,
    FlowSession as MontyFlowSession,
    FlowSessionAccessRuleArgs,
    FlowSessionStartRuleArgs,
    Participation as MontyParticipation,
)
from course.monty.module import run_rule


if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime
    from ipaddress import IPv4Address, IPv6Address

    from course.models import (
        Course,
        FlowPageData,
        FlowPageVisit,
        FlowSession,
        Participation,
    )
    from course.repo import Repo, RevisionID_ish


def _participation(value: Participation | MontyParticipation | None):
    return MontyParticipation.from_relate(value) if value is not None else None


@final
class FlowStartRulesUseCase:
    location = "<start rule>"
    args_type = FlowSessionStartRuleArgs

    @staticmethod
    def result_type():
        from course.content import FlowSessionStartMode
        return FlowSessionStartMode

    def __call__(self,
                code: str,
                *,
                repo: Repo,
                commit_sha: RevisionID_ish,
                course: Course | None,
                now: datetime,
                participation: Participation | MontyParticipation | None,
                flow_id: str,
                sessions: Sequence[FlowSession | MontyFlowSession],
                facilities: Collection[str],
                has_matching_exam_ticket: bool,
                remote_ip_address: IPv4Address | IPv6Address | None = None,
            ):
        args = FlowSessionStartRuleArgs(
            now=now, participation=_participation(participation), flow_id=flow_id,
            sessions=[MontyFlowSession.from_relate(session) for session in sessions],
            facilities=list(facilities),
            has_matching_exam_ticket=has_matching_exam_ticket,
        )
        return run_rule(code, self.location, args, self.result_type(), course,
                        remote_ip_address, repo=repo, commit_sha=commit_sha)


@final
class FlowSessionAccessRulesUseCase:
    location = "<session access rule>"
    args_type = FlowSessionAccessRuleArgs

    @staticmethod
    def result_type():
        from course.utils import FlowSessionAccessMode
        return FlowSessionAccessMode

    def __call__(self,
                code: str,
                *,
                repo: Repo,
                commit_sha: RevisionID_ish,
                course: Course | None,
                now: datetime,
                participation: Participation | MontyParticipation | None,
                flow_id: str,
                session: FlowSession | MontyFlowSession,
                facilities: Collection[str],
                has_matching_exam_ticket: bool,
                remote_ip_address: IPv4Address | IPv6Address | None = None,
            ):
        args = FlowSessionAccessRuleArgs(
            now=now, participation=_participation(participation), flow_id=flow_id,
            session=MontyFlowSession.from_relate(session), facilities=list(facilities),
            has_matching_exam_ticket=has_matching_exam_ticket,
        )
        return run_rule(code, self.location, args, self.result_type(), course,
                        remote_ip_address, repo=repo, commit_sha=commit_sha)


@final
class FlowPageAccessRulesUseCase:
    location = "<page access rule>"
    args_type = FlowPageAccessRuleArgs

    @staticmethod
    def result_type():
        from course.utils import FlowPageAccessMode
        return FlowPageAccessMode

    def __call__(self,
                code: str,
                *,
                repo: Repo,
                commit_sha: RevisionID_ish,
                course: Course | None,
                now: datetime,
                participation: Participation | MontyParticipation | None,
                flow_id: str,
                session: FlowSession | MontyFlowSession,
                page_data: FlowPageData,
                attempts: Sequence[FlowPageVisit | FlowPageAttempt],
                facilities: Collection[str],
                has_matching_exam_ticket: bool,
                remote_ip_address: IPv4Address | IPv6Address | None = None,
            ):
        args = FlowPageAccessRuleArgs(
            now=now, participation=_participation(participation), flow_id=flow_id,
            session=MontyFlowSession.from_relate(session), facilities=list(facilities),
            has_matching_exam_ticket=has_matching_exam_ticket,
            page_id=FlowPageId.from_relate(page_data),
            attempts=[FlowPageAttempt.from_relate(visit) for visit in attempts],
        )
        return run_rule(code, self.location, args, self.result_type(), course,
                        remote_ip_address, repo=repo, commit_sha=commit_sha)
