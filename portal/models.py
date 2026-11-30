import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import sleep
from typing import Any, Optional

from django.conf import settings
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Manager, Q
from django.db.models.functions import Lower
from django.db.models.signals import post_save, pre_save
from django.template.defaultfilters import slugify
from django.urls import reverse
from django.utils import formats, timezone
from requests import HTTPError
from sentry_sdk import capture_exception

from portal.services import discord, github

# How long after a meeting ends its attendance codes are still accepted
ATTENDANCE_CODE_GRACE_PERIOD = timedelta(minutes=30)
# With check-in turned on, how long after a meeting starts its check-in codes are accepted
CHECK_IN_CUTOFF = timedelta(minutes=15)
# With check-in turned on, how long before a meeting ends its check-out codes are accepted
CHECK_OUT_OPENS_BEFORE_END = timedelta(minutes=10)

logger = logging.getLogger(__name__)

# Upper bound for how long the semester list and active semester stay cached.
SEMESTER_CACHE_MAX_AGE = 60 * 60 * 24
_CACHE_MISS = object()

# Cached in place of repository data when GitHub couldn't return it.
GITHUB_REPO_FAILED = "failed"


def sync_discord(sender, instance, created, *args, **kwargs):
    instance.sync_discord()


def sync_discord_on_delete(sender, instance, *args, **kwargs):
    instance.sync_discord(is_deleted=True)


def clear_semester_cache(sender, instance, created, *args, **kwargs):
    cache.delete("semesters")
    cache.delete("active_semester")


class TimestampedModel(models.Model):
    """A base model that all other models should inherit from. It adds timestamps for creation and updating."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Room(TimestampedModel):
    """Represents a physical room on campus that events/small group meetings
    can be held in.".
    """

    building = models.CharField(max_length=100)
    room = models.CharField(max_length=100)
    capacity = models.PositiveIntegerField(blank=True, null=True)

    def __str__(self) -> str:
        return f"{self.building} {self.room}"


class Semester(TimestampedModel):
    """Represents an RPI semeseter that RCOS takes place during."""

    id = models.CharField(
        max_length=len("202201"),
        primary_key=True,
        help_text="The unique ID of the semseter in RPI's format of YYYYMM where YYYY is the starting year and MM is the starting month.",
    )
    name = models.CharField(
        max_length=30, help_text="User-facing name of semester, e.g. Fall 2024"
    )

    mentor_application_deadline = models.DateTimeField(
        help_text="The last date students can apply to be Mentors for this semester",
        blank=True,
        null=True,
    )
    enrollment_deadline = models.DateTimeField(
        help_text="The last date users can enroll in the semester (not with a project yet)",
        blank=True,
        null=True,
    )
    project_enrollment_application_deadline = models.DateTimeField(
        help_text="The last date users can apply to a project",
        blank=True,
        null=True,
    )
    project_pitch_deadline = models.DateTimeField(
        help_text="The last date users can pitch a project",
        blank=True,
        null=True,
    )
    project_proposal_deadline = models.DateTimeField(
        blank=True,
        null=True,
    )

    start_date = models.DateField(
        "first day",
        help_text="The first day of the semester according to the RPI Academic Calendar: https://info.rpi.edu/registrar/academic-calendar",
    )
    end_date = models.DateField(
        "last day",
        help_text="The last day of the semester according to the RPI Academic Calendar: https://info.rpi.edu/registrar/academic-calendar",
    )

    rooms = models.ManyToManyField(Room, related_name="semesters", blank=True)

    @property
    def projects(self):
        return Project.objects.filter(enrollments__semester_id=self.pk).distinct()

    @property
    def students(self):
        return User.rpi.filter(enrollments__semester_id=self.pk).distinct()

    @classmethod
    def get_cached(cls) -> tuple[list["Semester"], Optional["Semester"]]:
        """Returns `(semesters, active_semester)` from the cache, loading both on a miss.

        The entries expire at the next semester start or end (capped at a day), so the
        active semester rolls over on the right day without anyone saving a Semester.
        """
        semesters = cache.get("semesters")
        active = cache.get("active_semester", _CACHE_MISS)
        if semesters is not None and active is not _CACHE_MISS:
            return semesters, active

        semesters = list(cls.objects.all())
        now = timezone.now()
        today = now.date()
        # Same rule as get_active(): the latest-starting ongoing semester wins.
        active = max(
            (s for s in semesters if s.start_date <= today <= s.end_date),
            key=lambda s: (s.start_date, s.pk),
            default=None,
        )
        boundaries = [
            day
            for s in semesters
            for day in (s.start_date, s.end_date + timedelta(days=1))
            if day > today
        ]
        timeout = SEMESTER_CACHE_MAX_AGE
        if boundaries:
            next_boundary = datetime.combine(min(boundaries), datetime.min.time(), UTC)
            seconds = int((next_boundary - now).total_seconds())
            timeout = max(60, min(SEMESTER_CACHE_MAX_AGE, seconds))
        cache.set_many({"semesters": semesters, "active_semester": active}, timeout)
        return semesters, active

    @classmethod
    def get_active(cls):
        """Returns the currently ongoing semester or `None` if none exists."""
        now = timezone.now().date()
        return (
            cls.objects.filter(start_date__lte=now, end_date__gte=now)
            .order_by("-start_date", "-pk")
            .first()
        )

    @classmethod
    def get_next(cls):
        """Returns the closest semester that hasn't started yet."""
        now = timezone.now().date()
        return cls.objects.filter(start_date__gte=now).order_by("start_date").first()

    @property
    def enrollment_count(self):
        return self.enrollments.count()

    @property
    def project_count(self):
        return self.enrollments.values("project").distinct().count()

    @property
    def is_active(self):
        now = timezone.now().date()
        return self.start_date <= now <= self.end_date

    def get_admins(self):
        return (
            self.enrollments.filter(Q(is_coordinator=True) | Q(is_faculty_advisor=True))
            .order_by("is_faculty_advisor")
            .select_related("user")
        )

    def __str__(self) -> str:
        return self.name

    class Meta:
        ordering = ["-start_date"]
        indexes = [
            models.Index(fields=["start_date"]),
            models.Index(fields=["start_date", "end_date"]),
        ]


post_save.connect(clear_semester_cache, sender=Semester)


