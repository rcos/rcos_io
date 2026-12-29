from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connections, transaction
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from explorer import app_settings as explorer_settings
from explorer.ee.db_connections.utils import (
    default_db_connection,
    default_db_connection_id,
)
from explorer.models import Query, QueryLog

from portal.models import (
    ATTENDANCE_CODE_GRACE_PERIOD,
    Enrollment,
    Meeting,
    MeetingAttendance,
    MeetingAttendanceCode,
    Semester,
    SmallGroup,
    User,
)


def make_meeting(
    starts_in: timedelta,
    length: timedelta = timedelta(hours=1),
    is_check_in_enabled: bool = False,
):
    starts_at = timezone.now() + starts_in
    return Meeting(
        semester_id="test",
        starts_at=starts_at,
        ends_at=starts_at + length,
        is_check_in_enabled=is_check_in_enabled,
    )


@override_settings(DEBUG=True, TIME_ZONE="America/New_York")
class MeetingTimeDisplayTests(SimpleTestCase):
    def render_meeting(self, start, end):
        meeting = Meeting(pk=1, semester_id="test", starts_at=start, ends_at=end)
        return render_to_string("portal/meetings/detail.html", {"meeting": meeting})

    def test_multi_day_meeting_shows_both_dates(self):
        start = datetime(2024, 10, 11, 22, tzinfo=UTC)
        html = self.render_meeting(start, start + timedelta(days=2))
        self.assertInHTML("Friday, 10/11, 6 p.m. -<br>Sunday, 10/13, 6 p.m.", html)

    def test_same_local_day_keeps_single_date_across_utc_midnight(self):
        start = datetime(2024, 10, 11, 23, tzinfo=UTC)
        html = self.render_meeting(start, start + timedelta(hours=2))
        self.assertInHTML("Friday, 10/11<br>7 p.m. - 9 p.m.", html)

    def test_overnight_meeting_on_one_utc_date(self):
        start = datetime(2024, 10, 12, 3, tzinfo=UTC)
        html = self.render_meeting(start, start + timedelta(hours=2))
        self.assertInHTML("Friday, 10/11, 11 p.m. -<br>Saturday, 10/12, 1 a.m.", html)

    def test_index_shows_ranges_for_ongoing_and_upcoming_meetings(self):
        template = "portal/meetings/index.html"
        start = datetime(2024, 10, 11, 22, tzinfo=UTC)
        meeting = Meeting(pk=1, semester_id="test", starts_at=start)
        for group in ("ongoing_meetings", "upcoming_meetings"):
            with self.subTest(group=group):
                meeting.ends_at = start + timedelta(days=2)
                html = render_to_string(template, {group: [meeting]})
                self.assertInHTML("Friday, 10/11, 6 p.m. - Sunday, 10/13, 6 p.m.", html)
                meeting.ends_at = start + timedelta(hours=1)
                html = render_to_string(template, {group: [meeting]})
                self.assertInHTML("Friday, 10/11 @ 6 p.m. - 7 p.m.", html)


class AttendanceCodeValidityTests(SimpleTestCase):
    def assert_accepts(self, meeting: Meeting, expected: bool):
        self.assertEqual(meeting.is_accepting_attendance_codes, expected)
        self.assertEqual(
            MeetingAttendanceCode(code="ABCDE", meeting=meeting).is_valid, expected
        )

    def test_not_accepted_before_meeting_starts(self):
        self.assert_accepts(make_meeting(starts_in=timedelta(minutes=5)), False)

    def test_accepted_during_meeting(self):
        self.assert_accepts(make_meeting(starts_in=-timedelta(minutes=5)), True)

    def test_accepted_during_grace_period_after_meeting_ends(self):
        meeting = make_meeting(
            starts_in=-(timedelta(hours=1) + ATTENDANCE_CODE_GRACE_PERIOD / 2)
        )
        self.assertTrue(meeting.is_over)
        self.assert_accepts(meeting, True)

    def test_not_accepted_after_grace_period(self):
        meeting = make_meeting(
            starts_in=-(
                timedelta(hours=1) + ATTENDANCE_CODE_GRACE_PERIOD + timedelta(minutes=1)
            )
        )
        self.assert_accepts(meeting, False)


