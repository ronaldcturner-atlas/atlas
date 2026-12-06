from django.db import models
from django.contrib.auth.models import User
from apps.facilities.models import Facility
from apps.accounts.models import Physician
from apps.domains.models import Domain, get_default_domain_id


def _format_template_time(time_value):
    hour_24 = time_value.hour
    minute = time_value.minute
    suffix = 'a' if hour_24 < 12 else 'p'
    hour_12 = hour_24 % 12 or 12

    if minute == 0:
        return f"{hour_12}{suffix}"

    return f"{hour_12}:{minute:02d}{suffix}"


class Shift(models.Model):
    """A shift scheduled for a physician at a facility."""

    ROLE_CHOICES = [
        ('physician', 'Physician'),
        ('fast_track', 'Fast Track'),
        ('triage', 'Triage'),
        ('swing', 'Swing'),
        ('night', 'Night'),
        ('backup', 'Backup'),
        ('administrative', 'Administrative'),
    ]

    SHIFT_TYPE_CHOICES = [
        ('clinical', 'Clinical'),
        ('administrative', 'Administrative'),
        ('vacation', 'Vacation'),
        ('cme', 'CME'),
        ('meeting', 'Meeting'),
        ('holiday', 'Holiday'),
    ]

    STATUS_CHOICES = [
        ('scheduled', 'Scheduled'),
        ('requested', 'Requested'),
        ('approved', 'Approved'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]

    facility = models.ForeignKey(Facility, on_delete=models.CASCADE, related_name='shifts')
    physician = models.ForeignKey(Physician, on_delete=models.CASCADE, related_name='shifts')
    role = models.CharField(max_length=30, choices=ROLE_CHOICES, default='physician')
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    shift_type = models.CharField(max_length=30, choices=SHIFT_TYPE_CHOICES, default='clinical')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='scheduled')
    notes = models.TextField(blank=True)

    def __str__(self):
        return f"{self.physician} at {self.facility} - {self.date} {self.start_time}"

    class Meta:
        ordering = ['-date', 'start_time']


class ShiftTemplate(models.Model):
    """A generic recurring shift template not assigned to specific users."""

    class AvailabilityType(models.TextChoices):
        RECURRING = 'RECURRING', 'Recurring'
        DATE_SPECIFIC = 'DATE_SPECIFIC', 'Date specific'

    DAYS_OF_WEEK = [
        'Sunday',
        'Monday',
        'Tuesday',
        'Wednesday',
        'Thursday',
        'Friday',
        'Saturday',
    ]
    WEEKEND_ALLOWED_DAYS = ['Friday', 'Saturday', 'Sunday', 'Monday']

    domain = models.ForeignKey(
        Domain,
        on_delete=models.PROTECT,
        related_name='shift_templates',
        default=get_default_domain_id,
    )
    facility = models.ForeignKey(Facility, on_delete=models.CASCADE, related_name='shift_templates')
    name = models.CharField(max_length=120)
    start_time = models.TimeField()
    end_time = models.TimeField()
    active_days_of_week = models.JSONField(default=list)
    availability_type = models.CharField(
        max_length=20,
        choices=AvailabilityType.choices,
        default=AvailabilityType.RECURRING,
        db_index=True,
    )
    specific_dates = models.JSONField(default=list, blank=True)
    availability_start_date = models.DateField(null=True, blank=True)
    availability_end_date = models.DateField(null=True, blank=True)
    weekend_days = models.JSONField(default=list)
    date_specific_weekend = models.BooleanField(default=False)
    night_shift = models.BooleanField(default=False)
    default_staffing_count = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=True)
    is_one_off = models.BooleanField(default=False, db_index=True)
    source_template = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        related_name='one_off_copies',
        null=True,
        blank=True,
    )

    def generated_name(self):
        return f"{self.facility.short_name} {_format_template_time(self.start_time)}-{_format_template_time(self.end_time)}"

    def occurs_on(self, target_date):
        if self.availability_start_date and target_date < self.availability_start_date:
            return False
        if self.availability_end_date and target_date > self.availability_end_date:
            return False
        if self.availability_type == self.AvailabilityType.DATE_SPECIFIC:
            return target_date.isoformat() in set(self.specific_dates or [])
        return target_date.strftime('%A') in (self.active_days_of_week or [])

    def is_weekend_on(self, target_date):
        if self.availability_type == self.AvailabilityType.DATE_SPECIFIC:
            return self.date_specific_weekend and self.occurs_on(target_date)
        return target_date.strftime('%A') in (self.weekend_days or [])

    def save(self, *args, **kwargs):
        self.name = self.generated_name()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.generated_name()

    class Meta:
        ordering = [
            'facility__sort_order',
            'facility__name',
            'start_time',
            'end_time',
            'id',
        ]