class Organization(TimestampedModel):
    """Represents an external organization that users and projects can belong to."""

    name = models.CharField(max_length=100, unique=True)
    email_domain = models.CharField(
        max_length=100,
        blank=True,
        help_text="The email domain used to auto-associate users to this org.",
    )
    email_domain_secondary = models.CharField(
        max_length=100,
        blank=True,
        help_text="A secondary email domain used to auto-associate users to this org.",
    )
    homepage_url = models.URLField(
        max_length=200, help_text="The public homepage of the organization."
    )
    discord_role_id = models.CharField(max_length=100, blank=True)
    logo_url = models.URLField(max_length=500, blank=True)

    def sync_discord(self, is_deleted=False):
        """Ensures that a Discord role exists for the organization, and that all its members have it assigned."""
        # Ensure existence of role
        # TODO: if role ID is set, check that is still exists and recreate if not
        if not self.discord_role_id:
            role = discord.create_role(
                {"name": self.name, "hoist": True, "mentionable": True}
            )
            self.discord_role_id = role["id"]
            self.save()

        # Add role to members
        for user in self.users:
            user: User
            if user.discord_user_id:
                discord.add_role_to_member(user.discord_user_id, self.discord_role_id)
                sleep(1)

    def __str__(self) -> str:
        return self.name


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create_user(self, email, password, **extra_fields):
        """Create and save a User with the given email and password."""
        if not email:
            raise ValueError("The given email must be set")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra_fields):
        """Create and save a regular User with the given email and password."""
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(email, password, **extra_fields)

    def create_superuser(self, email, password, **extra_fields):
        """Create and save a SuperUser with the given email and password."""
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        return self._create_user(email, password, **extra_fields)

    def approved(self):
        return self.filter(is_active=True, is_approved=True)


class RPIUserManager(BaseUserManager):
    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(role=User.RPI, is_active=True, is_approved=True)
        )


class User(AbstractUser, TimestampedModel):
    """Represents an RCOS member, either an active RPI student/faculty with an RCS ID or an external user."""

    RPI = "rpi"
    EXTERNAL = "external"
    ROLE_CHOICES = ((RPI, "RPI User"), (EXTERNAL, "External User"))

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    username = None
    email = models.EmailField("primary email address", unique=True)
    is_approved = models.BooleanField(
        "approved?",
        default=False,
        help_text="Identity is verified and can participate in RCOS",
    )
    role = models.CharField(choices=ROLE_CHOICES, max_length=30, default=EXTERNAL)

    organization = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="users",
        help_text="The organization you represent.",
    )

    # Set for RPI users only
    rcs_id = models.CharField(
        blank=True,
        null=True,
        max_length=30,
        help_text="If the user is an RPI user, their RCS ID.",
        verbose_name="RCS ID",
        unique=True,
    )
    graduation_year = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="If you are a student, your graduation year.",
        validators=[MaxValueValidator(2038), MinValueValidator(1950)],
    )

    # Account integrations
    discord_user_id = models.CharField(
        blank=True,
        null=True,
        max_length=200,
        help_text="The user's Discord account ID from the Discord API",
        unique=True,
    )
    github_username = models.CharField(
        blank=True,
        null=True,
        max_length=200,
        help_text="The user's GitHub username (not user ID)",
        unique=True,
    )

    # Damn it people
    is_name_public = models.BooleanField(
        default=True, help_text="Is the user's name and RCS ID publicly visible?"
    )

    search_vector = SearchVectorField(null=True, editable=False)

    @property
    def is_rpi(self):
        return self.role == User.RPI

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip() or "Unnamed User"

    @property
    def display_name(self):
        """Returns a display name taking into account whatever parts of the user's profile is set."""
        chunks = []

        if self.first_name:
            chunks.append(self.first_name)
        if self.last_name:
            chunks.append(self.last_name[0])

        if self.role == User.RPI:
            if self.graduation_year:
                chunks.append(f"`{str(self.graduation_year)[2:]}")
            if len(chunks) > 0 and self.rcs_id:
                chunks.append(f"({self.rcs_id})")
            elif self.rcs_id:
                chunks.append(self.rcs_id)

        if len(chunks) == 0:
            chunks.append(self.email)

        return " ".join(chunks).strip()

    @property
    def is_setup(self):
        return (
            self.is_active
            and self.first_name
            and self.last_name
            and self.github_username
            and self.discord_user_id
        )

    def get_active_enrollment(self) -> Optional["Enrollment"]:
        # Memoized per instance: this is called repeatedly within a single
        # request (e.g. via Meeting.get_user_queryset / get_ongoing), and the
        # result doesn't change over the lifetime of a request.
        if not hasattr(self, "_active_enrollment"):
            _, active_semester = Semester.get_cached()
            if not active_semester:
                self._active_enrollment = None
            else:
                self._active_enrollment = (
                    self.enrollments.filter(semester=active_semester)
                    .select_related("project", "semester")
                    .first()
                )
        return self._active_enrollment

    def is_mentor(self, semester=None):
        if semester is None:
            active_enrollment = self.get_active_enrollment()
            return active_enrollment and active_enrollment.is_mentor

        return self.enrollments.filter(
            is_mentor=True,
            semester=semester,
        ).exists()

    def is_coordinator(self, semester=None):
        if semester is None:
            active_enrollment = self.get_active_enrollment()
            return active_enrollment and active_enrollment.is_coordinator

        return self.enrollments.filter(
            is_coordinator=True,
            semester=semester,
        ).exists()

    def is_faculty_advisor(self, semester=None):
        if semester is None:
            active_enrollment = self.get_active_enrollment()
            return active_enrollment and active_enrollment.is_faculty_advisor

        return self.enrollments.filter(
            is_faculty_advisor=True,
            semester=semester,
        ).exists()

    @property
    def discord_mention(self):
        if self.discord_user_id:
            return f"<@{self.discord_user_id}>"
        else:
            return str(self)

    @property
    def discord_user(self):
        return discord.get_user(self.discord_user_id) if self.discord_user_id else None

    @property
    def discord_member(self):
        return (
            discord.get_server_member(self.discord_user_id)
            if self.discord_user_id
            else None
        )

    def send_message(self, message_content: str):
        """Send a direct message to the user via Discord. If Discord is not linked or it fails, sends an email."""
        if settings.DEBUG:
            logger.info(
                f"Intercepted message to user {self} with content '{message_content}'"
            )
            return

        sent = False
        if self.discord_user_id:
            try:
                dm_channel = discord.create_user_dm_channel(self.discord_user_id)
                discord.dm_user(dm_channel["id"], message_content)
                sent = True
            except Exception as e:
                capture_exception(e)

        if not sent:
            # Send backup email
            # TODO: send_mail
            pass

    def get_active_semesters(self):
        return (
            Semester.objects.filter(enrollments__user=self.id)
            .order_by("-start_date")
            .distinct()
        )

    def get_expected_meetings(self, semester: Semester):
        # Determine what kinds of meetings this student is expected to attend
        meeting_types = [Meeting.LARGE_GROUP, Meeting.SMALL_GROUP, Meeting.WORKSHOP]
        return Meeting.objects.filter(type__in=meeting_types, semester=semester)

    def get_attendance_summary(self, semester: Semester) -> dict[str, Any]:
        """The user's expected meetings for a semester paired with their attendance, plus
        credit totals. Only meetings that take attendance count toward the totals, and
        each attendance counts for its `credit` (so half credit shows as 0.5)."""
        expected_meetings = self.get_expected_meetings(semester)
        attendances = {
            attendance.meeting_id: attendance
            for attendance in MeetingAttendance.objects.filter(
                user=self, meeting__in=expected_meetings
            ).select_related("meeting")
        }

        summary: dict[str, Any] = {
            "rows": [],
            "group_meetings_total": 0,
            "group_meetings_attended": 0,
            "workshops_total": 0,
            "workshops_attended": 0,
        }
        for meeting in expected_meetings:
            attendance = attendances.get(meeting.pk)
            summary["rows"].append({"meeting": meeting, "attendance": attendance})

            if not meeting.is_attendance_taken:
                continue
            if meeting.type in (Meeting.SMALL_GROUP, Meeting.LARGE_GROUP):
                key = "group_meetings"
            elif meeting.type == Meeting.WORKSHOP:
                key = "workshops"
            else:
                continue
            summary[f"{key}_total"] += 1
            if attendance:
                summary[f"{key}_attended"] += attendance.credit

        return summary

    def sync_discord(self, is_deleted=False):
        # Discord nickname and roles
        if self.discord_user_id:
            try:
                discord.set_member_nickname(self.discord_user_id, self.display_name)
                if self.is_approved:
                    discord.add_role_to_member(
                        self.discord_user_id, settings.DISCORD_VERIFIED_ROLE_ID
                    )
            except Exception as e:
                capture_exception(e)

    def get_absolute_url(self):
        return reverse("users_detail", args=[str(self.pk)])

    @property
    def public_name(self) -> str:
        """How the portal shows a person: first name, last initial, class year (Aimee M. \u201925).

        `display_name` (with the RCS ID) stays as the Discord nickname format.
        """
        parts = []
        if self.first_name:
            parts.append(self.first_name)
        if self.last_name:
            parts.append(f"{self.last_name[0]}.")
        if not parts:
            return self.rcs_id or self.email
        if self.role == User.RPI and self.graduation_year:
            # Typographic apostrophe for the elided century
            parts.append(f"\u2019{str(self.graduation_year)[2:]}")
        return " ".join(parts)

    def __str__(self) -> str:
        return self.public_name

    objects = UserManager()
    rpi = RPIUserManager()

    def clean(self):
        if self.role != User.RPI and self.graduation_year is not None:
            raise ValidationError("Only RPI users can have a graduation year set.")

    def save(self, *args, **kwargs):
        saved = super().save(*args, **kwargs)
        User.objects.filter(pk=self.pk).update(
            search_vector=SearchVector("first_name", "last_name", "rcs_id", "email")
        )
        return saved

    class Meta:
        ordering = [Lower("first_name"), Lower("last_name")]
        indexes = [
            models.Index(fields=["is_approved"]),
            models.Index(fields=["email"]),
            models.Index(fields=["rcs_id"]),
            models.Index(fields=["first_name", "last_name"]),
            GinIndex(fields=["search_vector"], name="user_search_gin"),
        ]