class CheckInCodeValidityTests(SimpleTestCase):
    def is_valid(self, meeting: Meeting, kind: str) -> bool:
        return MeetingAttendanceCode(code="ABCDE", meeting=meeting, kind=kind).is_valid

    def test_check_in_code_never_valid_when_check_in_off(self):
        meeting = make_meeting(starts_in=-timedelta(minutes=5))
        self.assertFalse(self.is_valid(meeting, MeetingAttendanceCode.CHECK_IN))
        self.assertTrue(self.is_valid(meeting, MeetingAttendanceCode.CHECK_OUT))

    def test_check_in_code_valid_for_first_15_minutes(self):
        for minutes_in, expected in ((-1, False), (1, True), (14, True), (16, False)):
            with self.subTest(minutes_in=minutes_in):
                meeting = make_meeting(
                    starts_in=-timedelta(minutes=minutes_in), is_check_in_enabled=True
                )
                self.assertEqual(
                    self.is_valid(meeting, MeetingAttendanceCode.CHECK_IN), expected
                )

    def test_check_out_code_valid_from_10_minutes_before_end_until_grace_period(self):
        # One-hour meetings, so minute 50 is 10 minutes before the end
        for minutes_in, expected in (
            (5, False),
            (49, False),
            (51, True),
            (60 + 29, True),
            (60 + 31, False),
        ):
            with self.subTest(minutes_in=minutes_in):
                meeting = make_meeting(
                    starts_in=-timedelta(minutes=minutes_in), is_check_in_enabled=True
                )
                self.assertEqual(
                    self.is_valid(meeting, MeetingAttendanceCode.CHECK_OUT), expected
                )

    def test_released_check_out_code_valid_from_release_until_grace_period(self):
        meeting = make_meeting(
            starts_in=-timedelta(minutes=20), is_check_in_enabled=True
        )
        code = MeetingAttendanceCode(
            code="ABCDE", meeting=meeting, kind=MeetingAttendanceCode.CHECK_OUT
        )
        self.assertFalse(code.is_valid)
        code.released_at = timezone.now() + timedelta(minutes=1)
        self.assertFalse(code.is_valid)
        code.released_at = timezone.now() - timedelta(minutes=1)
        self.assertTrue(code.is_valid)
        # Other rooms' codes stay closed
        self.assertFalse(meeting.is_accepting_check_out_codes)

        meeting = make_meeting(
            starts_in=-(timedelta(hours=1) + ATTENDANCE_CODE_GRACE_PERIOD * 2),
            is_check_in_enabled=True,
        )
        code.meeting = meeting
        self.assertFalse(code.is_valid)

    def test_meeting_wide_release_opens_every_check_out_code(self):
        meeting = make_meeting(
            starts_in=-timedelta(minutes=20), is_check_in_enabled=True
        )
        meeting.check_out_released_at = timezone.now() - timedelta(minutes=1)
        self.assertTrue(meeting.is_accepting_check_out_codes)
        self.assertTrue(self.is_valid(meeting, MeetingAttendanceCode.CHECK_OUT))
        self.assertFalse(self.is_valid(meeting, MeetingAttendanceCode.CHECK_IN))


