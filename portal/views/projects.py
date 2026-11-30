"""Views related to projects."""

import logging
from collections import defaultdict
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
)
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.generic.edit import CreateView

from portal.checks import (
    CheckUserCanCreateProject,
    CheckUserCanEnroll,
    CheckUserCanPitchProject,
    CheckUserCanSubmitProjectProposal,
    CheckUserIsProjectLeadOrOwner,
)
from portal.forms import ProjectCreateForm, ProjectEditForm
from portal.services import github

from ..models import (
    Enrollment,
    Organization,
    Project,
    ProjectPitch,
    ProjectProposal,
    ProjectRepository,
    Semester,
    User,
)
from . import (
    LenientPaginationMixin,
    OrganizationFilteredListView,
    SearchableListView,
    SemesterFilteredListView,
    UserRequiresSetupMixin,
    render_check_failure,
    target_semester_context,
)

logger = logging.getLogger(__name__)


@login_required
def project_lead_index(request: HttpRequest) -> HttpResponse:
    """Shows users options to either start a new project or continue an owned project."""

    check = CheckUserCanCreateProject().check(
        request.user, semester=Semester.get_cached()[1]
    )

    if not check.passed:
        return render_check_failure(
            request, check, "lead a project", reverse("projects_index")
        )

    return TemplateResponse(request, "portal/projects/lead_index.html", {})


class ProjectIndexView(
    LenientPaginationMixin,
    SearchableListView,
    OrganizationFilteredListView,
    SemesterFilteredListView,
):
    template_name = "portal/projects/index.html"
    context_object_name = "projects"
    paginate_by = 25

    # Default to all approved projects
    queryset = (
        Project.objects.filter(is_approved=True)
        .prefetch_related("tags", "pitches")
        .select_related("owner", "organization")
    )
    semester_filter_key = "enrollments__semester"
    search_fields = (
        "name",
        "owner__first_name",
        "owner__last_name",
        "owner__rcs_id",
        "description",
        "tags__name",
    )
    search_vector_field = "search_vector"

    def get_queryset(self):
        """Apply filters (semester is already handled)."""
        queryset = super().get_queryset()

        self.is_seeking_members = self.request.GET.get("is_seeking_members") == "yes"
        if self.is_seeking_members:
            queryset = queryset.filter(pitches__semester=self.target_semester)
            self.is_seeking_members = True

        return queryset.distinct()

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        data["organizations"] = Organization.objects.all()
        data["is_seeking_members"] = self.is_seeking_members

        # ListView has already paginated (and counted) the queryset; reuse it.
        data["total_count"] = data["paginator"].count
        projects = list(data["page_obj"].object_list)

        projects_rows = []
        enrollments = Enrollment.objects.filter(project__in=projects).select_related(
            "user", "semester"
        )
        if self.target_semester:
            enrollments = enrollments.filter(semester=self.target_semester)

        if self.request.user.is_authenticated:
            # Projects are always led in the active semester, whichever one is being browsed
            data["can_create_project_check"] = CheckUserCanCreateProject().check(
                self.request.user, Semester.get_cached()[1]
            )

        enrollments_by_project: dict[int, list[Enrollment]] = defaultdict(list)
        leads_by_project: dict[int, list[Enrollment]] = defaultdict(list)
        for enrollment in enrollments:
            enrollments_by_project[enrollment.project_id].append(enrollment)
            if self.target_semester and enrollment.is_project_lead:
                leads_by_project[enrollment.project_id].append(enrollment)

        for project in projects:
            projects_row = {
                "project": project,
                "enrollments": len(enrollments_by_project.get(project.pk, [])),
            }
            if self.target_semester:
                projects_row["leads"] = leads_by_project.get(project.pk, [])
                projects_row["pitch"] = next(
                    (
                        pitch
                        for pitch in project.pitches.all()
                        if pitch.semester_id == self.target_semester.pk
                    ),
                    None,
                )
            else:
                # Derive the project's active semesters from the enrollments
                # already loaded above (select_related("semester")) instead of
                # querying Project.get_active_semesters() once per row.
                semesters_by_id = {
                    enrollment.semester_id: enrollment.semester
                    for enrollment in enrollments_by_project.get(project.pk, [])
                }
                projects_row["active_semesters"] = sorted(
                    semesters_by_id.values(),
                    key=lambda semester: semester.start_date,
                    reverse=True,
                )
            projects_rows.append(projects_row)

        data["projects_rows"] = projects_rows

        return data


