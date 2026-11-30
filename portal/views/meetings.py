import csv
import logging
import random
import re
import string
from datetime import timedelta
from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.cache import cache
from django.db import IntegrityError
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import DetailView
from django.views.generic.edit import FormView
from sentry_sdk import capture_exception, capture_message

from portal.checks import CheckUserCanScheduleWorkshop
from portal.forms import SubmitAttendanceForm, WorkshopCreateForm
from portal.views import UserRequiresSetupMixin, render_check_failure
from portal.views.admin import is_admin

from ..models import (
    Meeting,
    MeetingAttendance,
    MeetingAttendanceCode,
    Semester,
    SmallGroup,
    User,
)

logger = logging.getLogger(__name__)


def generate_code(code_length: int = 5):
    """Generates & returns a new attendance code."""
    code = ""

    for _ in range(code_length):
        code += random.choice(string.ascii_uppercase)

    return code


def user_can_manage_attendance(user: User, meeting: Meeting) -> bool:
    """Whether a user can view attendance codes and add/verify/remove attendances for a meeting."""
    if not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    # Meeting hosts can manage attendance
    if meeting.host_id is not None and meeting.host_id == user.pk:
        return True

    enrollment = user.enrollments.filter(semester_id=meeting.semester_id).first()
    if not enrollment:
        return False

    if enrollment.is_faculty_advisor or enrollment.is_coordinator:
        return True

    # Mentors can manage general meeting attendance except mentor and coordinator meetings
    return enrollment.is_mentor and meeting.type not in (
        Meeting.MENTOR,
        Meeting.COORDINATOR,
    )


def get_or_create_attendance_code(
    meeting: Meeting, small_group: SmallGroup | None, kind: str
) -> MeetingAttendanceCode:
    """The meeting's attendance code of a kind for a small group (or for everyone when
    small_group is None), generating it if it doesn't exist yet."""
    code_query: dict[str, Any] = {"kind": kind}
    if small_group:
        code_query["small_group"] = small_group
    else:
        code_query["small_group__isnull"] = True
    try:
        # Codes are primary keys shared across all meetings, so a newly
        # generated code can collide with an existing one. Retry with a new code.
        for attempt in range(5):
            try:
                code, _ = meeting.attendance_codes.get_or_create(
                    **code_query,
                    defaults={"code": generate_code(), "small_group": small_group},
                )
                break
            except IntegrityError:
                if attempt == 4:
                    raise
    except MeetingAttendanceCode.MultipleObjectsReturned as err:
        logger.warning(
            f"Two or more global attendance codes found for meeting {meeting.pk}"
        )
        capture_exception(err)

        code = meeting.attendance_codes.filter(**code_query).order_by("code").first()
    return code


def attendance_code_cache_key(
    meeting: Meeting, small_group: SmallGroup | None, kind: str
) -> str:
    return f"attendance_codes:{meeting.pk}:{small_group.pk if small_group else 'none'}:{kind}"


def get_cached_attendance_code(
    meeting: Meeting, small_group: SmallGroup | None, kind: str
) -> MeetingAttendanceCode:
    return cache.get_or_set(
        attendance_code_cache_key(meeting, small_group, kind),
        default=lambda: get_or_create_attendance_code(meeting, small_group, kind),
        timeout=60 * 30,
    )


def user_can_release_check_out(
    user: User, meeting: Meeting, small_group: SmallGroup | None
) -> bool:
    """Whether a user can open a check-out code early when a meeting ends before its
    scheduled end: admins for any room, a Small Group's Mentors for their room, and
    the meeting host for the code shared by everyone."""
    if not user_can_manage_attendance(user, meeting):
        return False
    if user.is_superuser:
        return True
    if small_group is not None:
        return small_group.mentors.filter(pk=user.pk).exists()
    return meeting.host_id is not None and meeting.host_id == user.pk


def meeting_to_event(meeting: Meeting) -> dict[str, Any]:
    """Maps a Meeting database object to a dictionary in FullcalendarJS format."""
    return {
        "id": meeting.id,
        "title": meeting.display_name,
        "start": meeting.starts_at,
        "end": meeting.ends_at,
        "url": meeting.get_absolute_url(),
        "color": meeting.color,
    }