class AttendanceCreditTests(SimpleTestCase):
    def attendance(self, is_check_in_enabled=True, **kwargs):
        defaults = {"user_id": 1, "submitted_by_id": 1, "is_verified": True}
        return MeetingAttendance(
            meeting=make_meeting(
                starts_in=-timedelta(hours=2), is_check_in_enabled=is_check_in_enabled
            ),
            **{**defaults, **kwargs},
        )

    def test_full_credit_when_check_in_off(self):
        self.assertEqual(
            self.attendance(
                is_check_in_enabled=False, checked_out_at=timezone.now()
            ).credit,
            1,
        )

    def test_full_credit_for_both_codes(self):
        now = timezone.now()
        self.assertEqual(
            self.attendance(checked_in_at=now, checked_out_at=now).credit, 1
        )

    def test_half_credit_for_one_code(self):
        now = timezone.now()
        self.assertEqual(self.attendance(checked_in_at=now).credit, 0.5)
        self.assertEqual(self.attendance(checked_out_at=now).credit, 0.5)

    def test_full_credit_when_added_by_mentor(self):
        self.assertEqual(self.attendance(submitted_by_id=2).credit, 1)
        self.assertEqual(
            self.attendance(submitted_by_id=2, checked_in_at=timezone.now()).credit, 1
        )

    def test_no_credit_while_unverified(self):
        self.assertEqual(
            self.attendance(is_verified=False, checked_out_at=timezone.now()).credit, 0
        )


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class CheckInAttendanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.semester = Semester.objects.create(
            id="202609",
            name="Fall 2026",
            start_date=timezone.now().date() - timedelta(days=30),
            end_date=timezone.now().date() + timedelta(days=60),
        )
        # A set-up profile is required to submit attendance
        cls.student = User.objects.create_user(
            "student@rpi.edu",
            first_name="Stu",
            last_name="Dent",
            github_username="studentgh",
            discord_user_id="123",
        )
        cls.admin = User.objects.create_superuser("admin@rpi.edu", "pw")

    def make_meeting(self, minutes_in: int, is_check_in_enabled=True) -> Meeting:
        starts_at = timezone.now() - timedelta(minutes=minutes_in)
        return Meeting.objects.create(
            semester=self.semester,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=1),
            is_check_in_enabled=is_check_in_enabled,
            attendance_chance_verification_required=0,
        )

    def submit(self, meeting: Meeting, kind: str):
        code = MeetingAttendanceCode.objects.create(
            code=f"{kind.upper()}{meeting.pk}", meeting=meeting, kind=kind
        )
        self.client.force_login(self.student)
        return self.client.post(reverse("submit_attendance"), {"code": code.code})

    def move(self, meeting: Meeting, minutes_in: int):
        meeting.starts_at = timezone.now() - timedelta(minutes=minutes_in)
        meeting.ends_at = meeting.starts_at + timedelta(hours=1)
        meeting.save()

    def get_attendance(self, meeting) -> MeetingAttendance | None:
        return MeetingAttendance.objects.filter(
            meeting=meeting, user=self.student
        ).first()

    def test_both_codes_record_both_times_on_one_record_for_full_credit(self):
        meeting = self.make_meeting(minutes_in=5)
        self.submit(meeting, MeetingAttendanceCode.CHECK_IN)
        self.assertEqual(self.get_attendance(meeting).credit, 0.5)

        self.move(meeting, minutes_in=55)
        self.submit(meeting, MeetingAttendanceCode.CHECK_OUT)

        attendance = self.get_attendance(meeting)
        self.assertIsNotNone(attendance.checked_in_at)
        self.assertIsNotNone(attendance.checked_out_at)
        self.assertEqual(attendance.credit, 1)
        self.assertEqual(MeetingAttendance.objects.filter(meeting=meeting).count(), 1)

    def test_late_check_in_rejected_with_clear_error(self):
        meeting = self.make_meeting(minutes_in=20)
        response = self.submit(meeting, MeetingAttendanceCode.CHECK_IN)
        self.assertIsNone(self.get_attendance(meeting))
        self.assertIn(
            "Check-in closed 15 minutes after the meeting started",
            " ".join(str(m) for m in get_messages(response.wsgi_request)),
        )

    def test_early_check_out_rejected(self):
        meeting = self.make_meeting(minutes_in=20)
        response = self.submit(meeting, MeetingAttendanceCode.CHECK_OUT)
        self.assertIsNone(self.get_attendance(meeting))
        self.assertIn(
            "only accepted from 10 minutes before the meeting ends",
            " ".join(str(m) for m in get_messages(response.wsgi_request)),
        )

    def test_check_out_only_is_half_credit(self):
        meeting = self.make_meeting(minutes_in=55)
        self.submit(meeting, MeetingAttendanceCode.CHECK_OUT)
        attendance = self.get_attendance(meeting)
        self.assertIsNone(attendance.checked_in_at)
        self.assertEqual(attendance.credit, 0.5)

    def test_check_in_off_behaves_as_before(self):
        meeting = self.make_meeting(minutes_in=5, is_check_in_enabled=False)
        self.submit(meeting, MeetingAttendanceCode.CHECK_OUT)
        self.assertEqual(self.get_attendance(meeting).credit, 1)

    def test_repeat_submission_rejected(self):
        meeting = self.make_meeting(minutes_in=5)
        self.submit(meeting, MeetingAttendanceCode.CHECK_IN)
        checked_in_at = self.get_attendance(meeting).checked_in_at
        self.client.post(
            reverse("submit_attendance"), {"code": f"CHECK_IN{meeting.pk}"}
        )
        self.assertEqual(self.get_attendance(meeting).checked_in_at, checked_in_at)

    def test_mentor_manual_add_gives_full_credit(self):
        meeting = self.make_meeting(minutes_in=5)
        self.submit(meeting, MeetingAttendanceCode.CHECK_IN)
        self.client.force_login(self.admin)
        self.client.post(
            reverse("verify_attendance"),
            {"meeting": meeting.pk, "rcs_id": self.student.rcs_id, "action": "accept"},
        )
        self.assertEqual(self.get_attendance(meeting).credit, 1)

    def test_attendance_ratio_and_user_totals_are_weighted(self):
        meeting = self.make_meeting(minutes_in=55)
        meeting.type = Meeting.LARGE_GROUP
        meeting.save()
        self.submit(meeting, MeetingAttendanceCode.CHECK_OUT)

        data = meeting.get_attendance_data()
        self.assertEqual(data["attendance_credit"], 0.5)

        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("user_attendance", args=[self.student.pk]),
            {"semester": self.semester.pk},
        )
        self.assertEqual(response.context["group_meetings_attended"], 0.5)

        response = self.client.get(
            reverse("export_meeting_attendance", args=[meeting.pk])
        )
        self.assertIn(f"{self.student.rcs_id},", response.content.decode())
        self.assertIn(",0.5,0.5", response.content.decode())

    def test_check_out_code_hidden_until_check_out_opens(self):
        meeting = self.make_meeting(minutes_in=20)
        self.client.force_login(self.admin)
        response = self.client.get(meeting.get_absolute_url())
        self.assertIsNone(response.context["code"])
        self.assertNotIn("check_in_code", response.context)
        self.assertFalse(
            meeting.attendance_codes.filter(
                kind=MeetingAttendanceCode.CHECK_OUT
            ).exists()
        )

    def test_extend_refused_once_check_in_closed(self):
        meeting = self.make_meeting(minutes_in=55)
        ends_at = meeting.ends_at
        self.client.force_login(self.admin)
        self.client.post(reverse("extend_meeting", args=[meeting.pk]))
        meeting.refresh_from_db()
        self.assertEqual(meeting.ends_at, ends_at)

    def test_check_in_setting_locked_once_attendance_submitted(self):
        meeting = self.make_meeting(minutes_in=5, is_check_in_enabled=False)
        self.submit(meeting, MeetingAttendanceCode.CHECK_OUT)
        meeting.is_check_in_enabled = True
        with self.assertRaises(ValidationError):
            meeting.clean()

    def test_mentor_sees_each_code_in_its_window_and_attendee_times(self):
        meeting = self.make_meeting(minutes_in=5)
        self.submit(meeting, MeetingAttendanceCode.CHECK_IN)
        self.client.force_login(self.admin)

        response = self.client.get(meeting.get_absolute_url())
        self.assertIsNotNone(response.context["check_in_code"])
        self.assertIsNone(response.context["code"])
        self.assertContains(response, "Check-in Code")
        self.assertContains(response, "Half credit")

        self.move(meeting, minutes_in=55)
        response = self.client.get(meeting.get_absolute_url())
        self.assertIsNotNone(response.context["code"])
        self.assertContains(response, "Check-out Code")
        self.assertContains(response, "In: ")


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class ReleaseCheckOutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.semester = Semester.objects.create(
            id="202609",
            name="Fall 2026",
            start_date=timezone.now().date() - timedelta(days=30),
            end_date=timezone.now().date() + timedelta(days=60),
        )
        cls.admin = User.objects.create_superuser("admin@rpi.edu", "pw")
        cls.mentor = User.objects.create_user("mentor@rpi.edu")
        cls.other_mentor = User.objects.create_user("other@rpi.edu")
        cls.student = User.objects.create_user(
            "student@rpi.edu",
            first_name="Stu",
            last_name="Dent",
            github_username="studentgh",
            discord_user_id="123",
        )
        for user in (cls.mentor, cls.other_mentor):
            Enrollment.objects.create(user=user, semester=cls.semester, is_mentor=True)
        cls.group = SmallGroup.objects.create(semester=cls.semester, name="A")
        cls.group.mentors.add(cls.mentor)
        cls.other_group = SmallGroup.objects.create(semester=cls.semester, name="B")
        cls.other_group.mentors.add(cls.other_mentor)

    def setUp(self):
        # 20 minutes in: check-in has closed and check-out normally opens at minute 50
        starts_at = timezone.now() - timedelta(minutes=20)
        self.meeting = Meeting.objects.create(
            semester=self.semester,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=1),
            is_check_in_enabled=True,
            attendance_chance_verification_required=0,
        )

    def release(self, user, small_group=None, scope=None):
        self.client.force_login(user)
        data = {}
        if small_group:
            data["small_group"] = small_group.pk
        if scope:
            data["scope"] = scope
        return self.client.post(
            reverse("release_check_out", args=[self.meeting.pk]), data
        )

    def shown_code(self, user, small_group=None):
        self.client.force_login(user)
        url = self.meeting.get_absolute_url()
        if small_group:
            url += f"?small_group={small_group.pk}"
        return self.client.get(url).context["code"]

    def test_mentor_releases_only_their_rooms_code(self):
        self.assertIsNone(self.shown_code(self.mentor, self.group))
        response = self.release(self.mentor, self.group)
        self.assertEqual(response.status_code, 302)

        code = self.shown_code(self.mentor, self.group)
        self.assertIsNotNone(code)
        self.assertEqual(code.kind, MeetingAttendanceCode.CHECK_OUT)
        self.assertTrue(MeetingAttendanceCode.objects.get(pk=code.pk).is_valid)
        self.assertIsNone(self.shown_code(self.other_mentor, self.other_group))
        self.assertIsNone(self.shown_code(self.admin))

    def test_mentor_sees_release_button_before_check_out_opens(self):
        self.client.force_login(self.mentor)
        response = self.client.get(
            self.meeting.get_absolute_url() + f"?small_group={self.group.pk}"
        )
        self.assertTrue(response.context["can_release_check_out"])
        self.assertFalse(response.context["can_release_check_out_for_all"])
        self.assertContains(response, "Release check-out for A")

    def test_mentor_cannot_release_other_rooms_or_everyone(self):
        self.assertEqual(self.release(self.mentor, self.other_group).status_code, 403)
        self.assertEqual(self.release(self.mentor).status_code, 403)
        self.assertEqual(self.release(self.mentor, scope="all").status_code, 403)
        self.assertFalse(
            MeetingAttendanceCode.objects.exclude(released_at=None).exists()
        )
        self.meeting.refresh_from_db()
        self.assertIsNone(self.meeting.check_out_released_at)

    def test_host_releases_all_students_code_but_not_rooms(self):
        host = User.objects.create_user("host@rpi.edu")
        self.meeting.host = host
        self.meeting.save()
        self.assertEqual(self.release(host, self.group).status_code, 403)
        self.assertEqual(self.release(host, scope="all").status_code, 403)
        self.assertIsNone(self.shown_code(host))
        self.assertEqual(self.release(host).status_code, 302)
        self.assertIsNotNone(self.shown_code(host))
        self.assertIsNone(self.shown_code(self.mentor, self.group))

    def test_admin_releases_a_room(self):
        self.release(self.admin, self.other_group)
        self.assertIsNotNone(self.shown_code(self.other_mentor, self.other_group))
        self.assertIsNone(self.shown_code(self.mentor, self.group))

    def test_admin_releases_every_room_and_students_can_check_out(self):
        self.release(self.admin, scope="all")
        self.assertIsNotNone(self.shown_code(self.mentor, self.group))
        self.assertIsNotNone(self.shown_code(self.other_mentor, self.other_group))
        code = self.shown_code(self.admin)
        self.assertIsNotNone(code)

        self.client.force_login(self.student)
        self.client.post(reverse("submit_attendance"), {"code": code.code})
        attendance = MeetingAttendance.objects.get(
            meeting=self.meeting, user=self.student
        )
        self.assertIsNotNone(attendance.checked_out_at)

    def test_cannot_release_before_meeting_starts(self):
        self.meeting.starts_at = timezone.now() + timedelta(minutes=5)
        self.meeting.ends_at = self.meeting.starts_at + timedelta(hours=1)
        self.meeting.save()
        self.release(self.admin, scope="all")
        self.meeting.refresh_from_db()
        self.assertIsNone(self.meeting.check_out_released_at)