class ShiftStatsGroup(models.Model):
    name = models.CharField(max_length=80, unique=True)
    shift_templates = models.ManyToManyField(ShiftTemplate, related_name='stats_groups')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='shift_stats_groups_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']

    def __str__(self):
        return self.name


class ScheduleBlock(models.Model):
    """Defines the lifecycle and metadata for a schedule planning block."""

    class BuildStatus(models.TextChoices):
        PRE_BUILD = 'PRE_BUILD', 'PRE_BUILD'
        BUILD = 'BUILD', 'BUILD'
        PREVIEW = 'PREVIEW', 'PREVIEW'
        ARCHIVE = 'ARCHIVE', 'ARCHIVE'

    domain = models.ForeignKey(
        Domain,
        on_delete=models.PROTECT,
        related_name='schedule_blocks',
        default=get_default_domain_id,
    )
    start_date = models.DateField()
    end_date = models.DateField()
    request_open_datetime = models.DateTimeField()
    request_close_datetime = models.DateTimeField()
    # Dates on which clinicians may not submit USER-scoped requests. Scheduler
    # ADMIN requests remain available on these dates.
    user_request_blocked_dates = models.JSONField(default=list, blank=True)
    build_status = models.CharField(
        max_length=20,
        choices=BuildStatus.choices,
        default=BuildStatus.PRE_BUILD,
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True, blank=True)
    preview_optimizer_run = models.ForeignKey(
        'OptimizerRun',
        on_delete=models.SET_NULL,
        related_name='preview_schedule_blocks',
        null=True,
        blank=True,
    )
    shift_configuration_revision = models.PositiveBigIntegerField(default=0)
    # Scheduler-only, block-scoped user targets and temporary partial-block
    # contracts.  Keys are physician IDs so these settings never alter the
    # physician's permanent Contract assignment or user override.
    user_planning_settings = models.JSONField(default=dict, blank=True)
    user_planning_updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name='updated_schedule_block_user_plans',
        null=True,
        blank=True,
    )
    user_planning_updated_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.generated_name

    @property
    def generated_name(self):
        start_label = self.start_date.strftime('%b %Y')
        end_label = self.end_date.strftime('%b %Y')
        if start_label == end_label:
            return start_label
        return f'{start_label}-{end_label}'

    class Meta:
        ordering = ['-created_at', '-id']


class ScheduleDateComment(models.Model):
    """Scheduler-authored note displayed on one date of a published block."""

    schedule_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.CASCADE,
        related_name='date_comments',
    )
    date = models.DateField()
    title = models.CharField(max_length=100)
    details = models.TextField(blank=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_date_comments_created',
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_date_comments_updated',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['schedule_block', 'date'],
                name='unique_schedule_date_comment_per_block',
            ),
        ]

    def __str__(self):
        return f'{self.date}: {self.title}'


class ScheduleCommentSeries(models.Model):
    class RecurrenceType(models.TextChoices):
        WEEKLY = 'WEEKLY', 'Weekly interval'
        MONTHLY = 'MONTHLY', 'Monthly weekday'

    class EndType(models.TextChoices):
        NEVER = 'NEVER', 'Does not end'
        ON_DATE = 'ON_DATE', 'End on date'
        AFTER_COUNT = 'AFTER_COUNT', 'End after occurrences'

    domain = models.ForeignKey(
        Domain,
        on_delete=models.CASCADE,
        related_name='schedule_comment_series',
        null=True,
        blank=True,
    )
    title = models.CharField(max_length=100)
    details = models.TextField(blank=True)
    start_date = models.DateField()
    recurrence_type = models.CharField(max_length=12, choices=RecurrenceType.choices)
    interval = models.PositiveSmallIntegerField(default=1)
    weekday = models.PositiveSmallIntegerField()
    monthly_ordinal = models.SmallIntegerField(null=True, blank=True)
    end_type = models.CharField(
        max_length=16,
        choices=EndType.choices,
        default=EndType.NEVER,
    )
    end_date = models.DateField(null=True, blank=True)
    occurrence_count = models.PositiveIntegerField(null=True, blank=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_comment_series_created',
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_comment_series_updated',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['start_date', 'id']


class ScheduleCommentSeriesException(models.Model):
    series = models.ForeignKey(
        ScheduleCommentSeries,
        on_delete=models.CASCADE,
        related_name='exceptions',
    )
    date = models.DateField()
    is_cancelled = models.BooleanField(default=False)
    title = models.CharField(max_length=100, null=True, blank=True)
    details = models.TextField(null=True, blank=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_comment_series_exceptions_updated',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['series', 'date'],
                name='unique_schedule_comment_series_exception',
            ),
        ]