def meetings_index(request: HttpRequest) -> HttpResponse:
    now = timezone.now()
    active_semester = Semester.get_active()

    ongoing_meetings = (
        Meeting.get_user_queryset(request.user)
        .filter(starts_at__lte=now)
        .filter(ends_at__gte=now)
        .order_by("starts_at")
        .select_related("room", "host")[:3]
    )

    ongoing_meeting = None
    if len(ongoing_meetings) > 0:
        ongoing_meeting = ongoing_meetings[0]

    upcoming_meetings = (
        Meeting.get_user_queryset(request.user)
        .filter(starts_at__gte=now)
        .order_by("starts_at")
        .prefetch_related()
        .select_related("room", "host")[:3]
    )

    next_meeting = None
    if len(upcoming_meetings) > 0:
        next_meeting = upcoming_meetings[0]

    return TemplateResponse(
        request,
        "portal/meetings/index.html",
        {
            "ongoing_meetings": ongoing_meetings,
            "ongoing_meeting": ongoing_meeting,
            "upcoming_meetings": upcoming_meetings,
            "next_meeting": next_meeting,
            "is_enrolled": request.user.enrollments.filter(
                semester=active_semester
            ).exists()
            if request.user.is_authenticated
            else False,
            "can_schedule_workshops_check": CheckUserCanScheduleWorkshop().check(
                request.user, active_semester
            ),
        },
    )


class MeetingDetailView(DetailView):
    object: Meeting
    small_group: SmallGroup | None
    template_name = "portal/meetings/detail.html"
    model = Meeting
    context_object_name = "meeting"

    def can_manage_attendance(self):
        return user_can_manage_attendance(self.request.user, self.object)

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)

        # Check attendance status
        if self.request.user.is_authenticated and self.request.user.is_rpi:
            try:
                data["user_attendance"] = MeetingAttendance.objects.get(
                    meeting=self.object, user=self.request.user
                )
            except MeetingAttendance.DoesNotExist:
                data["user_attendance"] = None

            user_attendance = data["user_attendance"]
            data["can_submit_attendance"] = (
                self.object.is_accepting_attendance_codes
                and (
                    user_attendance is None
                    # With check-in, a student who only checked in still has to check out
                    or (
                        self.object.is_check_in_enabled
                        and user_attendance.submitted_by_id == user_attendance.user_id
                        and user_attendance.checked_out_at is None
                    )
                )
            )
            data["submit_attendance_form"] = SubmitAttendanceForm()
        else:
            data["submit_attendance_form"] = None

        data["can_manage_attendance"] = False

        if self.can_manage_attendance():
            data["can_manage_attendance"] = True

            if self.request.user.is_superuser:
                data["small_groups"] = SmallGroup.objects.filter(
                    semester_id=self.object.semester_id
                )
            else:
                data["small_groups"] = self.request.user.mentored_small_groups.filter(
                    semester_id=self.object.semester_id
                )

            small_group_pk = self.request.GET.get("small_group")
            small_group = None
            if small_group_pk:
                try:
                    small_group = data["small_groups"].get(pk=int(small_group_pk))
                except (ValueError, SmallGroup.DoesNotExist) as err:
                    raise Http404("Small Group not found") from err
                data["target_small_group"] = small_group

            # With check-in, each code is only shown while it is accepted, so students
            # can't note the check-out code at the start and leave.
            code = None
            if self.object.is_check_in_enabled:
                if self.object.is_accepting_check_in_codes:
                    data["check_in_code"] = get_cached_attendance_code(
                        self.object, small_group, MeetingAttendanceCode.CHECK_IN
                    )
                # A Mentor or admin may have released this room's check-out code early
                # (the meeting ended before its scheduled end). Look it up without
                # creating it, so the code doesn't exist before it can be shown.
                released_at = (
                    self.object.attendance_codes.filter(
                        kind=MeetingAttendanceCode.CHECK_OUT,
                        **(
                            {"small_group": small_group}
                            if small_group
                            else {"small_group__isnull": True}
                        ),
                    )
                    .exclude(released_at=None)
                    .values_list("released_at", flat=True)
                    .first()
                )
                if self.object.is_check_out_open(released_at):
                    code = get_cached_attendance_code(
                        self.object, small_group, MeetingAttendanceCode.CHECK_OUT
                    )
                elif self.object.is_accepting_attendance_codes:
                    data["can_release_check_out"] = user_can_release_check_out(
                        self.request.user, self.object, small_group
                    )
                    data["can_release_check_out_for_all"] = (
                        self.request.user.is_superuser
                    )
                data["check_out_opens_at"] = self.object.check_out_opens_at(released_at)
            elif self.object.is_accepting_check_out_codes:
                code = get_cached_attendance_code(
                    self.object, small_group, MeetingAttendanceCode.CHECK_OUT
                )

            data["code"] = code

            if self.request.user.is_superuser:
                data["small_group_attendance_ratios"] = cache.get_or_set(
                    f"small_group_attendance_ratios:{self.object.pk}",
                    self.object.get_small_group_attendance_ratios,
                    60 * 30,
                )

            data = {
                **data,
                **self.object.get_attendance_data(small_group),
            }

        return data


