from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, connections, transaction
from django.test import SimpleTestCase, TestCase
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
    Meeting,
    MeetingAttendanceCode,
    User,
)


def make_meeting(starts_in: timedelta, length: timedelta = timedelta(hours=1)):
    starts_at = timezone.now() + starts_in
    return Meeting(semester_id="test", starts_at=starts_at, ends_at=starts_at + length)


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