class ScheduleVersion(models.Model):
    """A domain-scoped schedule workspace version for a Schedule Block."""

    class Status(models.TextChoices):
        BUILD = 'BUILD', 'Build'
        PREVIEW = 'PREVIEW', 'Preview'
        ARCHIVED = 'ARCHIVED', 'Archived'

    schedule_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.CASCADE,
        related_name='schedule_versions',
    )
    domain = models.ForeignKey(
        Domain,
        on_delete=models.CASCADE,
        related_name='schedule_versions',
    )
    version_number = models.PositiveIntegerField(default=1)
    name = models.CharField(max_length=120)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.BUILD)
    optimizer_summary = models.JSONField(default=dict, blank=True)
    workload_hour_overrides = models.JSONField(default=dict, blank=True)
    shift_template_fingerprint = models.CharField(max_length=64, blank=True, default='')
    shift_configuration_revision = models.PositiveBigIntegerField(default=0)
    score_is_stale = models.BooleanField(default=False)
    published_optimizer_run = models.ForeignKey(
        'OptimizerRun',
        on_delete=models.SET_NULL,
        related_name='published_schedule_versions',
        null=True,
        blank=True,
    )
    published_violation_report = models.JSONField(default=dict, blank=True)
    original_published_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.schedule_block.generated_name}: {self.name}'

    class Meta:
        ordering = ['-version_number', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['schedule_block', 'domain', 'version_number'],
                name='unique_schedule_version_number_per_block_domain',
            ),
        ]


class OptimizerRun(models.Model):
    """A historical optimizer result for a Schedule Version."""

    class Status(models.TextChoices):
        RUNNING = 'RUNNING', 'Running'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    class StartMode(models.TextChoices):
        CURRENT_SCHEDULE = 'CURRENT_SCHEDULE', 'Current schedule'
        ORIGINAL_PUBLISHED_SCHEDULE = (
            'ORIGINAL_PUBLISHED_SCHEDULE', 'Original published schedule'
        )
        FRESH_FILL = 'FRESH_FILL', 'Fresh fill'

    class OptimizationFocus(models.TextChoices):
        STANDARD = 'STANDARD', 'Standard optimization'
        DISTRIBUTION = 'DISTRIBUTION', 'Facility/Shift distribution focus'

    schedule_version = models.ForeignKey(
        ScheduleVersion,
        on_delete=models.CASCADE,
        related_name='optimizer_runs',
    )
    run_number = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name='created_optimizer_runs',
        null=True,
        blank=True,
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RUNNING)
    seed = models.BigIntegerField(null=True, blank=True)
    initial_score = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    final_score = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    score_breakdown = models.JSONField(default=dict, blank=True)
    optimizer_summary = models.JSONField(default=dict, blank=True)
    optimizer_debug = models.JSONField(default=dict, blank=True)
    manual_edit_snapshot = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)
    scheduler_comment = models.TextField(blank=True, default='')
    scheduler_comment_updated_at = models.DateTimeField(null=True, blank=True)
    scheduler_comment_updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name='updated_optimizer_run_comments',
        null=True,
        blank=True,
    )
    is_active = models.BooleanField(default=False)
    score_is_stale = models.BooleanField(default=False)
    shift_configuration_revision = models.PositiveBigIntegerField(default=0)
    copied_from_run = models.ForeignKey(
        'self', on_delete=models.SET_NULL, related_name='copies', null=True, blank=True,
    )
    started_from_run = models.ForeignKey(
        'self', on_delete=models.SET_NULL, related_name='derived_runs', null=True, blank=True,
    )
    # Preserve the lineage label even if an administrator later deletes the
    # source run.  The score itself is snapshotted in initial_score.
    started_from_run_number = models.PositiveIntegerField(null=True, blank=True)
    # Internal optimizer-lineage measurements. These are intentionally not
    # user-facing; they allow Atlas to reason about cumulative search effort
    # across a Fresh Fill and its continuation runs.
    lineage_fresh_fill_run_number = models.PositiveIntegerField(
        null=True, blank=True,
    )
    lineage_cumulative_runtime_seconds = models.FloatField(default=0.0)
    lineage_runtime_since_penalty_reduction_seconds = models.FloatField(
        default=0.0,
    )
    lineage_search_exhaustion_count = models.PositiveIntegerField(default=0)
    # Optimizer-neutral evidence for comparing parallel search lanes. The
    # worker samples already-verified scores in memory and persists once.
    telemetry_group_id = models.UUIDField(null=True, blank=True, db_index=True)
    trajectory_telemetry = models.JSONField(default=list, blank=True)
    # Parallel search lanes exist only while a grouped search is running. The
    # winning lane is promoted to an ordinary run; every other lane is removed.
    is_internal_lane = models.BooleanField(default=False, db_index=True)
    lane_index = models.PositiveSmallIntegerField(null=True, blank=True)
    lane_prune_checkpoint_minutes = models.PositiveIntegerField(
        null=True, blank=True,
    )
    lane_group_winner = models.BooleanField(default=False)
    run_kind = models.CharField(max_length=20, default='OPTIMIZER')
    locked_open_shift_instance_ids = models.JSONField(default=list, blank=True)
    # Published backdates may remove an occurrence from the live schedule while
    # retaining the original instance and assignments for run history/audit.
    suppressed_shift_instance_ids = models.JSONField(default=list, blank=True)
    # Latest Shift Builder revision applied to each published date/template.
    # Keys are ``YYYY-MM-DD:template_id`` so limited-window backdates do not
    # incorrectly acknowledge the same change across the whole schedule.
    backdated_shift_template_revisions = models.JSONField(default=dict, blank=True)
    start_mode = models.CharField(
        max_length=32, choices=StartMode.choices, default=StartMode.FRESH_FILL,
    )
    max_runtime_seconds = models.PositiveIntegerField(default=120 * 60)
    optimization_focus = models.CharField(
        max_length=24,
        choices=OptimizationFocus.choices,
        default=OptimizationFocus.STANDARD,
    )
    # Blank identifies historical runs created before optimizer release
    # pinning. New V2 runs always snapshot these values when queued.
    optimizer_revision = models.CharField(max_length=64, blank=True, default='')
    scoring_revision = models.CharField(max_length=64, blank=True, default='')
    optimizer_commit = models.CharField(max_length=128, blank=True, default='')
    configuration_digest = models.CharField(max_length=64, blank=True, default='')
    # Immutable completion evidence. ``final_score`` may later be refreshed
    # under a newer scoring revision; these fields are never recalculated.
    completion_score = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )
    completion_score_breakdown = models.JSONField(default=dict, blank=True)
    completion_scoring_revision = models.CharField(
        max_length=64, blank=True, default='',
    )

    def __str__(self):
        return f'{self.schedule_version_id}: Run {self.run_number}'

    class Meta:
        ordering = ['-run_number', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['schedule_version', 'run_number'],
                name='unique_optimizer_run_number_per_schedule_version',
            ),
            models.UniqueConstraint(
                fields=['schedule_version'],
                condition=models.Q(is_active=True),
                name='unique_active_optimizer_run_per_schedule_version',
            ),
        ]