class ExplorerTestCase(TestCase):
    """SQL Explorer runs on the "readonly" alias, which points at the test DB as the
    SELECT-only role. Grant that role read access before the test transaction opens."""

    databases = {"default", "readonly"}

    @classmethod
    def setUpClass(cls):
        role = connections["default"].ops.quote_name(
            settings.DATABASES["readonly"]["USER"]
        )
        with connections["default"].cursor() as cursor:
            cursor.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}")
        super().setUpClass()

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser("admin@example.com", "pw")
        cls.staff = User.objects.create_user("staff@example.com", is_staff=True)
        cls.member = User.objects.create_user("member@example.com")
        cls.query = Query.objects.create(
            title="Numbers", sql="SELECT n FROM generate_series(1, 1500) AS n"
        )


class ExplorerAccessTests(ExplorerTestCase):
    def urls(self):
        return [
            reverse("explorer_index"),
            reverse("explorer_playground"),
            reverse("explorer_logs"),
            reverse("explorer_schema", args=[default_db_connection_id()]),
            reverse("query_create"),
            reverse("query_detail", args=[self.query.id]),
            reverse("download_query", args=[self.query.id]),
            reverse("explorer_upload_create"),
        ]

    def test_reachable_under_admin(self):
        self.assertEqual(reverse("explorer_index"), "/admin/explorer/")
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("explorer_index")).status_code, 200)

    def test_anonymous_redirected_to_login(self):
        for url in self.urls():
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.url.startswith("/auth/login/"))

    def test_non_admins_forbidden(self):
        for user in (self.member, self.staff):
            self.client.force_login(user)
            for url in self.urls():
                with self.subTest(user=user.email, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)

    def test_admins_cannot_manage_connections(self):
        self.client.force_login(self.admin)
        for url in (
            reverse("explorer_connections"),
            reverse("explorer_connection_create"),
            reverse("explorer_connection_validate"),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)


