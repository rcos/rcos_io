from collections import defaultdict
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone

from ..models import Enrollment, Organization, Project, Semester, User
from . import (
    LenientPaginationMixin,
    OrganizationFilteredListView,
    SearchableListView,
    SemesterFilteredListView,
    target_semester_context,
)


class UserIndexView(
    LenientPaginationMixin,
    SearchableListView,
    OrganizationFilteredListView,
    SemesterFilteredListView,
):
    template_name = "portal/users/index.html"
    context_object_name = "users"
    paginate_by = 50

    # Default to all active RPI members
    queryset = User.objects.approved().select_related("organization")

    semester_filter_key = "enrollments__semester"
    search_fields = (
        "first_name",
        "last_name",
        "rcs_id",
        "graduation_year",
        "enrollments__project__name",
    )
    search_vector_field = "search_vector"

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)

        data["organizations"] = Organization.objects.all()

        # ListView has already paginated (and counted) the queryset; reuse it.
        data["total_count"] = data["paginator"].count
        users = list(data["page_obj"].object_list)

        enrollments = Enrollment.objects.filter(user__in=users).select_related(
            "semester", "project", "user"
        )

        if self.target_semester:
            enrollments = enrollments.filter(semester=self.target_semester)

        enrollments_by_user: dict[int, list[Enrollment]] = defaultdict(list)
        for enrollment in enrollments:
            enrollments_by_user[enrollment.user_id].append(enrollment)

        user_rows = []
        for user in users:
            user_row = {
                "user": user,
            }

            if self.target_semester:
                user_row["enrollment"] = next(
                    (e for e in enrollments_by_user.get(user.pk, [])), None
                )
                user_row["project"] = (
                    user_row["enrollment"].project if user_row["enrollment"] else None
                )
            else:
                # Newest semester first (IDs are YYYYMM)
                user_enrollments = sorted(
                    enrollments_by_user.get(user.pk, []),
                    key=lambda e: e.semester_id,
                    reverse=True,
                )
                user_row["enrollments"] = user_enrollments
                user_row["latest_enrollment"] = next(
                    (e for e in user_enrollments if e.project_id is not None), None
                )

            user_rows.append(user_row)

        data["user_rows"] = user_rows

        return data


def user_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Fetches the profile of a an approved, active user."""
    user: User = get_object_or_404(User.objects.approved(), pk=pk)
    context: dict[str, Any] = {
        "user": user,
    } | target_semester_context(request)

    if "target_semester" in context:
        semester: Semester = context["target_semester"]
        enrollment = (
            Enrollment.objects.filter(semester=semester, user=user)
            .select_related("project")
            .first()
        )
        context["enrollment"] = enrollment
        context["mentored_small_groups"] = user.mentored_small_groups.filter(
            semester=semester
        )

        project = enrollment.project if enrollment else None
        if project:
            context["teammates"] = project.get_semester_team(semester).exclude(
                user=user
            )
            context["small_group"] = project.small_groups.filter(
                semester=semester
            ).first()
            if enrollment.is_project_lead:
                context["pitch"] = project.pitches.filter(semester=semester).first()
                context["proposal"] = project.proposals.filter(
                    semester=semester
                ).first()
                context["presentation"] = project.presentations.filter(
                    semester=semester
                ).first()

        # The user's own record for the semester: only they and superusers see it
        can_see_record = request.user.is_superuser or request.user == user
        context["can_see_record"] = can_see_record
        if can_see_record:
            context["now"] = timezone.now()
            if enrollment and user.is_rpi:
                context["attendance"] = user.get_attendance_summary(semester)

            submissions = {
                submission.status_update_id: submission
                for submission in user.status_update_submissions.filter(
                    status_update__semester=semester
                )
            }
            context["status_update_rows"] = [
                {
                    "status_update": status_update,
                    "submission": submissions.get(status_update.pk),
                }
                for status_update in semester.status_updates.filter(
                    opens_at__lte=context["now"]
                )
            ]
            context["mentor_application"] = user.mentor_applications.filter(
                semester=semester
            ).first()
            context["project_applications"] = (
                user.project_enrollment_applications.filter(semester=semester)
                .select_related("project")
                .order_by("created_at")
            )
    else:
        context["enrollments"] = user.enrollments.select_related("semester", "project")

    return TemplateResponse(request, "portal/users/detail.html", context)


@login_required
def enroll_user(request, pk: str):
    if not request.user.is_setup:
        messages.error(
            request,
            "Please fill your profile out and connect your Discord and GitHub first.",
        )
        return redirect(reverse("profile"))

    if request.method == "POST":
        semester = Semester.objects.get(pk=request.POST["semester"])

        user = User.objects.get(pk=pk)

        project = None
        if request.POST.get("project", None):
            project = Project.objects.get(pk=request.POST.get("project", None))

        credits = 0
        if request.POST.get("credits", 0):
            credits = int(request.POST.get("credits", 0))

        is_project_lead = request.POST.get("is_project_lead", None) == "on"

        messages.success(request, "Confirmed your enrollment!")
        _enrollment, _is_new = Enrollment.objects.update_or_create(
            user=user,
            semester=semester,
            defaults={
                "project": project,
                "credits": credits,
                "is_project_lead": is_project_lead,
            },
        )

    return redirect("/")