class OptimizerLaneSearch(models.Model):
    """Durable, lightweight audit record for one multi-lane optimizer search."""

    class Status(models.TextChoices):
        RUNNING = 'RUNNING', 'Running'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    id = models.UUIDField(primary_key=True, editable=False)
    schedule_version = models.ForeignKey(
        ScheduleVersion,
        on_delete=models.CASCADE,
        related_name='optimizer_lane_searches',
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name='created_optimizer_lane_searches',
        null=True,
        blank=True,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RUNNING,
    )
    public_run_number = models.PositiveIntegerField()
    lane_count = models.PositiveSmallIntegerField(default=6)
    lane_telemetry = models.JSONField(default=list, blank=True)
    winner = models.OneToOneField(
        OptimizerRun,
        on_delete=models.SET_NULL,
        related_name='winning_lane_search',
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']


class ScheduleShiftInstance(models.Model):
    """A dated shift requirement generated from a recurring Shift Template."""

    class Status(models.TextChoices):
        OPEN = 'OPEN', 'Open'
        ASSIGNED = 'ASSIGNED', 'Assigned'

    schedule_version = models.ForeignKey(
        ScheduleVersion,
        on_delete=models.CASCADE,
        related_name='shift_instances',
    )
    schedule_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.CASCADE,
        related_name='shift_instances',
    )
    date = models.DateField()
    shift_template = models.ForeignKey(
        ShiftTemplate,
        on_delete=models.PROTECT,
        related_name='shift_instances',
    )
    facility = models.ForeignKey(
        Facility,
        on_delete=models.PROTECT,
        related_name='schedule_shift_instances',
    )
    start_datetime = models.DateTimeField()
    end_datetime = models.DateTimeField()
    required_staffing = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    is_locked_open = models.BooleanField(default=False)
    split_parent = models.ForeignKey(
        'self', on_delete=models.PROTECT, related_name='split_segments', null=True, blank=True,
    )
    segment_start_time = models.TimeField(null=True, blank=True)
    segment_end_time = models.TimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.date}: {self.shift_template.generated_name()}'

    class Meta:
        ordering = ['date', 'start_datetime', 'facility__name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['schedule_version', 'date', 'shift_template', 'start_datetime'],
                name='unique_shift_segment_per_schedule_version',
            ),
        ]


