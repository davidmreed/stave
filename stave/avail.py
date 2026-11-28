import functools
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Generator, Tuple, List
from uuid import UUID
import enum

from django.db import transaction
from django.db.models import Prefetch, QuerySet

from . import models


class ConflictKind(enum.Enum):
    NONE = 1
    NON_SWAPPABLE_CONFLICT = 2
    SWAPPABLE_CONFLICT = 3


ConflictKind.do_not_call_in_templates = True


class UserNotAvailableException(Exception):
    pass


@dataclass
class ApplicationEntry:
    application: models.Application
    user_game_count: int
    availability_status: ConflictKind
    conflicting_roles: List[models.Role] | None = None


@dataclass
class UserAvailabilityEntry:
    crew: models.Crew
    role: models.Role
    # Denormalize these off the crew's Game
    # to avoid excess queries.
    start_time: datetime | None
    end_time: datetime | None
    exclusive: bool

    def overlaps(
        self,
        other: "UserAvailabilityEntry",
        swappable_role_groups: set[models.RoleGroup],
    ) -> ConflictKind:
        has_times = None not in (
            self.start_time,
            self.end_time,
            other.start_time,
            other.end_time,
        )
        if (
            self.start_time == other.start_time
            and self.end_time == other.end_time
            and self.crew.role_group == other.crew.role_group
        ):
            # This is a self-swap: either the same crew entirely,
            # or an override crew and a static crew assigned to the
            # same game. That means we need to account for role
            # exclusiveness: the two roles could be complementary.
            if self.exclusive and other.exclusive:
                return ConflictKind.SWAPPABLE_CONFLICT
            else:
                return ConflictKind.NONE
        elif has_times:
            # This is a comparison between two override crews, which always
            # have defined start and end times, or between two assigned static crews
            # or an assigned static crew and an override crew, which will
            # also have times.
            time_overlap = (
                self.start_time < other.end_time and self.end_time > other.start_time
            )

            if time_overlap:
                if (
                    other.crew.role_group in swappable_role_groups
                    or other.crew.role_group == self.crew.role_group
                ):
                    return ConflictKind.SWAPPABLE_CONFLICT
                else:
                    return ConflictKind.NON_SWAPPABLE_CONFLICT

        elif self.crew.kind == other.crew.kind:
            # This comparison is between static crews _without_ assignments
            # or between event crews. No times involved.
            if other.crew.role_group in swappable_role_groups:
                return ConflictKind.SWAPPABLE_CONFLICT
            else:
                return ConflictKind.NON_SWAPPABLE_CONFLICT

        return ConflictKind.NONE


class ScheduleManager:
    event: models.Event

    def __init__(self, event: models.Event, role_groups: QuerySet[models.RoleGroup]):
        self.event = event
        self.event = (
            models.Event.objects.filter(id=event.id)
            .prefetch_related(
                Prefetch("role_groups", queryset=role_groups),
                "role_groups__roles",
                Prefetch(
                    "games",
                    queryset=models.Game.objects.filter(
                        role_groups__in=role_groups
                    ).distinct(),
                ),
                Prefetch(
                    "games__role_group_crew_assignments",
                    queryset=models.RoleGroupCrewAssignment.objects.filter(
                        role_group__in=role_groups
                    ).select_related("crew", "role_group"),
                ),
                "games__role_group_crew_assignments__crew__role_group__roles",
                "games__role_group_crew_assignments__crew_overrides__role_group__roles",
                Prefetch(
                    "games__role_group_crew_assignments__crew__assignments",
                    queryset=models.CrewAssignment.objects.select_related(
                        "user", "role", "role__role_group"
                    ),
                ),
                Prefetch(
                    "games__role_group_crew_assignments__crew_overrides__assignments",
                    queryset=models.CrewAssignment.objects.select_related(
                        "user", "role", "role__role_group"
                    ),
                ),
                Prefetch(
                    "crews",
                    queryset=models.Crew.objects.filter(
                        role_group__in=role_groups
                    ).select_related("role_group"),
                ),
                "crews__role_group__roles",
                Prefetch(
                    "crews__assignments",
                    queryset=models.CrewAssignment.objects.select_related(
                        "user", "role", "role__role_group"
                    ),
                ),
            )
            .select_related("league")
        ).first()

    @property
    @functools.cache
    def static_crews(self) -> list[models.Crew]:
        return [
            crew
            for crew in self.event.crews.all()
            if crew.kind == models.CrewKind.GAME_CREW
        ]

    @property
    @functools.cache
    def event_crews(self) -> list[models.Crew]:
        return [
            crew
            for crew in self.event.crews.all()
            if crew.kind == models.CrewKind.EVENT_CREW
        ]