def project_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """Fetches a project and its details either at the semester level or aggregated across all semesters."""

    project: Project = get_object_or_404(
        Project.objects.approved()
        .prefetch_related("tags", "pitches")
        .select_related("owner", "organization"),
        slug=slug,
    )
    context: dict[str, Any] = {"project": project} | target_semester_context(request)

    active_enrollment = None
    if request.user.is_authenticated:
        active_enrollment = request.user.get_active_enrollment()
        context["active_enrollment"] = active_enrollment

        if (
            active_enrollment
            and active_enrollment.project == project
            and active_enrollment.is_project_lead
        ):
            is_owner_or_lead = True
        elif project.owner == request.user:
            is_owner_or_lead = True
        else:
            is_owner_or_lead = False

        context["is_owner_or_lead"] = is_owner_or_lead

        # Populate all enrolled students RCS IDs for easy adding team members
        if is_owner_or_lead and active_enrollment:
            context["enrolled_rcs_ids"] = (
                active_enrollment.semester.students.values_list("rcs_id", flat=True)
            )

    # Fetch enrollments for either target semester or teams across semesters
    if "target_semester" in context:
        context["target_semester_enrollments"] = project.get_semester_team(
            context["target_semester"]
        )
        context["can_enroll"] = CheckUserCanEnroll().passes(
            request.user, context["target_semester"], None
        ) and (active_enrollment is None or active_enrollment.project is None)
    else:
        context["enrollments_by_semester"] = project.get_all_teams()

    # GitHub details are lazy-loaded by project_repositories so they can't slow the page
    context["repository_links"] = list(project.repositories.all())

    return TemplateResponse(request, "portal/projects/detail.html", context)


def project_repositories(request: HttpRequest, slug: str) -> HttpResponse:
    """Renders a project's GitHub repositories and recent commits as a page fragment.

    Loaded by htmx from the project detail page, since it may call the GitHub API.
    """
    project: Project = get_object_or_404(Project.objects.approved(), slug=slug)
    return TemplateResponse(
        request,
        "portal/projects/sections/repositories.html",
        {"repositories": project.get_repositories()},
    )


@login_required
def edit_project(request: HttpRequest, slug: str) -> HttpResponse:
    """Allows project owners and active leads to edit project metadata."""
    context = {}

    # Fetch project
    project: Project = get_object_or_404(
        Project.objects.approved()
        .prefetch_related("tags", "pitches")
        .select_related("owner", "organization"),
        slug=slug,
    )
    context: dict[str, Any] = {"project": project}

    # Check permission to edit project
    check = CheckUserIsProjectLeadOrOwner().check(
        request.user, Semester.get_active(), project
    )
    if not check.passed:
        return render_check_failure(
            request, check, "edit this project", project.get_absolute_url()
        )

    # Handle form
    if request.method == "POST":
        form = ProjectEditForm(request.POST, instance=project)

        # Parse repository URLs, storing them as https://github.com/<owner>/<name>
        repository_urls = []
        for url in request.POST.get("repositories", "").split(","):
            url = url.strip()
            if not url:
                continue
            parsed = github.parse_repo_url(url)
            if parsed:
                repository_urls.append(github.canonical_repo_url(*parsed))
            else:
                messages.warning(
                    request, f"'{url}' isn't a GitHub repository URL, ignoring!"
                )

        ProjectRepository.objects.filter(project=project).exclude(
            url__in=repository_urls
        ).delete()
        for url in dict.fromkeys(repository_urls):
            try:
                ProjectRepository.objects.get_or_create(url=url, project=project)
            except Exception:
                messages.warning(request, f"Couldn't add repository '{url}'")

        if form.is_valid():
            messages.success(request, f"{project.name} was updated.")
            form.save()
            return redirect(project.get_absolute_url())
    else:
        form = ProjectEditForm(instance=project)

    context["form"] = form

    return TemplateResponse(request, "portal/projects/edit.html", context)


@login_required
def modify_project_team(request: HttpRequest, slug: str) -> HttpResponse:
    """Add/remove team members for a project."""

    project: Project = get_object_or_404(Project.objects.approved(), slug=slug)

    semester_id = request.GET["semester"]
    semester = get_object_or_404(Semester.objects.all(), pk=semester_id)

    # Logged in user must be project lead to modify team
    try:
        Enrollment.objects.get(
            semester_id=semester.pk,
            user_id=request.user.pk,
            project_id=project.pk,
            is_project_lead=True,
        )
    except Enrollment.DoesNotExist:
        return HttpResponseForbidden()

    if request.method == "POST":
        action = request.GET["action"]
        rcs_id = request.POST.get("rcs_id", None)
        user_id = request.POST.get("user_id", None)

        if not rcs_id and not user_id:
            raise HttpResponseBadRequest("No RCS ID or user ID provided.")

        # Find user either by RCS ID or ID
        if rcs_id:
            user: User = get_object_or_404(User.rpi, rcs_id=rcs_id)
        else:
            user: User = get_object_or_404(User.objects.approved(), pk=user_id)

        if action == "add":
            Enrollment.objects.update_or_create(
                user=user,
                semester=semester,
                defaults={"project": project},
            )
            messages.success(request, f"{user} was added to the team for {semester}.")
            # Notify user
            user.send_message(
                f"{request.user.discord_mention} added you to the **{project}** team on RCOS IO! {settings.PUBLIC_BASE_URL}{project.get_absolute_url()}?semester={semester_id}"
            )
        elif action == "remove":
            user.enrollments.filter(semester=semester_id).update(project=None)
            # Notify user
            user.send_message(
                f"{request.user.discord_mention} removed you from the **{project}** team on RCOS IO."
            )
            messages.info(request, f"{user} was removed from the team for {semester}.")
        else:
            raise HttpResponseBadRequest()

    return redirect(
        reverse("projects_detail", args=(slug,)) + "?semester=" + semester_id
    )


