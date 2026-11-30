from typing import Any

from django import template
from django.utils import timezone

from portal.models import User

register = template.Library()


@register.simple_tag
def project_leads(project, semester):
    if semester and project:
        return project.enrollments.filter(semester=semester, is_project_lead=True)
    return []


@register.simple_tag
def project_enrollments(project, semester):
    if semester and project:
        return project.enrollments.filter(semester=semester).order_by(
            "-is_project_lead"
        )
    return []


@register.simple_tag
def semester_admins(semester):
    if semester:
        return semester.get_admins()
    return []


@register.simple_tag
def is_mentor(user: User, semester=None):
    return user.is_mentor(semester)


@register.simple_tag
def user_enrollment(user, semester):
    if semester:
        return user.enrollments.filter(semester=semester).first()
    return None


@register.simple_tag
def project_documents(project, semester) -> dict[str, Any]:
    if semester:
        return {
            "pitch": project.pitches.filter(semester=semester).first(),
            "proposal": project.proposals.filter(semester=semester).first(),
            "presentation": project.presentations.filter(semester=semester).first(),
        }

    return {"pitch": None, "proposal": None, "presentation": None}


@register.simple_tag
def project_small_group(project, semester) -> dict[str, Any]:
    if semester and project:
        return project.small_groups.filter(semester=semester).first()
    return None


@register.simple_tag(takes_context=True)
def target_semester_query(context):
    if context.get("target_semester"):
        return "?semester=" + context["target_semester"].id
    return ""


@register.simple_tag(takes_context=True)
def active_semester_query(context):
    if context.get("active_semester"):
        return "?semester=" + context["active_semester"].id
    return ""


@register.simple_tag(takes_context=True)
def target_or_active_semester_query(context):
    if context.get("target_semester"):
        return "?semester=" + context["target_semester"].id
    if context.get("active_semester"):
        return "?semester=" + context["active_semester"].id
    return ""


@register.filter(name="to_date")
def to_date(date_string: str):
    return timezone.datetime.strptime(date_string, "%Y-%m-%dT%H:%M:%SZ")


@register.filter(name="to_short_repository")
def to_short_repository(repository_url: str):
    return repository_url.removeprefix("https://github.com/").removeprefix(
        "https://www.github.com/"
    )


@register.simple_tag
def elided_page_range(page_obj, on_each_side=2, on_ends=1):
    """Page numbers around the current page, with `Paginator.ELLIPSIS` for gaps."""
    return page_obj.paginator.get_elided_page_range(
        page_obj.number, on_each_side=on_each_side, on_ends=on_ends
    )
