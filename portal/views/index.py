from django.core.cache import cache
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.generic.base import TemplateView

from portal.checks import (
    CheckUserCanCreateProject,
    CheckUserCanEnroll,
    CheckUserRPI,
    CheckUserSetup,
)
from portal.forms import SubmitAttendanceForm
from portal.models import (
    Enrollment,
    Meeting,
    Project,
    ProjectPitch,
    ProjectProposal,
    Semester,
)


def build_next_steps(user, semester: Semester, enrollment: Enrollment | None):
    """The checklist at the top of the dashboard: what this user still has to do this semester.

    Each step is a dict with `label`, `done`, `url` (where to do it, if elsewhere) and
    `current` (the first step not done yet).
    """
    project = enrollment.project if enrollment else None
    steps = [
        {
            "label": "Complete your profile",
            "detail": "Name, Discord and GitHub",
            "done": CheckUserSetup().passes(user, semester, None),
            "url": reverse("profile"),
        },
        {
            "label": f"Enroll in {semester}",
            "detail": "Use the Enroll button below",
            "done": enrollment is not None,
            "url": None,
        },
        {
            "label": "Join or lead a project",
            "detail": "Browse this semester's projects",
            "done": project is not None,
            "url": reverse("projects_index") + f"?semester={semester.pk}",
        },
    ]
    if project is not None and enrollment.is_project_lead:
        steps += [
            {
                "label": "Pitch your project",
                "detail": "Optional: helps you recruit members",
                "done": ProjectPitch.objects.filter(
                    project=project, semester=semester
                ).exists(),
                "url": reverse("projects_add_pitch", args=[project.slug]),
            },
            {
                "label": "Submit your project proposal",
                "detail": "Goals and milestones for the semester",
                "done": ProjectProposal.objects.filter(
                    project=project, semester=semester
                ).exists(),
                "url": reverse("projects_add_proposal", args=[project.slug]),
            },
        ]

    current = next((step for step in steps if not step["done"]), None)
    for step in steps:
        step["current"] = step is current
    return steps


class IndexView(TemplateView):
    """Renders either the splash page or the user dashboard."""

    template_name = "portal/index/index.html"

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)

        _, active_semester = Semester.get_cached()
        data["next_meeting"] = (
            Meeting.get_user_queryset(self.request.user)
            .filter(ends_at__gte=timezone.now())
            .first()
        )

        if self.request.user.is_authenticated:
            data["now"] = timezone.now()
            data["ongoing_meeting"] = Meeting.get_ongoing(self.request.user)
            data["is_user_rpi_check"] = CheckUserRPI().check(self.request.user, None)
            data["can_enroll_check"] = CheckUserCanEnroll().check(
                self.request.user, active_semester
            )
            data["can_create_project_check"] = CheckUserCanCreateProject().check(
                self.request.user, active_semester
            )

            data["enrollment"] = (
                self.request.user.enrollments.filter(semester=active_semester).first()
                if active_semester is not None
                else None
            )
            if active_semester is not None and self.request.user.is_approved:
                data["next_steps"] = build_next_steps(
                    self.request.user, active_semester, data["enrollment"]
                )
                data["has_open_steps"] = any(
                    not step["done"] for step in data["next_steps"]
                )
            data["project_team_enrollments"] = (
                data["enrollment"]
                .project.enrollments.filter(semester=active_semester)
                .select_related("user")
                .order_by("-is_project_lead", "-credits", "-user__first_name")
                if data["enrollment"] and data["enrollment"].project
                else []
            )
        else:
            data["submit_attendance_form"] = SubmitAttendanceForm()

            # Fetch and cache ongoing meeting and stats for the splash page
            # We cache it since it doesn't matter if it's slightly outdated
            data["ongoing_meeting"] = None
            # Pass callables so the queries only run on a cache miss.
            data["enrollment_count"] = cache.get_or_set(
                "enrollment_count", lambda: Enrollment.objects.count(), 60 * 60 * 24
            )
            data["project_count"] = cache.get_or_set(
                "project_count", lambda: Project.objects.count(), 60 * 60 * 24
            )
            data["active_semester_admins"] = cache.get_or_set(
                f"active_semester_admins:{active_semester.pk if active_semester else 'none'}",
                lambda: list(
                    Enrollment.objects.filter(
                        Q(is_faculty_advisor=True) | Q(is_coordinator=True),
                        semester=active_semester,
                    ).select_related("user")
                ),
                60 * 60 * 24,
            )

        return data


def handbook(request: HttpRequest) -> HttpResponse:
    """Renders an embedded iframe of the RCOS Handbook,
    optionally with a initial route to display.
    """
    return TemplateResponse(
        request,
        "portal/index/handbook.html",
        {"initial_route": request.GET.get("initial_route")},
    )