class ExplorerReadOnlyConnectionTests(ExplorerTestCase):
    def test_explorer_uses_readonly_connection(self):
        self.assertEqual(default_db_connection().alias, "readonly")
        self.assertIs(
            default_db_connection().as_django_connection(), connections["readonly"]
        )

    def test_select_works(self):
        with connections["readonly"].cursor() as cursor:
            cursor.execute("SELECT count(*) FROM portal_user")
            self.assertIsNotNone(cursor.fetchone())

    def assert_fails_in_db(self, sql):
        # Executed directly on the connection, so Explorer's keyword blacklist is bypassed
        with self.assertRaises(DatabaseError):
            with transaction.atomic(using="readonly"):
                with connections["readonly"].cursor() as cursor:
                    cursor.execute(sql)

    def test_insert_fails(self):
        self.assert_fails_in_db(
            "INSERT INTO explorer_query (title, sql, description, created_at, last_run_date, snapshot, connection, few_shot) "
            "VALUES ('x', 'SELECT 1', '', now(), now(), false, '', false)"
        )

    def test_update_fails(self):
        self.assert_fails_in_db("UPDATE portal_user SET is_superuser = true")

    def test_delete_fails(self):
        self.assert_fails_in_db("DELETE FROM portal_user")

    def test_drop_fails(self):
        self.assert_fails_in_db("DROP TABLE explorer_query")

    def test_long_query_cancelled_and_error_shown(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("explorer_playground"), {"sql": "SELECT pg_sleep(15)"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("statement timeout", response.context["error"])
        self.assertContains(response, "statement timeout")


class ExplorerResultsTests(ExplorerTestCase):
    def test_display_capped_at_1000_rows(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("query_detail", args=[self.query.id]))
        self.assertEqual(len(response.context["data"]), 1000)
        self.assertEqual(response.context["total_rows"], 1500)

    def test_csv_export_has_full_result(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("download_query", args=[self.query.id]), {"format": "csv"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        lines = response.content.decode().strip().splitlines()
        self.assertEqual(len(lines), 1 + 1500)  # header + every row

    def test_query_run_logged_with_user_and_time(self):
        self.client.force_login(self.admin)
        self.client.get(reverse("query_detail", args=[self.query.id]))
        log = QueryLog.objects.get(query=self.query)
        self.assertEqual(log.run_by_user, self.admin)
        self.assertIsNotNone(log.run_at)
        self.assertTrue(log.success)

    def test_ai_assistant_and_uploads_disabled(self):
        self.assertFalse(explorer_settings.has_assistant())
        self.assertFalse(explorer_settings.user_uploads_enabled())
        self.assertFalse(explorer_settings.EXPLORER_ENABLE_ANONYMOUS_STATS)