def pre_save_user(instance, sender, *args, **kwargs):
    if instance._state.adding:
        if instance.email.endswith("@rpi.edu"):
            instance.role = User.RPI
            instance.is_approved = True
            instance.rcs_id = instance.email.removesuffix("@rpi.edu").lower()

        # Search for org with matching email domain
        email_domain = instance.email.split("@")[1]
        try:
            instance.organization = Organization.objects.get(
                Q(email_domain=email_domain) | Q(email_domain_secondary=email_domain)
            )
            instance.is_approved = True

            if instance.discord_user_id and instance.organization.discord_role_id:
                try:
                    discord.add_role_to_member(
                        instance.discord_user_id, instance.organization.discord_role_id
                    )
                except HTTPError as e:
                    capture_exception(e)
                    logger.exception(
                        f"Failed to add org Discord role for {instance.organization} to {instance}",
                        exc_info=e,
                    )
        except Organization.DoesNotExist:
            pass


pre_save.connect(pre_save_user, sender=User)
# post_save.connect(sync_discord, sender=User)


class ProjectTag(TimestampedModel):
    """Represents a technology/language/framework/category/etc. that can be tagged to a project."""

    name = models.CharField(max_length=100, unique=True)

    def __str__(self) -> str:
        return self.name


class ProjectQuerySet(models.QuerySet):
    def approved(self):
        return self.filter(is_approved=True)