class ScheduleShiftAssignment(models.Model):
    """A physician assigned to one dated Schedule Shift Instance."""

    class AssignmentSource(models.TextChoices):
        MANUAL = 'MANUAL', 'Manual'
        OPTIMIZER = 'OPTIMIZER', 'Optimizer'

    shift_instance = models.ForeignKey(
        ScheduleShiftInstance,
        on_delete=models.CASCADE,
        related_name='assignments',
    )
    physician = models.ForeignKey(
        Physician,
        on_delete=models.CASCADE,
        related_name='schedule_shift_assignments',
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name='created_schedule_shift_assignments',
        null=True,
        blank=True,
    )
    assignment_source = models.CharField(
        max_length=20,
        choices=AssignmentSource.choices,
        default=AssignmentSource.MANUAL,
    )
    optimizer_run = models.ForeignKey(
        OptimizerRun,
        on_delete=models.SET_NULL,
        related_name='assignments',
        null=True,
        blank=True,
    )
    is_locked = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.shift_instance_id}: {self.physician}'

    class Meta:
        ordering = ['physician__user__last_name', 'physician__user__first_name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['shift_instance', 'physician'],
                condition=models.Q(assignment_source='MANUAL', optimizer_run__isnull=True),
                name='unique_legacy_manual_physician_per_shift_instance',
            ),
            models.UniqueConstraint(
                fields=['shift_instance', 'physician', 'optimizer_run'],
                condition=models.Q(assignment_source='MANUAL', optimizer_run__isnull=False),
                name='unique_manual_run_physician_per_shift_instance',
            ),
            models.UniqueConstraint(
                fields=['shift_instance', 'physician', 'optimizer_run'],
                condition=models.Q(assignment_source='OPTIMIZER', optimizer_run__isnull=False),
                name='unique_optimizer_run_physician_per_shift_instance',
            ),
        ]


class ScheduleImportProfile(models.Model):
    """Reusable organization/domain mapping for a structured schedule export."""

    organization = models.ForeignKey(
        'domains.Organization',
        on_delete=models.CASCADE,
        related_name='schedule_import_profiles',
    )
    domain = models.ForeignKey(
        Domain,
        on_delete=models.CASCADE,
        related_name='schedule_import_profiles',
    )
    name = models.CharField(max_length=120)
    source_format = models.CharField(max_length=12)
    column_mapping = models.JSONField(default=dict)
    value_mappings = models.JSONField(default=dict)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_schedule_import_profiles',
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_schedule_import_profiles',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['organization__name', 'domain__name', 'name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'domain', 'name'],
                name='unique_schedule_import_profile_name_per_domain',
            ),
        ]


class ScheduleImportBatch(models.Model):
    """Auditable support-led import of an external published assignment roster."""

    class Status(models.TextChoices):
        PARSED = 'parsed', 'Parsed'
        VALIDATED = 'validated', 'Validated'
        APPLIED = 'applied', 'Applied'

    organization = models.ForeignKey(
        'domains.Organization',
        on_delete=models.PROTECT,
        related_name='schedule_import_batches',
    )
    domain = models.ForeignKey(
        Domain,
        on_delete=models.PROTECT,
        related_name='schedule_import_batches',
    )
    schedule_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.PROTECT,
        related_name='schedule_import_batches',
        null=True,
        blank=True,
    )
    import_start_date = models.DateField()
    import_end_date = models.DateField()
    profile = models.ForeignKey(
        ScheduleImportProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='batches',
    )
    actor = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='schedule_import_batches',
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PARSED,
    )
    source_filename = models.CharField(max_length=255)
    source_format = models.CharField(max_length=12)
    source_layout = models.CharField(max_length=24, default='flat_table')
    source_sha256 = models.CharField(max_length=64)
    source_file = models.BinaryField()
    headers = models.JSONField(default=list)
    source_rows = models.JSONField(default=list)
    column_mapping = models.JSONField(default=dict)
    value_mappings = models.JSONField(default=dict)
    preview = models.JSONField(default=dict)
    result = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    validated_at = models.DateTimeField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']


class ShiftTrade(models.Model):
    open_shift_instance = models.ForeignKey(
        'ScheduleShiftInstance', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='open_pickup_requests',
    )

    class TradeType(models.TextChoices):
        PICKUP = 'PICKUP', 'Pickup'
        TRADE = 'TRADE', 'Trade'

    class Status(models.TextChoices):
        PENDING_RECIPIENT = 'PENDING_RECIPIENT', 'Pending recipient'
        PENDING_SCHEDULER = 'PENDING_SCHEDULER', 'Pending scheduler'
        DECLINED = 'DECLINED', 'Declined'
        APPROVED = 'APPROVED', 'Approved'
        CANCELLED = 'CANCELLED', 'Cancelled'
        EXPIRED = 'EXPIRED', 'Expired'

    domain = models.ForeignKey(
        Domain,
        on_delete=models.PROTECT,
        related_name='shift_trades',
        null=True,
        blank=True,
    )

    offered_assignment = models.ForeignKey(
        ScheduleShiftAssignment, on_delete=models.SET_NULL, related_name='trades_offered',
        null=True, blank=True,
    )
    requested_assignment = models.ForeignKey(
        ScheduleShiftAssignment, on_delete=models.SET_NULL, related_name='trades_requested',
        null=True, blank=True,
    )
    offered_assignment_snapshot = models.JSONField(default=dict, blank=True)
    requested_assignment_snapshot = models.JSONField(default=dict, blank=True)
    requester = models.ForeignKey(
        Physician, on_delete=models.PROTECT, related_name='shift_trades_requested',
    )
    recipient = models.ForeignKey(
        Physician, on_delete=models.PROTECT, related_name='shift_trades_received', null=True, blank=True,
    )
    trade_type = models.CharField(max_length=12, choices=TradeType.choices, default=TradeType.TRADE)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING_RECIPIENT)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='shift_trades_reviewed',
    )

    def save(self, *args, **kwargs):
        if self.domain_id is None:
            assignment = self.offered_assignment or self.requested_assignment
            if assignment is not None:
                self.domain_id = assignment.shift_instance.schedule_version.domain_id
        super().save(*args, **kwargs)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['open_shift_instance', 'requester'], condition=models.Q(open_shift_instance__isnull=False, status='PENDING_SCHEDULER'), name='unique_pending_open_pickup')]
        ordering = ['-created_at', '-id']