def meetings_api(request: HttpRequest) -> HttpResponse:
    start, end = request.GET.get("start"), request.GET.get("end")

    meetings = Meeting.get_user_queryset(request.user).filter(
        starts_at__range=[start, end]
    )

    events = list(map(meeting_to_event, meetings))
    return JsonResponse(events, safe=False)


class SubmitAttendanceFormView(LoginRequiredMixin, UserRequiresSetupMixin, FormView):
    template_name = "portal/meetings/attendance/submit.html"
    form_class = SubmitAttendanceForm
    success_url = "/meetings"

    def form_valid(self, form: SubmitAttendanceForm):
        code = form.cleaned_data["code"]
        user = self.request.user

        # Search for attendance code. Generated codes are uppercase, so an exact
        # match on the uppercased input can use the primary key index. Fall back
        # to a case-insensitive match for any codes entered by hand in the admin.
        codes = MeetingAttendanceCode.objects.select_related("meeting", "small_group")
        try:
            meeting_attendance_code = codes.get(pk=code.strip().upper())
        except MeetingAttendanceCode.DoesNotExist:
            meeting_attendance_code = codes.filter(pk__iexact=code.strip()).first()
        if meeting_attendance_code is None:
            messages.error(
                self.request,
                "Attendance code not recognized. Your attendance was not recorded.",
            )
            return super().form_valid(form)

        meeting = meeting_attendance_code.meeting
        is_check_in = meeting_attendance_code.kind == MeetingAttendanceCode.CHECK_IN

        if not meeting_attendance_code.is_valid:
            if (
                is_check_in
                and meeting.is_check_in_enabled
                and meeting.is_accepting_attendance_codes
            ):
                error = "Check-in closed 15 minutes after the meeting started. You can still submit the check-out code at the end of the meeting for half credit."
            elif not is_check_in and meeting.is_check_in_enabled and meeting.is_ongoing:
                error = "The check-out code is only accepted from 10 minutes before the meeting ends, or once your Mentor opens it."
            else:
                error = "That attendance code is not currently valid."
            messages.error(self.request, error + " Your attendance was not recorded.")
            return redirect(meeting.get_absolute_url())

        # Confirm user is in small group if it is for a small group
        if (
            meeting_attendance_code.small_group
            and not meeting_attendance_code.small_group.has_user(user)
        ):
            messages.warning(
                self.request,
                "That is not your Small Group's attendance code... Nice try. If we're wrong about this, let your Mentor know immediately!",
            )
            capture_message(
                f"User {self.request.user} submitted attendance code {meeting_attendance_code} for meeting {meeting} from wrong Small Group"
            )
            return redirect(reverse("submit_attendance"))

        user.enrollments.get_or_create(semester_id=meeting.semester_id)

        timestamp_field = "checked_in_at" if is_check_in else "checked_out_at"
        attendance = MeetingAttendance.objects.filter(
            meeting=meeting, user=user
        ).first()
        if attendance:
            # With check-in, the second code completes the same attendance record.
            # Anything else is a repeat submission.
            if (
                not meeting.is_check_in_enabled
                or attendance.submitted_by_id != user.pk
                or getattr(attendance, timestamp_field) is not None
            ):
                messages.warning(
                    self.request,
                    "You've already submitted attendance for this meeting!",
                )
                return redirect(reverse("submit_attendance"))

            setattr(attendance, timestamp_field, timezone.now())
            attendance.save(update_fields=[timestamp_field, "updated_at"])
        else:
            attendance = MeetingAttendance(
                meeting=meeting,
                user=user,
                submitted_by=self.request.user,
                is_verified=random.random()
                > meeting.attendance_chance_verification_required,
                **{timestamp_field: timezone.now()},
            )

            # If the user has previously failed verification, require verification
            # until they get explicitly verified.
            # This cache key is cleared when a Mentor verifies them.
            if cache.has_key(f"failed-verification:{user.pk}"):
                attendance.is_verified = False

            try:
                attendance.save()
            except IntegrityError:
                messages.warning(
                    self.request,
                    "You've already submitted attendance for this meeting!",
                )
                return redirect(reverse("submit_attendance"))

        if not attendance.is_verified:
            messages.warning(
                self.request,
                f"VERIFICATION REQUIRED! Contact your Small Group Mentor to verify your attendance at {meeting}.",
            )
        elif not meeting.is_check_in_enabled or attendance.credit == 1:
            messages.success(
                self.request,
                f"Your attendance at {meeting} has been recorded!",
            )
        elif is_check_in:
            messages.success(
                self.request,
                f"You're checked in for {meeting}! Submit the check-out code at the end of the meeting for full credit.",
            )
        else:
            messages.success(
                self.request,
                f"You're checked out of {meeting}. You didn't check in, so this counts for half credit.",
            )

        return redirect(meeting.get_absolute_url())