class Project(TimestampedModel):
    """Represents an open source project in RCOS."""

    slug = models.SlugField(unique=True)
    name = models.CharField(
        max_length=100, unique=True, help_text="The project's unique name"
    )
    owner = models.ForeignKey(
        User,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="owned_projects",
        help_text="The user that can edit the project",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="projects",
        help_text="The external organization this project belongs to",
    )
    is_approved = models.BooleanField(
        "approved?",
        default=True,
        help_text="Whether the project has been approved by Mentors/Coordinators to participate in RCOS",
    )

    description = models.TextField(
        max_length=10_000, help_text="A description of the project", blank=True
    )

    external_chat_url = models.URLField(
        blank=True,
        help_text="Optional URL to an external chat that this project uses (e.g. a Discord invite link)",
    )

    homepage_url = models.URLField(
        blank=True,
        help_text="Optional URL to a homepage for the project, potentially where it is publicly deployed or to documentation",
    )

    logo_url = models.URLField(
        blank=True,
        help_text="Optional URL to a logo for the project",
    )

    tags = models.ManyToManyField(
        ProjectTag,
        blank=True,
        related_name="projects",
        help_text="Use Ctrl or Cmd to select multiple tags that apply to your project.",
    )

    discord_role_id = models.CharField(max_length=200, blank=True)

    discord_text_channel_id = models.CharField(max_length=200, blank=True)

    discord_voice_channel_id = models.CharField(max_length=200, blank=True)

    search_vector = SearchVectorField(null=True, editable=False)

    @property
    def discord_text_channel_url(self):
        if self.discord_text_channel_id:
            return f"https://discord.com/channels/{settings.DISCORD_SERVER_ID}/{self.discord_text_channel_id}"
        return None

    def send_discord_message(self, message_content: str):
        if self.discord_text_channel_id:
            discord.send_message(
                self.discord_text_channel_id, {"content": message_content}
            )

    def sync_discord(self, is_deleted=False):
        active_semester = Semester.get_active()

        if not active_semester:
            # TODO: delete all project channels except external ones?
            logger.warning(
                f"No active semester, deleting all Discord channels and roles for project {self}"
            )
            return

        # Determine if this project is running this semester
        enrollments = self.enrollments.filter(semester=active_semester).select_related(
            "user"
        )

        if len(enrollments) > 0:
            logger.info(
                f"{self} is an active project, upserting Discord channels and roles"
            )
            # An active project, ensure roles and channels exist
            if not self.discord_role_id:
                try:
                    project_role = discord.create_role(
                        {"name": self.name, "hoist": True, "mentionable": True}
                    )

                    self.discord_role_id = project_role["id"]
                    self.save()
                    sleep(1)
                except HTTPError as e:
                    capture_exception(e)
                    logger.exception(
                        f"Failed to create project Discord role for {self}", exc_info=e
                    )

            if self.discord_role_id:
                # Apply role to team members
                for enrollment in enrollments:
                    discord_user_id = enrollment.user.discord_user_id
                    if not discord_user_id:
                        logger.warning(
                            f"Skipping {enrollment.user} since no Discord linked"
                        )
                        continue

                    if enrollment.is_project_lead:
                        try:
                            discord.add_role_to_member(
                                discord_user_id, settings.DISCORD_PROJECT_LEAD_ROLE_ID
                            )
                            sleep(1)
                        except HTTPError as e:
                            capture_exception(e)
                            logger.exception(
                                f"Failed to add Project Lead role to {enrollment.user}",
                                exc_info=e,
                            )
                    try:
                        discord.add_role_to_member(
                            discord_user_id, self.discord_role_id
                        )
                        sleep(1)
                    except HTTPError as e:
                        capture_exception(e)
                        logger.exception(
                            f"Failed to add project Discord role for {self} to {enrollment.user}",
                            exc_info=e,
                        )
        else:
            # TODO: Not an active project, DESTROY EVERY TRACE OF IT
            logger.info(
                f"{self} is a UNACTIVE project, removing Discord channels and roles"
            )
            pass

        # Channels
        # text_channel_params = None
        # # Are small groups formed yet?
        # if SmallGroup.objects.filter(semester=semester).count() > 0:
        #     raise NotImplementedError
        # else:
        #     pitch = self.is_seeking_members(semester)
        #     if pitch:
        #         # No! This is early semester, only a text channel should exist and it should be under the
        #         # Project Pairing category

        #         lead_discord_mentions = " / ".join(
        #             [
        #                 (
        #                     f"<@{e.user.discord_user_id}>"
        #                     if e.user.discord_user_id
        #                     else e.user.display_name
        #                 )
        #                 for e in self.enrollments.filter(
        #                     semester=semester, is_project_lead=True
        #                 ).select_related("user")
        #             ]
        #         )

        #         repos = "Repositories:\n" + "\n".join(
        #             [r.url for r in self.repositories.all()]
        #         )
        #         text_channel_params = {
        #             "name": self.name,
        #             "type": discord.TEXT_CHANNEL_TYPE,
        #             "parent_id": settings.DISCORD_PROJECT_PAIRING_CATEGORY_ID,
        #             "topic": inspect.cleandoc(
        #                 f"""**{self.name}**

        #                 {self.description}

        #                 Project Lead(s): {lead_discord_mentions}

        #                 Pitch: {pitch.url}

        #                 {repos}

        #                 {settings.PUBLIC_BASE_URL + reverse("projects_detail", args=(self.pk,))}
        #                 """
        #             ),
        #         }

        # if text_channel_params:
        #     if self.discord_text_channel_id:
        #         try:
        #             text_channel = discord.modify_server_channel(
        #                 self.discord_text_channel_id,
        #                 cast(discord.ModifyChannelParams, text_channel_params),
        #             )
        #         except HTTPError as e:
        #             capture_exception(e)
        #             logger.exception(
        #                 f"Failed to update project Discord text channel for {self}",
        #                 exc_info=e,
        #             )
        #     else:
        #         try:
        #             text_channel = discord.create_server_channel(
        #                 cast(discord.CreateServerChannelParams, text_channel_params)
        #             )
        #             self.discord_text_channel_id = text_channel["id"]
        #             self.save()
        #         except HTTPError as e:
        #             capture_exception(e)
        #             logger.exception(
        #                 f"Failed to create project Discord text channel for {self}",
        #                 exc_info=e,
        #             )

    def get_active_semesters(self):
        return (
            Semester.objects.filter(enrollments__project=self.id)
            .order_by("-start_date")
            .distinct()
        )

    def get_absolute_url(self):
        return reverse("projects_detail", kwargs={"slug": self.slug})

    def get_repositories(self) -> list[dict[str, Any]]:
        """Fetches GitHub details for each of this project's repositories.

        Returns one dict per repository: `source` (the ProjectRepository) and `data`
        (the GitHub repository data, or None if it couldn't be loaded). Results are
        cached per repo, successes for an hour and failures briefly, so a broken
        repo doesn't call GitHub on every page view.
        """
        sources = list(self.repositories.all())
        keys: dict[int, str | None] = {}
        for source in sources:
            parsed = github.parse_repo_url(source.url)
            keys[source.pk] = (
                f"github_repo:{parsed[0]}/{parsed[1]}".lower() if parsed else None
            )

        cached = cache.get_many([key for key in keys.values() if key])
        missing = [
            (source, key)
            for source in sources
            if (key := keys[source.pk]) and key not in cached
        ]

        if missing:
            to_cache_ok: dict[str, Any] = {}
            to_cache_failed: dict[str, Any] = {}
            try:
                results = github.get_repositories_details(
                    github.client_factory(),
                    [github.parse_repo_url(source.url) for source, _ in missing],
                )
            except Exception as e:
                logger.warning(f"Failed to fetch GitHub repositories for {self}: {e}")
                results = [None] * len(missing)

            for (_, key), result in zip(missing, results, strict=True):
                cached[key] = result or GITHUB_REPO_FAILED
                if result:
                    to_cache_ok[key] = result
                else:
                    to_cache_failed[key] = GITHUB_REPO_FAILED
            cache.set_many(to_cache_ok, 60 * 60)
            cache.set_many(to_cache_failed, 60 * 10)

        repositories = []
        for source in sources:
            data = cached.get(keys[source.pk]) if keys[source.pk] else None
            repositories.append(
                {
                    "source": source,
                    "data": None if data == GITHUB_REPO_FAILED else data,
                }
            )
        return repositories

    def get_semester_team(self, semester: Semester):
        """Fetches enrollments for a given semester with user data eagerly loaded via select_related."""
        return (
            Enrollment.objects.filter(semester=semester, project=self)
            .select_related("user")
            .order_by("-is_project_lead", "user__first_name")
        )

    def get_all_teams(self):
        """Fetches teams for each semester, grouped by semester."""
        enrollments_by_semester = defaultdict(list)
        enrollments = self.enrollments.select_related("semester", "user").order_by(
            "-semester__start_date", "-is_project_lead", "user__first_name"
        )

        for enrollment in enrollments:
            enrollments_by_semester[enrollment.semester].append(enrollment)
        return dict(enrollments_by_semester)

    def is_seeking_members(self, semester: Semester) -> Optional["ProjectPitch"]:
        return self.pitches.filter(semester=semester, project=self).first()

    def _generate_unique_slug(self, base: str) -> str:
        """Return `base`, suffixed with `-2`, `-3`, ... if needed so the slug is
        unique across projects. `slugify` is lossy (e.g. "C++" and "C#" both
        become "c"), so distinct project names can otherwise collide on slug."""
        max_length = self._meta.get_field("slug").max_length
        siblings = Project.objects.exclude(pk=self.pk) if self.pk else Project.objects
        slug = base[:max_length] or "project"
        suffix = 2
        while siblings.filter(slug=slug).exists():
            tail = f"-{suffix}"
            slug = f"{base[: max_length - len(tail)]}{tail}"
            suffix += 1
        return slug

    def save(self, *args, **kwargs):
        base = slugify(self.name) or "project"
        # (Re)generate the slug only when it is missing or no longer derived
        # from the name. A stable slug is either the base itself or the base
        # plus a `-N` de-duplication suffix; matching both avoids needlessly
        # regenerating (and re-querying) on every save -- including for names
        # whose own slug ends in a number, e.g. "Section 2" -> "section-2".
        if not self.slug or not re.fullmatch(rf"{re.escape(base)}(-\d+)?", self.slug):
            self.slug = self._generate_unique_slug(base)
        saved = super().save(*args, **kwargs)
        Project.objects.filter(pk=self.pk).update(
            search_vector=SearchVector("name", "description")
        )
        return saved

    def __str__(self) -> str:
        return self.name

    objects: Manager["Project"] = ProjectQuerySet.as_manager()

    class Meta:
        ordering = [Lower("name")]
        get_latest_by = "created_at"
        indexes = [
            models.Index(fields=["name", "description"]),
            GinIndex(fields=["search_vector"], name="project_search_gin"),
        ]