class ShiftTradeView(models.Model):
    trade = models.ForeignKey(
        ShiftTrade, on_delete=models.CASCADE, related_name='user_views',
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='viewed_shift_trades',
    )
    viewed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['trade', 'user'],
                name='unique_shift_trade_view_per_user',
            ),
        ]


class ShiftPosting(models.Model):
    class Mode(models.TextChoices):
        PICKUP = 'PICKUP', 'Available for pickup'
        TRADE_ONLY = 'TRADE_ONLY', 'Trade only'

    assignment = models.OneToOneField(
        ScheduleShiftAssignment, on_delete=models.CASCADE, related_name='posting',
    )
    posted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='shift_postings')
    mode = models.CharField(max_length=16, choices=Mode.choices)
    comment = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class ShiftTradePolicy(models.Model):
    require_scheduler_approval = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='shift_trade_policy_updates',
    )

    @classmethod
    def load(cls):
        policy, _created = cls.objects.get_or_create(pk=1)
        return policy


class DomainShiftConfiguration(models.Model):
    """Monotonic Shift Builder revision for one scheduling Domain."""

    domain = models.OneToOneField(
        Domain,
        on_delete=models.CASCADE,
        related_name='shift_configuration',
    )
    revision = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)


class ShiftTemplateChange(models.Model):
    class ChangeType(models.TextChoices):
        ADDED = 'ADDED', 'Added'
        UPDATED = 'UPDATED', 'Updated'
        DELETED = 'DELETED', 'Deleted'

    domain = models.ForeignKey(
        Domain,
        on_delete=models.CASCADE,
        related_name='shift_template_changes',
    )
    shift_template = models.ForeignKey(
        ShiftTemplate,
        on_delete=models.PROTECT,
        related_name='configuration_changes',
    )
    revision = models.PositiveBigIntegerField()
    change_type = models.CharField(max_length=12, choices=ChangeType.choices)
    before_state = models.JSONField(default=dict, blank=True)
    after_state = models.JSONField(default=dict, blank=True)
    changed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='shift_template_changes_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['revision', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['domain', 'revision'],
                name='unique_shift_configuration_revision_per_domain',
            ),
        ]


class ScheduleBlockShiftChange(models.Model):
    """A Shift Builder change that must be acknowledged by one Build workspace."""

    schedule_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.CASCADE,
        related_name='pending_shift_changes',
    )
    change = models.ForeignKey(
        ShiftTemplateChange,
        on_delete=models.CASCADE,
        related_name='affected_schedule_blocks',
    )
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_block_shift_changes_acknowledged',
    )

    class Meta:
        ordering = ['change__revision', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['schedule_block', 'change'],
                name='unique_shift_change_per_schedule_block',
            ),
        ]


class PublishedShiftBackdate(models.Model):
    """Immutable audit record for a targeted published-schedule correction."""

    domain = models.ForeignKey(
        Domain,
        on_delete=models.PROTECT,
        related_name='published_shift_backdates',
    )
    initiated_from_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.SET_NULL,
        related_name='published_shift_backdates',
        null=True,
        blank=True,
    )
    start_date = models.DateField()
    end_date = models.DateField()
    shift_template_ids = models.JSONField(default=list)
    changes = models.JSONField(default=list)
    cancelled_trade_ids = models.JSONField(default=list)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='published_shift_backdates_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


