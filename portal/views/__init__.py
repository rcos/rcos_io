from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.db.models import F
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.views.generic import DetailView, ListView

from ..models import Organization, Semester


def load_semesters(request):
    semesters, active_semester = Semester.get_cached()
    return {"semesters": semesters, "active_semester": active_semester}


def render_check_failure(
    request: HttpRequest, check, action: str, back_url: str | None = None
) -> TemplateResponse:
    """Explain why the user can't do `action` yet, how to fix it, and give a way back.

    Use instead of redirecting with an error message, which leaves people at a dead end.
    """
    return TemplateResponse(
        request,
        "portal/check_failed.html",
        {"check": check, "action": action, "back_url": back_url},
        status=403,
    )


def target_semester_context(request: HttpRequest, default_to_active_semester=False):
    target_semester = None

    semester_id = request.GET.get("semester", None)
    if semester_id:
        target_semester = get_object_or_404(Semester, pk=semester_id)
    elif default_to_active_semester:
        target_semester = Semester.get_active()

    return {"target_semester": target_semester} if target_semester else {}


class SemesterFilteredDetailView(DetailView):
    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)

        semester_id = self.request.GET.get("semester")
        if semester_id:
            data["target_semester"] = get_object_or_404(Semester, pk=semester_id)

        return data


class SemesterFilteredListView(ListView):
    """Render some list of objects, set by self.model or self.queryset. self.queryset can actually be any iterable of items, not just a queryset.

    If `semester` query parameter is present AND valid:
        - finds semester and passes it to template as `target_semester`
        - filters queryset with `<self.semester_filter_key>=target_semester`

    If `semester`is present and INVALID:
        - throws a 404

    Example:
    -------
    ```
    class ProjectIndexView(SemesterFilteredListView):
        template_name = "portal/projects/index.html"
        context_object_name = "projects"

        # Default to all approved projects
        queryset = Project.objects.filter(is_approved=True)
        # Filter projects where `enrollments__semester` == the semester with the ID passed in the URL (if present)
        semester_filter_key = "enrollments__semester"
    ```
    """

    target_semester = None
    require_semester = False
    semester_filter_key = "semester"
    """The key to match with the semester object when filtering."""

    def get_queryset(self):
        """Default to queryset, and filters down to a particular semester if requested."""
        queryset = super().get_queryset()

        semester_id = self.request.GET.get("semester")
        if semester_id and not self.target_semester:
            self.target_semester = get_object_or_404(Semester, pk=semester_id)

        if not self.target_semester and self.require_semester:
            # If not semester requested and one must be set, fetch active semester or 404
            self.target_semester = Semester.get_active()

            if not self.target_semester:
                self.target_semester = Semester.objects.latest("start_date")

            if not self.target_semester:
                raise Http404("No semesters available.")

        if self.target_semester:
            queryset = queryset.filter(
                **{self.semester_filter_key: self.target_semester}
            )

        return queryset

    def get_context_data(self, **kwargs):
        """Expose `target_semester` to the template if present."""
        data = super().get_context_data(**kwargs)
        data["target_semester"] = self.target_semester
        return data


class OrganizationFilteredListView(ListView):
    """Render some list of objects, set by self.model or self.queryset. self.queryset can actually be any iterable of items, not just a queryset.

    If `organization` query parameter is present AND valid:
        - finds organization and passes it to template as `organization`
        - filters queryset with `organization_id=organization`
    """

    organization = None

    def get_queryset(self):
        """Default to queryset, and filters down to a particular organization if requested."""
        queryset = super().get_queryset()

        org_id = self.request.GET.get("organization")

        if org_id and not self.organization:
            self.organization = get_object_or_404(Organization, pk=org_id)

        if self.organization:
            queryset = queryset.filter(organization_id=org_id)

        return queryset

    def get_context_data(self, **kwargs):
        """Expose `organization` to the template if present."""
        data = super().get_context_data(**kwargs)
        data["organization"] = self.organization
        return data


class SearchableListView(ListView):
    """Render some list of objects, set by self.model or self.queryset. self.queryset can actually be any iterable of items, not just a queryset.

    If `search` query parameter is present AND valid:
        - filters queryset by searching through columns `self.search_fields`

    Example:
    -------
    ```
    class ProjectIndexView(SearchableListView):
        template_name = "portal/projects/index.html"
        context_object_name = "projects"

        # Default to all approved projects
        queryset = Project.objects.filter(is_approved=True)
        # If search is passed in URL, search that value on these fields
        search_fields = ("name", "description", "owner__rcs_id)
    ```
    """

    search_fields = tuple()
    search_vector_field: str | None = None

    def get_queryset(self):
        """Apply search."""
        queryset = super().get_queryset()

        self.search = self.request.GET.get("search")
        if self.search:
            if self.search_vector_field:
                query = SearchQuery(self.search)
                queryset = (
                    queryset.annotate(
                        rank=SearchRank(F(self.search_vector_field), query)
                    )
                    .filter(**{self.search_vector_field: query})
                    .order_by("-rank")
                )
            else:
                queryset = queryset.annotate(
                    search=SearchVector(*self.search_fields),
                ).filter(search=self.search)

        return queryset.distinct()

    def get_context_data(self, **kwargs):
        data = super().get_context_data(**kwargs)
        data["search"] = " ".join(self.request.GET.getlist("search"))
        return data


class LenientPaginationMixin(ListView):
    """Paginate like ListView, but fall back to the first/last page on an
    invalid or out-of-range `?page=` instead of raising a 404."""

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(
            queryset,
            page_size,
            orphans=self.get_paginate_orphans(),
            allow_empty_first_page=self.get_allow_empty(),
        )
        page = paginator.get_page(self.request.GET.get(self.page_kwarg))
        return (paginator, page, page.object_list, page.has_other_pages())


class UserRequiresSetupMixin(UserPassesTestMixin):
    def test_func(self):
        if settings.DEBUG:
            return True

        return self.request.user.is_setup

    def handle_no_permission(self):
        messages.warning(
            self.request,
            "Please fill your profile out and connect your Discord and GitHub to get full access.",
        )
        return redirect(reverse("profile"))