# post_save.connect(sync_discord, sender=Project)


class ProjectRepository(TimestampedModel):
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="repositories"
    )
    url = models.URLField(help_text="URL of GitHub repository")

    @property
    def short_name(self):
        parsed = github.parse_repo_url(self.url)
        return f"{parsed[0]}/{parsed[1]}" if parsed else self.url

    def __str__(self) -> str:
        return self.url


class ProjectPitch(TimestampedModel):
    semester = models.ForeignKey(
        Semester, on_delete=models.CASCADE, related_name="project_pitches"
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="pitches"
    )
    url = models.URLField(
        "Presentation URL",
        help_text="Direct link to the pitch presentation (usually a Google Slides link)",
    )

    def __str__(self) -> str:
        return f"{self.semester} {self.project} Pitch: {self.url}"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "project"], name="unique_semester_pitch"
            )
        ]


class ProjectProposal(TimestampedModel):
    semester = models.ForeignKey(
        Semester, on_delete=models.CASCADE, related_name="project_proposals"
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="proposals"
    )
    url = models.URLField(
        "Proposal Document URL",
        help_text="Link to the proposal document, typically a Google Doc. Make sure it is publicly viewable!",
    )

    grade = models.DecimalField(
        max_digits=3,
        null=True,
        blank=True,
        decimal_places=1,
        help_text="The grade assigned to this proposal",
    )
    grader = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="graded_project_proposals",
    )
    grader_comments = models.TextField(
        max_length=10000,
        blank=True,
        help_text="Optional comments from the grader",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "project"], name="unique_semester_proposal"
            )
        ]


class ProjectPresentation(TimestampedModel):
    semester = models.ForeignKey(
        Semester, on_delete=models.CASCADE, related_name="project_presentations"
    )
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="presentations"
    )
    url = models.URLField(help_text="Link to the actual presentation")

    grade = models.DecimalField(
        max_digits=3,
        null=True,
        blank=True,
        decimal_places=1,
        help_text="The grade assigned to this presentation",
    )
    grader = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="graded_project_presentations",
    )
    grader_comments = models.TextField(
        max_length=10000,
        blank=True,
        help_text="Optional comments from the grader",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "project"], name="unique_semester_presentation"
            )
        ]


class ProjectEnrollmentApplication(TimestampedModel):
    """Represents an application from a student to join a project."""

    semester = models.ForeignKey(
        Semester,
        on_delete=models.CASCADE,
        related_name="project_enrollment_applications",
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="project_enrollment_applications"
    )
    project = models.ForeignKey(
        Project,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="enrollment_applications",
    )
    is_accepted = models.BooleanField(null=True, default=None)
    why = models.TextField(
        max_length=10000, help_text="Why you want to join the project?"
    )
    experience = models.TextField(
        max_length=10000,
        help_text="What prior knowledge/experience related to this project do you have?",
    )

    rejection_reason = models.CharField(
        max_length=200,
        blank=True,
        help_text="Why the project lead rejected the application",
    )

    def accept(self):
        """Approves the user's request to join this project. Enrolls the user to the project and marks as approved."""
        if self.is_accepted is not None:
            return

        # Mark as accepted
        self.is_accepted = True

        # Upsert enrollment
        Enrollment.objects.update_or_create(
            semester=self.semester, user=self.user, defaults={"project": self.project}
        )

        self.save()

        # Notify user
        self.user.send_message(
            f"🎉 You've been accepted onto the **{self.project}** team!"
        )

    def reject(self):
        if self.is_accepted is not None:
            return

        # Mark as denied
        self.is_accepted = False

        self.save()

        # Notify user
        self.user.send_message(
            f"⚠ **{self.project}** has decided to not move forward with your application for the following reason:\n{self.rejection_reason}!"
        )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "user"],
                condition=Q(is_accepted=True),
                name="unique_accepted_application",
            )
        ]


class Enrollment(TimestampedModel):
    semester = models.ForeignKey(
        Semester, on_delete=models.CASCADE, related_name="enrollments"
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="enrollments")
    project = models.ForeignKey(
        Project,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="enrollments",
    )
    credits = models.IntegerField(
        default=0,
        help_text="How many course credits the user is participating in RCOS for this semester. 0 means just for experience.",
    )
    is_for_pay = models.BooleanField(
        "for pay?",
        default=False,
        help_text="Whether the user is participating in RCOS for pay instead of course credit",
    )
    is_project_lead = models.BooleanField("project lead?", default=False)
    is_coordinator = models.BooleanField("coordinator?", default=False)
    is_mentor = models.BooleanField("mentor?", default=False)
    is_faculty_advisor = models.BooleanField("faculty advisor?", default=False)

    final_grade = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        help_text="The user's final grade for this semester (if taken for credits)",
        null=True,
        blank=True,
    )

    notes_markdown = models.TextField(
        max_length=10000,
        blank=True,
        help_text="Private notes for admins about this user for this semester",
    )

    def sync_discord(self, is_deleted=False):
        pass

    def get_absolute_url(self):
        return (
            reverse("users_detail", args=[str(self.user_id)])
            + "?semester="
            + str(self.semester_id)
        )

    def __str__(self) -> str:
        return f"{self.semester.name} - {self.user} - {self.project or 'No project'}"

    class Meta:
        indexes = [
            models.Index(fields=["user", "semester"]),
            models.Index(fields=["user"]),
            models.Index(fields=["semester"]),
            models.Index(fields=["semester", "project"]),
            models.Index(fields=["semester", "is_mentor"]),
            models.Index(fields=["semester", "is_coordinator"]),
            models.Index(fields=["semester", "is_project_lead"]),
            models.Index(fields=["project", "semester"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "user"], name="unique_semester_enrollment"
            )
        ]
        ordering = ["semester", "user__first_name"]
        get_latest_by = ["semester"]