class ScheduleRequest(models.Model):
    """A physician request entered for a specific date inside a Schedule Block."""

    class RequestScope(models.TextChoices):
        USER = 'USER', 'User'
        ADMIN = 'ADMIN', 'Admin'

    class RequestType(models.TextChoices):
        DAY_OFF = 'DAY_OFF', 'Day Off'
        SHIFT_OFF = 'SHIFT_OFF', 'Shift Off'
        DAY_ON = 'DAY_ON', 'Day On'
        SHIFT_ON = 'SHIFT_ON', 'Shift On'

    class Weight(models.TextChoices):
        LOW = 'LOW', 'Low'
        MEDIUM = 'MEDIUM', 'Medium'
        HIGH = 'HIGH', 'High'
        FIXED = 'FIXED', 'Fixed'

    schedule_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.CASCADE,
        related_name='requests',
    )
    physician = models.ForeignKey(
        Physician,
        on_delete=models.CASCADE,
        related_name='schedule_requests',
    )
    date = models.DateField()
    request_scope = models.CharField(max_length=10, choices=RequestScope.choices, default=RequestScope.USER)
    request_type = models.CharField(max_length=12, choices=RequestType.choices)
    weight = models.CharField(max_length=10, choices=Weight.choices)
    shift_templates = models.ManyToManyField(ShiftTemplate, blank=True, related_name='schedule_requests')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_schedule_requests')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.schedule_block_id}:{self.physician_id}:{self.date}:{self.request_scope}:{self.request_type}'

    class Meta:
        ordering = ['date', 'physician__user__last_name', 'physician__user__first_name', 'request_scope']
        constraints = [
            models.UniqueConstraint(
                fields=['schedule_block', 'physician', 'date'],
                condition=models.Q(request_scope='USER'),
                name='unique_user_request_per_block_physician_date',
            ),
            models.UniqueConstraint(
                fields=['schedule_block', 'physician', 'date'],
                condition=models.Q(request_scope='ADMIN'),
                name='unique_admin_request_per_block_physician_date',
            ),
        ]


class ScheduleRequestGroup(models.Model):
    """A persistent Domain-scoped recipient shortcut for scheduler requests."""

    domain = models.ForeignKey(
        Domain,
        on_delete=models.CASCADE,
        related_name='schedule_request_groups',
    )
    name = models.CharField(max_length=120)
    normalized_name = models.CharField(max_length=120)
    revision = models.PositiveBigIntegerField(default=1)
    needs_attention = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_schedule_request_groups',
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='updated_schedule_request_groups',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['normalized_name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['domain', 'normalized_name'],
                name='unique_schedule_request_group_name_per_domain',
            ),
        ]


class ScheduleRequestGroupMember(models.Model):
    """Persistent group membership anchored to one Domain membership."""

    group = models.ForeignKey(
        ScheduleRequestGroup,
        on_delete=models.CASCADE,
        related_name='memberships',
    )
    domain_membership = models.ForeignKey(
        'domains.DomainMembership',
        on_delete=models.CASCADE,
        related_name='schedule_request_group_memberships',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = [
            'domain_membership__user__last_name',
            'domain_membership__user__first_name',
            'id',
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['group', 'domain_membership'],
                name='unique_schedule_request_group_member',
            ),
        ]


class ScheduleRequestBulkOperation(models.Model):
    """Temporary audit record for one confirmed bulk-request operation."""

    schedule_block = models.ForeignKey(
        ScheduleBlock,
        on_delete=models.CASCADE,
        related_name='request_bulk_operations',
    )
    request_scope = models.CharField(max_length=10, choices=ScheduleRequest.RequestScope.choices)
    request_type = models.CharField(max_length=12, choices=ScheduleRequest.RequestType.choices)
    weight = models.CharField(max_length=10, choices=ScheduleRequest.Weight.choices)
    group_snapshot = models.JSONField(default=list, blank=True)
    recipient_snapshot = models.JSONField(default=list, blank=True)
    dates = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_request_bulk_operations',
    )
    expires_after = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']


class ScheduleRequestBulkOperationItem(models.Model):
    operation = models.ForeignKey(
        ScheduleRequestBulkOperation,
        on_delete=models.CASCADE,
        related_name='items',
    )
    schedule_request = models.ForeignKey(
        ScheduleRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='bulk_operation_items',
    )
    physician = models.ForeignKey(
        Physician,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='schedule_request_bulk_operation_items',
    )
    physician_name = models.CharField(max_length=200)
    date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date', 'physician_name', 'id']


class OptimizerControl(models.Model):
    """Cooperative cancellation, committed separately from the search transaction."""
    token = models.UUIDField(primary_key=True)
    schedule_version = models.ForeignKey(
        ScheduleVersion,
        on_delete=models.CASCADE,
        related_name='optimizer_controls',
    )
    created_by = models.ForeignKey(User, on_delete=models.CASCADE)
    optimizer_run = models.OneToOneField(
        OptimizerRun, on_delete=models.CASCADE, related_name='control', null=True, blank=True,
    )
    source_run = models.ForeignKey(
        OptimizerRun, on_delete=models.SET_NULL, related_name='queued_from_controls',
        null=True, blank=True,
    )
    stop_requested = models.BooleanField(default=False)
    started_at = models.DateTimeField(null=True, blank=True)
    live_best_score = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )
    progress_updated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=['schedule_version', 'started_at', 'created_at'],
                name='sched_opt_control_claim_idx',
            ),
        ]


