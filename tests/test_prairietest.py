from __future__ import annotations


__copyright__ = """
Copyright (C) 2024 University of Illinois Board of Trustees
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


from datetime import datetime, timedelta
from ipaddress import ip_address, ip_network
from uuid import uuid1

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils.timezone import now as tz_now

from course.models import Course
from prairietest.models import (
    AllowEvent,
    DenyEvent,
    Facility,
    MostRecentDenyEvent,
    save_deny_event,
)
from prairietest.utils import (
    check_signature,
    denials_at,
    denied_ip_networks_at,
    has_access_to_exam,
)


# {{{ test signature checking against real-life PT data

_TEST_SIG_BODY = b"""{
  "id": "38f7057a-2e3a-477d-b325-addc2da1f07d",
  "api_version": "2023-07-18",
  "created": "2024-09-13T17:06:05.175Z",
  "type": "allow_access",
  "data": {
    "end": "2024-09-13T17:15:41.709Z",
    "start": "2024-09-13T17:00:41.709Z",
    "user_uid": "andreask@illinois.edu",
    "user_uin": "676896347",
    "exam_uuid": "d1936a77-341d-49ab-ac9b-1291afaaf87a",
    "cidr_blocks": [
      "0.0.0.0/0"
    ]
  }
}"""


def test_check_signature():
    valid, msg = check_signature(
        {"PrairieTest-Signature":
            "t=1726247206,"
            "v1=149ff0fbabc55558d081cbb64b61ef2248ba71e1d912bab7a19684f2b30afc31"
        },
        _TEST_SIG_BODY,
        secret="xADEAxO8RjRysTu9YN8olCk5ZcpVQwvoTpCNs4jD2sAzU4YR",
        now_timestamp=1726247206
    )
    assert valid
    assert not msg

# }}}


# {{{ fixtures

@pytest.fixture
def fix_course():
    course = Course(
        identifier="cs123-f24",
        name="Sample Course",
        number="CS123",
        time_period="Fall 2024",
        git_source="https://github.com/inducer/relate-sample.git",
        from_email="andreask@illinois.edu",
        notify_email="andreask@illinois.edu",
        active_git_commit_sha="abcabc",
    )
    course.save()
    return course


@pytest.fixture
def fix_facility(fix_course) -> Facility:
    tf = Facility(
        course=fix_course,
        identifier="cbtf",
        secret="abc123",
    )
    tf.save()
    return tf

# }}}


@pytest.mark.django_db
def test_allow_event_processing(fix_facility):
    course = fix_facility.course
    uid = "test@illinois.edu"
    uin = "1234897234"
    exam1_uuid = str(uuid1())
    exam2_uuid = str(uuid1())
    now = tz_now()

    assert not has_access_to_exam(
                    course, uid, uin, exam1_uuid, now, ip_address("192.168.123.32"))

    aevt = AllowEvent(
        facility=fix_facility,
        event_id=uuid1(),
        created=now,
        received_time=now,

        user_uid=uid,
        user_uin=uin,
        exam_uuid=exam1_uuid,
        start=now - timedelta(hours=1),
        end=now + timedelta(hours=1),
        cidr_blocks=["192.168.123.32/27"],
        )
    aevt.save()

    ip_addr = ip_address("192.168.123.32")

    for test_uid, test_uin in [
        (uid, None),
        (uid, uin),
        (None, uin),
    ]:
        assert has_access_to_exam(
                course, test_uid, test_uin, exam1_uuid, now, ip_addr)
        assert has_access_to_exam(
                course, test_uid, test_uin, exam1_uuid, now + timedelta(minutes=30),
                ip_addr)
        assert not has_access_to_exam(
                course, "joe@illinois.edu", "1234", exam1_uuid, now, ip_addr)
        assert not has_access_to_exam(
                course, test_uid, test_uin, exam2_uuid, now, ip_addr)
        assert not has_access_to_exam(
                course, test_uid, test_uin, exam1_uuid, now - timedelta(hours=2),
                ip_addr)
        assert not has_access_to_exam(
                course, test_uid, test_uin, exam1_uuid, now + timedelta(hours=2),
                ip_addr)
        assert not has_access_to_exam(
                course, test_uid, test_uin, exam1_uuid, now,
                ip_address("192.168.123.31"))

    # override for shorter duration
    aevt.pk = None
    aevt.created = now + timedelta(minutes=1)
    aevt.end = now + timedelta(minutes=10)
    aevt.save()

    assert has_access_to_exam(
            course, uid, uin, exam1_uuid, now + timedelta(minutes=5),
            ip_addr)
    assert not has_access_to_exam(
            course, uid, uin, exam1_uuid, now + timedelta(minutes=30),
            ip_addr)

    # no-op override from the past
    aevt.pk = None
    aevt.created = now - timedelta(minutes=1)
    aevt.end = now + timedelta(hours=1)
    aevt.save()

    assert has_access_to_exam(
            course, uid, uin, exam1_uuid, now + timedelta(minutes=5),
            ip_addr)
    assert not has_access_to_exam(
            course, uid, uin, exam1_uuid, now + timedelta(minutes=30),
            ip_addr)


@pytest.mark.django_db
def test_deny_event_processing(fix_facility):
    deny1_uuid = str(uuid1())
    now = tz_now()

    devt = DenyEvent(
        facility=fix_facility,
        event_id=uuid1(),
        created=now,
        received_time=now,

        deny_uuid=deny1_uuid,
        start=now - timedelta(hours=1),
        end=now + timedelta(hours=1),

        cidr_blocks=["192.168.123.32/27"],
    )
    save_deny_event(devt)

    from functools import partial
    denied_at = partial(denied_ip_networks_at, cache=False)

    assert denied_at(now)
    assert not denied_at(now + timedelta(hours=2))
    assert not denied_at(now - timedelta(hours=2))

    # no-op override from the past
    devt.pk = None
    devt.created = now - timedelta(minutes=1)
    devt.end = now + timedelta(minutes=30)
    save_deny_event(devt)

    # using never-asked query to avoid lru_cache
    assert denied_at(now + timedelta(minutes=40))

    # override from the future
    devt.pk = None
    devt.created = now + timedelta(minutes=1)
    devt.end = now + timedelta(minutes=30)
    save_deny_event(devt)

    assert not denied_at(now + timedelta(minutes=42))


@pytest.mark.django_db
@pytest.mark.parametrize("same_course", [False, True])
def test_deny_event_facility_scoped(fix_course: Course, same_course: bool):
    # A deny_uuid used by two different facilities must not let one facility's
    # event repoint the other's current denial.
    now = tz_now()

    course_b = Course(
        identifier="cs456-f24",
        name="Sample Course B",
        number="CS456",
        time_period="Fall 2024",
        git_source="https://github.com/inducer/relate-sample.git",
        from_email="andreask@illinois.edu",
        notify_email="andreask@illinois.edu",
        active_git_commit_sha="abcabc",
    )
    course_b.save()

    if same_course:
        course_b = fix_course

    fac_a = Facility(course=fix_course, identifier="fac_a", secret="s1")
    fac_a.save()
    fac_b = Facility(course=course_b, identifier="fac_b", secret="s2")
    fac_b.save()

    deny_uuid = str(uuid1())

    devt_a = DenyEvent(
        facility=fac_a,
        event_id=uuid1(),
        created=now,
        received_time=now,
        deny_uuid=deny_uuid,
        start=now - timedelta(hours=1),
        end=now + timedelta(hours=1),
        cidr_blocks=["192.168.123.32/27"],
    )
    save_deny_event(devt_a)

    devt_b = DenyEvent(
        facility=fac_b,
        event_id=uuid1(),
        created=now + timedelta(minutes=1),
        received_time=now,
        deny_uuid=deny_uuid,
        start=now - timedelta(hours=1),
        end=now + timedelta(hours=1),
        cidr_blocks=["192.168.123.64/27"],
    )
    save_deny_event(devt_b)

    mrde_a = MostRecentDenyEvent.objects.get(
        deny_uuid=deny_uuid, facility=fac_a)
    mrde_b = MostRecentDenyEvent.objects.get(
        deny_uuid=deny_uuid, facility=fac_b)

    # Each facility keeps its own current denial; B's later event must not
    # have repointed A's.
    assert mrde_a.event_id == devt_a.pk
    assert mrde_b.event_id == devt_b.pk
    assert MostRecentDenyEvent.objects.filter(deny_uuid=deny_uuid).count() == 2

    def check_denials(at: datetime, expected_events: list[DenyEvent]) -> None:
        for course in [None, fix_course, course_b]:
            events = [
                event for event in expected_events
                if course is None or event.facility.course_id == course.pk
            ]
            assert {event.pk for event in denials_at(at, course)} == {
                event.pk for event in events
            }
            assert denied_ip_networks_at(at, course, cache=False) == {
                (event.facility.course_id, event.facility.identifier): {
                    ip_network(cidr) for cidr in event.cidr_blocks
                }
                for event in events
            }

    check_denials(now, [devt_a, devt_b])
    check_denials(now - timedelta(hours=2), [])
    check_denials(now + timedelta(hours=2), [])

    # B can cancel its own denial without cancelling A's. Also ensure that A's
    # next update is accepted even though B has a later creation timestamp.
    devt_b.pk = None
    devt_b.created = now + timedelta(minutes=3)
    devt_b.end = now - timedelta(minutes=5)
    save_deny_event(devt_b)
    check_denials(now, [devt_a])

    devt_a.pk = None
    devt_a.created = now + timedelta(minutes=2)
    devt_a.end = now + timedelta(minutes=30)
    devt_a.cidr_blocks = ["192.168.123.96/27"]
    save_deny_event(devt_a)
    current_a_id = devt_a.pk
    check_denials(now, [devt_a])
    check_denials(now + timedelta(minutes=40), [])

    # Neither stale nor equal-timestamp updates may replace a current event,
    # including when trying to reinstate B's cancelled denial.
    for event in [devt_a, devt_b]:
        for age in [timedelta(0), timedelta(minutes=1)]:
            stale = DenyEvent(
                facility=event.facility,
                event_id=uuid1(),
                created=event.created - age,
                deny_uuid=deny_uuid,
                start=now - timedelta(hours=1),
                end=now + timedelta(hours=2),
                cidr_blocks=["0.0.0.0/0"],
            )
            save_deny_event(stale)
            check_denials(now, [devt_a])
            check_denials(now + timedelta(minutes=40), [])

    mrde_a.refresh_from_db()
    mrde_b.refresh_from_db()
    assert (mrde_a.facility_id, mrde_a.event_id, mrde_a.end) == (
        fac_a.pk, current_a_id, devt_a.end)
    assert (mrde_b.facility_id, mrde_b.event_id, mrde_b.end) == (
        fac_b.pk, devt_b.pk, devt_b.end)
    assert MostRecentDenyEvent.objects.filter(deny_uuid=deny_uuid).count() == 2

    with transaction.atomic(), pytest.raises(IntegrityError):
        MostRecentDenyEvent.objects.create(
            deny_uuid=deny_uuid, facility=fac_a,
            event=devt_a, end=devt_a.end)


@pytest.mark.django_db(transaction=True)
def test_deny_event_facility_migration(fix_facility: Facility):
    migrate_from = (
        "prairietest", "0003_rename_test_facility_allowevent_facility_and_more")
    migrate_to = ("prairietest", "0004_mostrecentdenyevent_facility")
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()

    try:
        executor.migrate([migrate_from])
        old_apps = executor.loader.project_state([migrate_from]).apps
        deny_event_model = old_apps.get_model("prairietest", "DenyEvent")
        most_recent_model = old_apps.get_model("prairietest", "MostRecentDenyEvent")
        facility_model = old_apps.get_model("prairietest", "Facility")
        second_facility = facility_model.objects.create(
            course_id=fix_facility.course_id, identifier="second", secret="second")
        now = tz_now()
        rows = []
        for facility_id in [fix_facility.pk, second_facility.pk]:
            event = deny_event_model.objects.create(
                facility_id=facility_id,
                event_id=uuid1(), created=now,
                deny_uuid=uuid1(),
                start=now - timedelta(hours=1),
                end=now + timedelta(hours=1),
                cidr_blocks=["192.168.123.32/27"],
            )
            row = most_recent_model.objects.create(
                deny_uuid=event.deny_uuid, end=event.end, event=event)
            rows.append((row, facility_id))

        executor = MigrationExecutor(connection)
        executor.migrate([migrate_to])
        for row, facility_id in rows:
            current = MostRecentDenyEvent.objects.get(pk=row.pk)
            assert current.facility_id == facility_id
            assert current.event_id == row.event_id
            assert current.deny_uuid == row.deny_uuid
            assert current.end == row.end

        # The migrated database must permit the same UUID in another facility,
        # but still reject duplicates within the original facility.
        other_facility = Facility.objects.create(
            course=fix_facility.course, identifier="other", secret="other")
        original_row, _ = rows[0]
        other_event = DenyEvent.objects.create(
            facility=other_facility, event_id=uuid1(), created=now,
            deny_uuid=original_row.deny_uuid, start=now, end=now,
            cidr_blocks=[],
        )
        MostRecentDenyEvent.objects.create(
            facility=other_facility, deny_uuid=other_event.deny_uuid,
            event=other_event, end=other_event.end)
        with transaction.atomic(), pytest.raises(IntegrityError):
            MostRecentDenyEvent.objects.create(
                facility=fix_facility, deny_uuid=original_row.deny_uuid,
                event_id=original_row.event_id, end=original_row.end)
    finally:
        MigrationExecutor(connection).migrate(latest)