# post_save.connect(sync_discord, sender=Enrollment)


class PublicManager(models.Manager):
    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .filter(is_published=True)
            .exclude(type=Meeting.COORDINATOR)
            .exclude(type=Meeting.MENTOR)
        )


class Meeting(TimestampedModel):
    SMALL_GROUP = "small_group"
    LARGE_GROUP = "large_group"
    WORKSHOP = "workshop"
    MENTOR = "mentor"
    COORDINATOR = "coordinator"
    OFFICE_HOURS = "office_hours"
    TYPE_CHOICES = (
        (SMALL_GROUP, "Small Group"),
        (LARGE_GROUP, "Large Group"),
        (WORKSHOP, "Workshop"),
        (OFFICE_HOURS, "Office Hours"),
        (MENTOR, "Mentor"),
        (COORDINATOR, "Coordinator"),
    )
    TYPE_COLORS = {
        SMALL_GROUP: "#ffbac8",
        LARGE_GROUP: "#bbbbff",
        OFFICE_HOURS: "#a7d1ff",
        WORKSHOP: "#ffedbb",
        MENTOR: "#78b9af",
        COORDINATOR: "#f8bb14",
    }

    semester = models.ForeignKey(
        Semester,
        on_delete=models.CASCADE,
        related_name="meetings",
        default=Semester.get_active,
    )
    name = models.CharField(
        max_length=100, blank=True, help_text="The optional title of the meeting"
    )
    host = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        help_text="Optional host for the meeting (e.g. mentor hosting a workshop)",
        limit_choices_to=Q(role=User.RPI),
    )
    type = models.CharField(choices=TYPE_CHOICES, max_length=100, default=SMALL_GROUP)
    is_published = models.BooleanField(
        "published?", default=True, help_text="Whether the meeting is visible to users"
    )
    is_attendance_taken = models.BooleanField(
        "attendance taken?",
        default=True,
        help_text="Whether attendance is taken at this meeting. If false, all expected users are counted as attended.",
    )
    is_check_in_enabled = models.BooleanField(
        "check-in enabled?",
        default=False,
        help_text="Whether students must also submit a check-in code within 15 minutes of the start. Students who submit only one of the check-in and check-out codes get half credit.",
    )
    starts_at = models.DateTimeField(help_text="When the meeting starts")
    ends_at = models.DateTimeField(help_text="When the meeting ends")
    check_out_released_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="With check-in turned on, when an admin opened check-out early for every room (e.g. the meeting ended early). Blank to use the normal window.",
    )
    room = models.ForeignKey(
        Room,
        on_delete=models.RESTRICT,
        blank=True,
        null=True,
        help_text="Physical location of the meeting, or blank if on Discord",
    )
    description_markdown = models.TextField(
        max_length=10000,
        blank=True,
        help_text="Optional publicly displayed description for the meeting. Supports Markdown.",
    )

    presentation_url = models.URLField(
        blank=True,
        help_text="The URL to the meeting's slideshow presentation if exists",
    )

    recording_url = models.URLField(
        blank=True, help_text="The URL to the meeting's recording (optional)"
    )

    attendance_chance_verification_required = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=Decimal("0.25"),
        help_text="The % chance that a student submitting attendance will have to be verified (as a decimal)",
    )

    discord_event_id = models.CharField(
        blank=True,
        max_length=len("759071349561491526") + 5,
        help_text="Automatically managed, do not touch!",
    )

    # Relationships
    attendances = models.ManyToManyField(
        User,
        through="MeetingAttendance",
        related_name="meeting_attendances",
        through_fields=("meeting", "user"),
    )

    objects = models.Manager()

    public = PublicManager()
    """Public meetings that can be displayed to all users (and not logged in users)"""

    @property
    def presentation_embed_url(self):
        # e.g. https://docs.google.com/presentation/d/1McqgFPrXd3efJty39ekgZpj2kVwapkY6iuU6zGFKuEA/edit#slide=id.g550345e1c6_0_74
        if (
            self.presentation_url
            and "docs.google.com/presentation/d" in self.presentation_url
        ):
            match = re.search(r"[-\w]{25,}", self.presentation_url)
            if match:
                presentation_id = match.group()
                return f"https://docs.google.com/presentation/d/{presentation_id}/embed"
        return None

    @property
    def display_name(self):
        return self.name or self.get_type_display()

    @property
    def color(self):
        return (
            Meeting.TYPE_COLORS[self.type]
            if self.type in Meeting.TYPE_COLORS
            else "grey"
        )

    @property
    def is_over(self):
        now = timezone.now()
        return self.ends_at < now

    @property
    def is_upcoming(self):
        now = timezone.now()
        return self.starts_at > now

    @property
    def is_ongoing(self):
        now = timezone.now()
        return self.starts_at < now < self.ends_at

    @property
    def is_accepting_attendance_codes(self):
        """Attendance codes are accepted from the start of the meeting until a grace period after it ends."""
        now = timezone.now()
        return self.starts_at < now < self.ends_at + ATTENDANCE_CODE_GRACE_PERIOD

    def clean(self):
        super().clean()
        # Credit depends on this setting, so changing it once attendance has been
        # submitted would change everyone's credit after the fact.
        if (
            self.pk
            and Meeting.objects.filter(pk=self.pk)
            .exclude(is_check_in_enabled=self.is_check_in_enabled)
            .exists()
            and MeetingAttendance.objects.filter(meeting_id=self.pk).exists()
        ):
            raise ValidationError(
                {
                    "is_check_in_enabled": "Check-in can't be turned on or off once attendance has been submitted for this meeting."
                }
            )

    @property
    def is_accepting_check_in_codes(self):
        """With check-in turned on, check-in codes are accepted until a cutoff after the start."""
        now = timezone.now()
        return (
            self.is_check_in_enabled
            and self.starts_at < now < self.starts_at + CHECK_IN_CUTOFF
        )

    @property
    def is_accepting_check_out_codes(self):
        """Whether check-out codes are accepted for every room (see is_check_out_open)."""
        return self.is_check_out_open()

    def check_out_opens_at(self, code_released_at=None):
        """With check-in turned on, when check-out codes start being accepted: shortly
        before the end, or earlier if check-out was released for the whole meeting or
        (code_released_at) for one room's code."""
        released = [
            r for r in (self.check_out_released_at, code_released_at) if r is not None
        ]
        return min([self.ends_at - CHECK_OUT_OPENS_BEFORE_END, *released])

    def is_check_out_open(self, code_released_at=None):
        """Check-out codes are the regular attendance codes. With check-in turned on, they
        are only accepted from check_out_opens_at until the grace period after the end."""
        if not self.is_check_in_enabled:
            return self.is_accepting_attendance_codes
        now = timezone.now()
        return (
            self.check_out_opens_at(code_released_at)
            <= now
            < self.ends_at + ATTENDANCE_CODE_GRACE_PERIOD
        )

    @property
    def expected_attendance_users(self):
        # Get expected users based on meeting type and desired small group
        if self.type == Meeting.COORDINATOR:
            expected_users = User.rpi.filter(
                Q(enrollments__semester=self.semester_id)
                & (
                    Q(enrollments__is_coordinator=True)
                    | Q(enrollments__is_faculty_advisor=True)
                )
            )
        elif self.type == Meeting.MENTOR:
            expected_users = User.rpi.filter(
                enrollments__semester=self.semester_id, enrollments__is_mentor=True
            )
        else:
            expected_users = User.rpi.filter(enrollments__semester=self.semester_id)
        return expected_users

    def get_attendance_data(self, small_group: Optional["SmallGroup"] = None):
        expected_users = self.expected_attendance_users

        query = {"meeting": self}

        if small_group:
            small_group_user_ids = (
                small_group.get_users().values_list("pk", flat=True)
                if small_group
                else None
            )
            expected_users = expected_users.filter(pk__in=small_group_user_ids)
            query["user__in"] = small_group_user_ids

        submitted_attendances = MeetingAttendance.objects.filter(
            **query
        ).select_related("user", "submitted_by", "meeting")

        needs_verification_attendances = []
        attendances = []
        attended_ids = set()
        for attendance in submitted_attendances:
            attendance: MeetingAttendance
            if attendance.is_verified:
                attendances.append(attendance)
            else:
                needs_verification_attendances.append(attendance)
            attended_ids.add(attendance.user.pk)

        non_attended_users = expected_users.exclude(pk__in=attended_ids)

        expected_users_count = expected_users.count()
        attendance_credit = sum(attendance.credit for attendance in attendances)

        return {
            "expected_users": expected_users,
            "needs_verification_attendances": needs_verification_attendances,
            "attendances": attendances,
            "non_attended_users": non_attended_users,
            "attendance_credit": attendance_credit,
            "attendance_ratio": attendance_credit / expected_users_count
            if expected_users_count > 0
            else 0,
        }

    def get_small_group_attendance_ratios(self):
        small_groups = {}
        for small_group in SmallGroup.objects.filter(semester_id=self.semester_id):
            attendance_data = self.get_attendance_data(small_group)
            small_groups[small_group.name] = attendance_data["attendance_ratio"]

        return small_groups

    @property
    def attended_users(self):
        return self.attendances.filter(meetingattendance__is_verified=True)

    @classmethod
    def get_ongoing(cls, user):
        now = timezone.now()
        return (
            cls.get_user_queryset(user)
            .filter(is_published=True, starts_at__lte=now, ends_at__gte=now)
            .first()
        )

    def get_absolute_url(self):
        return reverse("meetings_detail", args=[str(self.id)])

    def sync_discord(self, is_deleted=False):
        description = f"""**{self.get_type_display()} Meeting**

        View details: {settings.PUBLIC_BASE_URL}/meetings/{self.pk}
        {f"Slides: {self.presentation_url}" if self.presentation_url else ""}
        """

        try:
            if is_deleted:
                discord.delete_server_event(self.discord_event_id)
                self.discord_event_id = ""
                self.save()
            else:
                if self.is_ongoing or self.is_upcoming:
                    if not self.discord_event_id and self.is_published:
                        event = discord.create_server_event(
                            name=self.display_name,
                            scheduled_start_time=self.starts_at.isoformat(),
                            scheduled_end_time=self.ends_at.isoformat(),
                            description=description,
                            location=str(self.room),
                        )
                        self.discord_event_id = event["id"]
                        self.save()
                    elif self.discord_event_id and self.is_published:
                        discord.update_server_event(
                            self.discord_event_id,
                            name=self.display_name,
                            scheduled_start_time=self.starts_at.isoformat(),
                            scheduled_end_time=self.ends_at.isoformat(),
                            description=description,
                            location=str(self.room),
                        )
                    elif self.discord_event_id and not self.is_published:
                        discord.delete_server_event(self.discord_event_id)
                        self.discord_event_id = ""
                        self.save()
        except Exception as e:
            capture_exception(e)

    def __str__(self) -> str:
        starts_at = timezone.localtime(self.starts_at)
        date_format = (
            "D, M j" if starts_at.year == timezone.localtime().year else "D, M j, Y"
        )
        return " · ".join(
            [
                self.display_name,
                formats.date_format(starts_at, date_format),
                formats.date_format(starts_at, "P"),
            ]
        )

    @classmethod
    def get_user_queryset(cls, user):
        if user.is_authenticated:
            active_enrollment = user.get_active_enrollment()
            queryset = cls.objects
            if user.is_superuser or (
                active_enrollment and active_enrollment.is_coordinator
            ):
                pass
            elif active_enrollment and active_enrollment.is_mentor:
                queryset = queryset.exclude(
                    is_published=False, type=Meeting.COORDINATOR
                )
            else:
                queryset = queryset.exclude(
                    is_published=False, type__in=(Meeting.MENTOR, Meeting.COORDINATOR)
                )
        else:
            queryset = cls.public

        return queryset

    class Meta:
        ordering = ["starts_at"]
        get_latest_by = ["starts_at"]