class Contract(models.Model):
    """A domain-specific scheduling rule set."""

    domain = models.ForeignKey(Domain, on_delete=models.CASCADE, related_name='contracts')
    name = models.CharField(max_length=255)
    active = models.BooleanField(default=True)
    manual_assignment_only = models.BooleanField(default=False)
    facilities = models.ManyToManyField(Facility, blank=True, related_name='contracts')
    facility_settings = models.JSONField(default=dict, blank=True)
    workload_settings = models.JSONField(default=dict, blank=True)
    shift_settings = models.JSONField(default=dict, blank=True)
    night_settings = models.JSONField(default=dict, blank=True)
    weekend_settings = models.JSONField(default=dict, blank=True)
    request_settings = models.JSONField(default=dict, blank=True)
    request_penalty_shared_fields = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.domain.name}: {self.name}'

    class Meta:
        ordering = ['domain__name', 'name', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['domain', 'name'],
                name='unique_contract_name_per_domain',
            ),
        ]


class DomainRequestPenaltyPolicy(models.Model):
    """Domain defaults that contracts may follow one priority at a time."""

    domain = models.OneToOneField(
        Domain,
        on_delete=models.CASCADE,
        related_name='request_penalty_policy',
    )
    weight_fixed = models.PositiveIntegerField(null=True, blank=True)
    weight_high = models.PositiveIntegerField(null=True, blank=True)
    weight_medium = models.PositiveIntegerField(null=True, blank=True)
    weight_low = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.domain.name}: request penalties'


class ContractUserAssignment(models.Model):
    """Assigns a physician to a contract as their default contract for a domain."""

    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name='user_assignments')
    domain = models.ForeignKey(Domain, on_delete=models.CASCADE, related_name='contract_user_assignments')
    physician = models.ForeignKey(Physician, on_delete=models.CASCADE, related_name='contract_assignments')
    rule_overrides = models.JSONField(default=dict, blank=True)
    overrides_updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name='updated_contract_user_overrides',
        null=True,
        blank=True,
    )
    overrides_updated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        self.domain = self.contract.domain
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.physician_id}:{self.domain_id}:{self.contract_id}'

    class Meta:
        ordering = ['physician__user__last_name', 'physician__user__first_name']
        constraints = [
            models.UniqueConstraint(
                fields=['contract', 'physician'],
                name='unique_physician_per_contract_assignment',
            ),
            models.UniqueConstraint(
                fields=['domain', 'physician'],
                name='unique_physician_default_contract_per_domain',
            ),
        ]


class SharedRule(models.Model):
    """A reusable custom shift rule shared by multiple contracts."""

    class PeriodType(models.TextChoices):
        WEEK = 'WEEK', 'Rolling 7 days'
        MONTH = 'MONTH', 'Month'
        SCHEDULE_BLOCK = 'SCHEDULE_BLOCK', 'Schedule Block'

    class Units(models.TextChoices):
        HOURS = 'HOURS', 'Hours'
        SHIFTS = 'SHIFTS', 'Shifts'

    domain = models.ForeignKey(
        Domain, on_delete=models.CASCADE, related_name='shared_rules',
    )
    name = models.CharField(max_length=255)
    active = models.BooleanField(default=True)
    period_type = models.CharField(
        max_length=20,
        choices=PeriodType.choices,
        default=PeriodType.SCHEDULE_BLOCK,
    )
    units = models.CharField(
        max_length=10,
        choices=Units.choices,
        default=Units.SHIFTS,
    )
    reference_contract_settings = models.JSONField(default=list, blank=True)
    reference_shift_templates = models.JSONField(default=list, blank=True)
    shift_templates = models.ManyToManyField(
        ShiftTemplate, related_name='shared_rules',
    )
    contracts = models.ManyToManyField(
        Contract,
        through='SharedRuleContract',
        related_name='shared_rules',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.domain.name}: {self.name}'

    class Meta:
        ordering = ['domain__name', 'name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['domain', 'name'],
                name='unique_shared_rule_name_per_domain',
            ),
        ]


class SharedRuleContract(models.Model):
    """Contract-specific limits for one reusable Shared Rule."""

    shared_rule = models.ForeignKey(
        SharedRule, on_delete=models.CASCADE, related_name='contract_links',
    )
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, related_name='shared_rule_links',
    )
    enabled = models.BooleanField(default=True)
    min_value = models.PositiveIntegerField(null=True, blank=True)
    max_value = models.PositiveIntegerField(null=True, blank=True)
    min_penalty_weight = models.PositiveIntegerField(null=True, blank=True)
    max_penalty_weight = models.PositiveIntegerField(null=True, blank=True)
    max_same_shifts_in_row = models.PositiveIntegerField(null=True, blank=True)
    max_same_shifts_in_row_penalty_weight = models.PositiveIntegerField(
        null=True, blank=True,
    )
    spread_violations = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['contract__name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['shared_rule', 'contract'],
                name='unique_contract_per_shared_rule',
            ),
        ]