MEETING_EXTENSION = timedelta(minutes=15)


@login_required
@require_POST
def extend_meeting(request: HttpRequest, pk: Any) -> HttpResponse:
    """Pushes a meeting's end time back so its attendance codes stay open longer."""
    meeting: Meeting = get_object_or_404(Meeting, pk=pk)

    if not user_can_manage_attendance(request.user, meeting):
        return HttpResponseForbidden("You cannot extend this meeting.")

    if not meeting.is_accepting_attendance_codes:
        messages.error(request, "This meeting is no longer accepting attendance codes.")
        return redirect(meeting.get_absolute_url())

    # Extending moves the check-out window, which would close it again once it has opened
    if meeting.is_check_in_enabled and not meeting.is_accepting_check_in_codes:
        messages.error(
            request,
            "Meetings with check-in can only be extended while check-in is open.",
        )
        return redirect(meeting.get_absolute_url())

    # Extend from now if the meeting already ended (codes still in grace period),
    # otherwise from the current end time.
    meeting.ends_at = max(meeting.ends_at, timezone.now()) + MEETING_EXTENSION
    meeting.save(update_fields=["ends_at", "updated_at"])

    messages.success(
        request,
        f"Meeting extended. It now ends at {timezone.localtime(meeting.ends_at):%-I:%M %p}.",
    )
    small_group = request.POST.get("small_group", "")
    url = meeting.get_absolute_url()
    if small_group.isdigit():
        url += f"?small_group={small_group}"
    return redirect(url + "#attendance-hero")


@login_required
@require_POST
def release_check_out(request: HttpRequest, pk: Any) -> HttpResponse:
    """Opens a meeting's check-out code early, for when the meeting ends before its
    scheduled end time. Releases one room's code, or with scope=all (admins only)
    every code for the meeting."""
    meeting: Meeting = get_object_or_404(Meeting, pk=pk)

    small_group = None
    small_group_pk = request.POST.get("small_group", "")
    if small_group_pk.isdigit():
        small_group = get_object_or_404(
            SmallGroup, pk=small_group_pk, semester_id=meeting.semester_id
        )

    url = meeting.get_absolute_url()
    if small_group:
        url += f"?small_group={small_group.pk}"
    url += "#attendance-hero"

    release_all = request.POST.get("scope") == "all"
    if release_all:
        if not request.user.is_superuser:
            return HttpResponseForbidden(
                "Only admins can release check-out for every room."
            )
    elif not user_can_release_check_out(request.user, meeting, small_group):
        return HttpResponseForbidden("You cannot release this check-out code.")

    if not meeting.is_check_in_enabled:
        messages.error(
            request, "This meeting doesn't use check-in and check-out codes."
        )
        return redirect(url)
    if not meeting.is_accepting_attendance_codes:
        messages.error(
            request,
            "Check-out can only be released while the meeting is running.",
        )
        return redirect(url)

    now = timezone.now()
    if release_all:
        if meeting.is_accepting_check_out_codes:
            messages.info(request, "Check-out is already open for every room.")
            return redirect(url)
        meeting.check_out_released_at = now
        meeting.save(update_fields=["check_out_released_at", "updated_at"])
        messages.success(request, "Check-out code released for every room.")
        return redirect(url)

    code = get_or_create_attendance_code(
        meeting, small_group, MeetingAttendanceCode.CHECK_OUT
    )
    if meeting.is_check_out_open(code.released_at):
        messages.info(request, "The check-out code is already open.")
        return redirect(url)
    code.released_at = now
    code.save(update_fields=["released_at", "updated_at"])
    # The meeting page caches codes, so drop this one to show it released
    cache.delete(
        attendance_code_cache_key(meeting, small_group, MeetingAttendanceCode.CHECK_OUT)
    )
    messages.success(
        request,
        f"Check-out code released for {small_group or 'All Students'}.",
    )
    return redirect(url)


