from __future__ import annotations


__copyright__ = """
Copyright (C) 2026 University of Illinois Board of Trustees
"""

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

The license for the code marked as copied from the PrairieTest docs
is unknown.
"""


from django.db import transaction
from django.test import Client, TestCase
from django.urls import reverse

from course import models
from tests import factories
from tests.base_test_mixins import TwoCoursePageTestMixin
from tests.constants import QUIZ_FLOW_ID


class SessionLookupScopeTest(TwoCoursePageTestMixin, TestCase):
    flow_id = QUIZ_FLOW_ID

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        client = Client()
        for participation in (
                cls.course1_student_participation,
                cls.course2_student_participation,
                cls.course1_ta_participation):
            client.force_login(participation.user)
            cls.start_flow(client, cls.flow_id,
                           course_identifier=participation.course.identifier)
            response = cls.end_flow(client,
                                   course_identifier=participation.course.identifier,
                                   flow_session_id=cls.default_flow_params[
                                       "flow_session_id"])
            assert response.status_code == 200
            assert not models.FlowSession.objects.get(
                pk=cls.default_flow_params["flow_session_id"]).in_progress

        cls.session = models.FlowSession.objects.get(
            participation=cls.course1_student_participation)
        cls.foreign_session = models.FlowSession.objects.get(
            participation=cls.course2_student_participation)
        cls.other_participant_session = models.FlowSession.objects.get(
            participation=cls.course1_ta_participation)
        # Use an existing flow so rejection cannot be caused by missing content.
        cls.other_flow_session = factories.FlowSessionFactory(
            participation=cls.course1_student_participation,
            flow_id="001-linalg-recap")
        cls.opportunity = models.GradingOpportunity.objects.get(
            course=cls.course1, flow_id=cls.flow_id)
        cls.foreign_opportunity = models.GradingOpportunity.objects.get(
            course=cls.course2, flow_id=cls.flow_id)
        cls.missing_session_id = cls.other_flow_session.pk + 1000

    def setUp(self):
        super().setUp()
        self.client.force_login(self.course1_instructor_participation.user)
        # A missing lookup must produce a 404, not an uncaught DoesNotExist/500.
        self.client.raise_request_exception = False

    def assert_rejected_without_mutation(
            self, method: str, url: str, data: dict[str, str] | None = None,
            *, status: int = 404):
        tracked_models = (
            models.FlowSession, models.FlowPageData, models.FlowPageVisit,
            models.FlowPageVisitGrade, models.FlowPageBulkFeedback,
            models.GradeChange, models.FlowRuleException,
            models.GradingOpportunity,
        )
        before = [list(model.objects.order_by("pk").values())
                  for model in tracked_models]
        # Isolate subtests even when the unfixed view accepts a malicious request.
        with transaction.atomic():
            try:
                response = getattr(self.client, method)(url, data or {})
                self.assertEqual(response.status_code, status)
                for model, original in zip(tracked_models, before, strict=True):
                    self.assertEqual(
                        list(model.objects.order_by("pk").values()), original,
                        msg=f"Rejected request mutated {model.__name__}")
            finally:
                transaction.set_rollback(True)

    def single_grade_url(self, **kwargs: int):
        return reverse("relate-view_single_grade", kwargs={
            "course_identifier": self.course1.identifier,
            "participation_id": self.course1_student_participation.pk,
            "opportunity_id": self.opportunity.pk,
            **kwargs,
        })

    def exception_url(self, stage: int, **kwargs: int):
        return reverse(f"relate-grant_exception_stage_{stage}", kwargs={
            "course_identifier": self.course1.identifier,
            "participation_id": self.course1_student_participation.pk,
            "flow_id": self.flow_id,
            **kwargs,
        })

    def test_reopen_rejects_foreign_and_missing_sessions(self):
        data = {
            "set_access_rules_tag": "<<<NONE>>>",
            "comment": "must not reopen",
            "unsubmit_pages": "on",
            "reopen": "Reopen",
        }
        for session_id in (self.foreign_session.pk, self.missing_session_id):
            for method in ("get", "post"):
                with self.subTest(session_id=session_id, method=method):
                    url = reverse("relate-view_reopen_session", kwargs={
                        "course_identifier": self.course1.identifier,
                        "opportunity_id": self.opportunity.pk,
                        "flow_session_id": session_id,
                    })
                    self.assert_rejected_without_mutation(method, url, data)

    def check_single_grade_action(self, action: str):
        for session_id in (
                self.foreign_session.pk, self.other_participant_session.pk,
                self.other_flow_session.pk, self.missing_session_id):
            with self.subTest(action=action, session_id=session_id):
                with transaction.atomic():
                    try:
                        if action in ("end", "imposedl"):
                            models.FlowSession.objects.filter(pk=session_id).update(
                                in_progress=True, completion_time=None)
                        self.assert_rejected_without_mutation(
                            "post", self.single_grade_url(),
                            {f"{action}_{session_id}": "Submit"})
                    finally:
                        transaction.set_rollback(True)

    def test_single_grade_end_rejects_unrelated_sessions(self):
        self.check_single_grade_action("end")

    def test_single_grade_imposedl_rejects_unrelated_sessions(self):
        self.check_single_grade_action("imposedl")

    def test_single_grade_regrade_rejects_unrelated_sessions(self):
        self.check_single_grade_action("regrade")

    def test_single_grade_recalculate_rejects_unrelated_sessions(self):
        self.check_single_grade_action("recalculate")

    def test_single_grade_rejects_foreign_participation_and_opportunity(self):
        for kwargs in (
                {"participation_id": self.course2_student_participation.pk},
                {"opportunity_id": self.foreign_opportunity.pk}):
            for method in ("get", "post"):
                with self.subTest(kwargs=kwargs, method=method):
                    # These URL-level checks already reject with SuspiciousOperation.
                    self.assert_rejected_without_mutation(
                        method, self.single_grade_url(**kwargs),
                        {f"regrade_{self.session.pk}": "Submit"}, status=400)

    def test_exception_stage_2_rejects_foreign_participation(self):
        url = self.exception_url(
            2, participation_id=self.course2_student_participation.pk)
        for method, data in (
                ("get", {}),
                ("post", {"access_rules_tag_for_new_session": "<<<NONE>>>",
                          "create_session": "Create session"}),
                ("post", {"session": str(self.foreign_session.pk),
                          "next": "Next"})):
            with self.subTest(method=method, data=data):
                self.assert_rejected_without_mutation(method, url, data)

    def test_exception_stage_3_rejects_unrelated_objects(self):
        data = {
            "comment": "must not grant an exception",
            "save": "Save",
            "view": "on",
            "see_answer_after_submission": "on",
            "create_grading_exception": "on",
            "create_access_exception": "on",
            "set_access_rules_tag": "<<<NONE>>>",
            "access_expires": "",
            "due": "",
            "bonus_points": "0.0",
            "max_points": "",
            "credit_percent": "100.0",
            "max_points_enforced_cap": "",
            "generates_grade": "on",
            "see_correctness": "on",
        }
        for kwargs in (
                {"participation_id": self.course2_student_participation.pk,
                 "session_id": self.foreign_session.pk},
                {"session_id": self.foreign_session.pk},
                {"session_id": self.other_participant_session.pk},
                {"session_id": self.other_flow_session.pk},
                {"session_id": self.missing_session_id}):
            for method in ("get", "post"):
                with self.subTest(kwargs=kwargs, method=method):
                    self.assert_rejected_without_mutation(
                        method, self.exception_url(3, **kwargs), data)