# post_save.connect(sync_discord, sender=Meeting)
# post_delete.connect(sync_discord_on_delete, sender=Meeting)


class MeetingAttendanceManager(models.Manager):
    def get_queryset(self) -> models.QuerySet:
        return super().get_queryset().select_related("user")


class MeetingAttendance(TimestampedModel):
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    is_verified = models.BooleanField(default=True)
    submitted_by = models.ForeignKey(
        User,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        help_text="The user that submitted the attendance for user (either them or an administrator).",
        related_name="submitted_attendances",
    )
    checked_in_at = models.DateTimeField(
        blank=True, null=True, help_text="When the user submitted a check-in code"
    )
    checked_out_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="When the user submitted a check-out (regular attendance) code",
    )

    @property
    def credit(self) -> int | float:
        """How much this attendance counts for: 1 for full credit, 0.5 when check-in is
        turned on and the user submitted only one of the two codes themselves, and 0
        while it is unverified. Attendance added by someone else (a Mentor) is full credit."""
        if not self.is_verified:
            return 0
        if (
            self.meeting.is_check_in_enabled
            and self.submitted_by_id == self.user_id
            and (self.checked_in_at is None) != (self.checked_out_at is None)
        ):
            return 0.5
        return 1

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["meeting", "user"], name="unique_meeting_attendance"
            )
        ]
        indexes = [
            models.Index(fields=["meeting"]),
            models.Index(fields=["user"]),
            models.Index(fields=["meeting", "is_verified"]),
            models.Index(fields=["meeting", "user"]),
        ]

    objects = MeetingAttendanceManager()