@login_required
def manually_add_or_verify_attendance(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        meeting: Meeting = get_object_or_404(Meeting, pk=request.POST.get("meeting"))
        small_group_id = request.POST.get("small_group", "")
        if not small_group_id.isdigit():
            small_group_id = None

        # Only allow Mentors or above AND meeting hosts to add/verify attendances
        if not user_can_manage_attendance(request.user, meeting):
            messages.error(
                request,
                "You must be an enrolled Faculty Advisor/Coordinator/Mentor or the meeting host to perform this action.",
            )
            return redirect(reverse("meetings_detail", args=(meeting.pk,)))

        action = request.POST.get("action", "accept")

        if action not in ["accept", "deny", "delete"]:
            messages.error(request, "Action not understood.")
            return redirect(reverse("meetings_detail", args=(meeting.pk,)))

        user_ids = [
            s.strip()
            for s in re.split(r",|;|\s", request.POST.get("user", ""))
            if s.strip()
        ]

        # Split RCS IDs on whitespaces, commands, semicolons, and remove parentheses
        rcs_ids = [
            re.sub(r"\(|\)", "", s.strip()).removesuffix("@rpi.edu")
            for s in re.split(r",|;|\s", request.POST.get("rcs_id", ""))
            if s.strip()
        ]

        if not user_ids and not rcs_ids:
            messages.warning(request, "You did not enter a user ID or RCS ID!")
            return redirect(reverse("meetings_detail", args=(meeting.pk,)))

        if user_ids:
            users = User.objects.filter(pk__in=user_ids)
        else:
            users = User.objects.filter(rcs_id__in=rcs_ids)

        for user in users:
            user.enrollments.get_or_create(semester_id=meeting.semester_id)

            if action == "accept":
                try:
                    attendance = MeetingAttendance.objects.get(
                        user=user, meeting=meeting
                    )
                    if not attendance.is_verified:
                        attendance.is_verified = True
                        attendance.save()

                        # Clear the cache of any record of this person previously failing verification
                        cache.delete(f"failed-verification:{user.pk}")
                        messages.success(request, f"Verified attendance for {user}!")
                    if rcs_ids and attendance.credit < 1:
                        # Manually adding a student who only submitted one of the
                        # check-in/check-out codes gives them full credit.
                        attendance.submitted_by = request.user
                        attendance.save(update_fields=["submitted_by", "updated_at"])
                        messages.success(
                            request, f"Gave full attendance credit to {user}!"
                        )
                except MeetingAttendance.DoesNotExist:
                    attendance = MeetingAttendance(
                        meeting=meeting,
                        user=user,
                        is_verified=True,
                        submitted_by=request.user,
                    )
                    attendance.save()
                    messages.success(request, f"Added attendance for {user}!")

                # Submit attendance for submitter themselves
                try:
                    MeetingAttendance(
                        user=request.user, meeting=meeting, submitted_by=request.user
                    ).save()

                except IntegrityError:
                    pass
            elif action == "deny":
                cache.set(
                    f"failed-verification:{user.pk}", 1, 60 * 60 * 24 * 30 * 3
                )  # 3 months
                MeetingAttendance.objects.filter(user=user, meeting=meeting).delete()
                messages.success(request, f"Denied attendance verification for {user}!")
            elif action == "delete":
                MeetingAttendance.objects.filter(user=user, meeting=meeting).delete()
                messages.success(request, f"Removed attendance for {user}!")

        return redirect(
            reverse("meetings_detail", args=(meeting.pk,))
            + ("?small_group=" + small_group_id if small_group_id else "")
            + "#attendance"
        )

    return redirect(reverse("meetings_index"))


@login_required
def user_attendance(request: HttpRequest, pk: Any) -> HttpResponse:
    target_user = cast(User, User.objects.get(pk=pk))

    if not request.user.is_superuser and target_user != request.user:
        return HttpResponseForbidden()

    # The semester from ?semester=, else the active one
    semester_id = request.GET.get("semester")
    target_semester = (
        Semester.objects.filter(pk=semester_id).first()
        if semester_id
        else Semester.get_cached()[1]
    )
    if target_semester is None:
        messages.error(
            request,
            "Choose a semester to see attendance for."
            if not semester_id
            else f"There's no semester “{semester_id}”.",
        )
        return redirect(reverse("users_detail", args=(target_user.pk,)))

    summary = target_user.get_attendance_summary(target_semester)

    return render(
        request,
        "portal/meetings/attendance/index.html",
        {
            "target_user": target_user,
            "target_semester": target_semester,
            "expected_meetings_rows": summary["rows"],
            "group_meetings_total": summary["group_meetings_total"],
            "group_meetings_attended": summary["group_meetings_attended"],
            "workshops_total": summary["workshops_total"],
            "workshops_attended": summary["workshops_attended"],
        },
    )


@login_required
@user_passes_test(is_admin)
def export_meeting_attendance(request: HttpRequest, pk: Any) -> HttpResponse:
    meeting = get_object_or_404(Meeting, pk=pk)

    filename = "RCOS " + str(meeting) + " Attendance"

    # Set the appropriate response headers so the browser expects a CSV file download
    response = HttpResponse(
        content_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'},
    )

    # Create a CSV writer that writes to the response
    writer = csv.writer(response)

    # The grade column's header MUST match the column name shown in the Submitty
    # gradeable's grading table, so it is entered by the exporting admin.
    grade_column = request.GET.get("grade_column", "").strip() or "grade1"

    # Write the headers Submitty's "Upload Numeric Grade CSV" expects.
    # "User ID" is mandatory; "Given Name"/"Family Name" are for readability and
    # ignored on upload; "Total" is ignored and recalculated by Submitty. Only the
    # grade column is actually imported.
    writer.writerow(["User ID", "Given Name", "Family Name", grade_column, "Total"])

    # Iterate through every **verified** attendance and write a CSV row
    for attendance in MeetingAttendance.objects.filter(
        meeting=meeting, is_verified=True
    ).select_related("user", "meeting"):
        user = attendance.user
        writer.writerow(
            [
                user.rcs_id,
                user.first_name,
                user.last_name,
                attendance.credit,
                attendance.credit,
            ]
        )

    return response


@login_required
def schedule_workshop(request: HttpRequest) -> HttpResponse:
    active_semester = Semester.get_active()

    # Check that user can create meetings
    check = CheckUserCanScheduleWorkshop().check(request.user, active_semester)
    if not check.passed:
        return render_check_failure(
            request, check, "schedule a workshop", reverse("meetings_index")
        )

    if request.method == "POST":
        form = WorkshopCreateForm(request.POST)
        form.instance.semester = active_semester
        form.instance.type = Meeting.WORKSHOP
        form.instance.host = request.user
        # e.g. 2023-08-27T14:00
        form.instance.starts_at = timezone.datetime.strptime(
            request.POST["starts_at"], "%Y-%m-%dT%H:%M"
        )
        form.instance.ends_at = timezone.datetime.strptime(
            request.POST["ends_at"], "%Y-%m-%dT%H:%M"
        )

        if form.is_valid():
            form.save()
            messages.success(request, "Your meeting has been scheduled!")
            return HttpResponseRedirect(form.instance.get_absolute_url())
    else:
        form = WorkshopCreateForm()
        form.fields["room"].queryset = active_semester.rooms
    return TemplateResponse(
        request, "portal/meetings/schedule_workshop.html", {"form": form}
    )
