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

from typing import TYPE_CHECKING
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from course.constants import ParticipationPermission as PPerm
from course.models import (
    FlowSession,
    ParticipationPermission,
    ParticipationRolePermission,
)
from tests import factories
from tests.base_test_mixins import SingleCoursePageTestMixin
from tests.constants import QUIZ_FLOW_ID


if TYPE_CHECKING:
    from django.db.models import QuerySet


class OpportunityQueryTests(SingleCoursePageTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.opportunity = factories.GradingOpportunityFactory(
            course=cls.course, flow_id=QUIZ_FLOW_ID)
        cls.session = factories.FlowSessionFactory(
            participation=cls.student_participation,
            flow_id=QUIZ_FLOW_ID, page_count=1)
        cls.tag = factories.ParticipationTagFactory(
            course=cls.course, name="opportunity-query-test-tag")
        cls.student_participation.tags.add(cls.tag)

    def setUp(self):
        super().setUp()
        self.client.force_login(self.instructor_participation.user)
        self.url = reverse("relate-view_grades_by_opportunity",
                           args=[self.course.identifier, self.opportunity.pk])

    def test_query_count_does_not_grow_with_participants_or_sessions(self):
        for page_grades in ("0", "1"):
            with self.subTest(page_grades=page_grades):
                params = {"stats_only_participants": "0",
                          "view_page_grades": page_grades}
                # Warm request-independent caches before comparing requests.
                self.client.get(self.url, params)
                with CaptureQueriesContext(connection) as before:
                    response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                previous_sessions = response.context["total_sessions"]

                for _ in range(4):
                    participation = factories.ParticipationFactory(
                        course=self.course,
                        roles=list(self.student_participation.roles.all()),
                        tags=[self.tag])
                    # Exercise role-label rendering as well as tags.
                    ParticipationPermission.objects.create(
                        participation=participation, permission=PPerm.view_gradebook)
                    for _ in range(2):
                        factories.FlowSessionFactory(
                            participation=participation,
                            flow_id=QUIZ_FLOW_ID, page_count=1)

                with CaptureQueriesContext(connection) as after:
                    response = self.client.get(self.url, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["total_sessions"],
                                 previous_sessions + 8)
                self.assertContains(response, self.tag.name)
                self.assertEqual(len(after), len(before))

    def test_sessions_are_limited_to_course_and_selected_participants(self):
        foreign_course = factories.CourseFactory(identifier="foreign-query-course")
        foreign_participation = factories.ParticipationFactory(course=foreign_course)
        foreign_session = factories.FlowSessionFactory(
            participation=foreign_participation, flow_id=QUIZ_FLOW_ID,
            page_count=1)
        excluded_session = factories.FlowSessionFactory(
            participation=self.ta_participation, flow_id=QUIZ_FLOW_ID,
            page_count=1)
        anonymous_session = factories.FlowSessionFactory(
            participation=None, user=None, course=self.course,
            flow_id=QUIZ_FLOW_ID, page_count=1)
        # Capture evaluated querysets: checking only the displayed rows would
        # not catch loading and then discarding unrelated sessions in Python.
        original_iter = type(FlowSession.objects.all()).__iter__
        loaded_sessions = []

        def track_sessions(queryset: QuerySet[FlowSession]):
            result = list(original_iter(queryset))
            if queryset.model is FlowSession:
                loaded_sessions.extend(result)
            return iter(result)

        with patch.object(type(FlowSession.objects.all()), "__iter__", track_sessions):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_sessions"], 1)
        self.assertIn(self.session, loaded_sessions)
        for session in (foreign_session, excluded_session, anonymous_session):
            self.assertNotIn(session, loaded_sessions)

    def test_row_permission_matches_participation_permission_semantics(self):
        role = factories.ParticipationRoleFactory(
            course=self.course, identifier="gradebook-query-test", name="Query role")
        ParticipationRolePermission.objects.create(
            role=role, permission=PPerm.view_gradebook, argument="")
        role_participation = factories.ParticipationFactory(
            course=self.course, roles=[role])
        individual_participation = factories.ParticipationFactory(course=self.course)
        ParticipationPermission.objects.create(
            participation=individual_participation,
            permission=PPerm.view_gradebook)
        argument_participation = factories.ParticipationFactory(course=self.course)
        ParticipationPermission.objects.create(
            participation=argument_participation,
            permission=PPerm.view_gradebook, argument="not-argumentless")
        # Roles from another course must not grant permission here.
        foreign_course = factories.CourseFactory(identifier="foreign-query-course")
        foreign_role = factories.ParticipationRoleFactory(course=foreign_course)
        ParticipationRolePermission.objects.create(
            role=foreign_role, permission=PPerm.view_gradebook)
        argument_participation.roles.add(foreign_role)

        response = self.client.get(self.url, {"stats_only_participants": "0"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Query role")
        participations = response.context["participations"]
        for participation in participations:
            self.assertEqual(participation.can_view_gradebook,
                             participation.has_permission(PPerm.view_gradebook))
        permissions = {p.pk: p.can_view_gradebook for p in participations}
        self.assertTrue(permissions[role_participation.pk])
        self.assertTrue(permissions[individual_participation.pk])
        self.assertFalse(permissions[argument_participation.pk])