class MentorApplication(TimestampedModel):
    """Represents a submitted application by a student to be a Mentor for a particular semester."""

    semester = models.ForeignKey(
        Semester, on_delete=models.CASCADE, related_name="mentor_applications"
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="mentor_applications"
    )
    why = models.TextField(
        max_length=10000, help_text="Why do you want to be a Mentor?"
    )
    skills = models.ManyToManyField(
        ProjectTag,
        blank=True,
        related_name="mentor_applications",
        help_text="What skills can you offer help for?",
    )
    is_accepted = models.BooleanField(
        "accepted?", null=True, default=None, help_text="Was this application accepted"
    )

    def accept(self):
        if not self.semester.is_active:
            return

        self.is_accepted = True
        self.save()

        Enrollment.objects.update_or_create(
            user=self.user_id, semester=self.semester_id, defaults={"is_mentor": True}
        )

        # Notify user
        self.user.send_message(
            "✅ Your RCOS Mentor application has been **accepted**. You'll be contacted shortly by the Coordinators. Welcome to the team!"
        )

        # TODO: Add Mentors Discord role

    def deny(self):
        if not self.semester.is_active:
            return

        self.is_accepted = False
        self.save()

        # TODO: figure out message
        # self.user.send_message()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["semester", "user"], name="unique_mentor_application"
            )
        ]


class SmallGroup(TimestampedModel):
    semester = models.ForeignKey(
        Semester,
        on_delete=models.CASCADE,
        related_name="small_groups",
    )
    name = models.CharField(
        max_length=100, blank=True, help_text="Public-facing name of the Small Group"
    )
    room = models.ForeignKey(Room, on_delete=models.RESTRICT, blank=True, null=True)
    discord_category_id = models.CharField(max_length=200, blank=True)
    discord_role_id = models.CharField(max_length=200, blank=True)

    projects = models.ManyToManyField(Project, related_name="small_groups")
    mentors = models.ManyToManyField(User, related_name="mentored_small_groups")

    @property
    def display_name(self):
        if self.name:
            return self.name
        if self.room:
            return str(self.room)
        return "Unnamed Small Group"

    def get_absolute_url(self):
        return reverse("small_groups_detail", args=[str(self.id)])

    def get_enrollments(self):
        """Get all enrollments for projects in this small group."""
        return Enrollment.objects.filter(
            semester_id=self.semester_id, project__in=self.projects.all()
        ).select_related("user", "project")

    def get_users(self):
        return User.objects.filter(enrollments__in=self.get_enrollments())

    def has_user(self, user):
        return self.projects.filter(
            enrollments__user=user, enrollments__semester=self.semester
        ).exists()

    def __str__(self) -> str:
        return self.display_name

    class Meta:
        ordering = ["semester", Lower("name"), "room"]


class MeetingAttendanceCode(TimestampedModel):
    CHECK_IN = "check_in"
    CHECK_OUT = "check_out"
    KIND_CHOICES = (
        (CHECK_IN, "Check-in"),
        (CHECK_OUT, "Check-out"),
    )

    code = models.CharField(max_length=20, primary_key=True)
    meeting = models.ForeignKey(
        Meeting, on_delete=models.CASCADE, related_name="attendance_codes"
    )
    small_group = models.ForeignKey(
        SmallGroup,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="attendance_codes",
    )
    kind = models.CharField(
        choices=KIND_CHOICES,
        max_length=20,
        default=CHECK_OUT,
        help_text="Check-in codes are only used when the meeting has check-in turned on. Check-out codes are the regular attendance codes.",
    )
    released_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="For a check-out code, when a Mentor or admin opened it early for this room (e.g. the meeting ended early). Blank to use the normal window.",
    )

    @property
    def is_valid(self):
        if self.kind == MeetingAttendanceCode.CHECK_IN:
            return self.meeting.is_accepting_check_in_codes
        return self.meeting.is_check_out_open(self.released_at)

    def __str__(self) -> str:
        return self.code or "Unknown Attendance Code"

    class Meta:
        indexes = [
            models.Index(fields=["code"]),
            models.Index(fields=["meeting"]),
            models.Index(fields=["meeting", "small_group"]),
        ]
        constraints = [
            # Don't allow multiple attendance codes of the same kind for the same meeting and small group
            # Unfortunately, this doesn't prevent duplicate attendance codes for null small group and same meeting
            models.UniqueConstraint(
                fields=["meeting", "small_group", "kind"],
                name="unique_meeting_attendance_small_group_kind_code",
            )
        ]


class StatusUpdate(TimestampedModel):
    semester = models.ForeignKey(
        Semester, on_delete=models.CASCADE, related_name="status_updates"
    )
    name = models.CharField(
        max_length=200,
        blank=True,
        help_text="Optional title to display on Status Update page",
    )
    opens_at = models.DateTimeField(
        help_text="The date and time the status update opens for submissions"
    )
    closes_at = models.DateTimeField(
        help_text="The date and time the status update stops accepting submissions"
    )

    @property
    def display_name(self):
        return (
            (self.name or "Status Update")
            + " "
            + timezone.localtime(self.opens_at).strftime("%x")
        )

    def __str__(self) -> str:
        return self.display_name

    class Meta:
        ordering = ("semester", "opens_at")
        get_latest_by = "opens_at"


class StatusUpdateSubmission(TimestampedModel):
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="status_update_submissions"
    )
    status_update = models.ForeignKey(
        StatusUpdate, on_delete=models.CASCADE, related_name="submissions"
    )

    previous_week = models.TextField(max_length=10000)
    next_week = models.TextField(max_length=10000)
    blockers = models.TextField(max_length=10000)

    grade = models.DecimalField(
        max_digits=1,
        null=True,
        blank=True,
        decimal_places=1,
        help_text="The grade assigned to this submission",
    )
    grader = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="graded_status_update_submissions",
    )
    grader_comments = models.TextField(
        max_length=10000,
        blank=True,
        help_text="Optional comments from the grader to the submitter",
    )

    def __str__(self) -> str:
        return f"{self.user.display_name} submission for {self.status_update}"

    class Meta:
        ordering = ["created_at"]


class ShortLink(TimestampedModel):
    code = models.CharField(max_length=20, primary_key=True)
    url = models.URLField()

    def __str__(self) -> str:
        return f"{settings.PUBLIC_BASE_URL}/{self.code}"

    class Meta:
        indexes = [
            models.Index(fields=["code"]),
        ]