class AvailabilityManager:
    application_form: models.ApplicationForm

    @classmethod
    def with_application_form(
        klass, application_form: models.ApplicationForm
    ) -> "AvailabilityManager":
        application_form: models.ApplicationForm = (
            models.ApplicationForm.objects.filter(id=application_form.id)
            .prefetch_related(
                "role_groups",
                "role_groups__roles",
                Prefetch(
                    "applications",
                    queryset=models.Application.objects.select_related("user"),
                ),
                Prefetch(
                    "applications__roles",
                    queryset=models.Role.objects.select_related("role_group"),
                ),
                Prefetch(
                    "applications__availability_by_game",
                ),
                Prefetch(
                    "event__games",
                ),
                Prefetch(
                    "event__games__role_group_crew_assignments",
                    queryset=models.RoleGroupCrewAssignment.objects.select_related(
                        "crew", "role_group"
                    ),
                ),
                "event__games__role_group_crew_assignments__crew__role_group__roles",
                "event__games__role_group_crew_assignments__crew_overrides__role_group__roles",
                Prefetch(
                    "event__games__role_group_crew_assignments__crew__assignments",
                    queryset=models.CrewAssignment.objects.select_related(
                        "user", "role", "role__role_group"
                    ),
                ),
                Prefetch(
                    "event__games__role_group_crew_assignments__crew_overrides__assignments",
                    queryset=models.CrewAssignment.objects.select_related(
                        "user", "role", "role__role_group"
                    ),
                ),
                Prefetch(
                    "event__crews",
                    queryset=models.Crew.objects.filter(
                        role_group__in=application_form.role_groups.all()
                    ).select_related("role_group"),
                ),
                "event__crews__role_group__roles",
                Prefetch(
                    "event__crews__assignments",
                    queryset=models.CrewAssignment.objects.select_related(
                        "user", "role", "role__role_group"
                    ),
                ),
            )
            .select_related("event", "event__league")
        ).first()
        am = AvailabilityManager()
        am.application_form = application_form

        return am

    @property
    @functools.cache
    def applications(self) -> list[models.Application]:
        return list(self.application_form.applications.all())

    @property
    @functools.cache
    def applications_by_status(
        self,
    ) -> dict[models.ApplicationStatus, list[models.Application]]:
        apps = {}
        for application in self.applications:
            apps.setdefault(application.status, []).append(application)

        return apps

    @functools.cache
    def get_applications_in_statuses(
        self, statuses: tuple[models.ApplicationStatus]
    ) -> list[models.Application]:
        apps = []
        for status in statuses:
            apps.extend(self.applications_by_status.get(status, []))

        return sorted(apps, key=lambda a: a.user.preferred_name.lower())

    @property
    @functools.cache
    def role_groups(self) -> set[models.RoleGroup]:
        return set(self.application_form.role_groups.all())

    @property
    @functools.cache
    def static_crews(self) -> list[models.Crew]:
        return [
            crew
            for crew in self.application_form.event.crews.all()
            if crew.kind == models.CrewKind.GAME_CREW
        ]

    @property
    @functools.cache
    def event_crews(self) -> list[models.Crew]:
        return [
            crew
            for crew in self.application_form.event.crews.all()
            if crew.kind == models.CrewKind.EVENT_CREW
        ]

    @property
    def game_crew_assignments(
        self,
    ) -> Generator[Tuple[models.Game, models.CrewAssignment]]:
        for game in self.application_form.event.games.all():
            for rgca in game.role_group_crew_assignments.all():
                for ca in rgca.effective_crew_by_role_id().values():
                    yield (game, ca)

    @property
    @functools.cache
    def user_availability(self) -> dict[UUID, list[UserAvailabilityEntry]]:
        user_assigned_times_map = defaultdict(list)

        for game, assignment in self.game_crew_assignments:
            if assignment.user_id:
                user_assigned_times_map[assignment.user_id].append(
                    UserAvailabilityEntry(
                        crew=assignment.crew,
                        role=assignment.role,
                        start_time=game.start_time,
                        end_time=game.end_time,
                        exclusive=not assignment.role.nonexclusive,
                    )
                )

        return user_assigned_times_map

    def get_game_count_for_user(self, user: models.User) -> int:
        # Note that user_availability only includes game crew assignments.

        # This expression ensures that multiple assignments in the same
        # time window get coalesced.
        return len(
            set(
                (a.start_time, a.end_time)
                for a in self.user_availability.get(user.id, [])
            )
        )

    @property
    @functools.cache
    def game_counts_by_user(self) -> dict[UUID, int]:
        map = defaultdict(lambda: 0)
        map.update(
            {
                user_id: self.get_game_count_for_user(models.User(id=user_id))
                for user_id in self.user_availability
            }
        )
        return map

    @property
    @functools.cache
    def user_event_availability(self) -> dict[UUID, list[UserAvailabilityEntry]]:
        user_event_map = defaultdict(list)
        for crew in self.event_crews:
            for assignment in crew.assignments.all():
                user_event_map[assignment.user_id].append(
                    UserAvailabilityEntry(
                        crew,
                        assignment.role,
                        None,
                        None,
                        not assignment.role.nonexclusive,
                    )
                )

        return user_event_map

    @property
    @functools.cache
    def user_static_crew_availability(self) -> dict[UUID, list[UserAvailabilityEntry]]:
        user_static_map = defaultdict(list)
        for crew in self.static_crews:
            for assignment in crew.assignments.all():
                user_static_map[assignment.user_id].append(
                    UserAvailabilityEntry(
                        crew,
                        assignment.role,
                        None,
                        None,
                        not assignment.role.nonexclusive,
                    )
                )

        return user_static_map

    @property
    @functools.cache
    def user_game_counts(self) -> dict[UUID, int]:
        return {
            a.user.id: self.get_game_count_for_user(a.user)
            for a in self.all_applications
        }

    def get_application_counts(
        self, crew: models.Crew, game: models.Game | None, role: models.Role
    ) -> tuple[int, int]:
        return (
            len(
                [
                    a
                    for a in self.get_application_entries(crew, game, role)
                    if a.availability_status is ConflictKind.NONE
                ]
            ),
            len(self.get_potential_applications(crew, game, role)),
        )

    @functools.cache
    def get_potential_applications(
        self, crew: models.Crew, game: models.Game | None, role: models.Role
    ) -> list[models.Application]:
        potential_applications = [
            app
            for app in self.applications
            if (
                role.name in app.role_names_by_role_group_id()[role.role_group_id]
                and app.status not in models.CLOSED_STATUSES
            )
        ]
        return self._filter_for_basic_availability(potential_applications, crew, game)

    @functools.cache
    def get_application_entries(
        self, crew: models.Crew, game: models.Game | None, role: models.Role
    ) -> list[ApplicationEntry]:
        apps = self.get_potential_applications(crew, game, role)
        avail = self._get_avail_data_for_crew_kind(crew.kind)
        entries = []

        entry = UserAvailabilityEntry(
            crew,
            role,
            game.start_time if game else None,
            game.end_time if game else None,
            not role.nonexclusive,
        )

        for app in apps:
            game_count = self.get_game_count_for_user(app.user)
            overlaps = defaultdict(list)
            for t in avail[app.user_id]:
                overlap_kind = t.overlaps(entry, self.role_groups)
                overlaps[overlap_kind].append(t)

            if specific_overlaps := overlaps[ConflictKind.NON_SWAPPABLE_CONFLICT]:
                entries.append(
                    ApplicationEntry(
                        application=app,
                        user_game_count=game_count,
                        availability_status=ConflictKind.NON_SWAPPABLE_CONFLICT,
                        conflicting_roles=[o.role for o in specific_overlaps],
                    )
                )
            elif specific_overlaps := overlaps[ConflictKind.SWAPPABLE_CONFLICT]:
                entries.append(
                    ApplicationEntry(
                        application=app,
                        user_game_count=game_count,
                        availability_status=ConflictKind.SWAPPABLE_CONFLICT,
                        conflicting_roles=[o.role for o in specific_overlaps],
                    )
                )
            else:
                entries.append(
                    ApplicationEntry(
                        application=app,
                        user_game_count=game_count,
                        availability_status=ConflictKind.NONE,
                    )
                )

        return entries

    @functools.cache
    def get_swappable_assignments(
        self,
        user: models.User,
        crew: models.Crew,
        game: models.Game | None,
        role: models.Role,
    ) -> list[UserAvailabilityEntry]:
        entry = UserAvailabilityEntry(
            crew,
            role,
            game.start_time if game else None,
            game.end_time if game else None,
            not role.nonexclusive,
        )

        return [
            t
            for t in self._get_avail_data_for_crew_kind(crew.kind)[user.id]
            if t.overlaps(entry, self.role_groups) is ConflictKind.SWAPPABLE_CONFLICT
        ]

    @functools.cache
    def get_non_swappable_assignments(
        self,
        user: models.User,
        crew_kind: models.CrewKind,
        game: models.Game | None,
        role: models.Role,
    ) -> list[UserAvailabilityEntry]:
        entry = UserAvailabilityEntry(
            models.Crew(crew_kind, role_group=role.role_group),
            role,
            game.start_time if game else None,
            game.end_time if game else None,
            not role.nonexclusive,
        )
        breakpoint()

        return [
            t
            for t in self._get_avail_data_for_crew_kind(crew_kind)[user.id]
            if t.overlaps(entry, self.role_groups)
            is ConflictKind.NON_SWAPPABLE_CONFLICT
        ]

    def get_any_conflict_assignments(
        self,
        user: models.User,
        crew: models.Crew,
        game: models.Game | None,
        role: models.Role,
    ) -> list[UserAvailabilityEntry]:
        """Get all assignments that conflict with the given role/crew/game,
        including both swappable and non-swappable conflicts.
        """
        entry = UserAvailabilityEntry(
            crew,
            role,
            game.start_time if game else None,
            game.end_time if game else None,
            not role.nonexclusive,
        )

        return [
            t
            for t in self._get_avail_data_for_crew_kind(crew.kind)[user.id]
            if t.overlaps(entry, self.role_groups) is not ConflictKind.NONE
        ]

    def _get_avail_data_for_crew_kind(
        self, kind: models.CrewKind
    ) -> dict[UUID, list[UserAvailabilityEntry]]:
        match kind:
            case models.CrewKind.OVERRIDE_CREW:
                return self.user_availability
            case models.CrewKind.EVENT_CREW:
                return self.user_event_availability
            case models.CrewKind.GAME_CREW:
                return self.user_static_crew_availability

    def _filter_for_basic_availability(
        self,
        applications: Iterable[models.Application],
        crew: models.Crew,
        game: models.Game | None,
    ) -> Iterable[models.Application]:
        # Only game crews require this check.
        # Event crew forms aren't allowed to use BY_DAY, and static crews
        # don't have basic availability.
        if crew.kind == models.CrewKind.OVERRIDE_CREW:
            if (
                self.application_form.application_availability_kind
                == models.ApplicationAvailabilityKind.BY_DAY
            ):
                return [
                    app
                    for app in applications
                    if str(game.start_time.date()) in app.availability_by_day
                ]

            elif (
                self.application_form.application_availability_kind
                == models.ApplicationAvailabilityKind.BY_GAME
            ):
                return [
                    app
                    for app in applications
                    if game in app.availability_by_game.all()
                ]

        return applications

    def get_application_by_id(self, id: UUID) -> models.Application | None:
        for application in self.applications:
            if (
                application.id == id
                and application.status != models.ApplicationStatus.WITHDRAWN
            ):
                return application

    def get_application_for_user(self, user: models.User) -> models.Application | None:
        for application in self.applications:
            if (
                application.user == user
                and application.status != models.ApplicationStatus.WITHDRAWN
            ):
                return application

    def get_application_for_assignment(
        self, assignment: models.CrewAssignment
    ) -> models.Application | None:
        # There should be exactly one or zero non-withdrawn applications for this user.
        if assignment.user:
            return self.get_application_for_user(assignment.user)

    def get_assignment(
        self,
        role: models.Role,
        crew: models.Crew,
    ) -> models.CrewAssignment | None:
        for ca in crew.assignments.all():
            if ca.role == role:
                return ca

    def _swap_out_of_assignments(
        self, user: models.User, crew: models.Crew, role: models.Role
    ) -> None:
        application = self.get_application_for_user(user)
        if application:
            application.move_status_forwards_for_assignment()
        else:
            raise UserNotAvailableException("There is no application for user")

        old_availability_entries = self.get_swappable_assignments(
            user, crew, crew.get_context(), role
        )
        for avail_entry in old_availability_entries:
            # This UserAvailabilityEntry might come from a direct assignment
            # or from a static crew assignment; there are different ways
            # to replace those.
            # FIXME: could we get back a static crew entry when we are blanking
            # an override?
            match avail_entry.crew.kind:
                case models.CrewKind.GAME_CREW | models.CrewKind.EVENT_CREW:
                    keep_nonexclusive = (
                        # Swap within a crew
                        avail_entry.crew == crew
                        # Swap from a static crew to an override crew in the same context
                        or avail_entry.crew.get_context() == crew.get_context()
                    )
                case models.CrewKind.OVERRIDE_CREW:
                    # If we're reassigning within the same crew,
                    # just remove exclusive roles; otherwise, all roles.
                    keep_nonexclusive = avail_entry.crew == crew

            # This is a set, not a list, because when we're overriding a static crew
            # assignment, we'll get back a CrewAssignment for every game that the
            # static crew is assigned to from game_crew_assignments
            cas = {
                ca
                for (_, ca) in self.game_crew_assignments
                if (
                    ca.crew == avail_entry.crew
                    and ca.user == user
                    and ca.pk is not None
                )
            }
            # Also include direct crew assignments for event crews (which aren't in game_crew_assignments)
            if avail_entry.crew.kind == models.CrewKind.EVENT_CREW:
                for ca in avail_entry.crew.assignments.all():
                    if ca.user == user and ca.pk is not None:
                        cas.add(ca)
            if keep_nonexclusive:
                cas = {ca for ca in cas if not ca.role.nonexclusive}

            # Add an overriding CrewAssignment to blank for each relevant
            # assignment. This ensures that, if we are removing an override
            # crew assignment, any underlying static crew member is not
            # silently re-staffed into this role.
            # If this is an override crew being overridden by a different crew,
            # also delete the original CrewAssignment.
            #
            # Note that `crew` is not necessarily `avail_entry.crew`.
            # If the latter is a static crew, the former is an override crew.
            for ca in cas:
                if (
                    avail_entry.crew.kind == models.CrewKind.OVERRIDE_CREW
                    and avail_entry.crew != crew
                ):
                    # Override crew being replaced by a different crew - delete original
                    ca.delete()
                elif avail_entry.crew == crew:
                    # Swapping within the same crew (event crew, static crew, or override crew):
                    # update the existing assignment to blank instead of creating
                    # a new one (which would violate unique constraint).
                    ca.user = None
                    ca.save()
                else:
                    models.CrewAssignment.objects.create(
                        role=ca.role, crew=crew, user=None
                    )

    def set_assignment(
        self,
        role: models.Role,
        crew: models.Crew,
        user: models.User | None,
    ) -> None:
        with transaction.atomic():
            # Regardless of the "to" side of this assignment,
            # we need to remove any existing assignment.
            existing_assignment = self.get_assignment(role, crew)
            if existing_assignment:
                application = self.get_application_for_assignment(existing_assignment)
                existing_assignment.delete()
                if application:
                    application.move_status_backwards_for_unassignment()

            # If necessary, swap the new user out of their existing assignments.
            if user:
                self._swap_out_of_assignments(user, crew, role)

        # Finally, add the new entry.
        # Note that this might be a null override on top of a static crew,
        # including the case where we're blanking a static crew assignment.
        _ = models.CrewAssignment.objects.create(role=role, crew=crew, user=user)

        # If this is a static crew (GAME_CREW) and we're assigning a user (not blanking),
        # check override crews that use this static crew. If the user is not available
        # for a specific game context, create a blank override to prevent them from
        # being silently re-staffed.
        if crew.kind == models.CrewKind.GAME_CREW and user:
            self._ensure_blank_overrides_for_static_crew_assignment(crew, role, user)

    def _ensure_blank_overrides_for_static_crew_assignment(
        self, static_crew: models.Crew, role: models.Role, user: models.User
    ) -> None:
        """For each override crew that uses this static crew, check if the assigned
        user is available for that game context. If not available (any conflict),
        create a blank assignment on the override crew to prevent the user from being silently
        re-staffed from the static crew.
        """
        # Find all RoleGroupCrewAssignments that reference this static crew
        for rgca in static_crew.role_group_assignments.all():
            if rgca.crew_overrides:
                override_crew = rgca.crew_overrides
                game = rgca.game
                # Check if user has any conflicts for this game/role
                conflicts = self.get_any_conflict_assignments(
                    user, override_crew, game, role
                )
                if conflicts:
                    # User has a conflict for this game - create blank override
                    existing_blank = override_crew.assignments.filter(
                        role=role, user=None
                    ).first()
                    if not existing_blank:
                        models.CrewAssignment.objects.create(
                            crew=override_crew,
                            role=role,
                            user=None,
                        )

    def set_crew_assignment(
        self,
        role_group: models.RoleGroup,
        static_crew: models.Crew | None,
        game: models.Game,
    ) -> None:
        with transaction.atomic():
            # 1. Locate the existing RoleGroupCrewAssignment and remove any static crew.
            # Leaving the static crew in place would cause false conflicts.
            existing_crew_assignment = models.RoleGroupCrewAssignment.objects.filter(
                game=game,
                role_group=role_group,
            ).get()
            existing_crew_assignment.crew = None

            # 2. Remove any existing override-crew CrewAssignments
            # Same as above. We could in theory retain CrewAssignments that
            # are blank in the static crew, but this is unlikely to be the
            # user intent.
            if existing_crew_assignment:
                existing_crew_assignment.crew_overrides.assignments.all().delete()
            else:
                crew_overrides = models.Crew.objects.create(
                    kind=models.CrewKind.OVERRIDE_CREW,
                    role_group=role_group,
                    event_id=game.event_id,
                )
                existing_crew_assignment.crew_overrides = crew_overrides

            # 3. Check whether any members of the static crew are unavailable.
            #   a. if swappable, swap them out of their existing assignments.
            #   b. if not swappable, override them to a blank on the new override crew.
            non_swappable = []

            if static_crew:
                for ca in static_crew.assignments.all():
                    user = ca.user
                    role = ca.role

                    # We pass OVERRIDE_CREW here because it will cause
                    # us to use per-game availability, rather than static
                    # availability.
                    if self.get_non_swappable_assignments(
                        user, models.CrewKind.OVERRIDE_CREW, game, role
                    ):
                        print(f"Marking {role=} as non-swappable")
                        non_swappable.append(role)
                    else:
                        print(f"Swapping out of assignments for {user=}, {role=}")
                        self._swap_out_of_assignments(user, static_crew, role)

            # Set the crew on the RoleGroupCrewAssignment
            existing_crew_assignment.crew = static_crew
            existing_crew_assignment.save()

            # Create blank assignments on the override crew for all roles
            # that we couldn't swap out of.
            for non_swappable_role in non_swappable:
                models.CrewAssignment.objects.create(
                    crew=existing_crew_assignment.crew_overrides,
                    role=non_swappable_role,
                    user=None,
                )