class ProjectCreateView(
    SuccessMessageMixin, LoginRequiredMixin, UserRequiresSetupMixin, CreateView
):
    form_class = ProjectCreateForm
    template_name = "portal/projects/create.html"
    success_message = (
        "Your project has been created and you've been enrolled as Project Lead!"
    )

    def get(self, request, *args, **kwargs):
        active_semester = Semester.get_active()

        check = CheckUserCanCreateProject().check(self.request.user, active_semester)

        if not check.passed:
            return render_check_failure(
                self.request, check, "create a project", reverse("projects_index")
            )

        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        active_semester = Semester.get_active()
        if not CheckUserCanCreateProject().passes(
            self.request.user, active_semester, None
        ):
            messages.error(
                self.request, "You are not currently eligible to create new projects."
            )
            return redirect(reverse("projects_index"))

        form.instance.owner = self.request.user
        form.instance.organization = self.request.user.organization

        # Enroll user in project as lead

        response = super().form_valid(form)
        Enrollment.objects.update_or_create(
            semester=active_semester,
            user=self.request.user,
            defaults={"is_project_lead": True, "project": form.instance},
        )
        return response


class ProjectAddPitch(CreateView, LoginRequiredMixin, SuccessMessageMixin):
    model = ProjectPitch
    template_name = "portal/projects/pitch.html"
    fields = ["url"]
    success_url = "/"
    success_message = "You project pitch was submitted!"

    def get_context_data(self, **kwargs: Any):
        data = super().get_context_data(**kwargs)
        data["project"] = self.project
        data["semester"] = self.semester
        return data

    def get(self, request, *args: str, **kwargs: Any):
        self.semester = Semester.get_active()
        self.project = Project.objects.get(slug=self.kwargs["slug"])

        check = CheckUserCanPitchProject().check(
            self.request.user, self.semester, self.project
        )
        if not check.passed:
            return render_check_failure(
                self.request,
                check,
                "pitch this project",
                self.project.get_absolute_url(),
            )

        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        self.semester = Semester.get_active()
        self.project = Project.objects.get(slug=self.kwargs["slug"])

        check = CheckUserCanPitchProject().check(
            self.request.user, self.semester, self.project
        )
        if not check.passed:
            return render_check_failure(
                self.request,
                check,
                "pitch this project",
                self.project.get_absolute_url(),
            )

        form.instance.semester = self.semester
        form.instance.project = self.project
        return super().form_valid(form)


class ProjectAddProposal(CreateView, LoginRequiredMixin, SuccessMessageMixin):
    model = ProjectProposal
    template_name = "portal/projects/proposal.html"
    fields = ["url"]
    success_url = "/"
    success_message = "Your project proposal document was submitted!"

    def get_context_data(self, **kwargs: Any):
        data = super().get_context_data(**kwargs)
        data["project"] = self.project
        data["semester"] = self.semester
        return data

    def get(self, request, *args: str, **kwargs: Any):
        self.semester = Semester.get_active()
        self.project = Project.objects.get(slug=self.kwargs["slug"])

        # Check permission to submit proposal
        check = CheckUserCanSubmitProjectProposal().check(
            self.request.user, self.semester, self.project
        )
        if not check.passed:
            return render_check_failure(
                self.request,
                check,
                "submit a project proposal",
                self.project.get_absolute_url(),
            )

        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        self.semester = Semester.get_active()
        self.project = Project.objects.get(slug=self.kwargs["slug"])

        # Check permission to submit proposal
        check = CheckUserCanSubmitProjectProposal().check(
            self.request.user, self.semester, self.project
        )
        if not check.passed:
            return render_check_failure(
                self.request,
                check,
                "submit a project proposal",
                self.project.get_absolute_url(),
            )

        form.instance.semester = self.semester
        form.instance.project = self.project
        return super().form_valid(form)
