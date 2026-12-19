from apps.notifications.capture import notification_action
import calendar
import copy
import hashlib
import json
import secrets
from collections import defaultdict
from datetime import date as date_type, datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from uuid import UUID
from time import monotonic

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import FloatField, Prefetch, Q
from django.db.models.functions import Cast
from django.db import transaction, IntegrityError
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view
from rest_framework.decorators import authentication_classes, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.accounts.models import Physician
from apps.domains.models import AuditEvent, Domain, DomainMembership, Organization, OrganizationMembership
from apps.domains.permissions import (
    has_permission,
    is_clinically_active,
    is_org_admin,
    permitted_domain_ids,
)
from apps.facilities.models import Facility

from .models import (
    _format_template_time,
    Contract,
    ContractUserAssignment,
    DomainRequestPenaltyPolicy,
    DomainShiftConfiguration,
    OptimizerLaneSearch,
    OptimizerRun,
    OptimizerControl,
    PublishedShiftBackdate,
    ScheduleBlock,
    ScheduleBlockShiftChange,
    ScheduleCommentSeries,
    ScheduleCommentSeriesException,
    ScheduleDateComment,
    ScheduleImportBatch,
    ScheduleImportProfile,
    ScheduleRequest,
    ScheduleRequestBulkOperation,
    ScheduleRequestBulkOperationItem,
    ScheduleRequestGroup,
    ScheduleRequestGroupMember,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
    ScheduleVersion,
    Shift,
    ShiftPosting,
    ShiftStatsGroup,
    ShiftTrade,
    ShiftTradePolicy,
    ShiftTradeView,
    ShiftTemplate,
    ShiftTemplateChange,
    SharedRule,
    SharedRuleContract,
)
from .contract_overrides import (
    contract_rule_values,
    effective_contract_for_assignment,
    normalized_rule_overrides,
    override_differences,
)
from .block_user_planning import (
    BLOCK_VALUE_FIELDS,
    apply_block_user_plans,
    apply_manual_temporary_overrides,
    block_month_count,
    generated_partial_settings,
    prorated_block_values,
)
from .optimizer import (
    _effective_workload_rule,
    _period_windows,
    _version_contract_target,
    build_violation_report,
    canonical_assignment_snapshot,
    optimize_schedule_version,
    recalculate_schedule_version_score,
)
from .optimizer_v2_runner import V2_RUN_KIND
from .optimizer_v3 import REVISION as V3_REVISION, RUN_KIND as V3_RUN_KIND
from .optimizer_lineage import inherited_optimizer_lineage
from .optimizer_revisions import (
    code_release_identifier,
    configured_scoring_revision,
    configured_v2_revision,
    optimizer_run_score_is_stale,
)
from .run_state import (
    assignments_for_viewed_run,
    get_active_optimizer_run,
    get_viewed_optimizer_run,
    resolve_build_workspace_run_context,
    serialize_run_state,
    visible_assignment_filter,
)
from .schedule_import import (
    apply_import,
    build_preview as build_schedule_import_preview,
    import_period_name as schedule_import_period_name,
    json_safe as schedule_import_json_safe,
    mapping_options as schedule_import_mapping_options,
    mapping_values as schedule_import_mapping_values,
    parse_schedule_file,
)
from .serializers import (
    ContractSerializer,
    OptimizerRunHistorySerializer,
    OptimizerRunSerializer,
    ScheduleBlockSerializer,
    ScheduleRequestSerializer,
    ScheduleShiftInstanceSerializer,
    ScheduleVersionSerializer,
    ScheduleVersionWorkspaceSerializer,
    ShiftSerializer,
    ShiftTemplateSerializer,
    SharedRuleSerializer,
)
from .shared_rules import (
    remove_shared_rule_from_contracts,
    sync_shared_rule_contract_settings,
)
from .workload_feasibility import build_workload_feasibility
from .request_feasibility import review_request_placements
from .trade_lifecycle import expire_started_trade_activity, shift_has_started


STALE_OPTIMIZER_RUN_MINUTES = 10
BACKDATE_TRADE_CANCEL_NOTE = (
    'Cancelled because an administrator backdated a change to this shift.'
)
PUBLISHED_SHIFT_DELETE_TRADE_CANCEL_NOTE = (
    'Cancelled because a scheduler deleted this dated shift occurrence.'
)
SHIFT_TEMPLATE_DISPLAY_ORDER = (
    'facility__sort_order',
    'facility__name',
    'start_time',
    'end_time',
    'id',
)


class CsrfProtectedSessionAuthentication(SessionAuthentication):
    """Session authentication with Django REST Framework's CSRF enforcement."""


def _can_manage_support_org_setup(user):
    return bool(
        user.is_authenticated
        and (
            user.is_superuser
            or user.has_perm('domains.manage_org_setup')
            or user.has_perm('accounts.import_user_onboarding')
        )
    )


def _schedule_import_batch_payload(batch, *, include_mapping=False):
    payload = {
        'id': batch.id,
        'organization_id': batch.organization_id,
        'organization_name': batch.organization.name,
        'region_id': batch.domain.region_id,
        'domain_id': batch.domain_id,
        'domain_name': batch.domain.name,
        'schedule_block_id': batch.schedule_block_id,
        'schedule_block_name': (
            batch.schedule_block.generated_name
            if batch.schedule_block_id
            else schedule_import_period_name(batch.import_start_date, batch.import_end_date)
        ),
        'import_start_date': batch.import_start_date.isoformat(),
        'import_end_date': batch.import_end_date.isoformat(),
        'profile_id': batch.profile_id,
        'status': batch.status,
        'source_filename': batch.source_filename,
        'source_format': batch.source_format,
        'source_layout': batch.source_layout,
        'headers': batch.headers,
        'column_mapping': batch.column_mapping,
        'value_mappings': batch.value_mappings,
        'preview': batch.preview,
        'result': batch.result,
        'created_at': batch.created_at.isoformat(),
        'applied_at': batch.applied_at.isoformat() if batch.applied_at else None,
    }
    if include_mapping:
        payload['options'] = schedule_import_mapping_options(batch)
        payload['mapping_values'], _options = schedule_import_mapping_values(
            batch,
            batch.column_mapping or {},
            batch.value_mappings or {},
        ) if batch.column_mapping else ({}, payload['options'])
    return schedule_import_json_safe(payload)


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def support_schedule_import_context(request):
    if not _can_manage_support_org_setup(request.user):
        return Response({'detail': 'ATLAS Support Org Setup permission is required.'}, status=status.HTTP_403_FORBIDDEN)
    organizations = []
    for organization in Organization.objects.filter(active=True).prefetch_related(
        'regions__domains',
    ).order_by('name', 'id'):
        regions = []
        for region in organization.regions.filter(active=True).order_by('name', 'id'):
            domains = []
            for domain in region.domains.filter(active=True).order_by('name', 'id'):
                domains.append({'id': domain.id, 'name': domain.name})
            regions.append({'id': region.id, 'name': region.name, 'domains': domains})
        organizations.append({'id': organization.id, 'name': organization.name, 'regions': regions})
    profiles = [
        {
            'id': profile.id,
            'organization_id': profile.organization_id,
            'domain_id': profile.domain_id,
            'name': profile.name,
            'source_format': profile.source_format,
            'column_mapping': profile.column_mapping,
            'value_mappings': profile.value_mappings,
            'updated_at': profile.updated_at.isoformat(),
        }
        for profile in ScheduleImportProfile.objects.select_related('organization', 'domain')[:200]
    ]
    recent = ScheduleImportBatch.objects.select_related(
        'organization', 'domain', 'schedule_block',
    )[:25]
    return Response(schedule_import_json_safe({
        'organizations': organizations,
        'profiles': profiles,
        'imports': [_schedule_import_batch_payload(item) for item in recent],
    }))


@api_view(['GET', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def support_schedule_import_detail(request, import_id):
    if not _can_manage_support_org_setup(request.user):
        return Response({'detail': 'ATLAS Support Org Setup permission is required.'}, status=status.HTTP_403_FORBIDDEN)
    batch = get_object_or_404(
        ScheduleImportBatch.objects.select_related(
            'organization', 'domain__region', 'schedule_block', 'profile',
        ),
        id=import_id,
        actor=request.user,
    )
    if request.method == 'DELETE':
        if batch.status == ScheduleImportBatch.Status.APPLIED:
            return Response(
                {'detail': 'A published schedule import cannot be deleted because it is the audit record for the live schedule.'},
                status=status.HTTP_409_CONFLICT,
            )
        batch.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    return Response(_schedule_import_batch_payload(batch, include_mapping=True))


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def support_schedule_import_parse(request):
    if not _can_manage_support_org_setup(request.user):
        return Response({'detail': 'ATLAS Support Org Setup permission is required.'}, status=status.HTTP_403_FORBIDDEN)
    uploaded_file = request.FILES.get('file')
    if uploaded_file is None:
        return Response({'detail': 'Choose an .xls, .xlsx, or .csv schedule export.'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        organization_id = int(request.data.get('organization_id'))
        domain_id = int(request.data.get('domain_id'))
    except (TypeError, ValueError):
        return Response({'detail': 'Organization and Domain are required.'}, status=status.HTTP_400_BAD_REQUEST)
    organization = get_object_or_404(Organization, id=organization_id, active=True)
    domain = get_object_or_404(Domain.objects.select_related('region'), id=domain_id, region__organization=organization, active=True)
    try:
        start_month = datetime.strptime(str(request.data.get('start_month') or ''), '%Y-%m').date()
        end_month = datetime.strptime(str(request.data.get('end_month') or ''), '%Y-%m').date()
    except ValueError:
        return Response({'detail': 'Choose valid From and Through months.'}, status=status.HTTP_400_BAD_REQUEST)
    import_start_date = start_month.replace(day=1)
    import_end_date = end_month.replace(day=calendar.monthrange(end_month.year, end_month.month)[1])
    month_count = (
        (import_end_date.year - import_start_date.year) * 12
        + import_end_date.month - import_start_date.month + 1
    )
    if month_count < 1:
        return Response({'detail': 'Through month cannot be earlier than From month.'}, status=status.HTTP_400_BAD_REQUEST)
    if month_count > 12:
        return Response({'detail': 'Import up to 12 consecutive months at a time.'}, status=status.HTTP_400_BAD_REQUEST)
    block = ScheduleBlock.objects.filter(
        domain=domain,
        start_date=import_start_date,
        end_date=import_end_date,
    ).order_by('-published_at', '-created_at', '-id').first()
    profile = None
    profile_id = request.data.get('profile_id')
    if profile_id not in (None, ''):
        profile = get_object_or_404(
            ScheduleImportProfile,
            id=profile_id,
            organization=organization,
            domain=domain,
        )
    try:
        parsed = parse_schedule_file(
            uploaded_file,
            import_start_date=import_start_date,
            import_end_date=import_end_date,
        )
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    batch = ScheduleImportBatch.objects.create(
        organization=organization,
        domain=domain,
        schedule_block=block,
        import_start_date=import_start_date,
        import_end_date=import_end_date,
        profile=profile,
        actor=request.user,
        source_filename=(uploaded_file.name or 'schedule')[:255],
        source_format=parsed['source_format'],
        source_layout=parsed['source_layout'],
        source_sha256=parsed['sha256'],
        source_file=parsed['content'],
        headers=parsed['headers'],
        source_rows=parsed['rows'],
        column_mapping=(parsed.get('column_mapping') or (profile.column_mapping if profile else {})),
        value_mappings=(profile.value_mappings if profile else {}),
    )
    if batch.column_mapping:
        values, _options = schedule_import_mapping_values(batch, batch.column_mapping, batch.value_mappings)
        batch.value_mappings = values
        batch.preview = build_schedule_import_preview(batch, batch.column_mapping, values)
        batch.status = (
            ScheduleImportBatch.Status.PARSED
            if batch.preview['has_errors']
            else ScheduleImportBatch.Status.VALIDATED
        )
        if batch.status == ScheduleImportBatch.Status.VALIDATED:
            batch.validated_at = timezone.now()
        batch.save(update_fields=['value_mappings', 'preview', 'status', 'validated_at'])
    return Response(_schedule_import_batch_payload(batch, include_mapping=True), status=status.HTTP_201_CREATED)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def support_schedule_import_configure(request, import_id):
    if not _can_manage_support_org_setup(request.user):
        return Response({'detail': 'ATLAS Support Org Setup permission is required.'}, status=status.HTTP_403_FORBIDDEN)
    batch = get_object_or_404(
        ScheduleImportBatch.objects.select_related(
            'organization', 'domain__region', 'schedule_block', 'profile',
        ),
        id=import_id,
        actor=request.user,
    )
    if batch.status == ScheduleImportBatch.Status.APPLIED:
        return Response({'detail': 'An applied import cannot be remapped.'}, status=status.HTTP_409_CONFLICT)
    columns = request.data.get('column_mapping') or {}
    supplied = request.data.get('value_mappings') or {}
    values, options = schedule_import_mapping_values(batch, columns, supplied)
    preview = build_schedule_import_preview(batch, columns, values)
    batch.column_mapping = columns
    batch.value_mappings = values
    batch.preview = preview
    batch.status = ScheduleImportBatch.Status.PARSED if preview['has_errors'] else ScheduleImportBatch.Status.VALIDATED
    batch.validated_at = timezone.now() if batch.status == ScheduleImportBatch.Status.VALIDATED else None

    save_profile = bool(request.data.get('save_profile'))
    profile_name = str(request.data.get('profile_name') or '').strip()
    if save_profile:
        if preview['has_errors']:
            return Response({'detail': 'Resolve every mapping error before saving the import profile.'}, status=status.HTTP_409_CONFLICT)
        if not profile_name:
            return Response({'detail': 'Enter a name for the reusable import profile.'}, status=status.HTTP_400_BAD_REQUEST)
        profile, created = ScheduleImportProfile.objects.get_or_create(
            organization=batch.organization,
            domain=batch.domain,
            name=profile_name,
            defaults={
                'source_format': batch.source_format,
                'column_mapping': columns,
                'value_mappings': values,
                'updated_by': request.user,
                'created_by': request.user,
            },
        )
        if not created:
            profile.source_format = batch.source_format
            profile.column_mapping = columns
            profile.value_mappings = values
            profile.updated_by = request.user
            profile.save(update_fields=[
                'source_format', 'column_mapping', 'value_mappings',
                'updated_by', 'updated_at',
            ])
        batch.profile = profile
    batch.save(update_fields=[
        'column_mapping', 'value_mappings', 'preview', 'status',
        'validated_at', 'profile',
    ])
    payload = _schedule_import_batch_payload(batch)
    payload['mapping_values'] = values
    payload['options'] = options
    return Response(schedule_import_json_safe(payload))


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def support_schedule_import_apply(request, import_id):
    if not _can_manage_support_org_setup(request.user):
        return Response({'detail': 'ATLAS Support Org Setup permission is required.'}, status=status.HTTP_403_FORBIDDEN)
    batch = get_object_or_404(
        ScheduleImportBatch.objects.select_related(
            'organization', 'domain__region', 'schedule_block',
        ),
        id=import_id,
        actor=request.user,
    )
    try:
        batch = apply_import(
            batch,
            request.user,
            replace_existing=bool(request.data.get('replace_existing')),
        )
    except ValueError as exc:
        batch.refresh_from_db()
        return Response(
            {'detail': str(exc), 'import': _schedule_import_batch_payload(batch)},
            status=status.HTTP_409_CONFLICT,
        )
    return Response(_schedule_import_batch_payload(batch))


def _ordered_shift_templates(queryset=None):
    queryset = queryset if queryset is not None else ShiftTemplate.objects.all()
    return queryset.select_related('facility', 'domain__region__organization').order_by(*SHIFT_TEMPLATE_DISPLAY_ORDER)


def _timezone_from_name(timezone_name):
    aliases = {
        'EST': 'America/New_York',
        'EDT': 'America/New_York',
        'Eastern': 'America/New_York',
        'CST': 'America/Chicago',
        'CDT': 'America/Chicago',
        'Central': 'America/Chicago',
        'MST': 'America/Denver',
        'MDT': 'America/Denver',
        'Mountain': 'America/Denver',
        'PST': 'America/Los_Angeles',
        'PDT': 'America/Los_Angeles',
        'Pacific': 'America/Los_Angeles',
    }
    try:
        return ZoneInfo(aliases.get(timezone_name, timezone_name or 'UTC'))
    except ZoneInfoNotFoundError:
        return datetime_timezone.utc


def _shift_template_fingerprint(block, templates):
    payload = {
        'block_start': block.start_date.isoformat(),
        'block_end': block.end_date.isoformat(),
        'templates': [
            {
                'id': template.id,
                'facility_id': template.facility_id,
                'facility_timezone': template.facility.timezone,
                'start_time': template.start_time.isoformat(),
                'end_time': template.end_time.isoformat(),
                'availability_type': template.availability_type,
                'active_days_of_week': sorted(template.active_days_of_week or []),
                'specific_dates': sorted(template.specific_dates or []),
                'availability_start_date': (
                    template.availability_start_date.isoformat()
                    if template.availability_start_date else None
                ),
                'availability_end_date': (
                    template.availability_end_date.isoformat()
                    if template.availability_end_date else None
                ),
                'default_staffing_count': template.default_staffing_count,
            }
            for template in templates
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def _shift_template_snapshot(template):
    return {
        'id': template.id,
        'domain_id': template.domain_id,
        'facility_id': template.facility_id,
        'name': template.generated_name(),
        'start_time': template.start_time.isoformat(),
        'end_time': template.end_time.isoformat(),
        'availability_type': template.availability_type,
        'active_days_of_week': list(template.active_days_of_week or []),
        'specific_dates': list(template.specific_dates or []),
        'availability_start_date': (
            template.availability_start_date.isoformat()
            if template.availability_start_date else None
        ),
        'availability_end_date': (
            template.availability_end_date.isoformat()
            if template.availability_end_date else None
        ),
        'weekend_days': list(template.weekend_days or []),
        'date_specific_weekend': template.date_specific_weekend,
        'night_shift': template.night_shift,
        'default_staffing_count': template.default_staffing_count,
        'active': template.active,
    }


def _record_shift_template_change(template, before_state, user):
    """Record one durable Shift Builder revision and fan it out to open Build workspaces."""
    after_state = _shift_template_snapshot(template)
    if before_state == after_state:
        return None
    if not before_state or (not before_state.get('active') and after_state['active']):
        change_type = ShiftTemplateChange.ChangeType.ADDED
    elif before_state.get('active') and not after_state['active']:
        change_type = ShiftTemplateChange.ChangeType.DELETED
    else:
        change_type = ShiftTemplateChange.ChangeType.UPDATED
    configuration, _created = DomainShiftConfiguration.objects.get_or_create(
        domain_id=template.domain_id,
    )
    configuration = DomainShiftConfiguration.objects.select_for_update().get(
        pk=configuration.pk,
    )
    configuration.revision += 1
    configuration.save(update_fields=['revision', 'updated_at'])
    change = ShiftTemplateChange.objects.create(
        domain_id=template.domain_id,
        shift_template=template,
        revision=configuration.revision,
        change_type=change_type,
        before_state=before_state or {},
        after_state=after_state,
        changed_by=user,
    )
    affected_blocks = ScheduleBlock.objects.filter(
        domain_id=template.domain_id,
        build_status=ScheduleBlock.BuildStatus.BUILD,
        published_at__isnull=True,
    )
    ScheduleBlockShiftChange.objects.bulk_create([
        ScheduleBlockShiftChange(schedule_block=block, change=change)
        for block in affected_blocks
    ])
    return change


def _pending_shift_change_rows(block):
    return (
        ScheduleBlockShiftChange.objects.filter(
            schedule_block=block,
            acknowledged_at__isnull=True,
        )
        .select_related('change__shift_template__facility', 'change__changed_by')
        .order_by('change__revision', 'id')
    )


def _pending_shift_change_payload(block):
    rows = list(_pending_shift_change_rows(block))
    return [
        {
            'id': row.id,
            'revision': row.change.revision,
            'change_type': row.change.change_type,
            'shift_template_id': row.change.shift_template_id,
            'shift_name': (
                row.change.after_state.get('name')
                or row.change.before_state.get('name')
                or row.change.shift_template.generated_name()
            ),
            'before': row.change.before_state,
            'after': row.change.after_state,
            'changed_at': row.change.created_at,
        }
        for row in rows
    ]


def _pending_shift_change_conflict(block):
    if _pending_shift_change_rows(block).exists():
        return Response(
            {
                'detail': (
                    'Shift Builder changes must be acknowledged before this Build workspace can be changed.'
                ),
                'entry_blocked_by_shift_changes': True,
            },
            status=status.HTTP_409_CONFLICT,
        )
    return None


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shifts_list_create(request):
    if request.method == 'GET':
        shifts = Shift.objects.select_related(
            'facility__region__organization', 'physician', 'physician__user',
        ).all()
        if not request.user.is_superuser:
            administered_organization_ids = OrganizationMembership.objects.filter(
                user=request.user,
                active=True,
                is_org_admin=True,
            ).values_list('organization_id', flat=True)
            shifts = shifts.filter(
                Q(physician__user=request.user)
                | Q(facility__region__organization_id__in=administered_organization_ids)
            )

        facility_id = request.query_params.get('facility')
        physician_id = request.query_params.get('physician')
        month = request.query_params.get('month')
        status_filter = request.query_params.get('status')
        search = request.query_params.get('search')

        if facility_id:
            shifts = shifts.filter(facility_id=facility_id)

        if physician_id:
            shifts = shifts.filter(physician_id=physician_id)

        if month:
            try:
                year_str, month_str = month.split('-', 1)
                shifts = shifts.filter(date__year=int(year_str), date__month=int(month_str))
            except ValueError:
                return Response(
                    {'month': 'Invalid month format. Use YYYY-MM.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if status_filter:
            shifts = shifts.filter(status=status_filter)

        if search:
            shifts = shifts.filter(
                Q(physician__user__first_name__icontains=search)
                | Q(physician__user__last_name__icontains=search)
                | Q(physician__display_name__icontains=search)
                | Q(facility__name__icontains=search)
                | Q(role__icontains=search)
                | Q(notes__icontains=search)
            )

        serializer = ShiftSerializer(shifts.distinct(), many=True)
        return Response(serializer.data)

    facility = get_object_or_404(
        Facility.objects.select_related('region__organization'),
        id=request.data.get('facility'),
    )
    if not is_org_admin(request.user, facility.region.organization):
        return Response(
            {'detail': 'Organization Administrator permission is required to create a legacy Shift.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    serializer = ShiftSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    physician = serializer.validated_data['physician']
    if not OrganizationMembership.objects.filter(
        organization=facility.region.organization,
        user=physician.user,
        active=True,
    ).exists():
        return Response(
            {'detail': 'The selected user does not belong to this Facility organization.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    with transaction.atomic():
        template = serializer.save()
        _record_shift_template_change(template, {}, request.user)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


def _accessible_published_schedule_domains(user, permission='view_published_schedules'):
    domains = Domain.objects.filter(active=True, region__active=True)
    if user.is_superuser:
        return domains
    return domains.filter(id__in=permitted_domain_ids(user, permission))


def _requested_published_schedule_domains(request, permission='view_published_schedules'):
    accessible_domains = _accessible_published_schedule_domains(request.user, permission)
    raw_domain_ids = request.query_params.get('domains') or request.query_params.get('domain')
    if not raw_domain_ids:
        return accessible_domains, None
    try:
        requested_ids = {
            int(value)
            for value in str(raw_domain_ids).split(',')
            if value.strip()
        }
    except (TypeError, ValueError):
        return None, Response(
            {'detail': 'domains must be a comma-separated list of Domain IDs.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    accessible_ids = set(accessible_domains.values_list('id', flat=True))
    if not requested_ids or not requested_ids.issubset(accessible_ids):
        return None, Response(
            {'detail': 'You do not have access to one or more selected Domains.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    return accessible_domains.filter(id__in=requested_ids), None


def _published_schedule_authority(domain_ids=None):
    published_blocks_query = ScheduleBlock.objects.filter(published_at__isnull=False)
    if domain_ids is not None:
        published_blocks_query = published_blocks_query.filter(domain_id__in=domain_ids)
    published_blocks = list(published_blocks_query.order_by('-published_at', '-id'))
    authoritative_block_by_date = {}
    for block in published_blocks:
        pointer = block.start_date
        while pointer <= block.end_date:
            authoritative_block_by_date.setdefault((block.domain_id, pointer), block.id)
            pointer += timedelta(days=1)
    return published_blocks, authoritative_block_by_date


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def published_schedule(request):
    """Return the assignments from the current published schedule of record."""
    expire_started_trade_activity()
    permission = (
        'view_domain_statistics'
        if request.query_params.get('purpose') == 'stats'
        else 'view_published_schedules'
    )
    domains, domain_error = _requested_published_schedule_domains(request, permission)
    if domain_error:
        return domain_error
    domain_ids = list(domains.values_list('id', flat=True))
    published_blocks, authoritative_block_by_date = _published_schedule_authority(domain_ids)

    active_runs = {}
    published_versions = ScheduleVersion.objects.filter(
        schedule_block__in=published_blocks,
    ).select_related('published_optimizer_run')
    for version in published_versions:
        published_run = version.published_optimizer_run
        if published_run is None:
            # Compatibility for legacy published rows before publication
            # snapshots were introduced, and for independently saved V2 runs
            # that were published before the publication fallback was added.
            published_run = version.optimizer_runs.filter(
                status=OptimizerRun.Status.COMPLETED,
            ).order_by('-is_active', '-run_number').first()
        if published_run is not None:
            active_runs[version.id] = published_run
    active_run_ids = [published_run.id for published_run in active_runs.values()]
    suppressed_instance_ids = {
        instance_id
        for published_run in active_runs.values()
        for instance_id in (published_run.suppressed_shift_instance_ids or [])
    }
    published_assignments = (
        ScheduleShiftAssignment.objects.filter(
            shift_instance__schedule_block__in=published_blocks,
        )
        .filter(
        Q(
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run__isnull=True,
        )
        | Q(optimizer_run_id__in=active_run_ids)
        )
        .order_by()
        .values(
            'id', 'assignment_source', 'optimizer_run_id', 'physician_id',
            'physician__display_name', 'physician__user__first_name',
            'physician__user__last_name', 'physician__user__username',
            'shift_instance__schedule_block_id', 'shift_instance__schedule_version_id',
            'shift_instance__schedule_version__domain_id',
            'shift_instance__schedule_version__domain__name',
            'shift_instance__schedule_version__domain__region_id',
            'shift_instance__schedule_version__domain__region__name',
            'shift_instance__id', 'shift_instance__split_parent_id',
            'shift_instance__split_parent__segment_start_time',
            'shift_instance__split_parent__shift_template__start_time',
            'shift_instance__date', 'shift_instance__facility_id',
            'shift_instance__facility__name', 'shift_instance__facility__short_name',
            'shift_instance__facility__sort_order', 'shift_instance__facility__timezone',
            'shift_instance__shift_template__name', 'shift_instance__start_datetime',
            'shift_instance__end_datetime', 'shift_instance__segment_start_time',
            'shift_instance__segment_end_time', 'posting__mode', 'posting__comment',
            'posting__active',
            'shift_instance__shift_template__start_time',
            'shift_instance__shift_template__end_time',
            'shift_instance__shift_template__night_shift',
            'shift_instance__shift_template_id',
        )
    )
    split_root_ids = {
        assignment['shift_instance__split_parent_id']
        for assignment in published_assignments
        if assignment['shift_instance__split_parent_id'] is not None
    }
    rows = []
    for assignment in published_assignments:
        assignment_date = assignment['shift_instance__date']
        block_id = assignment['shift_instance__schedule_block_id']
        version_id = assignment['shift_instance__schedule_version_id']
        domain_id = assignment['shift_instance__schedule_version__domain_id']
        if authoritative_block_by_date.get((domain_id, assignment_date)) != block_id:
            continue
        active_run = active_runs.get(version_id)
        if active_run is not None and active_run.run_kind in (
            'COPY', 'BENCHMARK', 'OPTIMIZER_V3', 'OPTIMIZER_V2', 'OPTIMIZER_V2_TEST',
        ):
            if assignment['optimizer_run_id'] != active_run.id:
                continue
        else:
            is_legacy_manual = (
                assignment['assignment_source'] == ScheduleShiftAssignment.AssignmentSource.MANUAL
                and assignment['optimizer_run_id'] is None
            )
            if not is_legacy_manual and (
                active_run is None or assignment['optimizer_run_id'] != active_run.id
            ):
                continue
        physician_name = assignment['physician__display_name'] or ' '.join(
            part for part in (
                assignment['physician__user__first_name'],
                assignment['physician__user__last_name'],
            ) if part
        ) or assignment['physician__user__username']
        start_time = assignment['shift_instance__segment_start_time'] or assignment['shift_instance__shift_template__start_time']
        end_time = assignment['shift_instance__segment_end_time'] or assignment['shift_instance__shift_template__end_time']
        instance_id = assignment['shift_instance__id']
        if instance_id in suppressed_instance_ids:
            continue
        split_parent_id = assignment['shift_instance__split_parent_id']
        split_group_id = split_parent_id or (instance_id if instance_id in split_root_ids else None)
        split_group_start_time = None
        if split_group_id is not None:
            split_group_start_time = (
                assignment['shift_instance__split_parent__segment_start_time']
                or assignment['shift_instance__split_parent__shift_template__start_time']
                if split_parent_id else start_time
            )
        rows.append({
            'id': assignment['id'],
            'shift_instance_id': instance_id,
            'facility': assignment['shift_instance__facility_id'],
            'facility_name': assignment['shift_instance__facility__name'],
            'facility_short_name': assignment['shift_instance__facility__short_name'],
            'facility_sort_order': assignment['shift_instance__facility__sort_order'],
            'physician': assignment['physician_id'],
            'physician_name': physician_name,
            'role': assignment['shift_instance__shift_template__name'],
            'role_display': assignment['shift_instance__shift_template__name'],
            'date': assignment_date.isoformat(),
            'start_datetime': assignment['shift_instance__start_datetime'].isoformat(),
            'start_time': start_time.isoformat(),
            'end_time': end_time.isoformat(),
            'is_night': assignment['shift_instance__shift_template__night_shift'],
            'shift_template_id': assignment['shift_instance__shift_template_id'],
            'split_group_id': split_group_id,
            'split_group_start_time': split_group_start_time.isoformat() if split_group_start_time else None,
            'is_split': split_group_id is not None,
            'posting_mode': assignment['posting__mode'] if assignment['posting__active'] else None,
            'posting_comment': assignment['posting__comment'] if assignment['posting__active'] else '',
            'can_pick_up': False,
            'pickup_ineligibility_reason': '',
            'status': 'scheduled',
            'status_display': 'Scheduled',
            'schedule_block': block_id,
            'schedule_version': version_id,
            'domain': domain_id,
            'domain_name': assignment['shift_instance__schedule_version__domain__name'],
            'region': assignment['shift_instance__schedule_version__domain__region_id'],
            'region_name': assignment['shift_instance__schedule_version__domain__region__name'],
        })
    current_physician = getattr(request.user, 'physician', None)
    published_now = timezone.now()
    open_instances = ScheduleShiftInstance.objects.filter(
        schedule_block__in=published_blocks,
        schedule_version_id__in=active_runs.keys(),
        is_locked_open=True,
    ).exclude(id__in=suppressed_instance_ids).select_related(
        'facility', 'shift_template', 'schedule_block',
        'schedule_version__domain__region',
    )
    for instance in open_instances:
        domain = instance.schedule_version.domain
        if authoritative_block_by_date.get((domain.id, instance.date)) != instance.schedule_block_id:
            continue
        can_pick_up = False
        pickup_ineligibility_reason = ''
        if (
            current_physician is not None
            and has_permission(request.user, 'pick_up_shifts', domain=domain)
            and _physician_is_active_in_domain(current_physician, domain)
        ):
            if instance.start_datetime <= published_now:
                pickup_ineligibility_reason = 'This shift has already started.'
            else:
                pickup_eligibility = _physician_assignment_eligibility(
                    current_physician, instance,
                )
                can_pick_up = pickup_eligibility['can_assign']
                pickup_ineligibility_reason = pickup_eligibility['ineligibility_reason']
        start_time = instance.segment_start_time or instance.shift_template.start_time
        end_time = instance.segment_end_time or instance.shift_template.end_time
        rows.append({
            'id': None,
            'shift_instance_id': instance.id,
            'facility': instance.facility_id,
            'facility_name': instance.facility.name,
            'facility_short_name': instance.facility.short_name,
            'facility_sort_order': instance.facility.sort_order,
            'physician': None,
            'physician_name': 'Open',
            'role': instance.shift_template.name,
            'role_display': instance.shift_template.name,
            'date': instance.date.isoformat(),
            'start_datetime': instance.start_datetime.isoformat(),
            'start_time': start_time.isoformat(),
            'end_time': end_time.isoformat(),
            'is_night': instance.shift_template.night_shift,
            'shift_template_id': instance.shift_template_id,
            'split_group_id': None,
            'split_group_start_time': None,
            'is_split': False,
            'posting_mode': None,
            'posting_comment': '',
            'can_pick_up': can_pick_up,
            'pickup_ineligibility_reason': pickup_ineligibility_reason,
            'status': 'open',
            'status_display': 'Open',
            'schedule_block': instance.schedule_block_id,
            'schedule_version': instance.schedule_version_id,
            'domain': domain.id,
            'domain_name': domain.name,
            'region': domain.region_id,
            'region_name': domain.region.name,
        })
    rows.sort(key=lambda row: (
        row['date'], row['facility_sort_order'], row['facility_name'],
        row['start_time'], row['physician_name'], row['id'],
    ))
    response = Response(rows)
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    return response


def _published_add_shift_context(domain):
    templates = _ordered_shift_templates().filter(
        domain=domain,
        is_one_off=False,
    )
    physicians = (
        Physician.objects.filter(
            active=True,
            user__is_active=True,
            user__domain_memberships__domain=domain,
            user__domain_memberships__active=True,
            user__domain_memberships__clinically_active=True,
        )
        .select_related('user')
        .distinct()
        .order_by('user__last_name', 'user__first_name', 'id')
    )
    return {
        'domain': {'id': domain.id, 'name': domain.name},
        'active_templates': ShiftTemplateSerializer(
            templates.filter(active=True), many=True,
        ).data,
        'archived_templates': ShiftTemplateSerializer(
            templates.filter(active=False), many=True,
        ).data,
        'facilities': [
            {
                'id': facility.id,
                'name': facility.name,
                'short_name': facility.short_name,
                'timezone': facility.timezone,
            }
            for facility in Facility.objects.filter(
                region=domain.region,
                active=True,
            ).order_by('sort_order', 'name', 'id')
        ],
        'physicians': [
            {'id': physician.id, 'name': _physician_display_name(physician)}
            for physician in physicians
        ],
    }


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def published_schedule_add_shift(request):
    """Add one dated occurrence to the authoritative live published schedule."""
    raw_domain_id = (
        request.query_params.get('domain_id')
        if request.method == 'GET'
        else request.data.get('domain_id')
    )
    try:
        domain_id = int(raw_domain_id)
    except (TypeError, ValueError):
        return Response(
            {'detail': 'Select one Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    domain = get_object_or_404(Domain.objects.select_related('region__organization'), id=domain_id, active=True)
    if not has_permission(request.user, 'manage_published_assignments', domain=domain):
        return Response(
            {'detail': 'Published schedule assignment permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if request.method == 'GET':
        return Response(_published_add_shift_context(domain))

    try:
        shift_date = date_type.fromisoformat(str(request.data.get('date', '')))
    except ValueError:
        shift_date = None
    if shift_date is None:
        return Response({'detail': 'Enter a valid shift date.'}, status=status.HTTP_400_BAD_REQUEST)

    block = ScheduleBlock.objects.filter(
        domain=domain,
        published_at__isnull=False,
        start_date__lte=shift_date,
        end_date__gte=shift_date,
    ).order_by('-published_at', '-id').first()
    if block is None:
        return Response(
            {'detail': 'No published schedule covers this date and Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    version = (
        ScheduleVersion.objects.filter(
            schedule_block=block,
            domain=domain,
            published_optimizer_run__isnull=False,
        )
        .select_related('published_optimizer_run')
        .order_by('-version_number', '-id')
        .first()
    )
    if version is None:
        version = (
            ScheduleVersion.objects.filter(schedule_block=block, domain=domain)
            .order_by('-version_number', '-id')
            .first()
        )
    published_run = _published_run_for_version(version) if version else None
    if version is None or published_run is None:
        return Response(
            {'detail': 'The published schedule does not have an authoritative Run.'},
            status=status.HTTP_409_CONFLICT,
        )

    source_type = str(request.data.get('source_type', '')).upper()
    if source_type not in {'ACTIVE_TEMPLATE', 'ARCHIVED_TEMPLATE', 'CUSTOM'}:
        return Response({'detail': 'Select an active, archived, or custom shift.'}, status=status.HTTP_400_BAD_REQUEST)

    source_template = None
    facility = None
    if source_type in {'ACTIVE_TEMPLATE', 'ARCHIVED_TEMPLATE'}:
        source_template = get_object_or_404(
            ShiftTemplate.objects.select_related('facility'),
            id=request.data.get('shift_template_id'),
            domain=domain,
            is_one_off=False,
        )
        expected_active = source_type == 'ACTIVE_TEMPLATE'
        if source_template.active != expected_active:
            return Response(
                {'detail': 'The selected shift is no longer in the requested active or archived list.'},
                status=status.HTTP_409_CONFLICT,
            )
        facility = source_template.facility
    else:
        facility = get_object_or_404(
            Facility,
            id=request.data.get('facility_id'),
            region=domain.region,
            active=True,
        )

    def parse_clock(field_name, fallback=None):
        raw_value = request.data.get(field_name)
        if raw_value in (None, ''):
            return fallback
        try:
            return datetime.strptime(str(raw_value), '%H:%M').time()
        except ValueError:
            return None

    start_clock = parse_clock('start_time', source_template.start_time if source_template else None)
    end_clock = parse_clock('end_time', source_template.end_time if source_template else None)
    if start_clock is None or end_clock is None or start_clock == end_clock:
        return Response(
            {'detail': 'Enter different valid start and end times.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        required_staffing = int(request.data.get(
            'required_staffing',
            source_template.default_staffing_count if source_template else 1,
        ))
    except (TypeError, ValueError):
        required_staffing = 0
    if required_staffing < 1:
        return Response(
            {'detail': 'Required staffing must be at least 1.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    night_shift = request.data.get(
        'night_shift', source_template.night_shift if source_template else False,
    )
    weekend_shift = request.data.get(
        'weekend_shift',
        bool(source_template and shift_date.strftime('%A') in (source_template.weekend_days or [])),
    )
    if type(night_shift) is not bool or type(weekend_shift) is not bool:
        return Response(
            {'detail': 'Night and weekend designations must be yes or no.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    physician = None
    raw_physician_id = request.data.get('physician_id')
    if raw_physician_id not in (None, ''):
        physician = get_object_or_404(
            Physician.objects.select_related('user'),
            id=raw_physician_id,
            active=True,
        )
        if not _physician_is_active_in_domain(physician, domain):
            return Response(
                {'detail': 'The selected user is not clinically active in this Domain.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    weekday = shift_date.strftime('%A')
    facility_zone = _timezone_from_name(facility.timezone)
    end_date = shift_date + timedelta(days=1) if end_clock <= start_clock else shift_date
    start_at = datetime.combine(shift_date, start_clock, tzinfo=facility_zone)
    end_at = datetime.combine(end_date, end_clock, tzinfo=facility_zone)

    with transaction.atomic():
        one_off_template = ShiftTemplate.objects.create(
            domain=domain,
            facility=facility,
            start_time=start_clock,
            end_time=end_clock,
            active_days_of_week=[weekday],
            weekend_days=[weekday] if weekend_shift else [],
            night_shift=night_shift,
            default_staffing_count=required_staffing,
            active=False,
            is_one_off=True,
            source_template=source_template,
        )
        instance = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=shift_date,
            shift_template=one_off_template,
            facility=facility,
            start_datetime=start_at,
            end_datetime=end_at,
            required_staffing=required_staffing,
            status=ScheduleShiftInstance.Status.OPEN,
            is_locked_open=True,
            segment_start_time=start_clock,
            segment_end_time=end_clock,
        )
        if physician is not None:
            eligibility = _physician_assignment_eligibility(physician, instance)
            if not eligibility['can_assign'] and not _force_requested(request):
                transaction.set_rollback(True)
                return _schedule_conflict_warning(
                    f"{eligibility['ineligibility_reason']} Proceed anyway?"
                )
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=request.user,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
                optimizer_run=published_run,
                is_locked=True,
            )
        remains_open = physician is None or required_staffing > 1
        instance.status = (
            ScheduleShiftInstance.Status.OPEN
            if remains_open
            else ScheduleShiftInstance.Status.ASSIGNED
        )
        instance.is_locked_open = remains_open
        instance.save(update_fields=['status', 'is_locked_open', 'updated_at'])
        locked_ids = set(published_run.locked_open_shift_instance_ids or [])
        if remains_open:
            locked_ids.add(instance.id)
        else:
            locked_ids.discard(instance.id)
        published_run.locked_open_shift_instance_ids = sorted(locked_ids)
        published_run.save(update_fields=['locked_open_shift_instance_ids'])
        AuditEvent.objects.create(
            organization=domain.region.organization,
            domain=domain,
            actor=request.user,
            target_user=physician.user if physician else None,
            action='published_shift_added',
            details={
                'schedule_block_id': block.id,
                'schedule_version_id': version.id,
                'optimizer_run_id': published_run.id,
                'shift_instance_id': instance.id,
                'source_type': source_type,
                'source_template_id': source_template.id if source_template else None,
                'date': shift_date.isoformat(),
                'facility_id': facility.id,
                'start_time': start_clock.isoformat(),
                'end_time': end_clock.isoformat(),
                'required_staffing': required_staffing,
                'night_shift': night_shift,
                'weekend_shift': weekend_shift,
                'physician_id': physician.id if physician else None,
                'virgin_schedule_changed': False,
            },
        )

    return Response({
        'detail': 'One-off shift added to the live schedule.',
        'shift_instance_id': instance.id,
        'assignment_id': (
            instance.assignments.filter(optimizer_run=published_run)
            .values_list('id', flat=True).first()
        ),
        'is_open': remains_open,
    }, status=status.HTTP_201_CREATED)


def _schedule_date_comment_payload(comment):
    return {
        'id': comment.id,
        'source': 'ONE_TIME',
        'series_id': None,
        'date': comment.date.isoformat(),
        'title': comment.title,
        'details': comment.details,
        'schedule_block': comment.schedule_block_id,
        'domain': comment.schedule_block.domain_id,
        'domain_name': comment.schedule_block.domain.name,
        'updated_at': comment.updated_at.isoformat(),
    }


def _monthly_series_date(year, month, weekday, ordinal):
    if ordinal == -1:
        last_day = calendar.monthrange(year, month)[1]
        candidate = date_type(year, month, last_day)
        offset = (int(candidate.strftime('%w')) - weekday) % 7
        return candidate - timedelta(days=offset)
    first = date_type(year, month, 1)
    offset = (weekday - int(first.strftime('%w'))) % 7
    day_number = 1 + offset + (ordinal - 1) * 7
    if day_number > calendar.monthrange(year, month)[1]:
        return None
    return date_type(year, month, day_number)


def _series_occurrence_index(series, candidate):
    if candidate < series.start_date:
        return None
    if series.recurrence_type == ScheduleCommentSeries.RecurrenceType.WEEKLY:
        period = 7 * series.interval
        delta = (candidate - series.start_date).days
        if delta % period:
            return None
        return delta // period + 1
    if int(candidate.strftime('%w')) != series.weekday:
        return None
    expected = _monthly_series_date(
        candidate.year,
        candidate.month,
        series.weekday,
        series.monthly_ordinal,
    )
    if expected != candidate:
        return None
    month_delta = (
        (candidate.year - series.start_date.year) * 12
        + candidate.month - series.start_date.month
    )
    return month_delta + 1


def _series_occurs_on(series, candidate):
    occurrence_index = _series_occurrence_index(series, candidate)
    if occurrence_index is None:
        return False
    if (
        series.end_type == ScheduleCommentSeries.EndType.ON_DATE
        and series.end_date is not None
        and candidate > series.end_date
    ):
        return False
    if (
        series.end_type == ScheduleCommentSeries.EndType.AFTER_COUNT
        and series.occurrence_count is not None
        and occurrence_index > series.occurrence_count
    ):
        return False
    return True


def _schedule_comment_series_payload(series, occurrence_date, exception=None):
    title = exception.title if exception and exception.title is not None else series.title
    details = (
        exception.details
        if exception and exception.details is not None
        else series.details
    )
    return {
        'id': f'series-{series.id}-{occurrence_date.isoformat()}',
        'source': 'RECURRING',
        'series_id': series.id,
        'domain': series.domain_id,
        'date': occurrence_date.isoformat(),
        'title': title,
        'details': details,
        'schedule_block': None,
        'updated_at': series.updated_at.isoformat(),
        'recurrence_type': series.recurrence_type,
        'interval': series.interval,
        'weekday': series.weekday,
        'monthly_ordinal': series.monthly_ordinal,
        'end_type': series.end_type,
        'end_date': series.end_date.isoformat() if series.end_date else None,
        'occurrence_count': series.occurrence_count,
    }


def _parse_comment_date(value):
    try:
        return date_type.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _comment_text(request):
    title = str(request.data.get('title', '')).strip()
    details = str(request.data.get('details', '')).strip()
    if not title:
        return None, None, Response(
            {'detail': 'Enter a comment title.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(title) > 100:
        return None, None, Response(
            {'detail': 'Comment titles may contain at most 100 characters.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return title, details, None


def _series_configuration(request, start_date):
    recurrence_type = request.data.get('recurrence_type')
    if recurrence_type not in ScheduleCommentSeries.RecurrenceType.values:
        return None, Response(
            {'detail': 'Choose a valid recurring comment pattern.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        interval = int(request.data.get('interval', 1))
        monthly_ordinal_value = request.data.get('monthly_ordinal')
        monthly_ordinal = (
            int(monthly_ordinal_value)
            if monthly_ordinal_value not in (None, '')
            else None
        )
    except (TypeError, ValueError):
        return None, Response(
            {'detail': 'Enter a valid recurrence interval.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if interval not in (1, 2, 3, 4):
        return None, Response(
            {'detail': 'Weekly comments may repeat every 1 to 4 weeks.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    weekday = int(start_date.strftime('%w'))
    if recurrence_type == ScheduleCommentSeries.RecurrenceType.MONTHLY:
        if monthly_ordinal not in (1, 2, 3, 4, -1):
            return None, Response(
                {'detail': 'Choose first, second, third, fourth, or last weekday.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if _monthly_series_date(
            start_date.year, start_date.month, weekday, monthly_ordinal,
        ) != start_date:
            return None, Response(
                {'detail': 'The selected monthly pattern must include the starting date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        interval = 1
    else:
        monthly_ordinal = None

    end_type = request.data.get('end_type', ScheduleCommentSeries.EndType.NEVER)
    if end_type not in ScheduleCommentSeries.EndType.values:
        return None, Response(
            {'detail': 'Choose a valid ending option.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    end_date = None
    occurrence_count = None
    if end_type == ScheduleCommentSeries.EndType.ON_DATE:
        end_date = _parse_comment_date(request.data.get('end_date'))
        if end_date is None or end_date < start_date:
            return None, Response(
                {'detail': 'The ending date must be on or after the starting date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    elif end_type == ScheduleCommentSeries.EndType.AFTER_COUNT:
        try:
            occurrence_count = int(request.data.get('occurrence_count'))
        except (TypeError, ValueError):
            occurrence_count = 0
        if occurrence_count < 1:
            return None, Response(
                {'detail': 'Enter at least one occurrence.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    return {
        'recurrence_type': recurrence_type,
        'interval': interval,
        'weekday': weekday,
        'monthly_ordinal': monthly_ordinal,
        'end_type': end_type,
        'end_date': end_date,
        'occurrence_count': occurrence_count,
    }, None


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def published_schedule_comments(request):
    domains, domain_error = _requested_published_schedule_domains(request)
    if domain_error:
        return domain_error
    domain_ids = list(domains.values_list('id', flat=True))
    published_blocks, authoritative_block_by_date = _published_schedule_authority(domain_ids)
    if request.method == 'GET':
        comments_by_key = {}
        authoritative_dates = sorted({key[1] for key in authoritative_block_by_date})
        series_rows = ScheduleCommentSeries.objects.filter(
            domain_id__in=domain_ids,
        ).prefetch_related('exceptions')
        for series in series_rows:
            exceptions = {row.date: row for row in series.exceptions.all()}
            for candidate in authoritative_dates:
                if not _series_occurs_on(series, candidate):
                    continue
                exception = exceptions.get(candidate)
                if exception and exception.is_cancelled:
                    continue
                comments_by_key[('series', candidate)] = _schedule_comment_series_payload(
                    series,
                    candidate,
                    exception,
                )
        comments = ScheduleDateComment.objects.filter(
            schedule_block__in=published_blocks,
        ).select_related('schedule_block__domain')
        for comment in comments:
            key = (comment.schedule_block.domain_id, comment.date)
            if authoritative_block_by_date.get(key) == comment.schedule_block_id:
                comments_by_key[key] = _schedule_date_comment_payload(comment)
        return Response([
            payload
            for _key, payload in sorted(
                comments_by_key.items(),
                key=lambda item: (item[1]['date'], str(item[0][0])),
            )
        ])

    comment_date = _parse_comment_date(request.data.get('date'))
    raw_domain_id = request.data.get('domain')
    if raw_domain_id in (None, ''):
        candidate_domain_ids = {
            domain_id
            for domain_id, candidate_date in authoritative_block_by_date
            if candidate_date == comment_date
        }
        domain_id = next(iter(candidate_domain_ids)) if len(candidate_domain_ids) == 1 else None
    else:
        try:
            domain_id = int(raw_domain_id)
        except (TypeError, ValueError):
            domain_id = None
    if domain_id is None:
        return Response(
            {'detail': 'Select one Domain before adding a calendar comment.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if domain_id not in domain_ids:
        return Response(
            {'detail': 'You do not have access to the selected Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    domain = get_object_or_404(Domain, id=domain_id)
    if not has_permission(request.user, 'manage_date_comments', domain=domain):
        return Response(
            {'detail': 'Schedule comment management permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    block_id = authoritative_block_by_date.get((domain_id, comment_date))
    if block_id is None:
        return Response(
            {'detail': 'That date is not part of a published schedule.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    title, details, error = _comment_text(request)
    if error:
        return error
    recurrence_type = request.data.get('recurrence_type')
    if recurrence_type:
        configuration, error = _series_configuration(request, comment_date)
        if error:
            return error
        ScheduleDateComment.objects.filter(
            schedule_block_id=block_id,
            date=comment_date,
        ).delete()
        series = ScheduleCommentSeries.objects.create(
            domain=domain,
            title=title,
            details=details,
            start_date=comment_date,
            created_by=request.user,
            updated_by=request.user,
            **configuration,
        )
        return Response(
            _schedule_comment_series_payload(series, comment_date),
            status=status.HTTP_201_CREATED,
        )
    comment, created = ScheduleDateComment.objects.update_or_create(
        schedule_block_id=block_id,
        date=comment_date,
        defaults={
            'title': title,
            'details': details,
            'updated_by': request.user,
        },
    )
    if created:
        comment.created_by = request.user
        comment.save(update_fields=['created_by'])
    return Response(_schedule_date_comment_payload(comment))


@api_view(['PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def published_schedule_comment_series_occurrence(request, series_id, comment_date):
    series = get_object_or_404(
        ScheduleCommentSeries.objects.select_related('domain'), id=series_id,
    )
    if series.domain_id is None:
        # Old unscoped rows predate Region/Domain isolation. They must never be
        # exposed as organization-wide data to an arbitrary Org Admin.
        can_manage_series = request.user.is_superuser
    else:
        can_manage_series = has_permission(
            request.user, 'manage_date_comments', domain=series.domain,
        )
    if not can_manage_series:
        return Response(
            {'detail': 'Schedule comment management permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    occurrence_date = _parse_comment_date(comment_date)
    if occurrence_date is None or not _series_occurs_on(series, occurrence_date):
        return Response(
            {'detail': 'That date is not an occurrence of this recurring comment.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    scope = request.data.get('scope', 'THIS')
    if scope not in ('THIS', 'FUTURE', 'ALL'):
        return Response(
            {'detail': 'Choose this date, this and future dates, or the entire series.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == 'DELETE':
        if scope == 'THIS':
            ScheduleCommentSeriesException.objects.update_or_create(
                series=series,
                date=occurrence_date,
                defaults={'is_cancelled': True, 'updated_by': request.user},
            )
        elif scope == 'ALL' or occurrence_date == series.start_date:
            series.delete()
        else:
            series.end_type = ScheduleCommentSeries.EndType.ON_DATE
            series.end_date = occurrence_date - timedelta(days=1)
            series.occurrence_count = None
            series.updated_by = request.user
            series.save(update_fields=[
                'end_type', 'end_date', 'occurrence_count', 'updated_by', 'updated_at',
            ])
            ScheduleCommentSeriesException.objects.filter(
                series=series,
                date__gte=occurrence_date,
            ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    title, details, error = _comment_text(request)
    if error:
        return error
    if scope == 'THIS':
        exception, _created = ScheduleCommentSeriesException.objects.update_or_create(
            series=series,
            date=occurrence_date,
            defaults={
                'is_cancelled': False,
                'title': title,
                'details': details,
                'updated_by': request.user,
            },
        )
        return Response(_schedule_comment_series_payload(
            series,
            occurrence_date,
            exception,
        ))
    if scope == 'ALL':
        configuration, error = _series_configuration(request, series.start_date)
        if error:
            return error
        for field, value in configuration.items():
            setattr(series, field, value)
        series.title = title
        series.details = details
        series.updated_by = request.user
        series.save()
        ScheduleCommentSeriesException.objects.filter(
            series=series,
            date=occurrence_date,
        ).delete()
        return Response(_schedule_comment_series_payload(series, occurrence_date))

    occurrence_index = _series_occurrence_index(series, occurrence_date)
    configuration = {
        'recurrence_type': series.recurrence_type,
        'interval': series.interval,
        'weekday': series.weekday,
        'monthly_ordinal': series.monthly_ordinal,
        'end_type': series.end_type,
        'end_date': series.end_date,
        'occurrence_count': series.occurrence_count,
    }
    if (
        configuration['end_type'] == ScheduleCommentSeries.EndType.AFTER_COUNT
        and configuration['occurrence_count'] is not None
    ):
        configuration['occurrence_count'] = max(
            1,
            configuration['occurrence_count'] - occurrence_index + 1,
        )
    with transaction.atomic():
        old_series_id = series.id
        replace_entire_series = occurrence_date == series.start_date
        if not replace_entire_series:
            series.end_type = ScheduleCommentSeries.EndType.ON_DATE
            series.end_date = occurrence_date - timedelta(days=1)
            series.occurrence_count = None
            series.updated_by = request.user
            series.save(update_fields=[
                'end_type', 'end_date', 'occurrence_count', 'updated_by', 'updated_at',
            ])
        new_series = ScheduleCommentSeries.objects.create(
            domain=series.domain,
            title=title,
            details=details,
            start_date=occurrence_date,
            created_by=request.user,
            updated_by=request.user,
            **configuration,
        )
        ScheduleCommentSeriesException.objects.filter(
            series_id=old_series_id,
            date__gte=occurrence_date,
        ).update(series=new_series)
        ScheduleCommentSeriesException.objects.filter(
            series=new_series,
            date=occurrence_date,
        ).delete()
        if replace_entire_series:
            ScheduleCommentSeries.objects.filter(id=old_series_id).delete()
    return Response(_schedule_comment_series_payload(new_series, occurrence_date))


@api_view(['DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def published_schedule_comment_detail(request, comment_date):
    parsed_date = _parse_comment_date(comment_date)
    domains, domain_error = _requested_published_schedule_domains(request)
    if domain_error:
        return domain_error
    domain_ids = list(domains.values_list('id', flat=True))
    _published_blocks, authoritative_block_by_date = _published_schedule_authority(domain_ids)
    if len(domain_ids) != 1:
        candidate_domain_ids = {
            domain_id
            for domain_id, candidate_date in authoritative_block_by_date
            if candidate_date == parsed_date
        }
        if len(candidate_domain_ids) == 1:
            domain_ids = list(candidate_domain_ids)
    if len(domain_ids) != 1:
        return Response(
            {'detail': 'Select one Domain before deleting a calendar comment.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    domain = get_object_or_404(Domain, id=domain_ids[0])
    if not has_permission(request.user, 'manage_date_comments', domain=domain):
        return Response(
            {'detail': 'Schedule comment management permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    block_id = authoritative_block_by_date.get((domain_ids[0], parsed_date))
    comment = get_object_or_404(
        ScheduleDateComment,
        schedule_block_id=block_id,
        date=parsed_date,
    )
    comment.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


def _published_run_for_version(version):
    """Return the one run represented by a published Schedule Version."""
    return version.published_optimizer_run or version.optimizer_runs.filter(
        status=OptimizerRun.Status.COMPLETED,
    ).order_by('-is_active', '-run_number').first()


def _is_authoritative_published_instance(instance):
    block = instance.schedule_block
    if block.published_at is None:
        return False
    authoritative_block_id = ScheduleBlock.objects.filter(
        domain_id=block.domain_id,
        published_at__isnull=False,
        start_date__lte=instance.date,
        end_date__gte=instance.date,
    ).order_by('-published_at', '-id').values_list('id', flat=True).first()
    return authoritative_block_id == block.id


def _published_assignment_or_404(assignment_id):
    assignment = get_object_or_404(
        ScheduleShiftAssignment.objects.select_related(
            'physician__user', 'shift_instance__facility', 'shift_instance__shift_template',
            'shift_instance__schedule_block', 'shift_instance__schedule_version__domain',
            'shift_instance__schedule_version__published_optimizer_run',
        ), id=assignment_id, shift_instance__schedule_block__published_at__isnull=False,
    )
    published_run = _published_run_for_version(assignment.shift_instance.schedule_version)
    if (
        published_run is None
        or assignment.optimizer_run_id != published_run.id
        or assignment.shift_instance_id in set(
            published_run.suppressed_shift_instance_ids or []
        )
        or not _is_authoritative_published_instance(assignment.shift_instance)
    ):
        raise Http404
    return assignment


def _published_instance_or_404(instance_id, **filters):
    instance = get_object_or_404(
        ScheduleShiftInstance.objects.select_related(
            'facility', 'schedule_block', 'schedule_version__domain',
            'schedule_version__published_optimizer_run',
        ),
        id=instance_id,
        schedule_block__published_at__isnull=False,
        **filters,
    )
    published_run = _published_run_for_version(instance.schedule_version)
    if (
        published_run is None
        or instance.id in set(published_run.suppressed_shift_instance_ids or [])
        or not _is_authoritative_published_instance(instance)
    ):
        raise Http404
    return instance


@api_view(['DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def published_shift_instance_delete(request, instance_id):
    """Remove one dated occurrence from the live schedule, never its template."""
    instance = _published_instance_or_404(instance_id)
    domain = instance.schedule_version.domain
    if not has_permission(
        request.user, 'manage_published_assignments', domain=domain,
    ):
        return Response(
            {'detail': 'Published schedule assignment permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    root_id = instance.split_parent_id or instance.id
    with transaction.atomic():
        root = ScheduleShiftInstance.objects.select_for_update().select_related(
            'schedule_version__domain__region__organization',
            'schedule_block', 'shift_template',
        ).get(id=root_id)
        published_run = OptimizerRun.objects.select_for_update().get(
            id=_published_run_for_version(root.schedule_version).id,
        )
        occurrence_ids = list(
            ScheduleShiftInstance.objects.filter(
                Q(id=root.id) | Q(split_parent_id=root.id),
            ).values_list('id', flat=True)
        )
        assignment_ids = list(
            assignments_for_viewed_run(root.schedule_version, published_run)
            .filter(shift_instance_id__in=occurrence_ids)
            .values_list('id', flat=True)
        )
        trades = list(
            ShiftTrade.objects.filter(
                Q(offered_assignment_id__in=assignment_ids)
                | Q(requested_assignment_id__in=assignment_ids)
                | Q(open_shift_instance_id__in=occurrence_ids),
                status__in=[
                    ShiftTrade.Status.PENDING_RECIPIENT,
                    ShiftTrade.Status.PENDING_SCHEDULER,
                ],
            ).select_related('requester__user')
        )
        trade_ids = [trade.id for trade in trades]
        if trade_ids:
            ShiftTrade.objects.filter(id__in=trade_ids).update(
                status=ShiftTrade.Status.CANCELLED,
                note=PUBLISHED_SHIFT_DELETE_TRADE_CANCEL_NOTE,
                updated_at=timezone.now(),
            )
            for trade in trades:
                ShiftTradeView.objects.filter(
                    trade_id=trade.id,
                    user_id=trade.requester.user_id,
                ).delete()
        ShiftPosting.objects.filter(assignment_id__in=assignment_ids).delete()

        suppressed_ids = set(published_run.suppressed_shift_instance_ids or [])
        suppressed_ids.update(occurrence_ids)
        locked_ids = set(published_run.locked_open_shift_instance_ids or [])
        locked_ids.difference_update(occurrence_ids)
        published_run.suppressed_shift_instance_ids = sorted(suppressed_ids)
        published_run.locked_open_shift_instance_ids = sorted(locked_ids)
        published_run.save(update_fields=[
            'suppressed_shift_instance_ids', 'locked_open_shift_instance_ids',
        ])
        AuditEvent.objects.create(
            organization=domain.region.organization,
            domain=domain,
            actor=request.user,
            action='published_shift_instance_deleted',
            details={
                'schedule_block_id': root.schedule_block_id,
                'schedule_version_id': root.schedule_version_id,
                'optimizer_run_id': published_run.id,
                'shift_instance_id': root.id,
                'suppressed_shift_instance_ids': sorted(occurrence_ids),
                'shift_template_id': root.shift_template_id,
                'shift_template_changed': False,
                'date': root.date.isoformat(),
                'cancelled_trade_ids': trade_ids,
                'virgin_schedule_changed': False,
            },
        )

    return Response({
        'detail': 'The dated shift was removed from the live schedule.',
        'shift_instance_id': root.id,
        'cancelled_trade_ids': trade_ids,
    })


def _physician_is_active_in_domain(physician, domain):
    return bool(
        physician.active
        and is_clinically_active(physician.user, domain)
    )


def _schedule_conflict_warning(detail, **extra):
    return Response(
        {
            'detail': detail,
            'requires_confirmation': True,
            **extra,
        },
        status=status.HTTP_409_CONFLICT,
    )


def _force_requested(request):
    return request.data.get('force') is True


@api_view(['GET', 'PATCH'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shift_trade_policy(request):
    policy = ShiftTradePolicy.load()
    # This remains one application-wide policy. A Domain-scoped approval role
    # must not be able to change behavior in every other Region and Domain.
    active_organization_count = Organization.objects.filter(active=True).count()
    can_manage_policy = bool(
        request.user.is_superuser
        or (
            active_organization_count == 1
            and is_org_admin(request.user)
        )
    )
    if request.method == 'PATCH':
        if not can_manage_policy:
            return Response(
                {
                    'detail': (
                        'This application-wide policy requires a system administrator '
                        'when more than one Organization exists.'
                    ),
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        value = request.data.get('require_scheduler_approval')
        if type(value) is not bool:
            return Response({'detail': 'Provide require_scheduler_approval as true or false.'}, status=status.HTTP_400_BAD_REQUEST)
        policy.require_scheduler_approval = value
        policy.updated_by = request.user
        policy.save()
    return Response({'require_scheduler_approval': policy.require_scheduler_approval, 'can_manage': can_manage_policy})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_assignment_posting(request, assignment_id):
    assignment = _published_assignment_or_404(assignment_id)
    expire_started_trade_activity()
    domain = assignment.shift_instance.schedule_version.domain
    owns_shift = assignment.physician.user_id == request.user.id
    can_post = (
        owns_shift
        and has_permission(request.user, 'post_own_shifts', domain=domain)
    ) or has_permission(request.user, 'manage_any_shift_posting', domain=domain)
    if not can_post:
        return Response({'detail': 'You do not have permission to manage this shift posting.'}, status=status.HTTP_403_FORBIDDEN)
    mode = request.data.get('mode')
    comment = str(request.data.get('comment', '')).strip()
    if len(comment) > 1000:
        return Response(
            {'detail': 'Posting comments cannot exceed 1000 characters.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if mode == 'CLOSE':
        ShiftPosting.objects.filter(assignment=assignment).update(active=False)
    elif mode in (ShiftPosting.Mode.PICKUP, ShiftPosting.Mode.TRADE_ONLY):
        if shift_has_started(assignment):
            return Response(
                {'detail': 'A shift cannot be posted after its start time.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        ShiftPosting.objects.update_or_create(
            assignment=assignment,
            defaults={
                'mode': mode,
                'comment': comment,
                'active': True,
                'posted_by': request.user,
            },
        )
    else:
        return Response({'detail': 'Choose pickup, trade only, or close.'}, status=status.HTTP_400_BAD_REQUEST)
    posting = ShiftPosting.objects.filter(assignment=assignment, active=True).first()
    return Response({
        'assignment_id': assignment.id,
        'posting_mode': posting.mode if posting else None,
        'posting_comment': posting.comment if posting else '',
    })


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def schedule_assignment_split(request, assignment_id):
    assignment = _published_assignment_or_404(assignment_id)
    domain = assignment.shift_instance.schedule_version.domain
    owns_shift = assignment.physician.user_id == request.user.id
    can_split = (
        owns_shift
        and has_permission(request.user, 'split_own_shift', domain=domain)
    ) or has_permission(request.user, 'split_any_published_shift', domain=domain)
    if not can_split:
        return Response({'detail': 'You do not have permission to split this shift.'}, status=status.HTTP_403_FORBIDDEN)
    try:
        split_clock = datetime.strptime(str(request.data.get('split_time', '')), '%H:%M').time()
    except ValueError:
        return Response({'detail': 'Enter a valid split time.'}, status=status.HTTP_400_BAD_REQUEST)
    instance = assignment.shift_instance
    facility_zone = _timezone_from_name(instance.facility.timezone)
    start_clock = instance.segment_start_time or instance.shift_template.start_time
    end_clock = instance.segment_end_time or instance.shift_template.end_time
    start_at = datetime.combine(instance.date, start_clock, tzinfo=facility_zone)
    end_date = instance.date + timedelta(days=1) if end_clock <= start_clock else instance.date
    end_at = datetime.combine(end_date, end_clock, tzinfo=facility_zone)
    split_date = instance.date + timedelta(days=1) if split_clock <= start_clock and end_date != instance.date else instance.date
    split_at = datetime.combine(split_date, split_clock, tzinfo=facility_zone)
    if not start_at < split_at < end_at:
        return Response({'detail': 'Split time must fall inside the shift.'}, status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        locked = ScheduleShiftAssignment.objects.select_for_update().select_related('shift_instance').get(id=assignment.id)
        original = locked.shift_instance
        prior_end = end_at
        original.end_datetime = split_at
        original.start_datetime = start_at
        original.segment_start_time = start_clock
        original.segment_end_time = split_clock
        original.save(update_fields=['start_datetime', 'end_datetime', 'segment_start_time', 'segment_end_time', 'updated_at'])
        second = ScheduleShiftInstance.objects.create(
            schedule_version=original.schedule_version, schedule_block=original.schedule_block,
            date=original.date, shift_template=original.shift_template, facility=original.facility,
            start_datetime=split_at, end_datetime=prior_end, required_staffing=original.required_staffing,
            status=original.status, is_locked_open=original.is_locked_open,
            split_parent=original.split_parent or original,
            segment_start_time=split_clock, segment_end_time=end_clock,
        )
        cohort = ScheduleShiftAssignment.objects.filter(
            shift_instance=original,
            optimizer_run=locked.optimizer_run,
        ).select_related('physician')
        ScheduleShiftAssignment.objects.bulk_create([
            ScheduleShiftAssignment(
                shift_instance=second, physician=row.physician, created_by=request.user,
                assignment_source=row.assignment_source, optimizer_run=row.optimizer_run,
                is_locked=row.is_locked,
            )
            for row in cohort
        ])
        ShiftPosting.objects.filter(assignment__shift_instance=original).update(active=False)
    return Response({'detail': 'Shift split successfully.'})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def schedule_assignment_unsplit(request, assignment_id):
    assignment = _published_assignment_or_404(assignment_id)
    domain = assignment.shift_instance.schedule_version.domain
    can_manage = has_permission(request.user, 'split_any_published_shift', domain=domain)
    owns_shift = assignment.physician.user_id == request.user.id
    if not can_manage and not (
        owns_shift and has_permission(request.user, 'split_own_shift', domain=domain)
    ):
        return Response({'detail': 'You may only unsplit your own shift.'}, status=status.HTTP_403_FORBIDDEN)
    instance = assignment.shift_instance
    root = instance.split_parent or instance
    segments = list(
        ScheduleShiftInstance.objects.filter(Q(id=root.id) | Q(split_parent=root))
        .select_related('shift_template', 'facility')
        .order_by('start_datetime', 'id')
    )
    if len(segments) < 2:
        return Response({'detail': 'This shift is not split.'}, status=status.HTTP_400_BAD_REQUEST)
    segment_ids = [segment.id for segment in segments]
    cohort_filter = {'optimizer_run': assignment.optimizer_run}
    group_assignments = list(
        ScheduleShiftAssignment.objects.filter(
            shift_instance_id__in=segment_ids,
            **cohort_filter,
        ).select_related('physician__user', 'shift_instance')
    )
    physician_sets = [
        {
            row.physician_id
            for row in group_assignments
            if row.shift_instance_id == segment.id
        }
        for segment in segments
    ]
    same_current_owners = bool(physician_sets[0]) and all(
        physicians == physician_sets[0]
        for physicians in physician_sets[1:]
    )
    if not same_current_owners and not can_manage:
        return Response(
            {
                'detail': (
                    'The split portions currently have different scheduled users. '
                    'Contact an administrator or scheduler to recombine this shift.'
                ),
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    selected_physician = None
    if not same_current_owners:
        selected_physician_id = request.data.get('physician_id')
        if selected_physician_id in (None, ''):
            return _schedule_conflict_warning(
                'The split portions have different scheduled users. Choose the user who should receive the recombined shift.',
                requires_physician_selection=True,
            )
        selected_physician = get_object_or_404(
            Physician.objects.select_related('user'),
            id=selected_physician_id,
            active=True,
        )
        if not _physician_is_active_in_domain(selected_physician, domain):
            return Response(
                {'detail': 'The selected user is not clinically active in this Domain.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not _force_requested(request):
            return _schedule_conflict_warning(
                f'The split portions have different scheduled users. Recombine them and assign the full shift to {selected_physician}?',
            )
    template = root.shift_template
    facility_zone = _timezone_from_name(root.facility.timezone)
    start_at = datetime.combine(root.date, template.start_time, tzinfo=facility_zone)
    end_date = root.date + timedelta(days=1) if template.end_time <= template.start_time else root.date
    end_at = datetime.combine(end_date, template.end_time, tzinfo=facility_zone)
    resulting_physician_ids = (
        {selected_physician.id}
        if selected_physician is not None
        else physician_sets[0]
    )
    group_assignment_ids = [row.id for row in group_assignments]
    overlap_names = []
    for physician_id in resulting_physician_ids:
        physician = next(
            (
                row.physician
                for row in group_assignments
                if row.physician_id == physician_id
            ),
            selected_physician,
        )
        overlap = ScheduleShiftAssignment.objects.filter(
            physician_id=physician_id,
            optimizer_run=assignment.optimizer_run,
            shift_instance__schedule_block=instance.schedule_block,
            shift_instance__start_datetime__lt=end_at,
            shift_instance__end_datetime__gt=start_at,
        ).exclude(id__in=group_assignment_ids).exists()
        if overlap:
            overlap_names.append(str(physician))
    if overlap_names:
        warning = (
            'Recombining this shift creates an overlapping assignment for '
            f'{", ".join(overlap_names)}.'
        )
        if not can_manage:
            return Response(
                {'detail': f'{warning} Contact an administrator or scheduler.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not _force_requested(request):
            return _schedule_conflict_warning(f'{warning} Proceed anyway?')

    with transaction.atomic():
        locked_root = ScheduleShiftInstance.objects.select_for_update().get(id=root.id)
        derived_ids = [segment.id for segment in segments if segment.id != root.id]
        root_assignments = list(
            ScheduleShiftAssignment.objects.select_for_update().filter(
                shift_instance=locked_root,
                **cohort_filter,
            )
        )
        root_by_physician = {
            row.physician_id: row
            for row in root_assignments
        }
        if selected_physician is not None:
            surviving_assignment = (
                root_by_physician.get(selected_physician.id)
                or root_assignments[0]
            )
            surviving_assignment.physician = selected_physician
            surviving_assignment.assignment_source = (
                ScheduleShiftAssignment.AssignmentSource.MANUAL
            )
            surviving_assignment.created_by = request.user
            surviving_assignment.is_locked = True
            surviving_assignment.save(update_fields=[
                'physician', 'assignment_source', 'created_by', 'is_locked',
            ])
            replacement_by_physician = {
                row.physician_id: surviving_assignment
                for row in group_assignments
            }
            extra_root_ids = [
                row.id for row in root_assignments
                if row.id != surviving_assignment.id
            ]
        else:
            replacement_by_physician = root_by_physician
            extra_root_ids = []

        now = timezone.now()
        ShiftTrade.objects.filter(
            Q(offered_assignment_id__in=group_assignment_ids)
            | Q(requested_assignment_id__in=group_assignment_ids),
            status__in=[
                ShiftTrade.Status.PENDING_RECIPIENT,
                ShiftTrade.Status.PENDING_SCHEDULER,
            ],
        ).update(status=ShiftTrade.Status.CANCELLED, updated_at=now)
        for row in group_assignments:
            if row.shift_instance_id == locked_root.id and row.id not in extra_root_ids:
                continue
            replacement = replacement_by_physician.get(row.physician_id)
            if replacement is None and selected_physician is not None:
                replacement = surviving_assignment
            if replacement is None:
                continue
            ShiftTrade.objects.filter(offered_assignment=row).update(
                offered_assignment=replacement,
                updated_at=now,
            )
            ShiftTrade.objects.filter(requested_assignment=row).update(
                requested_assignment=replacement,
                updated_at=now,
            )
        ShiftPosting.objects.filter(assignment__shift_instance_id__in=segment_ids).delete()
        if extra_root_ids:
            ScheduleShiftAssignment.objects.filter(id__in=extra_root_ids).delete()
        ScheduleShiftInstance.objects.filter(id__in=derived_ids).delete()
        locked_root.start_datetime = start_at
        locked_root.end_datetime = end_at
        locked_root.segment_start_time = None
        locked_root.segment_end_time = None
        locked_root.save(update_fields=['start_datetime', 'end_datetime', 'segment_start_time', 'segment_end_time', 'updated_at'])
    return Response({
        'detail': 'Shift recombined successfully.',
        'cancelled_active_trades': True,
    })


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def schedule_assignment_reassign(request, assignment_id):
    assignment = _published_assignment_or_404(assignment_id)
    domain = assignment.shift_instance.schedule_version.domain
    if not has_permission(request.user, 'manage_published_assignments', domain=domain):
        return Response({'detail': 'Only a scheduler or administrator can change the scheduled user.'}, status=status.HTTP_403_FORBIDDEN)
    physician = get_object_or_404(
        Physician.objects.select_related('user'),
        id=request.data.get('physician_id'),
        active=True,
    )
    if not _physician_is_active_in_domain(physician, domain):
        return Response(
            {'detail': 'The selected user is not clinically active in this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    valid, reason = _trade_assignment_is_valid(physician, assignment, [assignment.id])
    if not valid and not _force_requested(request):
        return _schedule_conflict_warning(f'{reason} Proceed anyway?')
    assignment.physician = physician
    assignment.assignment_source = ScheduleShiftAssignment.AssignmentSource.MANUAL
    assignment.created_by = request.user
    assignment.is_locked = True
    assignment.save()
    ShiftPosting.objects.filter(assignment=assignment).update(active=False)
    ShiftTrade.objects.filter(Q(offered_assignment=assignment) | Q(requested_assignment=assignment),
        status__in=['PENDING_RECIPIENT', 'PENDING_SCHEDULER']).update(status='CANCELLED', updated_at=timezone.now())
    return Response({'detail': 'Scheduled user changed.'})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def schedule_assignment_open(request, assignment_id):
    """Remove one published assignment while retaining its trade audit history."""
    assignment = _published_assignment_or_404(assignment_id)
    domain = assignment.shift_instance.schedule_version.domain
    if not has_permission(request.user, 'manage_published_assignments', domain=domain):
        return Response(
            {'detail': 'Only a scheduler or administrator can open a scheduled shift.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    instance = assignment.shift_instance
    now = timezone.now()
    with transaction.atomic():
        locked_assignment = (
            ScheduleShiftAssignment.objects.select_for_update()
            .select_related(
                'physician__user', 'shift_instance__facility',
                'shift_instance__shift_template',
            )
            .get(id=assignment.id)
        )
        snapshot = _trade_assignment_payload(locked_assignment)
        offered_trades = ShiftTrade.objects.filter(
            offered_assignment=locked_assignment,
        )
        requested_trades = ShiftTrade.objects.filter(
            requested_assignment=locked_assignment,
        )
        offered_trades.filter(offered_assignment_snapshot={}).update(
            offered_assignment_snapshot=snapshot,
        )
        requested_trades.filter(requested_assignment_snapshot={}).update(
            requested_assignment_snapshot=snapshot,
        )
        ShiftTrade.objects.filter(
            Q(offered_assignment=locked_assignment)
            | Q(requested_assignment=locked_assignment),
            status__in=[
                ShiftTrade.Status.PENDING_RECIPIENT,
                ShiftTrade.Status.PENDING_SCHEDULER,
            ],
        ).update(status=ShiftTrade.Status.CANCELLED, updated_at=now)
        ShiftPosting.objects.filter(assignment=locked_assignment).delete()
        locked_assignment.delete()
        locked_instance = ScheduleShiftInstance.objects.select_for_update().get(
            id=instance.id,
        )
        locked_instance.is_locked_open = True
        locked_instance.status = ScheduleShiftInstance.Status.OPEN
        locked_instance.save(update_fields=['is_locked_open', 'status', 'updated_at'])
        _set_active_run_locked_open(locked_instance, True)
    return Response({'detail': 'Shift opened.'})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def shift_instance_assign(request, instance_id):
    """Assign an explicitly open published shift to a selected user."""
    instance = _published_instance_or_404(instance_id, is_locked_open=True)
    if not has_permission(
        request.user, 'manage_published_assignments', domain=instance.schedule_version.domain,
    ):
        return Response(
            {'detail': 'Only a scheduler or administrator can fill an open shift.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    physician = get_object_or_404(
        Physician.objects.select_related('user'),
        id=request.data.get('physician_id'),
        active=True,
    )
    if not _physician_is_active_in_domain(
        physician, instance.schedule_version.domain,
    ):
        return Response(
            {'detail': 'The selected user is not clinically active in this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    active_run = _published_run_for_version(instance.schedule_version)
    if active_run is None:
        return Response(
            {'detail': 'This published schedule does not have an active run.'},
            status=status.HTTP_409_CONFLICT,
        )
    if ScheduleShiftAssignment.objects.filter(
        shift_instance=instance,
        optimizer_run=active_run,
        physician=physician,
    ).exists():
        return Response(
            {'detail': 'That user is already assigned to this shift.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    overlap = ScheduleShiftAssignment.objects.filter(
        physician=physician,
        optimizer_run=active_run,
        shift_instance__schedule_block=instance.schedule_block,
        shift_instance__start_datetime__lt=instance.end_datetime,
        shift_instance__end_datetime__gt=instance.start_datetime,
    ).exclude(shift_instance=instance).exists()
    if overlap and not _force_requested(request):
        return _schedule_conflict_warning(
            f'{physician} has an overlapping assignment. Proceed anyway?'
        )
    with transaction.atomic():
        locked_instance = ScheduleShiftInstance.objects.select_for_update().get(
            id=instance.id,
        )
        assigned_count = ScheduleShiftAssignment.objects.filter(
            shift_instance=locked_instance,
            optimizer_run=active_run,
        ).count()
        if assigned_count >= locked_instance.required_staffing:
            return Response(
                {'detail': 'This shift no longer has an open position.'},
                status=status.HTTP_409_CONFLICT,
            )
        ScheduleShiftAssignment.objects.create(
            shift_instance=locked_instance,
            physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=active_run,
            created_by=request.user,
            is_locked=True,
        )
        remains_open = assigned_count + 1 < locked_instance.required_staffing
        locked_instance.is_locked_open = remains_open
        locked_instance.status = (
            ScheduleShiftInstance.Status.OPEN
            if remains_open
            else ScheduleShiftInstance.Status.ASSIGNED
        )
        locked_instance.save(update_fields=['is_locked_open', 'status', 'updated_at'])
        _set_active_run_locked_open(locked_instance, remains_open)
    return Response({'detail': 'Open shift assigned.'})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shift_instance_pickup(request, instance_id):
    return _perform_open_shift_pickup(request, instance_id)


@transaction.atomic
def _perform_open_shift_pickup(request, instance_id):
    """Allow an eligible clinician to accept an open published shift."""
    instance = _published_instance_or_404(instance_id, is_locked_open=True)
    domain = instance.schedule_version.domain
    physician = getattr(request.user, 'physician', None)
    if physician is None:
        return Response(
            {'detail': 'Your user account is not linked to a physician.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not has_permission(request.user, 'pick_up_shifts', domain=domain):
        return Response(
            {'detail': 'You do not have permission to pick up shifts in this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not _physician_is_active_in_domain(physician, domain):
        return Response(
            {'detail': 'You are not clinically active in this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if instance.start_datetime <= timezone.now():
        return Response(
            {'detail': 'This shift is no longer eligible because its start time has passed.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    eligibility = _physician_assignment_eligibility(physician, instance)
    if not eligibility['can_assign']:
        return Response(
            {'detail': eligibility['ineligibility_reason'] or 'You are not eligible for this shift.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if ShiftTradePolicy.load().require_scheduler_approval and not getattr(request, '_approved_open_pickup', False):
        snapshot = {'id': None, 'date': instance.date.isoformat(), 'facility': instance.facility.name,
            'physician_name': 'Open shift', 'start_time': instance.start_datetime.isoformat(),
            'end_time': instance.end_datetime.isoformat()}
        trade, _ = ShiftTrade.objects.get_or_create(
            open_shift_instance=instance, requester=physician, status=ShiftTrade.Status.PENDING_SCHEDULER,
            defaults={'domain': domain, 'trade_type': ShiftTrade.TradeType.PICKUP,
                'offered_assignment_snapshot': snapshot})
        return Response(_trade_payload(trade, request.user), status=status.HTTP_202_ACCEPTED)

    with transaction.atomic():
        locked_instance = (
            ScheduleShiftInstance.objects.select_for_update()
            .select_related('schedule_version__domain', 'schedule_block')
            .get(id=instance.id)
        )
        published_run = _published_run_for_version(locked_instance.schedule_version)
        if (
            published_run is None
            or not locked_instance.is_locked_open
            or locked_instance.id in set(published_run.suppressed_shift_instance_ids or [])
            or not _is_authoritative_published_instance(locked_instance)
        ):
            return Response(
                {'detail': 'This shift is no longer available for pickup.'},
                status=status.HTTP_409_CONFLICT,
            )
        if locked_instance.start_datetime <= timezone.now():
            return Response(
                {'detail': 'This shift is no longer eligible because its start time has passed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        locked_domain = locked_instance.schedule_version.domain
        if not has_permission(request.user, 'pick_up_shifts', domain=locked_domain):
            return Response(
                {'detail': 'You do not have permission to pick up shifts in this Domain.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not _physician_is_active_in_domain(physician, locked_domain):
            return Response(
                {'detail': 'You are not clinically active in this Domain.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        locked_eligibility = _physician_assignment_eligibility(
            physician, locked_instance,
        )
        if not locked_eligibility['can_assign']:
            return Response(
                {
                    'detail': locked_eligibility['ineligibility_reason']
                    or 'You are not eligible for this shift.'
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        assigned_count = ScheduleShiftAssignment.objects.filter(
            shift_instance=locked_instance,
            optimizer_run=published_run,
        ).count()
        if assigned_count >= locked_instance.required_staffing:
            return Response(
                {'detail': 'This shift no longer has an open position.'},
                status=status.HTTP_409_CONFLICT,
            )
        if ScheduleShiftAssignment.objects.filter(
            shift_instance=locked_instance,
            optimizer_run=published_run,
            physician=physician,
        ).exists():
            return Response(
                {'detail': 'You are already assigned to this shift.'},
                status=status.HTTP_409_CONFLICT,
            )
        overlap = ScheduleShiftAssignment.objects.filter(
            physician=physician,
            optimizer_run=published_run,
            shift_instance__schedule_block=locked_instance.schedule_block,
            shift_instance__start_datetime__lt=locked_instance.end_datetime,
            shift_instance__end_datetime__gt=locked_instance.start_datetime,
        ).exclude(shift_instance=locked_instance).exists()
        if overlap:
            return Response(
                {'detail': f'{physician} has an overlapping assignment.'},
                status=status.HTTP_409_CONFLICT,
            )
        created_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=locked_instance,
            physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=published_run,
            created_by=request.user,
            is_locked=True,
        )
        remains_open = assigned_count + 1 < locked_instance.required_staffing
        locked_instance.is_locked_open = remains_open
        locked_instance.status = (
            ScheduleShiftInstance.Status.OPEN
            if remains_open
            else ScheduleShiftInstance.Status.ASSIGNED
        )
        locked_instance.save(update_fields=['is_locked_open', 'status', 'updated_at'])
        _set_active_run_locked_open(locked_instance, remains_open)
    if not getattr(request, '_approved_open_pickup', False):
        ShiftTrade.objects.create(domain=domain, open_shift_instance=instance,
            offered_assignment=created_assignment, offered_assignment_snapshot=_trade_assignment_payload(created_assignment),
            requester=physician, trade_type=ShiftTrade.TradeType.PICKUP, status=ShiftTrade.Status.APPROVED,
            reviewed_at=timezone.now(), reviewed_by=request.user)
    return Response({'detail': 'Open shift picked up.'})


@api_view(['PATCH'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def shift_instance_times(request, instance_id):
    """Change one published shift instance without altering its recurring template."""
    instance = _published_instance_or_404(instance_id)
    domain = instance.schedule_version.domain
    owns_shift = ScheduleShiftAssignment.objects.filter(
        shift_instance=instance,
        optimizer_run=_published_run_for_version(instance.schedule_version),
        physician__user=request.user,
    ).exists()
    if not (
        has_permission(request.user, 'modify_any_published_shift_times', domain=domain)
        or (
            owns_shift
            and has_permission(request.user, 'modify_own_shift_times', domain=domain)
        )
    ):
        return Response(
            {'detail': 'You do not have permission to change this shift’s actual times.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    try:
        start_clock = datetime.strptime(str(request.data.get('start_time', '')), '%H:%M').time()
        end_clock = datetime.strptime(str(request.data.get('end_time', '')), '%H:%M').time()
    except ValueError:
        return Response({'detail': 'Enter valid start and end times.'}, status=status.HTTP_400_BAD_REQUEST)
    if start_clock == end_clock:
        return Response({'detail': 'Start and end times must be different.'}, status=status.HTTP_400_BAD_REQUEST)

    facility_zone = _timezone_from_name(instance.facility.timezone)
    start_at = datetime.combine(instance.date, start_clock, tzinfo=facility_zone)
    end_date = instance.date + timedelta(days=1) if end_clock <= start_clock else instance.date
    end_at = datetime.combine(end_date, end_clock, tzinfo=facility_zone)
    active_run = _published_run_for_version(instance.schedule_version)
    instance_assignments = list(
        ScheduleShiftAssignment.objects.filter(
            shift_instance=instance,
            optimizer_run=active_run,
        ).select_related('physician')
    )
    overlap_names = []
    for row in instance_assignments:
        overlap = ScheduleShiftAssignment.objects.filter(
            physician=row.physician,
            optimizer_run=active_run,
            shift_instance__schedule_block=instance.schedule_block,
            shift_instance__start_datetime__lt=end_at,
            shift_instance__end_datetime__gt=start_at,
        ).exclude(shift_instance=instance).exists()
        if overlap:
            overlap_names.append(str(row.physician))
    if overlap_names and not _force_requested(request):
        return _schedule_conflict_warning(
            'These times create an overlapping assignment for '
            f'{", ".join(sorted(set(overlap_names)))}. Proceed anyway?'
        )
    instance.start_datetime = start_at
    instance.end_datetime = end_at
    instance.segment_start_time = start_clock
    instance.segment_end_time = end_clock
    try:
        instance.save(update_fields=[
            'start_datetime', 'end_datetime', 'segment_start_time', 'segment_end_time', 'updated_at',
        ])
    except IntegrityError:
        return Response(
            {'detail': 'Another instance of this shift already starts at that time.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Response({
        'detail': 'Actual shift times updated.', 'shift_instance_id': instance.id,
        'start_time': start_clock.isoformat(), 'end_time': end_clock.isoformat(),
    })


def _trade_assignment_payload(assignment, snapshot=None):
    if assignment is None:
        return snapshot or None
    instance = assignment.shift_instance
    physician = assignment.physician
    return {
        'id': assignment.id,
        'physician_id': physician.id,
        'physician_name': physician.display_name or physician.user.get_full_name() or physician.user.username,
        'date': instance.date.isoformat(),
        'facility': instance.facility.short_name,
        'shift': instance.shift_template.name,
        'start_time': instance.start_datetime.isoformat(),
        'end_time': instance.end_datetime.isoformat(),
    }


def _trade_schedule_block_id(trade):
    if trade.open_shift_instance_id:
        return trade.open_shift_instance.schedule_block_id
    assignment = trade.offered_assignment or trade.requested_assignment
    return assignment.shift_instance.schedule_block_id if assignment is not None else None


def _trade_open_shift_payload(trade):
    if not trade.open_shift_instance_id:
        return None
    instance = trade.open_shift_instance
    return {
        'id': instance.id,
        'date': instance.date.isoformat(),
        'facility': instance.facility.short_name,
        'shift': instance.shift_template.name,
        'start_time': instance.start_datetime.isoformat(),
        'end_time': instance.end_datetime.isoformat(),
    }


def _trade_payload(trade, user, viewed_trade_ids=None):
    domain_assignment = trade.offered_assignment or trade.requested_assignment
    trade_domain = trade.domain or (
        domain_assignment.shift_instance.schedule_version.domain
        if domain_assignment is not None else None
    )
    can_accept = (
        trade.status == ShiftTrade.Status.PENDING_RECIPIENT
        and trade.recipient
        and trade.recipient.user_id == user.id
    )
    can_review = (
        trade.status == ShiftTrade.Status.PENDING_SCHEDULER
        and trade_domain is not None
        and has_permission(user, 'approve_pickups_trades', domain=trade_domain)
    )
    is_backdate_cancellation_for_sender = (
        trade.status == ShiftTrade.Status.CANCELLED
        and trade.note == BACKDATE_TRADE_CANCEL_NOTE
        and trade.requester.user_id == user.id
    )
    is_incoming = can_accept or can_review or is_backdate_cancellation_for_sender
    if viewed_trade_ids is None:
        has_been_viewed = is_incoming and ShiftTradeView.objects.filter(
            trade=trade,
            user=user,
        ).exists()
    else:
        has_been_viewed = trade.id in viewed_trade_ids
    return {
        'id': trade.id,
        'status': trade.status,
        'status_display': trade.get_status_display(),
        'note': trade.note,
        'trade_type': trade.trade_type,
        'requester_id': trade.requester_id,
        'requester_name': trade.requester.display_name or trade.requester.user.get_full_name() or trade.requester.user.username,
        'recipient_id': trade.recipient_id,
        'recipient_name': (
            trade.recipient.display_name or trade.recipient.user.get_full_name() or trade.recipient.user.username
            if trade.recipient is not None else None
        ),
        'schedule_block_id': _trade_schedule_block_id(trade),
        'open_shift': _trade_open_shift_payload(trade),
        'offered_assignment': _trade_assignment_payload(
            trade.offered_assignment,
            trade.offered_assignment_snapshot,
        ),
        'requested_assignment': _trade_assignment_payload(
            trade.requested_assignment,
            trade.requested_assignment_snapshot,
        ),
        'created_at': trade.created_at.isoformat(),
        'can_accept': can_accept,
        'can_cancel': trade.status in (ShiftTrade.Status.PENDING_RECIPIENT, ShiftTrade.Status.PENDING_SCHEDULER) and trade.requester.user_id == user.id,
        'can_review': can_review,
        'is_unseen': is_incoming and not has_been_viewed,
    }


def _trade_queryset():
    return ShiftTrade.objects.select_related(
        'domain',
        'requester__user', 'recipient__user',
        'offered_assignment__physician__user',
        'offered_assignment__shift_instance__facility',
        'offered_assignment__shift_instance__shift_template',
        'offered_assignment__shift_instance__schedule_block',
        'offered_assignment__shift_instance__schedule_version__domain',
        'requested_assignment__physician__user',
        'requested_assignment__shift_instance__facility',
        'requested_assignment__shift_instance__shift_template',
        'requested_assignment__shift_instance__schedule_block',
        'requested_assignment__shift_instance__schedule_version__domain',
        'open_shift_instance__facility',
        'open_shift_instance__shift_template',
        'open_shift_instance__schedule_block',
    )


def _trade_schedule_block_filter(block):
    return (
        Q(open_shift_instance__schedule_block=block)
        | Q(offered_assignment__shift_instance__schedule_block=block)
        | Q(requested_assignment__shift_instance__schedule_block=block)
    )


def _pending_schedule_block_approvals(user, block):
    if not has_permission(user, 'approve_pickups_trades', domain=block.domain):
        return ShiftTrade.objects.none()
    return _trade_queryset().filter(
        _trade_schedule_block_filter(block),
        domain=block.domain,
        status=ShiftTrade.Status.PENDING_SCHEDULER,
    ).distinct()


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@transaction.atomic
def shift_trades(request):
    expire_started_trade_activity()
    physician = getattr(request.user, 'physician', None)
    if request.method == 'GET':
        access_filter = (
            Q(domain_id__in=permitted_domain_ids(request.user, 'manage_user_offers_trades'))
            & ~Q(status=ShiftTrade.Status.PENDING_SCHEDULER)
        )
        if physician is not None:
            access_filter |= Q(requester=physician) | Q(recipient=physician)
        trade_id = request.query_params.get('trade_id')
        trades_query = _trade_queryset().filter(access_filter)
        if trade_id:
            if not trade_id.isdecimal():
                return Response({'detail': 'Invalid trade request.'}, status=400)
            trades_query = trades_query.filter(pk=trade_id)
        trades = list(trades_query.distinct()[:200])
        viewed_trade_ids = set(ShiftTradeView.objects.filter(
            user=request.user,
            trade_id__in=[trade.id for trade in trades],
        ).values_list('trade_id', flat=True))
        return Response([
            _trade_payload(trade, request.user, viewed_trade_ids)
            for trade in trades
        ])

    if physician is None:
        return Response({'detail': 'Your user account is not linked to a physician.'}, status=status.HTTP_403_FORBIDDEN)
    target = _published_assignment_or_404(request.data.get('target_assignment_id'))
    ScheduleShiftAssignment.objects.select_for_update().get(pk=target.pk)
    target.refresh_from_db()
    if shift_has_started(target):
        return Response(
            {'detail': 'This shift is no longer eligible because its start time has passed.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    domain = target.shift_instance.schedule_version.domain
    posting = ShiftPosting.objects.filter(assignment=target, active=True).first()
    offered_id = request.data.get('offered_assignment_id')
    if target.physician_id == physician.id:
        return Response({'detail': 'This shift is not available to you.'}, status=status.HTTP_400_BAD_REQUEST)
    offered = None
    trade_type = ShiftTrade.TradeType.PICKUP
    if offered_id:
        if not has_permission(request.user, 'propose_trade', domain=domain):
            return Response({'detail': 'You do not have permission to propose a trade in this Domain.'}, status=status.HTTP_403_FORBIDDEN)
        offered = _published_assignment_or_404(offered_id)
        if shift_has_started(offered):
            return Response(
                {'detail': 'Your offered shift is no longer eligible because its start time has passed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        trade_type = ShiftTrade.TradeType.TRADE
        if offered.physician_id != physician.id:
            return Response({'detail': 'You may only offer one of your own shifts.'}, status=status.HTTP_403_FORBIDDEN)
        if offered.shift_instance.schedule_block_id != target.shift_instance.schedule_block_id:
            return Response({'detail': 'Both shifts must belong to the same schedule block.'}, status=status.HTTP_400_BAD_REQUEST)
        valid_option_ids = {
            option['id'] for option in _trade_options_for_assignment(offered)
        }
        if target.id not in valid_option_ids:
            return Response({'detail': 'That shift is not a valid trade option for your current schedule.'}, status=status.HTTP_400_BAD_REQUEST)
    elif not has_permission(request.user, 'pick_up_shifts', domain=domain):
        return Response({'detail': 'You do not have permission to pick up shifts in this Domain.'}, status=status.HTTP_403_FORBIDDEN)
    elif not posting or posting.mode != ShiftPosting.Mode.PICKUP:
        return Response({'detail': 'This shift is not posted for pickup.'}, status=status.HTTP_400_BAD_REQUEST)
    if ShiftTrade.objects.filter(
        Q(offered_assignment=target) | Q(requested_assignment=target),
        status__in=[ShiftTrade.Status.PENDING_RECIPIENT, ShiftTrade.Status.PENDING_SCHEDULER],
    ).exists():
        return Response({'detail': 'This shift already has a pending request.'}, status=status.HTTP_400_BAD_REQUEST)
    trade = ShiftTrade.objects.create(
        domain=domain,
        offered_assignment=target, requested_assignment=offered,
        offered_assignment_snapshot=_trade_assignment_payload(target),
        requested_assignment_snapshot=_trade_assignment_payload(offered) or {},
        requester=physician, recipient=target.physician, trade_type=trade_type,
        note=str(request.data.get('note', '')).strip(),
    )
    if trade.trade_type == ShiftTrade.TradeType.PICKUP:
        if ShiftTradePolicy.load().require_scheduler_approval:
            trade.status = ShiftTrade.Status.PENDING_SCHEDULER
            trade.save(update_fields=['status', 'updated_at'])
        else:
            applied, reason = _apply_shift_trade(trade, reviewed_by=request.user)
            if not applied:
                trade.status = ShiftTrade.Status.CANCELLED
                trade.save(update_fields=['status', 'updated_at'])
                return Response({'detail': reason}, status=status.HTTP_409_CONFLICT)
    return Response(_trade_payload(_trade_queryset().get(id=trade.id), request.user), status=status.HTTP_201_CREATED)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shift_trades_mark_seen(request):
    expire_started_trade_activity()
    incoming_filter = Q(pk__in=[])
    physician = getattr(request.user, 'physician', None)
    if physician is not None:
        incoming_filter |= Q(
            status=ShiftTrade.Status.PENDING_RECIPIENT,
            recipient=physician,
        )
    if physician is not None:
        incoming_filter |= Q(
            status=ShiftTrade.Status.CANCELLED,
            requester=physician,
            note=BACKDATE_TRADE_CANCEL_NOTE,
        )
    trade_ids = list(ShiftTrade.objects.filter(incoming_filter).values_list('id', flat=True))
    ShiftTradeView.objects.bulk_create([
        ShiftTradeView(trade_id=trade_id, user=request.user)
        for trade_id in trade_ids
    ], ignore_conflicts=True)
    return Response({'seen_trade_ids': trade_ids})


def _trade_options_for_assignment(offered, allow_conflicts=False):
    proposer = offered.physician
    run = offered.optimizer_run
    block = offered.shift_instance.schedule_block
    cohort = list(ScheduleShiftAssignment.objects.filter(
        shift_instance__schedule_block=block,
        shift_instance__start_datetime__gt=timezone.now(),
        optimizer_run=run,
        physician__active=True,
    ).select_related(
        'physician__user', 'shift_instance__facility',
        'shift_instance__shift_template', 'shift_instance__schedule_version__domain',
    ).order_by(
        'physician__display_name', 'shift_instance__date',
        'shift_instance__facility__sort_order', 'shift_instance__start_datetime', 'id',
    ))
    relevant_physician_ids = {proposer.id} | {
        assignment.physician_id for assignment in cohort
    }
    assignment_rows = list(ScheduleShiftAssignment.objects.filter(
        shift_instance__schedule_block=block,
        optimizer_run=run,
        physician_id__in=relevant_physician_ids,
    ).values(
        'id', 'physician_id',
        'shift_instance__start_datetime', 'shift_instance__end_datetime',
    ))
    domain = offered.shift_instance.schedule_version.domain
    clinical_activity = {
        proposer.id: _physician_is_active_in_domain(proposer, domain),
    }
    options = []
    for target in cohort:
        if target.physician_id == proposer.id:
            continue
        if not allow_conflicts:
            if target.physician_id not in clinical_activity:
                clinical_activity[target.physician_id] = (
                    _physician_is_active_in_domain(target.physician, domain)
                )
            excluded_ids = [offered.id, target.id]
            proposer_valid, _reason = _trade_assignment_is_valid(
                proposer, target, excluded_ids, assignment_rows=assignment_rows,
                clinically_active=clinical_activity[proposer.id],
            )
            recipient_valid, _reason = _trade_assignment_is_valid(
                target.physician, offered, excluded_ids,
                assignment_rows=assignment_rows,
                clinically_active=clinical_activity[target.physician_id],
            )
            if not proposer_valid or not recipient_valid:
                continue
        instance = target.shift_instance
        start_time = instance.segment_start_time or instance.shift_template.start_time
        end_time = instance.segment_end_time or instance.shift_template.end_time
        physician_name = target.physician.display_name or ' '.join(
            part for part in (
                target.physician.user.first_name, target.physician.user.last_name,
            ) if part
        ) or target.physician.user.username
        options.append({
            'id': target.id,
            'physician_id': target.physician_id,
            'physician_name': physician_name,
            'date': instance.date.isoformat(),
            'facility': instance.facility.short_name,
            'start_time': start_time.isoformat(),
            'end_time': end_time.isoformat(),
        })
    return options


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_assignment_trade_options(request, assignment_id):
    offered = _published_assignment_or_404(assignment_id)
    expire_started_trade_activity()
    if shift_has_started(offered):
        return Response(
            {'detail': 'This shift is no longer eligible because its start time has passed.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    domain = offered.shift_instance.schedule_version.domain
    can_manage_trades = has_permission(
        request.user, 'manage_user_offers_trades', domain=domain,
    )
    can_swap_assignments = has_permission(
        request.user, 'manage_published_assignments', domain=domain,
    )
    is_scheduler_swap_request = (
        request.query_params.get('purpose') == 'scheduler_swap'
    )
    if (
        offered.physician.user_id != request.user.id
        and not can_manage_trades
        and not (is_scheduler_swap_request and can_swap_assignments)
    ):
        return Response({'detail': 'You may only propose a trade from your own shift.'}, status=status.HTTP_403_FORBIDDEN)
    if offered.physician.user_id == request.user.id and not has_permission(
        request.user, 'propose_trade', domain=domain,
    ):
        return Response({'detail': 'You do not have permission to propose a trade in this Domain.'}, status=status.HTTP_403_FORBIDDEN)
    return Response(_trade_options_for_assignment(
        offered,
        allow_conflicts=is_scheduler_swap_request and can_swap_assignments,
    ))


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def schedule_assignment_swap(request, assignment_id):
    source = _published_assignment_or_404(assignment_id)
    domain = source.shift_instance.schedule_version.domain
    if not has_permission(request.user, 'manage_published_assignments', domain=domain):
        return Response(
            {'detail': 'Only a scheduler or administrator can directly swap scheduled users.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    target = _published_assignment_or_404(request.data.get('target_assignment_id'))
    if shift_has_started(source) or shift_has_started(target):
        return Response(
            {'detail': 'A shift cannot be traded once either shift has started.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if source.id == target.id or source.physician_id == target.physician_id:
        return Response(
            {'detail': 'Choose a shift assigned to a different user.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if (
        source.shift_instance.schedule_block_id
        != target.shift_instance.schedule_block_id
        or source.optimizer_run_id != target.optimizer_run_id
    ):
        return Response(
            {'detail': 'Both shifts must belong to the same published schedule.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    excluded = [source.id, target.id]
    warnings = []
    valid, reason = _trade_assignment_is_valid(
        target.physician,
        source,
        excluded,
    )
    if not valid:
        warnings.append(reason)
    valid, reason = _trade_assignment_is_valid(
        source.physician,
        target,
        excluded,
    )
    if not valid:
        warnings.append(reason)
    if warnings and not _force_requested(request):
        return _schedule_conflict_warning(
            f'{" ".join(warnings)} Proceed anyway?'
        )

    now = timezone.now()
    with transaction.atomic():
        locked = {
            row.id: row
            for row in ScheduleShiftAssignment.objects.select_for_update().filter(
                id__in=excluded,
            ).select_related('physician')
        }
        locked_source = locked[source.id]
        locked_target = locked[target.id]
        if shift_has_started(locked_source) or shift_has_started(locked_target):
            return Response(
                {'detail': 'A shift cannot be traded once either shift has started.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        source_physician = locked_source.physician
        target_physician = locked_target.physician
        ShiftTrade.objects.filter(
            Q(offered_assignment_id__in=excluded)
            | Q(requested_assignment_id__in=excluded),
            status__in=[
                ShiftTrade.Status.PENDING_RECIPIENT,
                ShiftTrade.Status.PENDING_SCHEDULER,
            ],
        ).update(status=ShiftTrade.Status.CANCELLED, updated_at=now)
        ShiftPosting.objects.filter(assignment_id__in=excluded).update(
            active=False,
            updated_at=now,
        )
        locked_source.physician = target_physician
        locked_target.physician = source_physician
        for row in (locked_source, locked_target):
            row.assignment_source = ScheduleShiftAssignment.AssignmentSource.MANUAL
            row.created_by = request.user
            row.is_locked = True
            row.save(update_fields=[
                'physician', 'assignment_source', 'created_by', 'is_locked',
            ])
        ShiftTrade.objects.create(
            domain=domain,
            offered_assignment=locked_target,
            requested_assignment=locked_source,
            offered_assignment_snapshot=_trade_assignment_payload(locked_target),
            requested_assignment_snapshot=_trade_assignment_payload(locked_source),
            requester=source_physician,
            recipient=target_physician,
            trade_type=ShiftTrade.TradeType.TRADE,
            status=ShiftTrade.Status.APPROVED,
            responded_at=now,
            reviewed_at=now,
            reviewed_by=request.user,
            note='Direct scheduler/admin swap.',
        )
    return Response({'detail': 'Scheduled users swapped.'})


def _trade_assignment_is_valid(
    physician, assignment, excluded_ids, assignment_rows=None,
    clinically_active=None,
):
    instance = assignment.shift_instance
    if not physician.active:
        return False, f'{physician} is not an active physician.'
    domain = instance.schedule_version.domain
    if clinically_active is None:
        clinically_active = _physician_is_active_in_domain(physician, domain)
    if not clinically_active:
        return False, f'{physician} is not clinically active in {domain.name}.'
    if assignment_rows is None:
        overlap = ScheduleShiftAssignment.objects.filter(
            physician=physician,
            optimizer_run=assignment.optimizer_run,
            shift_instance__schedule_block=instance.schedule_block,
            shift_instance__start_datetime__lt=instance.end_datetime,
            shift_instance__end_datetime__gt=instance.start_datetime,
        ).exclude(id__in=excluded_ids).exists()
    else:
        excluded_id_set = set(excluded_ids)
        overlap = any(
            row['physician_id'] == physician.id
            and row['id'] not in excluded_id_set
            and row['shift_instance__start_datetime'] < instance.end_datetime
            and row['shift_instance__end_datetime'] > instance.start_datetime
            for row in assignment_rows
        )
    if overlap:
        return False, f'{physician} has an overlapping assignment.'
    return True, ''


def _apply_shift_trade(trade, reviewed_by=None, force=False):
    if trade.open_shift_instance_id:
        with transaction.atomic():
            from types import SimpleNamespace
            response = _perform_open_shift_pickup(SimpleNamespace(user=trade.requester.user,
                _approved_open_pickup=True), trade.open_shift_instance_id)
            if response.status_code >= 300:
                return False, response.data.get('detail', 'Open shift is no longer available.')
            trade.status = ShiftTrade.Status.APPROVED
            trade.reviewed_at, trade.reviewed_by = timezone.now(), reviewed_by
            trade.save(update_fields=['status', 'reviewed_at', 'reviewed_by', 'updated_at'])
            ShiftTrade.objects.filter(open_shift_instance_id=trade.open_shift_instance_id, status__in=['PENDING_RECIPIENT', 'PENDING_SCHEDULER']).exclude(pk=trade.pk).update(status='CANCELLED', updated_at=timezone.now())
            return True, ''
    now = timezone.now()
    with transaction.atomic():
        target = ScheduleShiftAssignment.objects.select_for_update().select_related(
            'physician__user', 'shift_instance__schedule_block',
            'shift_instance__schedule_version__domain',
            'shift_instance__facility',
        ).get(id=trade.offered_assignment_id)
        offered = None
        if trade.requested_assignment_id:
            offered = ScheduleShiftAssignment.objects.select_for_update().select_related(
                'physician__user', 'shift_instance__schedule_block',
                'shift_instance__schedule_version__domain',
                'shift_instance__facility',
            ).get(id=trade.requested_assignment_id)
        assignments = [target] + ([offered] if offered else [])
        if any(shift_has_started(assignment, now=now) for assignment in assignments):
            trade.status = ShiftTrade.Status.EXPIRED
            trade.save(update_fields=['status', 'updated_at'])
            return False, 'This trade expired because one of its shifts has started.'
        if any(
            assignment.optimizer_run_id
            != getattr(
                _published_run_for_version(assignment.shift_instance.schedule_version),
                'id',
                None,
            )
            or not _is_authoritative_published_instance(assignment.shift_instance)
            for assignment in assignments
        ):
            return False, 'This request no longer belongs to the current published schedule.'
        if target.physician_id != trade.recipient_id or (offered and offered.physician_id != trade.requester_id):
            return False, 'An assignment changed after this request was created.'
        excluded = [target.id] + ([offered.id] if offered else [])
        valid, reason = _trade_assignment_is_valid(trade.requester, target, excluded)
        if not valid and not force:
            return False, reason
        if offered:
            valid, reason = _trade_assignment_is_valid(trade.recipient, offered, excluded)
            if not valid and not force:
                return False, reason
        target.physician = trade.requester
        target.assignment_source = ScheduleShiftAssignment.AssignmentSource.MANUAL
        target.created_by, target.is_locked = reviewed_by, True
        target.save()
        if offered:
            offered.physician = trade.recipient
            offered.assignment_source = ScheduleShiftAssignment.AssignmentSource.MANUAL
            offered.created_by, offered.is_locked = reviewed_by, True
            offered.save()
        ShiftPosting.objects.filter(assignment=target).update(active=False)
        trade.status = ShiftTrade.Status.APPROVED
        trade.reviewed_at, trade.reviewed_by = now, reviewed_by
        trade.save(update_fields=['status', 'reviewed_at', 'reviewed_by', 'updated_at'])
        _cancel_competing_trades(trade)
    return True, ''


def _cancel_competing_trades(trade):
    assignment_ids = [trade.offered_assignment_id]
    if trade.requested_assignment_id:
        assignment_ids.append(trade.requested_assignment_id)
    ShiftTrade.objects.filter(
        Q(offered_assignment_id__in=assignment_ids) | Q(requested_assignment_id__in=assignment_ids),
        status__in=[ShiftTrade.Status.PENDING_RECIPIENT, ShiftTrade.Status.PENDING_SCHEDULER],
    ).exclude(id=trade.id).update(status=ShiftTrade.Status.CANCELLED, updated_at=timezone.now())


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shift_trade_action(request, trade_id, action):
    expire_started_trade_activity()
    trade = get_object_or_404(_trade_queryset(), id=trade_id)
    now = timezone.now()
    if trade.status == ShiftTrade.Status.EXPIRED:
        return Response(
            {'detail': 'This trade expired because one of its shifts has started.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if action in ('accept', 'decline'):
        if trade.recipient.user_id != request.user.id or trade.status != ShiftTrade.Status.PENDING_RECIPIENT:
            return Response({'detail': 'This trade is not awaiting your response.'}, status=status.HTTP_403_FORBIDDEN)
        requires_review = ShiftTradePolicy.load().require_scheduler_approval
        trade.status = (ShiftTrade.Status.PENDING_SCHEDULER if requires_review else trade.status) if action == 'accept' else ShiftTrade.Status.DECLINED
        trade.responded_at = now
        trade.save(update_fields=['status', 'responded_at', 'updated_at'])
        if action == 'accept':
            _cancel_competing_trades(trade)
        if action == 'accept' and not requires_review:
            applied, reason = _apply_shift_trade(trade, reviewed_by=request.user)
            if not applied:
                return Response({'detail': reason}, status=status.HTTP_400_BAD_REQUEST)
    elif action == 'cancel':
        if trade.requester.user_id != request.user.id or trade.status not in (ShiftTrade.Status.PENDING_RECIPIENT, ShiftTrade.Status.PENDING_SCHEDULER):
            return Response({'detail': 'This trade cannot be cancelled.'}, status=status.HTTP_403_FORBIDDEN)
        trade.status = ShiftTrade.Status.CANCELLED
        trade.save(update_fields=['status', 'updated_at'])
    elif action in ('approve', 'reject'):
        domain = trade.domain or trade.offered_assignment.shift_instance.schedule_version.domain
        if not has_permission(
            request.user, 'approve_pickups_trades', domain=domain,
        ) or trade.status != ShiftTrade.Status.PENDING_SCHEDULER:
            return Response({'detail': 'This trade is not awaiting scheduler review.'}, status=status.HTTP_403_FORBIDDEN)
        if action == 'approve':
            applied, reason = _apply_shift_trade(
                trade,
                reviewed_by=request.user,
                force=_force_requested(request),
            )
            if not applied:
                return _schedule_conflict_warning(f'{reason} Proceed anyway?')
        else:
            trade.status = ShiftTrade.Status.DECLINED
            trade.reviewed_at, trade.reviewed_by = now, request.user
            trade.save(update_fields=['status', 'reviewed_at', 'reviewed_by', 'updated_at'])
    else:
        return Response({'detail': 'Unknown trade action.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(_trade_payload(_trade_queryset().get(id=trade.id), request.user))


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shift_detail(request, shift_id):
    shift = get_object_or_404(
        Shift.objects.select_related(
            'facility__region__organization', 'physician', 'physician__user',
        ),
        id=shift_id,
    )

    owns_shift = shift.physician.user_id == request.user.id
    can_administer = is_org_admin(
        request.user,
        shift.facility.region.organization,
    )

    if request.method == 'GET':
        if not owns_shift and not can_administer:
            return Response(
                {'detail': 'You do not have permission to view this legacy Shift.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        serializer = ShiftSerializer(shift)
        return Response(serializer.data)

    if not can_administer:
        return Response(
            {'detail': 'Organization Administrator permission is required to modify a legacy Shift.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method in ['PUT', 'PATCH']:
        partial = request.method == 'PATCH'
        serializer = ShiftSerializer(shift, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        target_facility = serializer.validated_data.get('facility', shift.facility)
        target_physician = serializer.validated_data.get('physician', shift.physician)
        if not is_org_admin(request.user, target_facility.region.organization):
            return Response(
                {'detail': 'You cannot move a legacy Shift into another organization.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        if not OrganizationMembership.objects.filter(
            organization=target_facility.region.organization,
            user=target_physician.user,
            active=True,
        ).exists():
            return Response(
                {'detail': 'The selected user does not belong to this Facility organization.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer.save()
        return Response(serializer.data)

    shift.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shift_templates_list_create(request):
    if request.method == 'GET':
        requested_permission = request.query_params.get(
            'permission', 'manage_shift_templates',
        )
        if requested_permission not in {
            'manage_shift_templates',
            'manage_build_workspace',
            'view_domain_statistics',
        }:
            return Response(
                {'permission': ['This permission cannot be used to view Shift Templates.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        allowed_domain_ids = permitted_domain_ids(
            request.user, requested_permission,
        )
        if not allowed_domain_ids:
            return Response(
                {'detail': 'Shift Template access is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        templates = _ordered_shift_templates().filter(
            domain_id__in=allowed_domain_ids,
            is_one_off=False,
        )

        facility_id = request.query_params.get('facility')
        domain_id = request.query_params.get('domain')
        region_id = request.query_params.get('region')
        active_filter = request.query_params.get('active')
        search = request.query_params.get('search')

        if facility_id:
            templates = templates.filter(facility_id=facility_id)
        if domain_id:
            templates = templates.filter(domain_id=domain_id)
        elif region_id:
            templates = templates.filter(domain__region_id=region_id)

        if active_filter in {'true', 'false'}:
            templates = templates.filter(active=active_filter == 'true')

        if search:
            templates = templates.filter(
                Q(name__icontains=search)
                | Q(facility__name__icontains=search)
            )

        serializer = ShiftTemplateSerializer(templates, many=True)
        return Response(serializer.data)

    serializer = ShiftTemplateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    domain = serializer.validated_data['domain']
    if not has_permission(request.user, 'manage_shift_templates', domain=domain):
        return Response(
            {'detail': 'Shift template management permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    with transaction.atomic():
        template = serializer.save()
        _record_shift_template_change(template, {}, request.user)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PUT', 'PATCH'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shift_template_detail(request, template_id):
    template = get_object_or_404(
        ShiftTemplate.objects.select_related('facility', 'domain__region'),
        id=template_id,
    )

    if not has_permission(request.user, 'manage_shift_templates', domain=template.domain):
        return Response(
            {'detail': 'Shift template management permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method == 'GET':
        serializer = ShiftTemplateSerializer(template)
        return Response(serializer.data)

    partial = request.method == 'PATCH'
    serializer = ShiftTemplateSerializer(template, data=request.data, partial=partial)
    serializer.is_valid(raise_exception=True)
    target_domain = serializer.validated_data.get('domain', template.domain)
    if not has_permission(request.user, 'manage_shift_templates', domain=target_domain):
        return Response(
            {'detail': 'Shift templates cannot be moved to a Domain you do not manage.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if target_domain.id != template.domain_id:
        return Response(
            {'domain': 'A Shift Template cannot be moved to another Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    before_state = _shift_template_snapshot(template)
    with transaction.atomic():
        template = serializer.save()
        _record_shift_template_change(template, before_state, request.user)
    return Response(serializer.data)


def _stats_group_payload(group, allowed_domain_ids=None):
    templates = group.shift_templates.order_by('facility__sort_order', 'start_time', 'id')
    if allowed_domain_ids is not None:
        templates = templates.filter(domain_id__in=allowed_domain_ids)
    return {
        'id': group.id,
        'name': group.name,
        'shift_template_ids': list(templates.values_list('id', flat=True)),
        'domain_ids': list(templates.order_by().values_list('domain_id', flat=True).distinct()),
    }


def _validate_stats_group_data(data, instance=None):
    name = str(data.get('name', instance.name if instance else '')).strip()
    raw_ids = data.get('shift_template_ids')
    if raw_ids is None and instance is not None:
        template_ids = list(instance.shift_templates.values_list('id', flat=True))
    elif not isinstance(raw_ids, list):
        return None, None, 'Select one or more shifts.'
    else:
        try:
            template_ids = list(dict.fromkeys(int(template_id) for template_id in raw_ids))
        except (TypeError, ValueError):
            return None, None, 'Shift selections are invalid.'
    if not name:
        return None, None, 'Enter a group name.'
    if not template_ids:
        return None, None, 'Select at least one shift.'
    duplicate = ShiftStatsGroup.objects.filter(name__iexact=name)
    if instance is not None:
        duplicate = duplicate.exclude(id=instance.id)
    if duplicate.exists():
        return None, None, 'A Stats group with this name already exists.'
    if ShiftTemplate.objects.filter(id__in=template_ids).count() != len(template_ids):
        return None, None, 'One or more selected shifts no longer exist.'
    return name, template_ids, None


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def stats_groups_list_create(request):
    if request.method == 'GET':
        allowed_domain_ids = permitted_domain_ids(request.user, 'view_domain_statistics')
        groups = ShiftStatsGroup.objects.filter(
            shift_templates__domain_id__in=allowed_domain_ids,
        ).prefetch_related('shift_templates').distinct()
        return Response([
            _stats_group_payload(group, allowed_domain_ids=allowed_domain_ids)
            for group in groups
        ])
    name, template_ids, error = _validate_stats_group_data(request.data)
    if error:
        return Response({'detail': error}, status=status.HTTP_400_BAD_REQUEST)
    template_domain_ids = set(ShiftTemplate.objects.filter(
        id__in=template_ids,
    ).values_list('domain_id', flat=True))
    if not template_domain_ids.issubset(
        permitted_domain_ids(request.user, 'manage_build_workspace')
    ):
        return _build_workspace_forbidden_response()
    with transaction.atomic():
        group = ShiftStatsGroup.objects.create(name=name, created_by=request.user)
        group.shift_templates.set(template_ids)
    return Response(_stats_group_payload(group), status=status.HTTP_201_CREATED)


@api_view(['PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def stats_group_detail(request, group_id):
    group = get_object_or_404(ShiftStatsGroup.objects.prefetch_related('shift_templates'), id=group_id)
    allowed_domain_ids = permitted_domain_ids(request.user, 'manage_build_workspace')
    existing_domain_ids = set(group.shift_templates.values_list('domain_id', flat=True))
    if not existing_domain_ids or not existing_domain_ids.issubset(allowed_domain_ids):
        return _build_workspace_forbidden_response()
    if request.method == 'DELETE':
        group.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    name, template_ids, error = _validate_stats_group_data(request.data, group)
    if error:
        return Response({'detail': error}, status=status.HTTP_400_BAD_REQUEST)
    target_domain_ids = set(ShiftTemplate.objects.filter(
        id__in=template_ids,
    ).values_list('domain_id', flat=True))
    if not target_domain_ids.issubset(allowed_domain_ids):
        return _build_workspace_forbidden_response()
    with transaction.atomic():
        group.name = name
        group.save(update_fields=['name', 'updated_at'])
        group.shift_templates.set(template_ids)
    return Response(_stats_group_payload(group))


def _has_published_overlap(domain, start_date, end_date, exclude_id=None):
    published_blocks = ScheduleBlock.objects.filter(
        domain=domain,
        published_at__isnull=False,
    )
    if exclude_id is not None:
        published_blocks = published_blocks.exclude(id=exclude_id)
    return published_blocks.filter(start_date__lte=end_date, end_date__gte=start_date).exists()


def _can_manage_requests(user, domain=None):
    return (
        has_permission(user, 'administer_requests', domain=domain)
        if domain is not None
        else bool(permitted_domain_ids(user, 'administer_requests'))
    )


def _can_manage_fixed_requests(user, domain=None):
    return (
        has_permission(user, 'manage_fixed_requests', domain=domain)
        if domain is not None
        else bool(permitted_domain_ids(user, 'manage_fixed_requests'))
    )


def _can_submit_own_requests(user, domain=None):
    return (
        has_permission(user, 'submit_own_requests', domain=domain)
        if domain is not None
        else bool(permitted_domain_ids(user, 'submit_own_requests'))
    )


def _request_blocks_for_regular_user(user):
    """Return relevant published and unexpired request blocks for each accessible Domain."""
    request_domain_ids = permitted_domain_ids(user, 'submit_own_requests')
    block_ids = set()
    now = timezone.now()
    today = timezone.localdate()
    for domain_id in request_domain_ids:
        domain_blocks = ScheduleBlock.objects.filter(domain_id=domain_id)
        latest_published = (
            domain_blocks.filter(published_at__isnull=False)
            .order_by('-published_at')
            .first()
        )
        upcoming_ids = (
            domain_blocks.filter(
                published_at__isnull=True,
                end_date__gte=today,
                request_close_datetime__gte=now,
            )
            .order_by('start_date', 'created_at')
            .values_list('id', flat=True)
        )
        if latest_published is not None:
            block_ids.add(latest_published.id)
        block_ids.update(upcoming_ids)
    return ScheduleBlock.objects.filter(
        Q(id__in=block_ids)
        | Q(
            domain_id__in=permitted_domain_ids(user, 'view_preview'),
            build_status=ScheduleBlock.BuildStatus.PREVIEW,
        )
    )


def _schedule_block_capabilities(user, block):
    can_manage_build = _can_manage_build_workspace(user, block.domain)
    can_administer_requests = _can_manage_requests(user, block.domain)
    can_submit_requests = _can_submit_own_requests(user, block.domain)
    can_view_preview = has_permission(user, 'view_preview', domain=block.domain)
    can_approve_trades = has_permission(user, 'approve_pickups_trades', domain=block.domain)
    return {
        'can_manage_build_workspace': can_manage_build,
        'can_administer_requests': can_administer_requests,
        'can_submit_own_requests': can_submit_requests,
        'can_view_preview': can_view_preview,
        'can_approve_trades': can_approve_trades,
        'pending_approval_count': (
            _pending_schedule_block_approvals(user, block).count()
            if can_approve_trades else 0
        ),
        'can_open_build_workspace': can_manage_build or (
            block.build_status == ScheduleBlock.BuildStatus.PREVIEW and can_view_preview
        ),
        'can_publish_schedule': can_manage_build and has_permission(
            user, 'publish_schedule', domain=block.domain,
        ),
        'can_unpublish_schedule': can_manage_build and has_permission(
            user, 'unpublish_schedule', domain=block.domain,
        ),
        'can_backdate_shifts': can_manage_build and has_permission(
            user, 'batch_update_published_shifts', domain=block.domain,
        ),
    }


def _serialize_schedule_block_for_user(user, block):
    return {
        **ScheduleBlockSerializer(block).data,
        **_schedule_block_capabilities(user, block),
    }


def _can_access_schedule_block(user, block):
    if _can_manage_build_workspace(user, block.domain) or _can_manage_requests(user, block.domain):
        return True
    if (
        block.build_status == ScheduleBlock.BuildStatus.PREVIEW
        and has_permission(user, 'view_preview', domain=block.domain)
    ):
        return True
    return _request_blocks_for_regular_user(user).filter(id=block.id).exists()


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_approvals(request, block_id):
    expire_started_trade_activity()
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not has_permission(request.user, 'approve_pickups_trades', domain=block.domain):
        return Response(
            {'detail': 'You do not have permission to approve requests in this Schedule Block.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    approvals = _pending_schedule_block_approvals(request.user, block)
    return Response({
        'schedule_block': _serialize_schedule_block_for_user(request.user, block),
        'approvals': [_trade_payload(trade, request.user) for trade in approvals],
    })


def _request_window_is_open(block):
    now = timezone.now()
    return block.request_open_datetime <= now <= block.request_close_datetime


def _can_manage_build_workspace(user, domain=None):
    return (
        has_permission(user, 'manage_build_workspace', domain=domain)
        if domain is not None
        else bool(permitted_domain_ids(user, 'manage_build_workspace'))
    )


def _editable_request_status(block):
    return block.build_status in {ScheduleBlock.BuildStatus.PRE_BUILD, ScheduleBlock.BuildStatus.BUILD}


def _resolve_self_physician(user):
    try:
        return user.physician
    except Physician.DoesNotExist:
        return None


def _parse_request_date(raw_value):
    if not raw_value or not isinstance(raw_value, str):
        return None

    try:
        return datetime.strptime(raw_value, '%Y-%m-%d').date()
    except ValueError:
        return None


def _user_request_blocked_dates(block):
    dates = set()
    for raw_value in block.user_request_blocked_dates or []:
        parsed_date = _parse_request_date(raw_value)
        if parsed_date and block.start_date <= parsed_date <= block.end_date:
            dates.add(parsed_date)
    return dates


def _user_request_date_is_blocked(block, request_date):
    return request_date in _user_request_blocked_dates(block)


def _domain_has_memberships(domain):
    return bool(domain and DomainMembership.objects.filter(domain=domain).exists())


def _working_request_physicians(block):
    """Return active users allowed to work in this Schedule Block's domain."""
    physicians = Physician.objects.filter(active=True).select_related('user')
    if _domain_has_memberships(block.domain):
        working_user_ids = DomainMembership.objects.filter(
            domain=block.domain,
            active=True,
            clinically_active=True,
        ).exclude(
            role=DomainMembership.Role.VIEW_ONLY,
        ).exclude(
            role_template__system_key='view_only',
        ).values_list('user_id', flat=True)
        physicians = physicians.filter(
            user_id__in=working_user_ids,
        )
    return physicians.distinct().order_by('user__last_name', 'user__first_name')


def _normalize_request_group_name(value):
    display_name = ' '.join(str(value or '').split())
    return display_name, display_name.casefold()


def _request_group_payload(group, block):
    eligible_ids = set(_working_request_physicians(block).values_list('id', flat=True))
    members = []
    for link in group.memberships.select_related(
        'domain_membership__user__physician',
        'domain_membership__role_template',
    ).all():
        membership = link.domain_membership
        physician = getattr(membership.user, 'physician', None)
        physician_id = physician.id if physician else None
        eligible = physician_id in eligible_ids
        if physician is None:
            reason = 'No clinician profile'
        elif not membership.active:
            reason = 'Domain access inactive'
        elif not membership.clinically_active:
            reason = 'Not clinically active'
        elif (
            membership.role == DomainMembership.Role.VIEW_ONLY
            or getattr(membership.role_template, 'system_key', '') == 'view_only'
        ):
            reason = 'View only'
        elif not physician.active:
            reason = 'User inactive'
        else:
            reason = ''
        name = (
            physician.display_name
            if physician and physician.display_name
            else membership.user.get_full_name()
            or membership.user.username
        )
        members.append({
            'domain_membership_id': membership.id,
            'physician_id': physician_id,
            'name': name,
            'eligible': eligible,
            'excluded_reason': reason,
        })
    members.sort(key=lambda item: item['name'].casefold())
    return {
        'id': group.id,
        'name': group.name,
        'revision': group.revision,
        'needs_attention': group.needs_attention or not members,
        'member_count': len(members),
        'eligible_member_count': sum(1 for member in members if member['eligible']),
        'member_physician_ids': [
            member['physician_id'] for member in members if member['physician_id'] is not None
        ],
        'members': members,
    }


def _request_groups_for_block(block):
    return list(
        ScheduleRequestGroup.objects.filter(domain=block.domain)
        .prefetch_related(
            'memberships__domain_membership__user__physician',
            'memberships__domain_membership__role_template',
        )
        .order_by('-needs_attention', 'normalized_name', 'id')
    )


def _request_group_memberships(block, physician_ids):
    eligible_ids = set(_working_request_physicians(block).values_list('id', flat=True))
    requested_ids = {int(value) for value in physician_ids}
    if not requested_ids or not requested_ids.issubset(eligible_ids):
        return None
    memberships = list(
        DomainMembership.objects.filter(
            domain=block.domain,
            user__physician__id__in=requested_ids,
            active=True,
            clinically_active=True,
        )
        .exclude(role=DomainMembership.Role.VIEW_ONLY)
        .exclude(role_template__system_key='view_only')
        .select_related('user__physician')
    )
    return memberships if len(memberships) == len(requested_ids) else None


def _mark_request_block_scores_stale(block):
    versions = ScheduleVersion.objects.filter(schedule_block=block)
    versions.update(score_is_stale=True)
    OptimizerRun.objects.filter(schedule_version__in=versions).update(score_is_stale=True)


def _get_request_contract(physician, domain=None):
    """Return the single active contract when Request Builder can resolve one unambiguously."""
    assignments_query = ContractUserAssignment.objects.filter(
        contract__active=True,
        physician=physician,
    )
    if domain is not None:
        domain_assignments = assignments_query.filter(domain=domain)
        if domain_assignments.exists() or _domain_has_memberships(domain):
            assignments_query = domain_assignments

    assignments = list(
        assignments_query
        .select_related('contract')
        .prefetch_related('contract__facilities')[:2]
    )
    return (
        effective_contract_for_assignment(assignments[0])
        if len(assignments) == 1 else None
    )


def _parse_request_limit(value):
    if value in (None, ''):
        return None

    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None

    return parsed if parsed >= 0 else None


def _get_request_policy(physician, can_manage=False, domain=None):
    all_types = [choice[0] for choice in ScheduleRequest.RequestType.choices]
    contract = _get_request_contract(physician, domain)

    if contract is None:
        return {
            'contract_id': None,
            'contract_name': None,
            'domain_id': domain.id if domain else None,
            'allowed_request_types': all_types if can_manage else [],
            'eligible_facility_ids': None,
            'limits': {
                'HIGH': None,
                'MEDIUM': None,
                'LOW': None,
                'WEEKEND': None,
            },
            'low_unlimited': True,
        }

    settings = contract.request_settings if isinstance(contract.request_settings, dict) else {}
    setting_names = {
        ScheduleRequest.RequestType.DAY_OFF: 'allow_day_off',
        ScheduleRequest.RequestType.SHIFT_OFF: 'allow_shift_off',
        ScheduleRequest.RequestType.DAY_ON: 'allow_day_on',
        ScheduleRequest.RequestType.SHIFT_ON: 'allow_shift_on',
    }
    contract_allowed_types = [
        request_type
        for request_type in all_types
        if settings.get(setting_names[request_type], True) is True
    ]

    return {
        'contract_id': contract.id,
        'contract_name': contract.name,
        'domain_id': contract.domain_id,
        'allowed_request_types': all_types if can_manage else contract_allowed_types,
        'eligible_facility_ids': list(contract.facilities.values_list('id', flat=True)),
        'limits': {
            'HIGH': _parse_request_limit(settings.get('high_request_limit')),
            'MEDIUM': _parse_request_limit(settings.get('medium_request_limit')),
            'LOW': _parse_request_limit(settings.get('low_request_limit')),
            'WEEKEND': _parse_request_limit(settings.get('weekend_request_limit')),
        },
        'low_unlimited': bool(settings.get('low_request_unlimited', False)),
    }


def _get_eligible_shift_templates(eligible_facility_ids=None, domain_id=None):
    templates = _ordered_shift_templates(ShiftTemplate.objects.filter(active=True))
    if domain_id is not None:
        templates = templates.filter(domain_id=domain_id)
    if eligible_facility_ids is not None:
        templates = templates.filter(facility_id__in=eligible_facility_ids)
    return list(templates)


def _get_available_shift_templates_for_date(target_date, eligible_facility_ids=None, domain_id=None):
    return [
        template
        for template in _get_eligible_shift_templates(eligible_facility_ids, domain_id)
        if template.occurs_on(target_date)
    ]


def _request_counts_as_weekend(schedule_request, eligible_facility_ids=None):
    if schedule_request.request_type == ScheduleRequest.RequestType.DAY_OFF:
        available_templates = _get_available_shift_templates_for_date(
            schedule_request.date,
            eligible_facility_ids,
            schedule_request.schedule_block.domain_id,
        )
        return any(template.is_weekend_on(schedule_request.date) for template in available_templates)

    if schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_OFF:
        return any(
            template.is_weekend_on(schedule_request.date)
            for template in schedule_request.shift_templates.all()
        )

    return False


def _build_request_counters(block, physician, policy, exclude_request_ids=None):
    exclude_request_ids = exclude_request_ids or []
    requests = (
        ScheduleRequest.objects.filter(
            schedule_block=block,
            physician=physician,
            request_scope=ScheduleRequest.RequestScope.USER,
            date__gte=block.start_date,
            date__lte=block.end_date,
        )
        .exclude(id__in=exclude_request_ids)
        .prefetch_related('shift_templates__facility')
    )

    used = {'HIGH': 0, 'MEDIUM': 0, 'LOW': 0, 'WEEKEND': 0}
    unavailable_dates = set(
        (block.user_planning_settings or {}).get(str(physician.id), {}).get(
            'unavailable_dates',
        ) or ()
    )
    for schedule_request in requests:
        if schedule_request.date.isoformat() in unavailable_dates:
            continue
        if schedule_request.weight in used:
            used[schedule_request.weight] += 1
        if _request_counts_as_weekend(schedule_request, policy['eligible_facility_ids']):
            used['WEEKEND'] += 1

    return {
        key: {
            'used': count,
            'limit': policy['limits'][key],
            'unlimited': key == 'LOW' and policy['low_unlimited'],
        }
        for key, count in used.items()
    }


def _build_schedule_block_request_totals(block, requests):
    """Summarize User and Admin requests without conflating priority and weekend use."""
    request_items = list(requests)
    counter_keys = ('FIXED', 'HIGH', 'MEDIUM', 'LOW', 'WEEKEND')
    totals = {
        scope: {key: 0 for key in counter_keys}
        for scope in (ScheduleRequest.RequestScope.USER, ScheduleRequest.RequestScope.ADMIN)
    }
    if not request_items:
        return totals

    physician_ids = {item.physician_id for item in request_items}
    eligible_facilities_by_physician = {
        assignment.physician_id: {facility.id for facility in assignment.contract.facilities.all()}
        for assignment in ContractUserAssignment.objects.filter(
            domain=block.domain,
            physician_id__in=physician_ids,
            contract__active=True,
        ).select_related('contract').prefetch_related('contract__facilities')
    }
    domain_templates = list(
        ShiftTemplate.objects.filter(active=True, domain=block.domain).only(
            'id', 'facility_id', 'availability_type', 'active_days_of_week',
            'specific_dates', 'availability_start_date',
            'availability_end_date', 'weekend_days', 'date_specific_weekend',
        )
    )

    for schedule_request in request_items:
        scope_totals = totals[schedule_request.request_scope]
        if schedule_request.weight in scope_totals:
            scope_totals[schedule_request.weight] += 1

        day_name = schedule_request.date.strftime('%A')
        is_weekend_request = False
        if schedule_request.request_type == ScheduleRequest.RequestType.DAY_OFF:
            eligible_facility_ids = eligible_facilities_by_physician.get(schedule_request.physician_id)
            is_weekend_request = any(
                template.occurs_on(schedule_request.date)
                and template.is_weekend_on(schedule_request.date)
                and (eligible_facility_ids is None or template.facility_id in eligible_facility_ids)
                for template in domain_templates
            )
        elif schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_OFF:
            is_weekend_request = any(
                day_name in (template.weekend_days or [])
                for template in schedule_request.shift_templates.all()
            )

        if is_weekend_request:
            scope_totals['WEEKEND'] += 1

    return totals


def _request_counter_increments(request_date, request_type, weight, selected_templates, policy):
    increments = {'HIGH': 0, 'MEDIUM': 0, 'LOW': 0, 'WEEKEND': 0}
    if weight in increments:
        increments[weight] = 1

    day_name = request_date.strftime('%A')
    if request_type == ScheduleRequest.RequestType.DAY_OFF:
        available_templates = _get_available_shift_templates_for_date(
            request_date,
            policy['eligible_facility_ids'],
            policy['domain_id'],
        )
        increments['WEEKEND'] = int(
            any(day_name in (template.weekend_days or []) for template in available_templates)
        )
    elif request_type == ScheduleRequest.RequestType.SHIFT_OFF:
        increments['WEEKEND'] = int(
            any(day_name in (template.weekend_days or []) for template in selected_templates)
        )

    return increments


def _prospective_request_limit_error(
    block,
    physician,
    policy,
    request_date,
    request_type,
    weight,
    selected_templates,
    request_scope,
    exclude_request_ids=None,
):
    if request_scope != ScheduleRequest.RequestScope.USER:
        return None

    counters = _build_request_counters(block, physician, policy, exclude_request_ids)
    increments = _request_counter_increments(
        request_date,
        request_type,
        weight,
        selected_templates,
        policy,
    )

    for key, increment in increments.items():
        if not increment:
            continue
        counter = counters[key]
        if counter['unlimited']:
            continue
        if counter['limit'] is not None and counter['used'] + increment > counter['limit']:
            return {
                'request_limit': (
                    f'{key.title()} request limit of {counter["limit"]} has been reached.'
                )
            }

    return None


def _serialize_physician_choice(physician):
    display_name = physician.display_name or physician.user.get_full_name() or physician.user.username
    return {
        'id': physician.id,
        'name': display_name,
    }


def _validate_request_payload(
    request_type,
    weight,
    shift_template_ids,
    available_template_ids,
    eligible_template_ids,
):
    allowed_types = {choice[0] for choice in ScheduleRequest.RequestType.choices}
    if request_type not in allowed_types:
        return {'request_type': 'Invalid request type.'}

    allowed_weights = {choice[0] for choice in ScheduleRequest.Weight.choices}
    if weight not in allowed_weights:
        return {'weight': 'Weight is required and must be one of LOW, MEDIUM, HIGH, or FIXED.'}

    if request_type in {ScheduleRequest.RequestType.DAY_OFF, ScheduleRequest.RequestType.DAY_ON}:
        if shift_template_ids:
            return {'shift_template_ids': 'Do not select shift templates for Day Off or Day On requests.'}
        return None

    if request_type == ScheduleRequest.RequestType.SHIFT_OFF and not shift_template_ids:
        return {'shift_template_ids': 'Select one or more shift templates for Shift Off requests.'}

    if request_type == ScheduleRequest.RequestType.SHIFT_ON and len(shift_template_ids) != 1:
        return {'shift_template_ids': 'Select exactly one shift template for Shift On requests.'}

    invalid_template_ids = [
        template_id
        for template_id in shift_template_ids
        if template_id not in eligible_template_ids
    ]
    if invalid_template_ids:
        return {'shift_template_ids': 'One or more selected shift templates are not active or eligible for this physician.'}

    if request_type == ScheduleRequest.RequestType.SHIFT_ON:
        if shift_template_ids[0] not in available_template_ids:
            return {'shift_template_ids': 'The selected Shift On template is not available on this date.'}

    if request_type == ScheduleRequest.RequestType.SHIFT_OFF:
        if not set(shift_template_ids).intersection(available_template_ids):
            return {
                'shift_template_ids': (
                    'At least one selected Shift Off template must be available on this date.'
                )
            }

    return None


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_request_groups(request, block_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    if not _can_manage_requests(request.user, block.domain):
        return Response(
            {'detail': 'Administrative request permission is required.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if request.method == 'GET':
        return Response([
            _request_group_payload(group, block)
            for group in _request_groups_for_block(block)
        ])

    if not _editable_request_status(block):
        return Response(
            {'detail': 'Request groups can only be changed from a writable Schedule Block.'},
            status=status.HTTP_409_CONFLICT,
        )
    name, normalized_name = _normalize_request_group_name(request.data.get('name'))
    if not name:
        return Response({'name': 'Group name is required.'}, status=status.HTTP_400_BAD_REQUEST)
    if len(name) > 120 or len(normalized_name) > 120:
        return Response({'name': 'Group name must be 120 characters or fewer.'}, status=status.HTTP_400_BAD_REQUEST)
    raw_physician_ids = request.data.get('physician_ids') or []
    if not isinstance(raw_physician_ids, list) or not raw_physician_ids:
        return Response(
            {'physician_ids': 'A request group must have at least one member.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        physician_ids = sorted({int(value) for value in raw_physician_ids})
    except (TypeError, ValueError):
        return Response({'physician_ids': 'Member ids must be integers.'}, status=status.HTTP_400_BAD_REQUEST)
    memberships = _request_group_memberships(block, physician_ids)
    if memberships is None:
        return Response(
            {'physician_ids': 'Every member must currently be eligible for requests in this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if ScheduleRequestGroup.objects.filter(
        domain=block.domain,
        normalized_name=normalized_name,
    ).exists():
        return Response(
            {'name': 'A request group with this name already exists in this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    with transaction.atomic():
        group = ScheduleRequestGroup.objects.create(
            domain=block.domain,
            name=name,
            normalized_name=normalized_name,
            created_by=request.user,
            updated_by=request.user,
        )
        ScheduleRequestGroupMember.objects.bulk_create([
            ScheduleRequestGroupMember(group=group, domain_membership=membership)
            for membership in memberships
        ])
    return Response(_request_group_payload(group, block), status=status.HTTP_201_CREATED)


@api_view(['PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_request_group_detail(request, block_id, group_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    if not _can_manage_requests(request.user, block.domain):
        return Response(
            {'detail': 'Administrative request permission is required.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not _editable_request_status(block):
        return Response(
            {'detail': 'Request groups can only be changed from a writable Schedule Block.'},
            status=status.HTTP_409_CONFLICT,
        )
    try:
        expected_revision = int(request.data.get('revision'))
    except (TypeError, ValueError):
        return Response(
            {'revision': 'The current group revision is required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    group = get_object_or_404(ScheduleRequestGroup, id=group_id, domain=block.domain)
    if request.method == 'DELETE':
        with transaction.atomic():
            group = ScheduleRequestGroup.objects.select_for_update().get(id=group.id)
            if group.revision != expected_revision:
                return Response(
                    {'detail': 'This group changed after it was opened. Refresh before deleting it.'},
                    status=status.HTTP_409_CONFLICT,
                )
            group.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    name, normalized_name = _normalize_request_group_name(request.data.get('name', group.name))
    if not name:
        return Response({'name': 'Group name is required.'}, status=status.HTTP_400_BAD_REQUEST)
    if len(name) > 120 or len(normalized_name) > 120:
        return Response({'name': 'Group name must be 120 characters or fewer.'}, status=status.HTTP_400_BAD_REQUEST)
    raw_physician_ids = request.data.get('physician_ids')
    if raw_physician_ids is None:
        physician_ids = list(
            group.memberships.values_list('domain_membership__user__physician__id', flat=True)
        )
    else:
        if not isinstance(raw_physician_ids, list) or not raw_physician_ids:
            return Response(
                {'physician_ids': 'A request group must have at least one member.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            physician_ids = sorted({int(value) for value in raw_physician_ids})
        except (TypeError, ValueError):
            return Response({'physician_ids': 'Member ids must be integers.'}, status=status.HTTP_400_BAD_REQUEST)
    current_links = list(
        group.memberships.select_related('domain_membership__user__physician')
    )
    current_memberships_by_physician = {
        link.domain_membership.user.physician.id: link.domain_membership
        for link in current_links
        if hasattr(link.domain_membership.user, 'physician')
    }
    retained_ids = set(physician_ids).intersection(current_memberships_by_physician)
    new_ids = set(physician_ids).difference(retained_ids)
    new_memberships = _request_group_memberships(block, new_ids) if new_ids else []
    if new_memberships is None:
        return Response(
            {'physician_ids': 'New members must currently be eligible for requests in this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    memberships = [current_memberships_by_physician[physician_id] for physician_id in retained_ids]
    memberships.extend(new_memberships)
    if ScheduleRequestGroup.objects.filter(
        domain=block.domain,
        normalized_name=normalized_name,
    ).exclude(id=group.id).exists():
        return Response(
            {'name': 'A request group with this name already exists in this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    with transaction.atomic():
        group = ScheduleRequestGroup.objects.select_for_update().get(id=group.id)
        if group.revision != expected_revision:
            return Response(
                {'detail': 'This group changed after it was opened. Refresh and try again.'},
                status=status.HTTP_409_CONFLICT,
            )
        next_revision = group.revision + 1
        group.memberships.all().delete()
        ScheduleRequestGroupMember.objects.bulk_create([
            ScheduleRequestGroupMember(group=group, domain_membership=membership)
            for membership in memberships
        ])
        group.name = name
        group.normalized_name = normalized_name
        group.revision = next_revision
        group.needs_attention = False
        group.updated_by = request.user
        group.save(update_fields=[
            'name', 'normalized_name', 'revision', 'needs_attention',
            'updated_by', 'updated_at',
        ])
    return Response(_request_group_payload(group, block))


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_requests_list(request, block_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    if not (
        _can_manage_requests(request.user, block.domain)
        or _can_submit_own_requests(request.user, block.domain)
    ):
        return Response(
            {'detail': 'Schedule request access is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    requests = (
        ScheduleRequest.objects.filter(
            schedule_block=block,
            date__gte=block.start_date,
            date__lte=block.end_date,
        )
        .select_related('physician__user')
        .prefetch_related('shift_templates__facility')
    )

    if not _can_manage_requests(request.user, block.domain):
        physician = _resolve_self_physician(request.user)
        if physician is None:
            requests = ScheduleRequest.objects.none()
        else:
            requests = requests.filter(
                physician=physician,
                request_scope=ScheduleRequest.RequestScope.USER,
            )

    return Response(ScheduleRequestSerializer(requests, many=True).data)


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_requests_context(request, block_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    can_manage = _can_manage_requests(request.user, block.domain)
    can_manage_fixed = _can_manage_fixed_requests(request.user, block.domain)
    can_submit_own = _can_submit_own_requests(request.user, block.domain)
    if not can_manage and not can_submit_own:
        return Response(
            {'detail': 'Schedule request access is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if can_manage:
        physicians = list(_working_request_physicians(block))
    else:
        self_physician = _resolve_self_physician(request.user)
        working_physician_ids = set(
            _working_request_physicians(block).filter(id=self_physician.id).values_list('id', flat=True)
        ) if self_physician else set()
        physicians = [self_physician] if self_physician and self_physician.id in working_physician_ids else []

    selected_physician_id_param = request.query_params.get('physician_id')
    selected_physician_id = physicians[0].id if physicians else None

    if selected_physician_id_param:
        try:
            requested_physician_id = int(selected_physician_id_param)
        except (TypeError, ValueError):
            return Response({'physician_id': 'physician_id must be a valid integer.'}, status=status.HTTP_400_BAD_REQUEST)

        if any(physician.id == requested_physician_id for physician in physicians):
            selected_physician_id = requested_physician_id
        else:
            return Response({'detail': 'You do not have permission to view requests for this physician.'}, status=status.HTTP_403_FORBIDDEN)

    request_items = (
        ScheduleRequest.objects.filter(
            schedule_block=block,
            physician_id=selected_physician_id,
            date__gte=block.start_date,
            date__lte=block.end_date,
        )
        .select_related('physician__user')
        .prefetch_related('shift_templates__facility')
        if selected_physician_id
        else ScheduleRequest.objects.none()
    )
    if not can_manage:
        request_items = request_items.filter(request_scope=ScheduleRequest.RequestScope.USER)

    selected_physician = next(
        (physician for physician in physicians if physician.id == selected_physician_id),
        None,
    )
    policy = _get_request_policy(selected_physician, can_manage, block.domain) if selected_physician else None

    visible_requests = (
        ScheduleRequest.objects.filter(
            schedule_block=block,
            date__gte=block.start_date,
            date__lte=block.end_date,
        )
        .select_related('physician__user')
        .prefetch_related('shift_templates__facility')
        if can_manage
        else request_items
    )

    domain_templates = _ordered_shift_templates(
        ShiftTemplate.objects.filter(active=True, domain=block.domain)
    )
    templates = domain_templates
    if policy and policy['eligible_facility_ids'] is not None:
        templates = templates.filter(facility_id__in=policy['eligible_facility_ids'])

    serialized_templates = ShiftTemplateSerializer(templates, many=True).data
    serialized_bulk_templates = ShiftTemplateSerializer(
        domain_templates if can_manage else templates,
        many=True,
    ).data
    counters = (
        _build_request_counters(block, selected_physician, policy)
        if selected_physician and policy
        else {
            key: {'used': 0, 'limit': None, 'unlimited': key == 'LOW'}
            for key in ['HIGH', 'MEDIUM', 'LOW', 'WEEKEND']
        }
    )

    return Response(
        {
            'schedule_block': ScheduleBlockSerializer(block).data,
            'can_manage_requests': can_manage,
            'can_manage_fixed_requests': can_manage_fixed,
            'can_submit_own_requests': can_submit_own,
            'is_scheduler_or_admin': can_manage,
            'selected_physician_id': selected_physician_id,
            'physicians': [_serialize_physician_choice(physician) for physician in physicians],
            'requests': ScheduleRequestSerializer(request_items, many=True).data,
            'visible_requests': ScheduleRequestSerializer(visible_requests, many=True).data,
            'shift_templates': serialized_templates,
            'bulk_shift_templates': serialized_bulk_templates,
            'request_policy': policy,
            'request_counters': counters,
            'request_totals': _build_schedule_block_request_totals(block, visible_requests),
            'request_groups': (
                [
                    _request_group_payload(group, block)
                    for group in _request_groups_for_block(block)
                ]
                if can_manage else []
            ),
        }
    )


@api_view(['PUT'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_request_blocked_dates(request, block_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    if not _can_manage_requests(request.user, block.domain):
        return Response(
            {'detail': 'Schedule request administration permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not _editable_request_status(block):
        return Response(
            {'detail': 'Blocked request dates can only be changed for PRE_BUILD or BUILD Schedule Blocks.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    raw_dates = request.data.get('dates')
    if not isinstance(raw_dates, list):
        return Response({'dates': 'dates must be an array.'}, status=status.HTTP_400_BAD_REQUEST)

    parsed_dates = set()
    for raw_date in raw_dates:
        parsed_date = _parse_request_date(raw_date)
        if not parsed_date:
            return Response(
                {'dates': 'All dates must be in YYYY-MM-DD format.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if parsed_date < block.start_date or parsed_date > block.end_date:
            return Response(
                {'dates': 'All blocked dates must be within the selected Schedule Block range.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        parsed_dates.add(parsed_date)

    block.user_request_blocked_dates = [value.isoformat() for value in sorted(parsed_dates)]
    block.save(update_fields=['user_request_blocked_dates', 'updated_at'])
    return Response({'user_request_blocked_dates': block.user_request_blocked_dates})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_request_upsert(request, block_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    if not _editable_request_status(block):
        return Response(
            {'detail': 'Requests can only be entered for PRE_BUILD or BUILD Schedule Blocks.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    can_manage = _can_manage_requests(request.user, block.domain)
    can_manage_fixed = _can_manage_fixed_requests(request.user, block.domain)
    self_physician = _resolve_self_physician(request.user)
    if not can_manage and not has_permission(request.user, 'submit_own_requests', domain=block.domain):
        return Response(
            {'detail': 'Request submission permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not can_manage and not _request_window_is_open(block):
        return Response(
            {'detail': 'The request window for this Schedule Block is not open.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    physician_id = request.data.get('physician_id')
    try:
        physician_id = int(physician_id)
    except (TypeError, ValueError):
        return Response({'physician_id': 'physician_id is required and must be a valid integer.'}, status=status.HTTP_400_BAD_REQUEST)

    if can_manage:
        physician = _working_request_physicians(block).filter(id=physician_id).first()
        if physician is None:
            return Response(
                {'physician_id': 'The selected user does not have working access to this Schedule Block domain.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    else:
        if not self_physician:
            return Response({'detail': 'Authenticated user is not linked to a physician profile.'}, status=status.HTTP_403_FORBIDDEN)
        if physician_id != self_physician.id:
            return Response({'detail': 'You do not have permission to modify requests for this physician.'}, status=status.HTTP_403_FORBIDDEN)
        physician = self_physician
        if not _working_request_physicians(block).filter(id=physician.id).exists():
            return Response(
                {'detail': 'You do not have working access to this Schedule Block domain.'},
                status=status.HTTP_403_FORBIDDEN,
            )
    policy = _get_request_policy(physician, can_manage, block.domain)

    parsed_date = _parse_request_date(request.data.get('date'))
    if not parsed_date:
        return Response({'date': 'date is required and must be in YYYY-MM-DD format.'}, status=status.HTTP_400_BAD_REQUEST)

    if parsed_date < block.start_date or parsed_date > block.end_date:
        return Response({'date': 'Date must be within the selected Schedule Block range.'}, status=status.HTTP_400_BAD_REQUEST)

    request_scope = str(request.data.get('request_scope') or ScheduleRequest.RequestScope.USER).upper()
    allowed_scopes = {choice[0] for choice in ScheduleRequest.RequestScope.choices}
    if request_scope not in allowed_scopes:
        return Response({'request_scope': 'Invalid request scope.'}, status=status.HTTP_400_BAD_REQUEST)

    if request_scope == ScheduleRequest.RequestScope.ADMIN and not can_manage:
        return Response({'detail': 'Only admin/scheduler users can create admin requests.'}, status=status.HTTP_403_FORBIDDEN)

    existing_request = ScheduleRequest.objects.filter(
        schedule_block=block,
        physician=physician,
        date=parsed_date,
        request_scope=request_scope,
    ).first()
    if (
        existing_request
        and existing_request.weight == ScheduleRequest.Weight.FIXED
        and not can_manage_fixed
    ):
        return Response(
            {'detail': 'Fixed request management permission is required.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    request_type = str(request.data.get('request_type') or '').upper()
    if request_type == 'NONE':
        deleted, _ = ScheduleRequest.objects.filter(id=getattr(existing_request, 'id', None)).delete()
        if deleted:
            _mark_request_block_scores_stale(block)
        return Response({'deleted': bool(deleted)})

    if (
        request_scope == ScheduleRequest.RequestScope.USER
        and _user_request_date_is_blocked(block, parsed_date)
    ):
        return Response(
            {'date': 'User-submitted requests are blocked on this date.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not can_manage and request_type not in policy['allowed_request_types']:
        return Response(
            {'request_type': 'This request type is not allowed by your contract.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    weight = str(request.data.get('weight') or '').upper()
    if weight == ScheduleRequest.Weight.FIXED:
        if request_scope != ScheduleRequest.RequestScope.ADMIN:
            return Response(
                {'weight': 'Fixed priority is only available for Admin requests.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_manage_fixed:
            return Response(
                {'detail': 'Fixed request management permission is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

    raw_shift_template_ids = request.data.get('shift_template_ids') or []
    if not isinstance(raw_shift_template_ids, list):
        return Response({'shift_template_ids': 'shift_template_ids must be an array of ids.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        shift_template_ids = sorted({int(template_id) for template_id in raw_shift_template_ids})
    except (TypeError, ValueError):
        return Response({'shift_template_ids': 'shift_template_ids must contain only integer ids.'}, status=status.HTTP_400_BAD_REQUEST)

    eligible_templates = _get_eligible_shift_templates(
        policy['eligible_facility_ids'],
        block.domain_id,
    )
    eligible_template_ids = {template.id for template in eligible_templates}
    day_name = parsed_date.strftime('%A')
    available_templates = [
        template
        for template in eligible_templates
        if template.occurs_on(parsed_date)
    ]
    available_template_ids = {template.id for template in available_templates}

    payload_error = _validate_request_payload(
        request_type,
        weight,
        shift_template_ids,
        available_template_ids,
        eligible_template_ids,
    )
    if payload_error:
        return Response(payload_error, status=status.HTTP_400_BAD_REQUEST)

    selected_templates = [
        template for template in eligible_templates if template.id in shift_template_ids
    ]
    applicable_selected_templates = [
        template for template in available_templates if template.id in shift_template_ids
    ]
    limit_error = _prospective_request_limit_error(
        block,
        physician,
        policy,
        parsed_date,
        request_type,
        weight,
        applicable_selected_templates,
        request_scope,
        [existing_request.id] if existing_request else None,
    )
    if limit_error:
        return Response(limit_error, status=status.HTTP_400_BAD_REQUEST)

    schedule_request, _ = ScheduleRequest.objects.get_or_create(
        schedule_block=block,
        physician=physician,
        date=parsed_date,
        request_scope=request_scope,
        defaults={
            'request_type': request_type,
            'weight': weight,
            'created_by': request.user,
        },
    )

    schedule_request.request_type = request_type
    schedule_request.weight = weight
    schedule_request.created_by = request.user
    schedule_request.save()

    if shift_template_ids:
        schedule_request.shift_templates.set(ShiftTemplate.objects.filter(id__in=shift_template_ids))
    else:
        schedule_request.shift_templates.clear()

    _mark_request_block_scores_stale(block)
    return Response(ScheduleRequestSerializer(schedule_request).data)


@api_view(['GET', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_request_detail(request, block_id, request_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    schedule_request = get_object_or_404(
        ScheduleRequest.objects.select_related('physician__user').prefetch_related('shift_templates__facility'),
        id=request_id,
        schedule_block=block,
        date__gte=block.start_date,
        date__lte=block.end_date,
    )

    can_manage = _can_manage_requests(request.user, block.domain)
    can_submit_own = _can_submit_own_requests(request.user, block.domain)
    if not can_manage and not can_submit_own:
        return Response(
            {'detail': 'Schedule request access is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    self_physician = _resolve_self_physician(request.user)
    if not can_manage and (
        self_physician is None
        or schedule_request.physician_id != self_physician.id
        or schedule_request.request_scope != ScheduleRequest.RequestScope.USER
    ):
        return Response({'detail': 'You do not have permission to access this request.'}, status=status.HTTP_403_FORBIDDEN)

    if request.method == 'GET':
        return Response(ScheduleRequestSerializer(schedule_request).data)

    if (
        schedule_request.weight == ScheduleRequest.Weight.FIXED
        and not _can_manage_fixed_requests(request.user, block.domain)
    ):
        return Response(
            {'detail': 'Fixed request management permission is required.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if not can_manage and not can_submit_own:
        return Response(
            {'detail': 'Request submission permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if not can_manage and not _request_window_is_open(block):
        return Response(
            {'detail': 'The request window for this Schedule Block is not open.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if not _editable_request_status(block):
        return Response(
            {'detail': 'Requests can only be removed from PRE_BUILD or BUILD Schedule Blocks.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    schedule_request.delete()
    _mark_request_block_scores_stale(block)
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_clear_requests(request, block_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    if not _can_manage_requests(request.user, block.domain):
        return Response(
            {'detail': 'Only admin/scheduler users can clear Schedule Block requests.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if not _editable_request_status(block):
        return Response(
            {'detail': 'Requests can only be cleared from PRE_BUILD or BUILD Schedule Blocks.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    request_scope = str(request.data.get('request_scope') or '').upper()
    if request_scope not in {
        ScheduleRequest.RequestScope.USER,
        ScheduleRequest.RequestScope.ADMIN,
    }:
        return Response(
            {'request_scope': 'request_scope must be USER or ADMIN.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    requests_to_delete = ScheduleRequest.objects.filter(
        schedule_block=block,
        request_scope=request_scope,
    )
    if (
        requests_to_delete.filter(weight=ScheduleRequest.Weight.FIXED).exists()
        and not _can_manage_fixed_requests(request.user, block.domain)
    ):
        return Response(
            {'detail': 'Fixed request management permission is required.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    deleted_count, _ = requests_to_delete.delete()
    if deleted_count:
        _mark_request_block_scores_stale(block)
    return Response({'deleted_count': deleted_count, 'request_scope': request_scope})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@transaction.atomic
def schedule_block_bulk_requests(request, block_id):
    block = get_object_or_404(ScheduleBlock, id=block_id)
    if not _editable_request_status(block):
        return Response(
            {'detail': 'Bulk requests can only be entered for PRE_BUILD or BUILD Schedule Blocks.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    can_manage = _can_manage_requests(request.user, block.domain)
    can_manage_fixed = _can_manage_fixed_requests(request.user, block.domain)
    self_physician = _resolve_self_physician(request.user)
    if not can_manage and not has_permission(request.user, 'submit_own_requests', domain=block.domain):
        return Response(
            {'detail': 'Request submission permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not can_manage and not _request_window_is_open(block):
        return Response(
            {'detail': 'The request window for this Schedule Block is not open.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    request_scope = str(request.data.get('request_scope') or ScheduleRequest.RequestScope.USER).upper()
    allowed_scopes = {choice[0] for choice in ScheduleRequest.RequestScope.choices}
    if request_scope not in allowed_scopes:
        return Response({'request_scope': 'Invalid request scope.'}, status=status.HTTP_400_BAD_REQUEST)
    if request_scope == ScheduleRequest.RequestScope.ADMIN and not can_manage:
        return Response({'detail': 'Only admin/scheduler users can create admin requests.'}, status=status.HTTP_403_FORBIDDEN)

    request_type = str(request.data.get('request_type') or '').upper()
    if request_type == 'NONE':
        return Response({'request_type': 'Bulk action does not support NONE.'}, status=status.HTTP_400_BAD_REQUEST)

    weight = str(request.data.get('weight') or '').upper()
    if weight == ScheduleRequest.Weight.FIXED:
        if request_scope != ScheduleRequest.RequestScope.ADMIN:
            return Response(
                {'weight': 'Fixed priority is only available for Admin requests.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not can_manage_fixed:
            return Response(
                {'detail': 'Fixed request management permission is required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

    preview_only = bool(request.data.get('preview_only', False))
    acknowledge_duplicates = bool(request.data.get('acknowledge_duplicates', False))

    physician_ids = request.data.get('physician_ids') or []
    if not isinstance(physician_ids, list):
        return Response({'physician_ids': 'physician_ids must be an array.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        individual_physician_ids = sorted({int(physician_id) for physician_id in physician_ids})
    except (TypeError, ValueError):
        return Response({'physician_ids': 'physician_ids must contain only integer ids.'}, status=status.HTTP_400_BAD_REQUEST)

    raw_group_ids = request.data.get('group_ids') or []
    if not isinstance(raw_group_ids, list):
        return Response({'group_ids': 'group_ids must be an array.'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        group_ids = sorted({int(group_id) for group_id in raw_group_ids})
    except (TypeError, ValueError):
        return Response({'group_ids': 'group_ids must contain only integer ids.'}, status=status.HTTP_400_BAD_REQUEST)
    if group_ids and not can_manage:
        return Response(
            {'detail': 'Only admin/scheduler users can use saved request groups.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not individual_physician_ids and not group_ids:
        return Response(
            {'physician_ids': 'Select one or more physicians or request groups.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    group_query = ScheduleRequestGroup.objects.filter(
        domain=block.domain,
        id__in=group_ids,
    ).prefetch_related(
        'memberships__domain_membership__user__physician',
        'memberships__domain_membership__role_template',
    )
    if not preview_only:
        group_query = group_query.select_for_update()
    selected_groups = list(group_query.order_by('normalized_name', 'id'))
    if len(selected_groups) != len(group_ids):
        return Response(
            {'group_ids': 'One or more selected request groups are unavailable in this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    attention_groups = [group.name for group in selected_groups if group.needs_attention or not group.memberships.exists()]
    if attention_groups:
        return Response(
            {'group_ids': f'Fix or delete these empty groups before continuing: {", ".join(attention_groups)}.'},
            status=status.HTTP_409_CONFLICT,
        )
    expected_revisions = request.data.get('group_revisions') or {}
    if not isinstance(expected_revisions, dict):
        return Response({'group_revisions': 'group_revisions must be an object.'}, status=status.HTTP_400_BAD_REQUEST)
    if not preview_only:
        changed_groups = [
            group.name for group in selected_groups
            if str(expected_revisions.get(str(group.id), expected_revisions.get(group.id, ''))) != str(group.revision)
        ]
        if changed_groups:
            return Response(
                {
                    'detail': 'One or more selected groups changed after review. Refresh and review again.',
                    'stale_groups': changed_groups,
                },
                status=status.HTTP_409_CONFLICT,
            )

    eligible_physicians = list(_working_request_physicians(block))
    eligible_by_id = {physician.id: physician for physician in eligible_physicians}
    invalid_individual_ids = [
        physician_id for physician_id in individual_physician_ids
        if physician_id not in eligible_by_id
    ]
    if not can_manage:
        if self_physician is None:
            return Response({'detail': 'Authenticated user is not linked to a physician profile.'}, status=status.HTTP_403_FORBIDDEN)
        if individual_physician_ids != [self_physician.id] or group_ids:
            return Response(
                {'detail': 'You do not have permission to modify requests for another user.'},
                status=status.HTTP_403_FORBIDDEN,
            )
    if invalid_individual_ids:
        return Response(
            {'physician_ids': 'One or more individually selected users do not have working access to this Schedule Block domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    expanded_physician_ids = set(individual_physician_ids)
    excluded_users = []
    excluded_keys = set()
    for group in selected_groups:
        payload = _request_group_payload(group, block)
        for member in payload['members']:
            physician_id = member['physician_id']
            if member['eligible'] and physician_id is not None:
                expanded_physician_ids.add(physician_id)
                continue
            key = (group.id, member['domain_membership_id'])
            if key not in excluded_keys:
                excluded_keys.add(key)
                excluded_users.append({
                    'group_id': group.id,
                    'group_name': group.name,
                    'name': member['name'],
                    'reason': member['excluded_reason'] or 'Not currently eligible',
                })
    physician_ids = sorted(expanded_physician_ids)
    if not physician_ids:
        return Response(
            {'physician_ids': 'No eligible recipients remain in the current selection.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not can_manage:
        if physician_ids != [self_physician.id]:
            return Response(
                {'detail': 'You do not have permission to modify requests for another user.'},
                status=status.HTTP_403_FORBIDDEN,
            )

    physicians = [eligible_by_id[physician_id] for physician_id in physician_ids]

    raw_dates = request.data.get('dates') or []
    if not isinstance(raw_dates, list) or not raw_dates:
        return Response({'dates': 'Select one or more dates.'}, status=status.HTTP_400_BAD_REQUEST)

    parsed_dates = []
    for raw_date in raw_dates:
        parsed_date = _parse_request_date(raw_date)
        if not parsed_date:
            return Response({'dates': 'All dates must be in YYYY-MM-DD format.'}, status=status.HTTP_400_BAD_REQUEST)
        if parsed_date < block.start_date or parsed_date > block.end_date:
            return Response({'dates': 'All dates must be within the selected Schedule Block range.'}, status=status.HTTP_400_BAD_REQUEST)
        parsed_dates.append(parsed_date)

    parsed_dates = sorted(set(parsed_dates))

    if request_scope == ScheduleRequest.RequestScope.USER:
        blocked_dates = _user_request_blocked_dates(block).intersection(parsed_dates)
        if blocked_dates:
            blocked_labels = ', '.join(value.isoformat() for value in sorted(blocked_dates))
            return Response(
                {'dates': f'User-submitted requests are blocked on: {blocked_labels}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    if (
        not can_manage_fixed
        and ScheduleRequest.objects.filter(
            schedule_block=block,
            physician_id__in=physician_ids,
            date__in=parsed_dates,
            request_scope=request_scope,
            weight=ScheduleRequest.Weight.FIXED,
        ).exists()
    ):
        return Response(
            {'detail': 'Fixed request management permission is required.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    raw_shift_template_ids = request.data.get('shift_template_ids') or []
    if not isinstance(raw_shift_template_ids, list):
        return Response({'shift_template_ids': 'shift_template_ids must be an array of ids.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        shift_template_ids = sorted({int(template_id) for template_id in raw_shift_template_ids})
    except (TypeError, ValueError):
        return Response({'shift_template_ids': 'shift_template_ids must contain only integer ids.'}, status=status.HTTP_400_BAD_REQUEST)

    existing_query = ScheduleRequest.objects.filter(
        schedule_block=block,
        physician_id__in=physician_ids,
        date__in=parsed_dates,
        request_scope=request_scope,
    ).select_related('physician__user')
    if not preview_only:
        existing_query = existing_query.select_for_update()
    existing_requests = list(existing_query)
    duplicate_requests = [
        {
            'request_id': item.id,
            'physician_id': item.physician_id,
            'physician_name': _serialize_physician_choice(item.physician)['name'],
            'date': item.date.isoformat(),
            'request_scope': item.request_scope,
            'request_type': item.request_type,
            'weight': item.weight,
        }
        for item in existing_requests
    ]

    plans = {}
    skipped_requests = []
    validation_conflicts = []
    for physician in physicians:
        policy = _get_request_policy(physician, can_manage=can_manage, domain=block.domain)
        if not can_manage and request_type not in policy['allowed_request_types']:
            return Response(
                {'request_type': 'This request type is not allowed by your contract.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        eligible_templates = _get_eligible_shift_templates(
            policy['eligible_facility_ids'],
            block.domain_id,
        )
        eligible_template_ids = {template.id for template in eligible_templates}
        selected_eligible_templates = [
            template for template in eligible_templates if template.id in shift_template_ids
        ]
        existing_target_ids = list(
            ScheduleRequest.objects.filter(
                schedule_block=block,
                physician=physician,
                date__in=parsed_dates,
                request_scope=request_scope,
            ).values_list('id', flat=True)
        )
        projected_counters = _build_request_counters(
            block,
            physician,
            policy,
            existing_target_ids if request_scope == ScheduleRequest.RequestScope.USER else None,
        )

        for parsed_date in parsed_dates:
            day_name = parsed_date.strftime('%A')
            available_templates = [
                template
                for template in eligible_templates
                if template.occurs_on(parsed_date)
            ]
            available_template_ids = {template.id for template in available_templates}
            applicable_selected_templates = [
                template
                for template in selected_eligible_templates
                if template.id in available_template_ids
            ]
            applicable_template_ids = [template.id for template in applicable_selected_templates]
            payload_error = _validate_request_payload(
                request_type,
                weight,
                applicable_template_ids,
                available_template_ids,
                eligible_template_ids,
            )
            if payload_error:
                skipped_requests.append({
                    'physician_id': physician.id,
                    'physician_name': _serialize_physician_choice(physician)['name'],
                    'date': parsed_date.isoformat(),
                    'message': next(iter(payload_error.values())),
                })
                continue

            # Validate the request against templates that occur on this date,
            # but retain the recipient's complete eligible Shift Off selection.
            # The saved request then preserves the scheduler's intended set
            # across a multi-date bulk operation.
            plans[(physician.id, parsed_date)] = selected_eligible_templates

            if request_scope != ScheduleRequest.RequestScope.USER:
                continue

            increments = _request_counter_increments(
                parsed_date,
                request_type,
                weight,
                applicable_selected_templates,
                policy,
            )
            for key, increment in increments.items():
                if not increment:
                    continue
                counter = projected_counters[key]
                if not counter['unlimited'] and counter['limit'] is not None:
                    if counter['used'] + increment > counter['limit']:
                        validation_conflicts.append({
                            'physician_id': physician.id,
                            'physician_name': _serialize_physician_choice(physician)['name'],
                            'date': parsed_date.isoformat(),
                            'message': f'{key.title()} request limit of {counter["limit"]} would be exceeded.',
                        })
                counter['used'] += increment

    valid_plan_keys = set(plans)
    duplicate_requests = [
        item
        for item in duplicate_requests
        if (item['physician_id'], date_type.fromisoformat(item['date'])) in valid_plan_keys
    ]
    planned_physician_ids = {physician_id for physician_id, _ in valid_plan_keys}
    planned_physicians = [
        physician for physician in physicians if physician.id in planned_physician_ids
    ]
    preview_payload = {
        'can_save': bool(plans) and not validation_conflicts,
        'selected_groups': [
            {'id': group.id, 'name': group.name, 'revision': group.revision}
            for group in selected_groups
        ],
        'group_revisions': {str(group.id): group.revision for group in selected_groups},
        'individual_recipient_count': len(individual_physician_ids),
        'recipient_count': len(planned_physicians),
        'recipients': [_serialize_physician_choice(physician) for physician in planned_physicians],
        'excluded_users': excluded_users,
        'dates': [parsed_date.isoformat() for parsed_date in parsed_dates],
        'date_count': len(parsed_dates),
        'request_count': len(plans),
        'request_scope': request_scope,
        'request_type': request_type,
        'weight': weight,
        'duplicate_requests': duplicate_requests,
        'skipped_requests': skipped_requests,
        'validation_conflicts': validation_conflicts,
    }
    if preview_only:
        return Response(preview_payload)
    if validation_conflicts:
        conflict_response = {
            'detail': 'Resolve all request conflicts before saving.',
            **preview_payload,
        }
        request_limit_conflict = next(
            (
                conflict['message']
                for conflict in validation_conflicts
                if 'request limit' in conflict['message'].lower()
            ),
            None,
        )
        if request_limit_conflict:
            conflict_response['request_limit'] = request_limit_conflict
        return Response(
            conflict_response,
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not plans:
        return Response(
            {
                'detail': 'None of the selected users are eligible for the selected shifts and dates.',
                **preview_payload,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if duplicate_requests and can_manage and not acknowledge_duplicates:
        return Response(
            {
                'detail': 'Same-mode requests already exist. Review and explicitly confirm before replacing them.',
                'requires_duplicate_confirmation': True,
                **preview_payload,
            },
            status=status.HTTP_409_CONFLICT,
        )

    saved_count = 0
    operation = None
    if selected_groups:
        operation = ScheduleRequestBulkOperation.objects.create(
            schedule_block=block,
            request_scope=request_scope,
            request_type=request_type,
            weight=weight,
            group_snapshot=preview_payload['selected_groups'],
            recipient_snapshot=preview_payload['recipients'],
            dates=preview_payload['dates'],
            created_by=request.user,
            expires_after=max(parsed_dates),
        )
    operation_items = []
    physician_by_id = {physician.id: physician for physician in physicians}
    for (physician_id, parsed_date), selected_templates in plans.items():
        physician = physician_by_id[physician_id]
        schedule_request, _ = ScheduleRequest.objects.get_or_create(
            schedule_block=block,
            physician=physician,
            date=parsed_date,
            request_scope=request_scope,
            defaults={
                'request_type': request_type,
                'weight': weight,
                'created_by': request.user,
            },
        )
        schedule_request.request_type = request_type
        schedule_request.weight = weight
        schedule_request.created_by = request.user
        schedule_request.save()
        if selected_templates:
            schedule_request.shift_templates.set(selected_templates)
        else:
            schedule_request.shift_templates.clear()
        if operation is not None:
            operation_items.append(ScheduleRequestBulkOperationItem(
                operation=operation,
                schedule_request=schedule_request,
                physician=physician,
                physician_name=_serialize_physician_choice(physician)['name'],
                date=parsed_date,
            ))
        saved_count += 1
    if operation_items:
        ScheduleRequestBulkOperationItem.objects.bulk_create(operation_items)
    _mark_request_block_scores_stale(block)

    return Response({
        'saved_count': saved_count,
        'skipped_requests': skipped_requests,
        'request_scope': request_scope,
        'audit_operation_id': operation.id if operation else None,
    })


def _build_workspace_forbidden_response():
    return Response(
        {'detail': 'Only admin/scheduler users can manage the Schedule Build Workspace.'},
        status=status.HTTP_403_FORBIDDEN,
    )


def _schedule_version_queryset(block):
    return (
        ScheduleVersion.objects.filter(schedule_block=block, domain=block.domain)
        .select_related('domain', 'published_optimizer_run')
    )


def _active_optimizer_run(version):
    return get_active_optimizer_run(version)


def _mark_schedule_score_stale(version, viewed_run=None):
    ScheduleVersion.objects.filter(id=version.id).update(score_is_stale=True)
    if viewed_run is not None:
        OptimizerRun.objects.filter(id=viewed_run.id).update(score_is_stale=True)


def _cleanup_stale_optimizer_runs(version):
    # A control row means the background worker owns this run. Do not attempt
    # to update the same OptimizerRun row while optimize_schedule_version holds
    # its transaction lock: that made the build workspace wait indefinitely
    # when a search overran. The enqueue path separately removes controls older
    # than 15 minutes before deciding whether a new run may start.
    controlled_run_ids = OptimizerControl.objects.filter(
        schedule_version=version,
        optimizer_run_id__isnull=False,
    ).values_list('optimizer_run_id', flat=True)
    stale_before = timezone.now() - timedelta(minutes=STALE_OPTIMIZER_RUN_MINUTES)
    stale_runs = OptimizerRun.objects.filter(
        schedule_version=version,
        status=OptimizerRun.Status.RUNNING,
        created_at__lt=stale_before,
    ).exclude(id__in=controlled_run_ids)
    stale_count = stale_runs.count()
    if stale_count:
        stale_runs.update(
            status=OptimizerRun.Status.FAILED,
            is_active=False,
            notes='Optimizer marked failed after exceeding stale running threshold.',
        )
    return stale_count


def _optimizer_concurrency_limit():
    return max(
        1,
        int(getattr(settings, 'OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION', 1)),
    )


def _running_optimizer_runs(version):
    _cleanup_stale_optimizer_runs(version)
    return version.optimizer_runs.filter(
        status=OptimizerRun.Status.RUNNING,
    ).order_by('run_number')


def _optimizer_capacity(version):
    running_runs = _running_optimizer_runs(version)
    running_count = running_runs.count()
    concurrency_limit = _optimizer_concurrency_limit()
    protected_source_run_ids = list(
        OptimizerControl.objects.filter(
            schedule_version=version,
            optimizer_run__status=OptimizerRun.Status.RUNNING,
            source_run_id__isnull=False,
        ).values_list('source_run_id', flat=True).distinct()
    )
    return {
        'limit': concurrency_limit,
        'running_count': running_count,
        'available_slots': max(0, concurrency_limit - running_count),
        'running_run_ids': list(running_runs.values_list('id', flat=True)),
        'protected_source_run_ids': protected_source_run_ids,
    }


def _blocking_optimizer_run(version):
    _cleanup_stale_optimizer_runs(version)
    return version.optimizer_runs.filter(status=OptimizerRun.Status.RUNNING).order_by('-run_number').first()


def _default_optimizer_run(version):
    _cleanup_stale_optimizer_runs(version)
    active_run = _active_optimizer_run(version)
    if active_run is not None:
        return active_run
    return version.optimizer_runs.filter(
        status=OptimizerRun.Status.COMPLETED,
        is_internal_lane=False,
    ).order_by('-run_number').first()


def _get_optimizer_run_for_version(version, run_id):
    return get_viewed_optimizer_run(version, run_id)


def _requested_editable_run(request, version):
    requested_id = request.data.get('optimizer_run_id') or request.query_params.get('optimizer_run_id')
    context = resolve_build_workspace_run_context(version, requested_id)
    if requested_id not in (None, '') and (
        context.viewed_run is None or str(context.viewed_run.id) != str(requested_id)
    ):
        return None, Response({'detail': 'The viewed optimizer run was not found.'}, status=status.HTTP_400_BAD_REQUEST)
    if context.viewed_run is not None and not context.viewed_run_is_editable:
        return None, Response({'detail': 'Manual edits apply only to the viewed active run.'}, status=status.HTTP_409_CONFLICT)
    return context.viewed_run, None


def _ensure_manual_edit_snapshot(optimizer_run):
    """Preserve a run before its first manual assignment edit."""
    if optimizer_run is None or optimizer_run.manual_edit_snapshot:
        return
    assignments = ScheduleShiftAssignment.objects.filter(
        optimizer_run=optimizer_run,
        shift_instance__schedule_version=optimizer_run.schedule_version,
    ).values(
        'shift_instance_id', 'physician_id', 'created_by_id',
        'assignment_source', 'is_locked',
    )
    optimizer_run.manual_edit_snapshot = {
        'assignments': list(assignments),
        'locked_open_shift_instance_ids': list(
            optimizer_run.locked_open_shift_instance_ids or []
        ),
        'initial_score': (
            str(optimizer_run.initial_score)
            if optimizer_run.initial_score is not None else None
        ),
        'final_score': (
            str(optimizer_run.final_score)
            if optimizer_run.final_score is not None else None
        ),
        'score_breakdown': copy.deepcopy(optimizer_run.score_breakdown or {}),
        'optimizer_summary': copy.deepcopy(optimizer_run.optimizer_summary or {}),
        'optimizer_debug': copy.deepcopy(optimizer_run.optimizer_debug or {}),
        'notes': optimizer_run.notes,
        'score_is_stale': optimizer_run.score_is_stale,
    }
    optimizer_run.save(update_fields=['manual_edit_snapshot'])


def _restore_run_from_manual_edit_snapshot(optimizer_run, snapshot):
    ScheduleShiftAssignment.objects.filter(
        optimizer_run=optimizer_run,
        shift_instance__schedule_version=optimizer_run.schedule_version,
    ).delete()
    ScheduleShiftAssignment.objects.bulk_create([
        ScheduleShiftAssignment(
            shift_instance_id=row['shift_instance_id'],
            physician_id=row['physician_id'],
            created_by_id=row.get('created_by_id'),
            assignment_source=row['assignment_source'],
            optimizer_run=optimizer_run,
            is_locked=bool(row.get('is_locked', False)),
        )
        for row in snapshot.get('assignments', [])
    ])
    optimizer_run.initial_score = snapshot.get('initial_score')
    optimizer_run.final_score = snapshot.get('final_score')
    optimizer_run.score_breakdown = snapshot.get('score_breakdown', {})
    optimizer_run.optimizer_summary = snapshot.get('optimizer_summary', {})
    optimizer_run.optimizer_debug = snapshot.get('optimizer_debug', {})
    optimizer_run.notes = snapshot.get('notes', '')
    optimizer_run.score_is_stale = bool(snapshot.get('score_is_stale', False))
    optimizer_run.locked_open_shift_instance_ids = snapshot.get(
        'locked_open_shift_instance_ids', []
    )
    optimizer_run.manual_edit_snapshot = {}
    optimizer_run.save(update_fields=[
        'initial_score', 'final_score', 'score_breakdown', 'optimizer_summary',
        'optimizer_debug', 'notes', 'score_is_stale',
        'locked_open_shift_instance_ids', 'manual_edit_snapshot',
    ])


def _set_active_run_locked_open(instance, is_locked_open):
    active_run = _active_optimizer_run(instance.schedule_version)
    if active_run is None:
        return
    locked_ids = set(active_run.locked_open_shift_instance_ids or [])
    if is_locked_open:
        locked_ids.add(instance.id)
    else:
        locked_ids.discard(instance.id)
    active_run.locked_open_shift_instance_ids = sorted(locked_ids)
    active_run.save(update_fields=['locked_open_shift_instance_ids'])


def _mark_contract_domain_scores_stale(contract):
    editable_versions = ScheduleVersion.objects.filter(
        domain=contract.domain,
        schedule_block__published_at__isnull=True,
    )
    editable_versions.update(score_is_stale=True)
    OptimizerRun.objects.filter(schedule_version__in=editable_versions).update(score_is_stale=True)


def _shift_instance_queryset(version, optimizer_run=None):
    visible_assignments = (
        ScheduleShiftAssignment.objects
        .filter(visible_assignment_filter(optimizer_run))
        .select_related('physician__user')
        .order_by('physician__user__last_name', 'physician__user__first_name', 'id')
    )
    return (
        ScheduleShiftInstance.objects.filter(schedule_version=version)
        .filter(
            date__gte=version.schedule_block.start_date,
            date__lte=version.schedule_block.end_date,
        )
        .select_related('facility', 'shift_template__facility')
        .prefetch_related(Prefetch(
            'assignments', queryset=visible_assignments,
            to_attr='visible_assignments_cached',
        ))
    )


def _shift_generation_required(block, version):
    if version is None:
        return True
    templates = list(
        ShiftTemplate.objects.filter(active=True, facility__active=True, domain=version.domain)
        .select_related('facility')
        .order_by(*SHIFT_TEMPLATE_DISPLAY_ORDER)
    )
    current_fingerprint = _shift_template_fingerprint(block, templates)
    if version.shift_template_fingerprint != current_fingerprint:
        return True
    return not version.shift_instances.filter(
        date__gte=block.start_date,
        date__lte=block.end_date,
    ).exists()


def _workload_feasibility_payload(version, optimizer_run=None):
    feasibility_report = build_workload_feasibility(
        version, optimizer_run, include_individual_diagnostics=False,
    )
    payload = {
        **feasibility_report['aggregate_feasibility'],
        'total_generated_shift_instances': feasibility_report['schedule_block'][
            'total_generated_shift_instances'
        ],
    }
    payload['night_feasibility'] = feasibility_report['night_feasibility']
    payload['request_off_feasibility'] = feasibility_report['request_off_feasibility']
    payload['weekend_feasibility'] = feasibility_report['weekend_feasibility']
    return payload


def _facility_timezone(facility):
    try:
        return ZoneInfo(facility.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return datetime_timezone.utc


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_build_context(request, block_id):
    block = get_object_or_404(
        ScheduleBlock.objects.select_related('domain__region', 'preview_optimizer_run'),
        id=block_id,
    )
    can_manage = _can_manage_build_workspace(request.user, block.domain)
    can_view_preview = has_permission(request.user, 'view_preview', domain=block.domain)
    if not can_manage and not (
        block.build_status == ScheduleBlock.BuildStatus.PREVIEW and can_view_preview
    ):
        return _build_workspace_forbidden_response()
    pending_shift_changes = _pending_shift_change_payload(block) if can_manage else []
    if pending_shift_changes:
        return Response({
            'schedule_block': ScheduleBlockSerializer(block).data,
            'can_manage_build_workspace': can_manage,
            'can_view_preview': can_view_preview,
            'can_publish_schedule': False,
            'default_optimizer_engine': settings.ATLAS_DEFAULT_OPTIMIZER_ENGINE,
            'atlas_v2_enabled': bool(getattr(settings, 'ATLAS_V2_ENABLED', False)),
            'atlas_v2_test_enabled': bool(getattr(settings, 'ATLAS_V2_ENABLED', False)),
            'domains': [{
                'id': block.domain_id,
                'name': block.domain.name,
                'region': block.domain.region_id,
                'region_name': block.domain.region.name,
            }],
            'entry_blocked_by_shift_changes': True,
            'pending_shift_changes': pending_shift_changes,
            'versions': [],
            'selected_version': None,
            'shift_generation_required': False,
            'optimizer_summary': None,
            'optimizer_runs': [],
            'selected_optimizer_run': None,
            'shift_instances': [],
            'workload_feasibility': None,
        })
    versions = _schedule_version_queryset(block)
    selected_version = None

    version_id = request.query_params.get('version_id')
    if version_id:
        try:
            version_id = int(version_id)
        except (TypeError, ValueError):
            return Response(
                {'version_id': 'version_id must be a valid integer.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        selected_version = get_object_or_404(versions, id=version_id)
    else:
        selected_version = versions.filter(status=ScheduleVersion.Status.BUILD).first() or versions.first()

    optimizer_run_id = request.query_params.get('optimizer_run_id')
    if (
        block.build_status == ScheduleBlock.BuildStatus.PREVIEW
        and block.preview_optimizer_run_id
        and (not optimizer_run_id or not can_manage)
    ):
        optimizer_run_id = str(block.preview_optimizer_run_id)
    if optimizer_run_id and not version_id:
        requested_optimizer_run = OptimizerRun.objects.filter(
            id=optimizer_run_id,
            schedule_version__schedule_block=block,
            schedule_version__domain=block.domain,
        ).select_related('schedule_version').first()
        if requested_optimizer_run is not None:
            selected_version = requested_optimizer_run.schedule_version

    if selected_version:
        _cleanup_stale_optimizer_runs(selected_version)
    run_context = resolve_build_workspace_run_context(selected_version, optimizer_run_id) if selected_version else None
    selected_optimizer_run = run_context.viewed_run if run_context else None
    optimizer_summary = None
    if selected_optimizer_run:
        optimizer_summary = selected_optimizer_run.optimizer_summary or None
    elif selected_version:
        optimizer_summary = selected_version.optimizer_summary or None
    shift_instances = (
        ScheduleShiftInstanceSerializer(
            _shift_instance_queryset(selected_version, selected_optimizer_run),
            many=True,
            context={'optimizer_run_id': selected_optimizer_run.id if selected_optimizer_run else None, 'viewed_run': selected_optimizer_run},
        ).data
        if selected_version
        else []
    )
    workload_feasibility = None
    include_workload_feasibility = request.query_params.get(
        'include_workload_feasibility', 'true',
    ).lower() not in {'0', 'false', 'no'}
    if (
        selected_version
        and block.published_at is None
        and include_workload_feasibility
    ):
        workload_feasibility = _workload_feasibility_payload(
            selected_version, selected_optimizer_run,
        )

    return Response(
        {
            'schedule_block': ScheduleBlockSerializer(block).data,
            'can_manage_build_workspace': can_manage,
            'can_view_preview': can_view_preview,
            'can_publish_schedule': can_manage and has_permission(
                request.user, 'publish_schedule', domain=block.domain,
            ),
            'default_optimizer_engine': settings.ATLAS_DEFAULT_OPTIMIZER_ENGINE,
            'atlas_v2_enabled': bool(
                getattr(settings, 'ATLAS_V2_ENABLED', False)
            ),
            # Compatibility response field for older open browser sessions.
            'atlas_v2_test_enabled': bool(
                getattr(settings, 'ATLAS_V2_ENABLED', False)
            ),
            'domains': [
                {
                    'id': block.domain_id,
                    'name': block.domain.name,
                    'region': block.domain.region_id,
                    'region_name': block.domain.region.name,
                }
            ],
            'versions': ScheduleVersionWorkspaceSerializer(versions, many=True).data,
            'selected_version': (
                ScheduleVersionWorkspaceSerializer(selected_version).data
                if selected_version
                else None
            ),
            'shift_generation_required': _shift_generation_required(
                block, selected_version,
            ),
            'entry_blocked_by_shift_changes': False,
            'pending_shift_changes': [],
            'optimizer_summary': (
                optimizer_summary
            ),
            'optimizer_runs': (
                OptimizerRunHistorySerializer(
                    selected_version.optimizer_runs
                    .filter(
                        Q(is_internal_lane=False)
                        | Q(status=OptimizerRun.Status.RUNNING)
                    )
                    .select_related('copied_from_run', 'control', 'schedule_version', 'created_by')
                    .annotate(runtime_seconds_value=Cast('optimizer_summary__runtime_seconds', FloatField()))
                    .defer('optimizer_summary', 'optimizer_debug', 'score_breakdown')
                    .order_by('-run_number'),
                    many=True,
                ).data
                if selected_version
                else []
            ),
            'selected_optimizer_run': (
                OptimizerRunHistorySerializer(selected_optimizer_run).data
                if selected_optimizer_run
                else None
            ),
            'run_state': serialize_run_state(run_context) if run_context else {
                'viewed_run_id': None, 'active_run_id': None,
                'viewed_run_is_editable': False, 'viewed_run_can_activate': False,
                'viewed_run_can_copy': False, 'viewed_run_can_be_optimizer_source': False,
            },
            'optimizer_capacity': (
                _optimizer_capacity(selected_version)
                if selected_version
                else {
                    'limit': _optimizer_concurrency_limit(),
                    'running_count': 0,
                    'available_slots': _optimizer_concurrency_limit(),
                    'running_run_ids': [],
                    'protected_source_run_ids': [],
                }
            ),
            'shift_instances': shift_instances,
            'workload_feasibility': workload_feasibility,
        }
    )


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_workload_feasibility(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    requested_run_id = request.query_params.get('optimizer_run_id')
    optimizer_run = get_viewed_optimizer_run(version, requested_run_id)
    if requested_run_id not in (None, '') and (
        optimizer_run is None or str(optimizer_run.id) != str(requested_run_id)
    ):
        return Response(
            {'detail': 'The completed optimizer run was not found.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Response(_workload_feasibility_payload(version, optimizer_run))


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_schedule_versions(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()
    return Response(ScheduleVersionSerializer(_schedule_version_queryset(block), many=True).data)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_workload_hour_adjustment(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'), id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if version.status != ScheduleVersion.Status.BUILD:
        return Response({'detail': 'Only a Build schedule version can be adjusted.'}, status=status.HTTP_409_CONFLICT)
    if request.data.get('reset') is True:
        version.workload_hour_overrides = {}
        version.score_is_stale = True
        version.save(update_fields=['workload_hour_overrides', 'score_is_stale', 'updated_at'])
        version.optimizer_runs.update(score_is_stale=True)
        return Response({'detail': 'Schedule Block workload adjustments were reset.'})

    try:
        hours_per_fte = Decimal(str(request.data.get('hours_per_fte')))
    except (InvalidOperation, TypeError):
        return Response({'hours_per_fte': 'Enter a valid number.'}, status=status.HTTP_400_BAD_REQUEST)
    if hours_per_fte <= 0 or hours_per_fte > Decimal('1000'):
        return Response({'hours_per_fte': 'Enter a value greater than 0 and no more than 1000.'}, status=status.HTTP_400_BAD_REQUEST)
    if hours_per_fte != hours_per_fte.to_integral_value():
        return Response({'hours_per_fte': 'Enter a whole number of hours.'}, status=status.HTTP_400_BAD_REQUEST)

    report = build_workload_feasibility(version)
    preview = report['aggregate_feasibility'].get('fte_adjustment_preview')
    if not preview or not preview.get('can_preview'):
        return Response({'detail': 'There is no applicable workload discrepancy to adjust.'}, status=status.HTTP_409_CONFLICT)
    direction = preview['direction']
    overrides = dict(version.workload_hour_overrides or {})
    rows = {row['physician_id']: row for row in report['physicians']}
    for proposal in preview['proposals']:
        row = rows[proposal['physician_id']]
        adjustment = hours_per_fte * Decimal(str(row['fte']))
        minimum = Decimal(str(row['effective_min_hours']))
        maximum = Decimal(str(row['effective_max_hours']))
        if direction == 'increase_maximum':
            maximum += adjustment
        else:
            minimum = max(Decimal('0'), minimum - adjustment)
        overrides[str(row['physician_id'])] = {
            'minimum_hours': str(minimum),
            'maximum_hours': str(maximum),
        }
    version.workload_hour_overrides = overrides
    version.score_is_stale = True
    version.save(update_fields=['workload_hour_overrides', 'score_is_stale', 'updated_at'])
    version.optimizer_runs.update(score_is_stale=True)
    return Response({
        'detail': 'Schedule Block workload limits were adjusted. Permanent Contracts were not changed.',
        'direction': direction,
        'hours_per_fte': float(hours_per_fte),
    })


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_shift_instances(request, block_id, version_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('domain'),
        id=version_id,
        schedule_block=block,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    optimizer_run = _get_optimizer_run_for_version(version, request.query_params.get('optimizer_run_id'))
    return Response(
        ScheduleShiftInstanceSerializer(
            _shift_instance_queryset(version, optimizer_run),
            many=True,
            context={'optimizer_run_id': optimizer_run.id if optimizer_run else None},
        ).data
    )


def _parse_optimizer_seed(request):
    if 'seed' not in request.data or request.data.get('seed') in (None, ''):
        return None, None
    try:
        return int(request.data.get('seed')), None
    except (TypeError, ValueError):
        return None, {'seed': 'seed must be an integer.'}


def _parse_optimizer_max_runtime_seconds(request):
    if 'max_runtime_minutes' not in request.data:
        return None, None
    value = request.data.get('max_runtime_minutes')
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None, {'max_runtime_minutes': 'Maximum runtime must be a whole number of minutes.'}
    if str(value).strip() != str(minutes):
        return None, {'max_runtime_minutes': 'Maximum runtime must be a whole number of minutes.'}
    if not 1 <= minutes <= 240:
        return None, {'max_runtime_minutes': 'Maximum runtime must be between 1 and 240 minutes.'}
    return minutes * 60, None


def _parse_optimizer_focus(request):
    value = request.data.get(
        'optimization_focus', OptimizerRun.OptimizationFocus.STANDARD,
    )
    if value not in OptimizerRun.OptimizationFocus.values:
        return None, {
            'optimization_focus': 'Use STANDARD or DISTRIBUTION.'
        }
    return value, None


def _parse_optimizer_engine(request):
    legacy_v1_enabled = getattr(
        settings, 'ATLAS_LEGACY_V1_LAUNCH_ENABLED', False,
    )
    default_engine = settings.ATLAS_DEFAULT_OPTIMIZER_ENGINE
    if legacy_v1_enabled and not request.data.get('lane_race'):
        default_engine = 'V1'
    value = request.data.get('optimizer_engine', default_engine)
    if value == 'V2_TEST':
        value = 'V2'
    if value == 'V3' and settings.ATLAS_DEFAULT_OPTIMIZER_ENGINE == 'V3':
        return value, None
    if value not in ('V1', 'V2'):
        return None, {'optimizer_engine': 'Select an available optimizer engine.'}
    if value == 'V1' and not legacy_v1_enabled:
        return None, {
            'optimizer_engine': (
                'Atlas V1 is historical and cannot be used for new runs.'
            ),
        }
    return value, None


def _optimizer_start_options(request, version):
    start_mode = request.data.get('start_mode', OptimizerRun.StartMode.FRESH_FILL)
    if start_mode not in OptimizerRun.StartMode.values:
        return None, None, {
            'start_mode': (
                'Use CURRENT_SCHEDULE, ORIGINAL_PUBLISHED_SCHEDULE, or FRESH_FILL.'
            ),
        }
    if start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE:
        run_id = (
            request.data.get('source_run_id')
            or request.data.get('currently_viewed_run_id')
            or request.data.get('optimizer_run_id')
        )
        if run_id in (None, ''):
            default_run = version.published_optimizer_run or _active_optimizer_run(version)
            run_id = default_run.id if default_run is not None else None
        if run_id in (None, ''):
            return None, None, {'source_run_id': 'No current schedule is available.'}
    elif start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE:
        if not version.original_published_snapshot:
            return None, None, {
                'start_mode': 'No original published schedule is available.'
            }
        run_id = None
    else:
        # Fresh Fill does not inherit optimizer assignments from a historical
        # result. The viewed run is accepted only so explicitly locked manual
        # assignments and locked-open shifts remain fixed.
        run_id = request.data.get('currently_viewed_run_id') or request.data.get('optimizer_run_id')
    source_run = None
    if run_id not in (None, ''):
        try:
            source_run = OptimizerRun.objects.get(
                id=int(run_id),
                schedule_version=version,
                status=OptimizerRun.Status.COMPLETED,
                is_internal_lane=False,
            )
        except (TypeError, ValueError, OptimizerRun.DoesNotExist):
            error_field = (
                'source_run_id'
                if start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE
                else 'currently_viewed_run_id'
            )
            return None, None, {error_field: 'Select a completed run in this schedule version.'}
    return start_mode, source_run, None


def _optimizer_authoritative_coverage_preflight(version, start_mode, source_run, *, review_requests=False):
    """Report immutable assignment/request combinations that exceed capacity."""
    instances = list(
        ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            date__gte=version.schedule_block.start_date,
            date__lte=version.schedule_block.end_date,
        )
        .select_related('facility', 'shift_template')
        .order_by('date', 'start_datetime', 'id')
    )
    instance_by_id = {instance.id: instance for instance in instances}
    if start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE:
        locked_open = set((version.original_published_snapshot or {}).get('locked_open_shift_instance_ids', []))
        suppressed = set()
    elif source_run is not None:
        locked_open = set(source_run.locked_open_shift_instance_ids or [])
        suppressed = set(source_run.suppressed_shift_instance_ids or [])
    else:
        locked_open = {instance.id for instance in instances if instance.is_locked_open}
        suppressed = set()

    # Resolve manual-only Shift On reservations once for both preflight checks.
    # As in V3, the first matching instance must actually be available to staff.
    instances_by_date_template = {}
    for instance in instances:
        if instance.id in locked_open or instance.id in suppressed:
            continue
        instances_by_date_template.setdefault(
            (instance.date, instance.shift_template_id), [],
        ).append(instance)

    manual_only_physician_ids = set(
        ContractUserAssignment.objects.filter(
            domain=version.domain,
            contract__active=True,
            contract__manual_assignment_only=True,
            physician__active=True,
        ).values_list('physician_id', flat=True)
    )
    if start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE:
        snapshot_rows = (version.original_published_snapshot or {}).get('assignments', [])
        physician_ids = {row.get('physician_id') for row in snapshot_rows}
        physicians = {
            physician.id: physician
            for physician in Physician.objects.filter(id__in=physician_ids).select_related('user')
        }
        raw_assignments = [
            ScheduleShiftAssignment(
                shift_instance=instance_by_id[row['shift_instance_id']],
                physician=physicians[row['physician_id']],
                assignment_source=row.get(
                    'assignment_source',
                    ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                ),
                is_locked=bool(row.get('is_locked', False)),
            )
            for row in snapshot_rows
            if (
                row.get('shift_instance_id') in instance_by_id
                and row.get('physician_id') in physicians
            )
        ]
    else:
        raw_assignments = list(
            assignments_for_viewed_run(version, source_run)
            .select_related('shift_instance', 'physician__user')
        )
    normalized_assignments, _normalization = canonical_assignment_snapshot(
        raw_assignments,
        instances,
        selected_run=source_run,
        preserve_physician_ids=manual_only_physician_ids,
    )
    normalized_assignments = [
        assignment
        for assignment in normalized_assignments
        if not (
            assignment.physician_id in manual_only_physician_ids
            and assignment.assignment_source
            == ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
        )
    ]

    contributors_by_instance = {}

    def physician_name(physician):
        return (
            physician.user.get_full_name()
            or physician.display_name
            or physician.user.username
        )

    for assignment in normalized_assignments:
        if assignment.shift_instance_id not in instance_by_id:
            continue
        # A previous run is only the optimizer's starting state. Unlocked
        # optimizer assignments remain movable and must yield to newer
        # authoritative Shift On requests. Only assignments that are actually
        # fixed should participate in the capacity preflight.
        include = (
            assignment.is_locked
            or assignment.physician_id in manual_only_physician_ids
        )
        if not include:
            continue
        key = (assignment.shift_instance_id, assignment.physician_id)
        contributors_by_instance.setdefault(assignment.shift_instance_id, {})[key] = {
            'physician_id': assignment.physician_id,
            'physician': physician_name(assignment.physician),
            'sources': [{
                'type': 'LOCKED_ASSIGNMENT' if assignment.is_locked else 'MANUAL_ONLY_ASSIGNMENT',
                'label': (
                    'Locked manual assignment'
                    if assignment.is_locked
                    else 'Manual-only assignment'
                ),
                'assignment_id': assignment.id,
            }],
        }

    requests = list(
        ScheduleRequest.objects.filter(
            schedule_block=version.schedule_block,
            physician_id__in=manual_only_physician_ids,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            date__gte=version.schedule_block.start_date,
            date__lte=version.schedule_block.end_date,
        )
        .select_related('physician__user')
        .prefetch_related('shift_templates')
        .order_by('date', 'id')
    )
    plans = version.schedule_block.user_planning_settings or {}
    manual_reservations = []
    unresolved_requests = []
    for schedule_request in requests:
        plan = plans.get(str(schedule_request.physician_id), {})
        if schedule_request.date.isoformat() in (plan.get('unavailable_dates') or ()):
            continue
        matching_instances = []
        for template in schedule_request.shift_templates.all():
            matching_instances.extend(
                instances_by_date_template.get(
                    (schedule_request.date, template.id), (),
                )
            )
        matching_instances.sort(
            key=lambda item: (item.start_datetime, item.end_datetime, item.id)
        )
        if not matching_instances:
            unresolved_requests.append({
                'request_id': schedule_request.id,
                'physician_id': schedule_request.physician_id,
                'physician': physician_name(schedule_request.physician),
                'date': schedule_request.date.isoformat(),
                'reason': 'No matching dated shift is available.',
            })
            continue
        instance = matching_instances[0]
        manual_reservations.append((schedule_request, instance))
        key = (instance.id, schedule_request.physician_id)
        contributor = contributors_by_instance.setdefault(instance.id, {}).setdefault(
            key,
            {
                'physician_id': schedule_request.physician_id,
                'physician': physician_name(schedule_request.physician),
                'sources': [],
            },
        )
        contributor['sources'].append({
            'type': 'AUTHORITATIVE_SHIFT_ON_REQUEST',
            'label': 'Authoritative manual-only Shift On request',
            'request_id': schedule_request.id,
            'request_scope': schedule_request.request_scope,
            'request_weight': schedule_request.weight,
        })

    conflicts = []
    for instance_id, contributors_by_pair in contributors_by_instance.items():
        instance = instance_by_id[instance_id]
        contributors = list(contributors_by_pair.values())
        if len(contributors) <= instance.required_staffing:
            continue
        conflicts.append({
            'shift_instance_id': instance.id,
            'date': instance.date.isoformat(),
            'facility': instance.facility.name,
            'shift': instance.shift_template.name,
            'required_staffing': instance.required_staffing,
            'mandatory_assignments': len(contributors),
            'overstaffed_by': len(contributors) - instance.required_staffing,
            'contributors': contributors,
        })

    report = {
        'status': 'conflict' if conflicts else 'ready',
        'has_conflicts': bool(conflicts),
        'conflict_count': len(conflicts),
        'conflicts': conflicts,
        'unresolved_requests': unresolved_requests,
        'start_mode': start_mode,
        'source_run_id': source_run.id if source_run is not None else None,
        'source_run_number': source_run.run_number if source_run is not None else None,
        'detail': (
            f'{len(conflicts)} shift(s) have more mandatory assignments than staffing capacity. '
            'Resolve the highlighted locked assignments and authoritative requests before optimizing or scoring.'
            if conflicts
            else 'No mandatory assignment capacity conflicts were found.'
        ),
    }
    if review_requests:
        report['request_review'] = review_request_placements(
            version, instances, normalized_assignments, manual_reservations,
            locked_open=locked_open, suppressed=suppressed,
        )
    return report


def _optimizer_preflight_response(version, start_mode, source_run):
    report = _optimizer_authoritative_coverage_preflight(
        version, start_mode, source_run,
    )
    if report['has_conflicts']:
        return Response(
            {'detail': report['detail'], 'optimizer_preflight': report},
            status=status.HTTP_409_CONFLICT,
        )
    return None


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_optimizer_preflight(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(version.schedule_block)
    if pending_conflict is not None:
        return pending_conflict
    start_mode, source_run, start_error = _optimizer_start_options(request, version)
    if start_error:
        return Response(start_error, status=status.HTTP_400_BAD_REQUEST)
    return Response(_optimizer_authoritative_coverage_preflight(
        version, start_mode, source_run, review_requests=True,
    ))


def _run_optimizer_response(request, version):
    seed, seed_error = _parse_optimizer_seed(request)
    if seed_error:
        return Response(seed_error, status=status.HTTP_400_BAD_REQUEST)
    max_runtime_seconds, runtime_error = _parse_optimizer_max_runtime_seconds(request)
    if runtime_error:
        return Response(runtime_error, status=status.HTTP_400_BAD_REQUEST)
    optimization_focus, focus_error = _parse_optimizer_focus(request)
    if focus_error:
        return Response(focus_error, status=status.HTTP_400_BAD_REQUEST)
    optimizer_engine, engine_error = _parse_optimizer_engine(request)
    if engine_error:
        return Response(engine_error, status=status.HTTP_400_BAD_REQUEST)
    start_mode, source_run, start_error = _optimizer_start_options(request, version)
    if start_error:
        return Response(start_error, status=status.HTTP_400_BAD_REQUEST)
    if (
        start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE
        and optimizer_engine not in ('V2', 'V3')
    ):
        return Response({
            'start_mode': 'Original Published Schedule requires Atlas V2.',
        }, status=status.HTTP_400_BAD_REQUEST)
    if (
        optimizer_engine == 'V2'
        and not getattr(settings, 'ATLAS_V2_ENABLED', False)
    ):
        return Response({
            'optimizer_engine': 'Atlas V2 is not available.',
        }, status=status.HTTP_409_CONFLICT)
    try:
        optimizer_revision = (
            configured_v2_revision() if optimizer_engine == 'V2' else ''
        )
    except ValueError as revision_error:
        return Response(
            {'optimizer_engine': str(revision_error)},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if optimizer_engine in ('V2', 'V3'):
        return Response({
            'optimizer_engine': f'Atlas {optimizer_engine} must run in the background.',
        }, status=status.HTTP_400_BAD_REQUEST)
    preflight_response = _optimizer_preflight_response(
        version, start_mode, source_run,
    )
    if preflight_response is not None:
        return preflight_response
    # This legacy request-bound path still performs shared-state activation and
    # therefore remains single-flight. Parallel searches use the background
    # endpoint, where every worker runs against an isolated run snapshot.
    running_run = _blocking_optimizer_run(version)
    if running_run is not None:
        return Response({
            'detail': 'An optimizer run is already running for this schedule version.',
            'optimizer_run_ids': [running_run.id],
            'optimizer_run_id': running_run.id,
            'optimizer_concurrency_limit': 1,
        }, status=status.HTTP_409_CONFLICT)
    control = None
    token = request.data.get('search_token')
    if token:
        try:
            token = UUID(str(token))
        except ValueError:
            return Response({'detail': 'Invalid search token.'}, status=400)
        OptimizerControl.objects.filter(
            schedule_version=version,
            started_at__isnull=True,
            created_at__lt=timezone.now() - timedelta(minutes=15),
        ).delete()
        try:
            with transaction.atomic():
                control = OptimizerControl.objects.create(token=token, schedule_version=version, created_by=request.user)
        except IntegrityError:
            return Response({'detail': 'An optimizer search is already running.'}, status=409)
    elif OptimizerControl.objects.filter(schedule_version=version).exists():
        return Response({'detail': 'An optimizer search is already running.'}, status=409)
    last_poll, requested = [0.0], [False]

    def stop_requested():
        now = monotonic()
        if control is not None and now - last_poll[0] >= 0.5:
            requested[0] = OptimizerControl.objects.filter(token=control.token, stop_requested=True).exists()
            last_poll[0] = now
        return requested[0]

    try:
        summary = optimize_schedule_version(
            version, created_by=request.user, seed=seed,
            start_mode=start_mode, source_run=source_run,
            max_runtime_seconds=max_runtime_seconds,
            optimization_focus=optimization_focus,
            adaptive_runtime=control is not None, stop_requested=stop_requested,
        )
    except ValueError as optimizer_error:
        return Response({'detail': str(optimizer_error)}, status=status.HTTP_400_BAD_REQUEST)
    finally:
        if control is not None:
            OptimizerControl.objects.filter(token=control.token).delete()
    return Response(summary)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_stop_optimizer(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('domain'), id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    run_id = request.data.get('optimizer_run_id')
    controls = OptimizerControl.objects.filter(
        schedule_version_id=version_id,
        created_by=request.user,
    )
    if run_id not in (None, ''):
        try:
            controls = controls.filter(optimizer_run_id=int(run_id))
        except (TypeError, ValueError):
            return Response({'detail': 'Invalid optimizer run.'}, status=400)
    else:
        try:
            controls = controls.filter(token=UUID(str(request.data.get('search_token', ''))))
        except ValueError:
            return Response({'detail': 'Invalid optimizer run.'}, status=400)
    updated = controls.update(stop_requested=True)
    if not updated:
        return Response({'detail': 'This search has finished or is not yet ready to stop.'}, status=409)
    return Response({'detail': 'Stop requested. Finishing the current check and preserving the best valid schedule.'})


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_optimize(request, block_id, version_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
        schedule_block=block,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    return _run_optimizer_response(request, version)


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_optimizer_runs(request, version_id):
    version = get_object_or_404(ScheduleVersion.objects.select_related('domain'), id=version_id)
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    _cleanup_stale_optimizer_runs(version)
    runs = (
        OptimizerRun.objects.filter(schedule_version=version)
        .filter(Q(is_internal_lane=False) | Q(status=OptimizerRun.Status.RUNNING))
        .select_related('created_by')
        .order_by('-run_number')
    )
    return Response(OptimizerRunSerializer(runs, many=True).data)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_run_optimizer(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(version.schedule_block)
    if pending_conflict is not None:
        return pending_conflict
    if not request.data.get('background'):
        return _run_optimizer_response(request, version)
    seed, seed_error = _parse_optimizer_seed(request)
    if seed_error:
        return Response(seed_error, status=status.HTTP_400_BAD_REQUEST)
    max_runtime_seconds, runtime_error = _parse_optimizer_max_runtime_seconds(request)
    if runtime_error:
        return Response(runtime_error, status=status.HTTP_400_BAD_REQUEST)
    optimization_focus, focus_error = _parse_optimizer_focus(request)
    if focus_error:
        return Response(focus_error, status=status.HTTP_400_BAD_REQUEST)
    optimizer_engine, engine_error = _parse_optimizer_engine(request)
    if engine_error:
        return Response(engine_error, status=status.HTTP_400_BAD_REQUEST)
    start_mode, source_run, start_error = _optimizer_start_options(request, version)
    if start_error:
        return Response(start_error, status=status.HTTP_400_BAD_REQUEST)
    if (
        start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE
        and optimizer_engine not in ('V2', 'V3')
    ):
        return Response({
            'start_mode': 'Original Published Schedule requires Atlas V2.',
        }, status=status.HTTP_400_BAD_REQUEST)
    if (
        optimizer_engine == 'V2'
        and not getattr(settings, 'ATLAS_V2_ENABLED', False)
    ):
        return Response({
            'optimizer_engine': 'Atlas V2 is not available.',
        }, status=status.HTTP_409_CONFLICT)
    try:
        optimizer_revision = (
            configured_v2_revision() if optimizer_engine == 'V2' else ''
        )
        scoring_revision = configured_scoring_revision()
    except ValueError as revision_error:
        return Response(
            {'optimizer_engine': str(revision_error)},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    preflight_response = _optimizer_preflight_response(
        version, start_mode, source_run,
    )
    if preflight_response is not None:
        return preflight_response
    if (
        version.status != ScheduleVersion.Status.BUILD
        or version.schedule_block.build_status != ScheduleBlock.BuildStatus.BUILD
    ):
        return Response(
            {'detail': 'Optimizer can only run on a BUILD Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    token = request.data.get('search_token')
    try:
        token = UUID(str(token)) if token else UUID(int=secrets.randbits(128))
    except ValueError:
        return Response({'detail': 'Invalid search token.'}, status=400)
    lane_race = bool(request.data.get('lane_race', optimizer_engine == 'V3'))
    if optimizer_engine == 'V3' and not lane_race:
        return Response({'lane_race': 'Use a grouped Build search for ATLAS V3.'}, status=400)
    lane_count = 6 if lane_race else 1
    telemetry_group_id = (
        UUID(int=secrets.randbits(128)) if lane_race else None
    )
    OptimizerControl.objects.filter(
        schedule_version=version,
        started_at__isnull=True,
        created_at__lt=timezone.now() - timedelta(minutes=15),
    ).delete()
    try:
        with transaction.atomic():
            locked_version = ScheduleVersion.objects.select_for_update().get(id=version.id)
            stale_controls = OptimizerControl.objects.filter(
                schedule_version=locked_version,
                started_at__isnull=True,
                created_at__lt=timezone.now() - timedelta(minutes=15),
            )
            stale_run_ids = list(
                stale_controls.exclude(optimizer_run_id=None).values_list(
                    'optimizer_run_id', flat=True,
                )
            )
            stale_controls.delete()
            if stale_run_ids:
                OptimizerRun.objects.filter(
                    id__in=stale_run_ids,
                    status=OptimizerRun.Status.RUNNING,
                ).update(
                    status=OptimizerRun.Status.FAILED,
                    is_active=False,
                    notes='Optimizer queue entry expired before a worker claimed it.',
                )
            running_runs = list(
                OptimizerRun.objects.filter(
                    schedule_version=locked_version,
                    status=OptimizerRun.Status.RUNNING,
                ).order_by('run_number').values_list('id', flat=True)
            )
            concurrency_limit = _optimizer_concurrency_limit()
            if len(running_runs) + lane_count > concurrency_limit:
                return Response({
                    'detail': 'Another optimizer search is already in progress.',
                    'optimizer_run_ids': running_runs,
                    'optimizer_run_id': running_runs[0] if running_runs else None,
                    'optimizer_concurrency_limit': concurrency_limit,
                }, status=status.HTTP_409_CONFLICT)
            latest_number = (
                OptimizerRun.objects.filter(schedule_version=locked_version)
                .order_by('-run_number').values_list('run_number', flat=True).first() or 0
            )
            if lane_race:
                OptimizerLaneSearch.objects.create(
                    id=telemetry_group_id,
                    schedule_version=locked_version,
                    created_by=request.user,
                    public_run_number=latest_number + 1,
                    lane_count=lane_count,
                )
            if start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE:
                locked_open_ids = list(
                    (locked_version.original_published_snapshot or {}).get(
                        'locked_open_shift_instance_ids', [],
                    )
                )
            else:
                locked_open_ids = (
                    list(source_run.locked_open_shift_instance_ids or [])
                    if source_run is not None else list(
                        ScheduleShiftInstance.objects.filter(
                            schedule_version=locked_version, is_locked_open=True,
                        ).values_list('id', flat=True)
                    )
                )
            suppressed_ids = (
                []
                if start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE
                else list(source_run.suppressed_shift_instance_ids or [])
                if source_run is not None else []
            )
            backdated_revisions = (
                {}
                if start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE
                else dict(source_run.backdated_shift_template_revisions or {})
                if source_run is not None else {}
            )
            revision_fields = {}
            if optimizer_engine == 'V3':
                from .optimizer_v3.runner import launch_digest
                optimizer_revision = V3_REVISION
                revision_fields['configuration_digest'] = launch_digest(locked_version, source_run, start_mode)
            created_runs = []
            for lane_index in range(lane_count):
                lane_seed = (
                    (int(seed) + lane_index) % (1 << 63)
                    if seed is not None else secrets.randbits(63)
                )
                optimizer_run = OptimizerRun.objects.create(
                    schedule_version=locked_version,
                    shift_configuration_revision=locked_version.shift_configuration_revision,
                    run_number=latest_number + lane_index + 1,
                    created_by=request.user,
                    status=OptimizerRun.Status.RUNNING,
                    seed=lane_seed,
                    start_mode=start_mode,
                    started_from_run=(
                        source_run
                        if start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE
                        else None
                    ),
                    started_from_run_number=(
                        source_run.run_number
                        if start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE
                        and source_run is not None
                        else None
                    ),
                    # Every lane independently rescored the same current source
                    # before search; no lane shares candidates or assignments.
                    initial_score=None,
                    max_runtime_seconds=max_runtime_seconds or 120 * 60,
                    optimization_focus=optimization_focus,
                    run_kind=(
                        V2_RUN_KIND
                        if optimizer_engine == 'V2'
                        else V3_RUN_KIND if optimizer_engine == 'V3' else 'OPTIMIZER'
                    ),
                    **revision_fields,
                    optimizer_revision=optimizer_revision,
                    scoring_revision=scoring_revision,
                    optimizer_commit=code_release_identifier(),
                    locked_open_shift_instance_ids=locked_open_ids,
                    suppressed_shift_instance_ids=suppressed_ids,
                    backdated_shift_template_revisions=backdated_revisions,
                    telemetry_group_id=telemetry_group_id,
                    is_internal_lane=lane_race,
                    lane_index=lane_index + 1 if lane_race else None,
                )
                OptimizerControl.objects.create(
                    token=(
                        token if lane_index == 0
                        else UUID(int=secrets.randbits(128))
                    ),
                    schedule_version=locked_version,
                    created_by=request.user,
                    optimizer_run=optimizer_run,
                    source_run=source_run,
                )
                created_runs.append(optimizer_run)
    except IntegrityError:
        return Response(
            {'detail': 'The optimizer run could not be numbered safely. Please try again.'},
            status=409,
        )
    if lane_race:
        payload = {
            'optimizer_runs': OptimizerRunSerializer(created_runs, many=True).data,
            'telemetry_group_id': str(telemetry_group_id),
            'message': 'Optimizer search queued. Atlas will retain the best result.',
        }
    else:
        payload = OptimizerRunSerializer(created_runs[0]).data
        payload['message'] = 'Optimizer queued. You may leave this page; the search will continue.'
    return Response(payload, status=status.HTTP_202_ACCEPTED)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_recalculate_score(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(version.schedule_block)
    if pending_conflict is not None:
        return pending_conflict
    if (
        version.schedule_block.build_status != ScheduleBlock.BuildStatus.BUILD
        or version.status != ScheduleVersion.Status.BUILD
    ):
        return Response(
            {'detail': 'Scores can only be recalculated in a BUILD Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    requested_run_id = request.data.get('optimizer_run_id')
    if requested_run_id in (None, ''):
        return Response(
            {'detail': 'Select a completed optimizer run to recalculate its score.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        requested_run_id = int(requested_run_id)
    except (TypeError, ValueError):
        return Response(
            {'optimizer_run_id': 'optimizer_run_id must be a valid optimizer run ID.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    optimizer_run = OptimizerRun.objects.filter(
        id=requested_run_id,
        schedule_version=version,
        status=OptimizerRun.Status.COMPLETED,
    ).first()
    if optimizer_run is None:
        return Response(
            {'detail': 'Select a completed optimizer run from this Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    preflight_response = _optimizer_preflight_response(
        version, OptimizerRun.StartMode.CURRENT_SCHEDULE, optimizer_run,
    )
    if preflight_response is not None:
        return preflight_response
    summary, report = recalculate_schedule_version_score(version, optimizer_run)
    return Response({
        'optimizer_summary': summary,
        'optimizer_run': OptimizerRunSerializer(
            OptimizerRun.objects.get(id=optimizer_run.id)
        ).data,
        'violation_report': report,
    })


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_run_save_copy(request, run_id):
    source = get_object_or_404(
        OptimizerRun.objects.select_related('schedule_version__schedule_block', 'schedule_version__domain'),
        id=run_id, status=OptimizerRun.Status.COMPLETED,
    )
    version = source.schedule_version
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if version.status != ScheduleVersion.Status.BUILD or version.schedule_block.build_status != ScheduleBlock.BuildStatus.BUILD:
        return Response({'detail': 'Copies can only be saved in a BUILD Schedule Version.'}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        version = ScheduleVersion.objects.select_for_update().get(id=version.id)
        source = OptimizerRun.objects.select_for_update().get(id=source.id)
        latest_number = OptimizerRun.objects.filter(schedule_version=version).order_by('-run_number').values_list('run_number', flat=True).first() or 0
        locked_open_ids = list(
            ScheduleShiftInstance.objects.filter(schedule_version=version, is_locked_open=True)
            .values_list('id', flat=True)
        ) if source.is_active else list(source.locked_open_shift_instance_ids or [])
        OptimizerRun.objects.filter(schedule_version=version, is_active=True).update(is_active=False)
        copied = OptimizerRun.objects.create(
            schedule_version=version,
            shift_configuration_revision=version.shift_configuration_revision,
            run_number=latest_number + 1,
            created_by=request.user,
            status=OptimizerRun.Status.COMPLETED,
            seed=source.seed,
            initial_score=source.initial_score,
            final_score=source.final_score,
            score_breakdown=source.score_breakdown,
            optimizer_summary=source.optimizer_summary,
            optimizer_debug=source.optimizer_debug,
            notes=f'Copy of Run {source.run_number}',
            is_active=True,
            score_is_stale=source.score_is_stale,
            copied_from_run=source,
            run_kind='COPY',
            optimizer_revision=source.optimizer_revision,
            scoring_revision=source.scoring_revision,
            optimizer_commit=source.optimizer_commit,
            configuration_digest=source.configuration_digest,
            completion_score=source.completion_score,
            completion_score_breakdown=source.completion_score_breakdown,
            completion_scoring_revision=source.completion_scoring_revision,
            **inherited_optimizer_lineage(source),
            locked_open_shift_instance_ids=locked_open_ids,
            suppressed_shift_instance_ids=list(source.suppressed_shift_instance_ids or []),
            backdated_shift_template_revisions=dict(source.backdated_shift_template_revisions or {}),
            start_mode=source.start_mode,
            optimization_focus=source.optimization_focus,
        )
        source_assignments = ScheduleShiftAssignment.objects.filter(
            visible_assignment_filter(source),
            shift_instance__schedule_version=version,
        )
        source_instances = list(
            ScheduleShiftInstance.objects.filter(schedule_version=version)
        )
        source_assignments, _normalization = canonical_assignment_snapshot(
            list(source_assignments), source_instances, selected_run=source,
        )
        ScheduleShiftAssignment.objects.bulk_create([
            ScheduleShiftAssignment(
                shift_instance_id=row.shift_instance_id,
                physician_id=row.physician_id,
                created_by=request.user,
                assignment_source=row.assignment_source,
                optimizer_run=copied,
                is_locked=row.is_locked,
            )
            for row in source_assignments
        ])
        ScheduleShiftInstance.objects.filter(schedule_version=version).update(is_locked_open=False)
        ScheduleShiftInstance.objects.filter(id__in=locked_open_ids, schedule_version=version).update(is_locked_open=True)
        copied.optimizer_summary = {**(copied.optimizer_summary or {}), 'optimizer_run_id': copied.id, 'optimizer_run_number': copied.run_number}
        copied.save(update_fields=['optimizer_summary'])
        version.optimizer_summary = copied.optimizer_summary
        version.score_is_stale = copied.score_is_stale
        version.save(update_fields=['optimizer_summary', 'score_is_stale', 'updated_at'])
    return Response(OptimizerRunSerializer(copied).data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_run_save_manual_changes(request, run_id):
    optimizer_run = get_object_or_404(
        OptimizerRun.objects.select_related(
            'schedule_version__schedule_block', 'schedule_version__domain'
        ),
        id=run_id,
        status=OptimizerRun.Status.COMPLETED,
    )
    version = optimizer_run.schedule_version
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if (
        version.status != ScheduleVersion.Status.BUILD
        or version.schedule_block.build_status != ScheduleBlock.BuildStatus.BUILD
    ):
        return Response(
            {'detail': 'Manual changes can only be saved while the schedule is in BUILD.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not optimizer_run.is_active or not optimizer_run.manual_edit_snapshot:
        return Response(
            {'detail': 'This run has no unsaved manual changes.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    preflight_response = _optimizer_preflight_response(
        version, OptimizerRun.StartMode.CURRENT_SCHEDULE, optimizer_run,
    )
    if preflight_response is not None:
        return preflight_response
    summary, report = recalculate_schedule_version_score(version, optimizer_run)
    optimizer_run.refresh_from_db()
    optimizer_run.manual_edit_snapshot = {}
    optimizer_run.save(update_fields=['manual_edit_snapshot'])
    return Response({
        'optimizer_summary': summary,
        'optimizer_run': OptimizerRunSerializer(optimizer_run).data,
        'violation_report': report,
    })


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_run_save_manual_changes_as_new(request, run_id):
    source = get_object_or_404(
        OptimizerRun.objects.select_related(
            'schedule_version__schedule_block', 'schedule_version__domain'
        ),
        id=run_id,
        status=OptimizerRun.Status.COMPLETED,
    )
    version = source.schedule_version
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if (
        version.status != ScheduleVersion.Status.BUILD
        or version.schedule_block.build_status != ScheduleBlock.BuildStatus.BUILD
    ):
        return Response(
            {'detail': 'Manual changes can only be saved while the schedule is in BUILD.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not source.is_active or not source.manual_edit_snapshot:
        return Response(
            {'detail': 'This run has no unsaved manual changes.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    preflight_response = _optimizer_preflight_response(
        version, OptimizerRun.StartMode.CURRENT_SCHEDULE, source,
    )
    if preflight_response is not None:
        return preflight_response

    with transaction.atomic():
        version = ScheduleVersion.objects.select_for_update().get(id=version.id)
        source = OptimizerRun.objects.select_for_update().get(id=source.id)
        snapshot = copy.deepcopy(source.manual_edit_snapshot)
        if not source.is_active or not snapshot:
            return Response(
                {'detail': 'This run has no unsaved manual changes.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        edited_assignments = list(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=source,
                shift_instance__schedule_version=version,
            ).values(
                'shift_instance_id', 'physician_id', 'created_by_id',
                'assignment_source', 'is_locked',
            )
        )
        edited_locked_open_ids = list(source.locked_open_shift_instance_ids or [])
        latest_number = (
            OptimizerRun.objects.filter(schedule_version=version)
            .order_by('-run_number')
            .values_list('run_number', flat=True)
            .first() or 0
        )
        source.is_active = False
        source.save(update_fields=['is_active'])
        saved = OptimizerRun.objects.create(
            schedule_version=version,
            shift_configuration_revision=version.shift_configuration_revision,
            run_number=latest_number + 1,
            created_by=request.user,
            status=OptimizerRun.Status.COMPLETED,
            seed=source.seed,
            initial_score=source.initial_score,
            final_score=source.final_score,
            score_breakdown=copy.deepcopy(source.score_breakdown or {}),
            optimizer_summary=copy.deepcopy(source.optimizer_summary or {}),
            optimizer_debug=copy.deepcopy(source.optimizer_debug or {}),
            notes=f'Manual changes saved from Run {source.run_number}',
            is_active=True,
            score_is_stale=True,
            copied_from_run=source,
            run_kind='COPY',
            optimizer_revision=source.optimizer_revision,
            scoring_revision=source.scoring_revision,
            optimizer_commit=source.optimizer_commit,
            configuration_digest=source.configuration_digest,
            completion_score=source.completion_score,
            completion_score_breakdown=copy.deepcopy(
                source.completion_score_breakdown or {}
            ),
            completion_scoring_revision=source.completion_scoring_revision,
            **inherited_optimizer_lineage(source),
            locked_open_shift_instance_ids=edited_locked_open_ids,
            suppressed_shift_instance_ids=list(source.suppressed_shift_instance_ids or []),
            backdated_shift_template_revisions=dict(source.backdated_shift_template_revisions or {}),
            start_mode=source.start_mode,
            optimization_focus=source.optimization_focus,
        )
        ScheduleShiftAssignment.objects.bulk_create([
            ScheduleShiftAssignment(
                shift_instance_id=row['shift_instance_id'],
                physician_id=row['physician_id'],
                created_by_id=row.get('created_by_id'),
                assignment_source=row['assignment_source'],
                optimizer_run=saved,
                is_locked=bool(row.get('is_locked', False)),
            )
            for row in edited_assignments
        ])
        _restore_run_from_manual_edit_snapshot(source, snapshot)
        ScheduleShiftInstance.objects.filter(schedule_version=version).update(
            is_locked_open=False
        )
        ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            id__in=edited_locked_open_ids,
        ).update(is_locked_open=True)
        summary, report = recalculate_schedule_version_score(version, saved)

    saved.refresh_from_db()
    return Response({
        'optimizer_summary': summary,
        'optimizer_run': OptimizerRunSerializer(saved).data,
        'violation_report': report,
    }, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_run_detail(request, run_id):
    optimizer_run = get_object_or_404(
        OptimizerRun.objects.select_related('schedule_version__schedule_block', 'schedule_version__domain'),
        id=run_id,
    )
    if not _can_manage_build_workspace(request.user, optimizer_run.schedule_version.domain):
        return _build_workspace_forbidden_response()
    if request.method == 'PATCH':
        if optimizer_run.status != OptimizerRun.Status.COMPLETED or not optimizer_run.is_active:
            return Response(
                {'detail': 'Scheduler comments can only be edited on the active completed run.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        comment = request.data.get('scheduler_comment', '')
        if not isinstance(comment, str):
            return Response(
                {'detail': 'scheduler_comment must be text.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        comment = comment.strip()
        if len(comment) > 2000:
            return Response(
                {'detail': 'Scheduler comments cannot exceed 2000 characters.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        optimizer_run.scheduler_comment = comment
        optimizer_run.scheduler_comment_updated_at = timezone.now()
        optimizer_run.scheduler_comment_updated_by = request.user
        optimizer_run.save(update_fields=[
            'scheduler_comment',
            'scheduler_comment_updated_at',
            'scheduler_comment_updated_by',
        ])
        return Response(OptimizerRunHistorySerializer(optimizer_run).data)
    if request.method == 'DELETE':
        if (
            optimizer_run.schedule_version.status != ScheduleVersion.Status.BUILD
            or optimizer_run.schedule_version.schedule_block.build_status
            != ScheduleBlock.BuildStatus.BUILD
        ):
            return Response(
                {'detail': 'Optimizer runs can only be deleted while the schedule is in BUILD.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        viewed_run_id = request.query_params.get('viewed_run_id')
        try:
            viewed_run_id = int(viewed_run_id) if viewed_run_id not in (None, '') else None
        except (TypeError, ValueError):
            return Response(
                {'detail': 'viewed_run_id must be an integer.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if optimizer_run.is_active:
            return Response(
                {
                    'detail': 'Cannot delete active optimizer run. Activate another run first.',
                    'deleted_run_ids': [],
                    'skipped_run_ids': [{'id': optimizer_run.id, 'reason': 'active_run'}],
                    'next_viewed_run_id': viewed_run_id,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if viewed_run_id == optimizer_run.id:
            return Response(
                {
                    'detail': 'Cannot delete the currently viewed optimizer run. View another run first.',
                    'deleted_run_ids': [],
                    'skipped_run_ids': [{'id': optimizer_run.id, 'reason': 'viewed_run'}],
                    'next_viewed_run_id': viewed_run_id,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if OptimizerControl.objects.filter(
            source_run=optimizer_run,
            optimizer_run__status=OptimizerRun.Status.RUNNING,
        ).exists():
            return Response(
                {
                    'detail': 'Cannot delete a run while an optimizer is using it as its starting schedule.',
                    'deleted_run_ids': [],
                    'skipped_run_ids': [{'id': optimizer_run.id, 'reason': 'optimizer_source'}],
                    'next_viewed_run_id': viewed_run_id,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if optimizer_run.status == OptimizerRun.Status.RUNNING:
            _cleanup_stale_optimizer_runs(optimizer_run.schedule_version)
            optimizer_run.refresh_from_db()
            if optimizer_run.status == OptimizerRun.Status.RUNNING:
                return Response(
                    {
                        'detail': 'Cannot delete a running optimizer run until it is stale or failed.',
                        'deleted_run_ids': [],
                        'skipped_run_ids': [{'id': optimizer_run.id, 'reason': 'running'}],
                        'next_viewed_run_id': viewed_run_id,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
        version = optimizer_run.schedule_version
        with transaction.atomic():
            deleted_assignment_count, _ = ScheduleShiftAssignment.objects.filter(
                optimizer_run=optimizer_run,
            ).delete()
            optimizer_run.delete()
        next_viewed_run = (
            OptimizerRun.objects.filter(
                schedule_version=version,
                status=OptimizerRun.Status.COMPLETED,
                is_active=True,
            ).first()
            or OptimizerRun.objects.filter(
                schedule_version=version,
                status=OptimizerRun.Status.COMPLETED,
            ).order_by('-run_number').first()
        )
        return Response(
            {
                'message': f'Deleted optimizer run and {deleted_assignment_count} optimizer assignment(s).',
                'assignments_deleted': deleted_assignment_count,
                'deleted_run_ids': [run_id],
                'skipped_run_ids': [],
                'next_viewed_run_id': (
                    viewed_run_id
                    if viewed_run_id and OptimizerRun.objects.filter(
                        id=viewed_run_id, schedule_version=version,
                    ).exists()
                    else getattr(next_viewed_run, 'id', None)
                ),
            }
        )
    if request.query_params.get('compact') in {'1', 'true', 'TRUE'}:
        return Response(OptimizerRunHistorySerializer(optimizer_run).data)
    return Response(OptimizerRunSerializer(optimizer_run).data)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_runs_bulk_delete(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'), id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if (
        version.status != ScheduleVersion.Status.BUILD
        or version.schedule_block.build_status != ScheduleBlock.BuildStatus.BUILD
    ):
        return Response(
            {'detail': 'Optimizer runs can only be deleted while the schedule is in BUILD.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    run_ids = request.data.get('run_ids')
    if not isinstance(run_ids, list) or not run_ids:
        return Response(
            {'detail': 'run_ids must be a non-empty list.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        requested_ids = list(dict.fromkeys(int(run_id) for run_id in run_ids))
        viewed_run_id = request.data.get('viewed_run_id')
        viewed_run_id = int(viewed_run_id) if viewed_run_id not in (None, '') else None
    except (TypeError, ValueError):
        return Response(
            {'detail': 'run_ids and viewed_run_id must contain integer IDs.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    deleted_ids = []
    skipped = []
    assignments_deleted = 0
    protected_source_run_ids = set(
        OptimizerControl.objects.filter(
            schedule_version=version,
            optimizer_run__status=OptimizerRun.Status.RUNNING,
            source_run_id__in=requested_ids,
        ).values_list('source_run_id', flat=True)
    )
    with transaction.atomic():
        # Do not lock the schedule version or a currently running row. The
        # optimizer owns those records for the duration of its search, while
        # completed inactive history rows are independent deletion targets.
        candidate_runs_by_id = {
            run.id: run
            for run in OptimizerRun.objects.filter(
                schedule_version=version, id__in=requested_ids,
            )
        }
        eligible_ids = [
            run_id
            for run_id, run in candidate_runs_by_id.items()
            if not run.is_active
            and run.id != viewed_run_id
            and run.status != OptimizerRun.Status.RUNNING
            and run_id not in protected_source_run_ids
        ]
        locked_eligible_runs = {
            run.id: run
            for run in OptimizerRun.objects.select_for_update().filter(
                schedule_version=version, id__in=eligible_ids,
            )
        }
        deletable_ids = []
        for run_id in requested_ids:
            run = candidate_runs_by_id.get(run_id)
            reason = None
            if run is None:
                reason = 'not_found_in_schedule_version'
            elif run.is_active:
                reason = 'active_run'
            elif run.id == viewed_run_id:
                reason = 'viewed_run'
            elif run.status == OptimizerRun.Status.RUNNING:
                reason = 'running'
            elif run.id in protected_source_run_ids:
                reason = 'optimizer_source'
            if reason:
                skipped.append({'id': run_id, 'reason': reason})
                continue
            run = locked_eligible_runs.get(run_id)
            if run is None:
                skipped.append({'id': run_id, 'reason': 'changed_during_delete'})
                continue
            if run.is_active or run.status == OptimizerRun.Status.RUNNING:
                skipped.append({
                    'id': run_id,
                    'reason': 'active_run' if run.is_active else 'running',
                })
                continue
            deletable_ids.append(run_id)

        if deletable_ids:
            assignments = ScheduleShiftAssignment.objects.filter(
                optimizer_run_id__in=deletable_ids,
            )
            assignments_deleted = assignments.count()
            assignments.delete()
            OptimizerRun.objects.filter(id__in=deletable_ids).delete()
            deleted_ids.extend(deletable_ids)

    next_viewed_run_id = viewed_run_id
    if not (
        next_viewed_run_id
        and OptimizerRun.objects.filter(
            id=next_viewed_run_id, schedule_version=version,
        ).exists()
    ):
        next_run = (
            OptimizerRun.objects.filter(
                schedule_version=version,
                status=OptimizerRun.Status.COMPLETED,
                is_active=True,
            ).first()
            or OptimizerRun.objects.filter(
                schedule_version=version,
                status=OptimizerRun.Status.COMPLETED,
            ).order_by('-run_number').first()
        )
        next_viewed_run_id = getattr(next_run, 'id', None)
    return Response({
        'message': f'Deleted {len(deleted_ids)} optimizer run(s).',
        'deleted_run_ids': deleted_ids,
        'skipped_run_ids': skipped,
        'assignments_deleted': assignments_deleted,
        'next_viewed_run_id': next_viewed_run_id,
    })


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_run_activate(request, run_id):
    optimizer_run = get_object_or_404(
        OptimizerRun.objects.select_related('schedule_version__schedule_block', 'schedule_version__domain'),
        id=run_id,
    )
    if not _can_manage_build_workspace(request.user, optimizer_run.schedule_version.domain):
        return _build_workspace_forbidden_response()
    if optimizer_run.schedule_version.schedule_block.published_at is not None:
        return Response(
            {'detail': 'Unpublish this Schedule Block before activating another optimizer run.'},
            status=status.HTTP_409_CONFLICT,
        )
    if optimizer_run.status != OptimizerRun.Status.COMPLETED:
        return Response(
            {'detail': 'Only completed optimizer runs can be activated.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    with transaction.atomic():
        OptimizerRun.objects.filter(
            schedule_version=optimizer_run.schedule_version,
            is_active=True,
        ).exclude(id=optimizer_run.id).update(is_active=False)
        optimizer_run.is_active = True
        optimizer_run.save(update_fields=['is_active'])
        version = optimizer_run.schedule_version
        ScheduleShiftInstance.objects.filter(schedule_version=version).update(is_locked_open=False)
        ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            id__in=optimizer_run.locked_open_shift_instance_ids or [],
        ).update(is_locked_open=True)
        version.optimizer_summary = optimizer_run.optimizer_summary
        version.save(update_fields=['optimizer_summary', 'updated_at'])
    return Response(OptimizerRunSerializer(optimizer_run).data)


def _published_violation_report(version):
    """Return publication-time scoring without consulting current rules."""
    if version.published_violation_report:
        return version.published_violation_report

    published_run = version.published_optimizer_run
    breakdown = dict(published_run.score_breakdown or {}) if published_run else {}
    total_score = float(published_run.final_score or 0) if published_run else 0.0
    return {
        'schedule_version': {
            'id': version.id,
            'schedule_block': version.schedule_block_id,
            'domain': version.domain_id,
            'domain_name': version.domain.name,
            'version_number': version.version_number,
            'name': version.name,
            'status': version.status,
        },
        'schedule_block': {
            'id': version.schedule_block_id,
            'name': version.schedule_block.generated_name,
            'start_date': version.schedule_block.start_date.isoformat(),
            'end_date': version.schedule_block.end_date.isoformat(),
        },
        'optimizer_run': (
            {
                'id': published_run.id,
                'schedule_version': published_run.schedule_version_id,
                'run_number': published_run.run_number,
                'created_at': published_run.created_at.isoformat(),
                'status': published_run.status,
                'initial_score': float(published_run.initial_score) if published_run.initial_score is not None else None,
                'final_score': float(published_run.final_score) if published_run.final_score is not None else None,
                'is_active': published_run.is_active,
                'score_is_stale': False,
            }
            if published_run is not None
            else None
        ),
        'total_score': total_score,
        'score_breakdown': breakdown,
        'warnings': [
            'This legacy publication predates detailed scoring snapshots. The stored published score is shown without reevaluating current contracts or requests.'
        ],
        'fixed_request_feasibility': {},
        'score_audit': {},
        'debug': {'publication_snapshot': True, 'legacy_snapshot': True},
        'users': [],
    }


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_violation_report(request, version_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related(
            'schedule_block', 'domain', 'published_optimizer_run',
        ),
        id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if version.schedule_block.published_at is not None:
        requested_run_id = request.query_params.get('optimizer_run_id')
        if requested_run_id not in (None, '') and str(
            version.published_optimizer_run_id or ''
        ) != str(requested_run_id):
            return Response(
                {'detail': 'Published schedules can only show the frozen published-run report.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(_published_violation_report(version))
    optimizer_run = _get_optimizer_run_for_version(version, request.query_params.get('optimizer_run_id'))
    report = build_violation_report(version, optimizer_run=optimizer_run)
    report['requests'] = []

    requested_physician_id = request.query_params.get('physician_id')
    if requested_physician_id:
        try:
            requested_physician_id = int(requested_physician_id)
        except (TypeError, ValueError):
            return Response(
                {'physician_id': 'physician_id must be a valid integer.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        get_object_or_404(Physician, id=requested_physician_id)
        request_items = (
            ScheduleRequest.objects.filter(
                schedule_block=version.schedule_block,
                physician_id=requested_physician_id,
                date__gte=version.schedule_block.start_date,
                date__lte=version.schedule_block.end_date,
            )
            .select_related('physician__user')
            .prefetch_related('shift_templates__facility')
        )
        report['requests'] = ScheduleRequestSerializer(request_items, many=True).data

    return Response(report)


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_run_violations(request, run_id):
    optimizer_run = get_object_or_404(
        OptimizerRun.objects.select_related(
            'schedule_version__schedule_block',
            'schedule_version__domain',
            'schedule_version__published_optimizer_run',
        ),
        id=run_id,
    )
    if not _can_manage_build_workspace(request.user, optimizer_run.schedule_version.domain):
        return _build_workspace_forbidden_response()
    if optimizer_run.schedule_version.schedule_block.published_at is not None:
        if optimizer_run.schedule_version.published_optimizer_run_id != optimizer_run.id:
            return Response(
                {'detail': 'Published schedules can only show the frozen published-run report.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(_published_violation_report(optimizer_run.schedule_version))
    return Response(build_violation_report(optimizer_run.schedule_version, optimizer_run=optimizer_run))


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def optimizer_run_statistics(request, run_id):
    optimizer_run = get_object_or_404(
        OptimizerRun.objects.select_related(
            'schedule_version__schedule_block',
            'schedule_version__domain',
            'schedule_version__published_optimizer_run',
        ),
        id=run_id,
        status=OptimizerRun.Status.COMPLETED,
    )
    version = optimizer_run.schedule_version
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if not optimizer_run.is_active:
        return Response(
            {'detail': 'Statistics are available for the active optimizer run.'},
            status=status.HTTP_409_CONFLICT,
        )
    if (
        version.schedule_block.published_at is not None
        and version.published_optimizer_run_id != optimizer_run.id
    ):
        return Response(
            {'detail': 'Published schedules can only show statistics for the published run.'},
            status=status.HTTP_409_CONFLICT,
        )

    instances = list(
        ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            date__gte=version.schedule_block.start_date,
            date__lte=version.schedule_block.end_date,
        )
        .exclude(id__in=optimizer_run.suppressed_shift_instance_ids or [])
        .select_related('shift_template__facility')
        .order_by('date', 'start_datetime', 'id')
    )
    raw_assignments = list(
        assignments_for_viewed_run(version, optimizer_run)
        .exclude(shift_instance_id__in=optimizer_run.suppressed_shift_instance_ids or [])
        .select_related(
            'physician__user',
            'shift_instance__shift_template__facility',
        )
    )
    assignments, _normalization = canonical_assignment_snapshot(
        raw_assignments,
        instances,
        selected_run=optimizer_run,
    )

    month_columns = []
    month_cursor = date_type(
        version.schedule_block.start_date.year,
        version.schedule_block.start_date.month,
        1,
    )
    while month_cursor <= version.schedule_block.end_date:
        month_columns.append({
            'key': month_cursor.strftime('%Y-%m'),
            'label': month_cursor.strftime('%b %Y'),
        })
        if month_cursor.month == 12:
            month_cursor = date_type(month_cursor.year + 1, 1, 1)
        else:
            month_cursor = date_type(month_cursor.year, month_cursor.month + 1, 1)

    physician_ids = {assignment.physician_id for assignment in assignments}
    for row in (optimizer_run.optimizer_summary or {}).get('workload_summary', []):
        try:
            physician_ids.add(int(row.get('physician_id')))
        except (TypeError, ValueError):
            continue
    physicians = {
        physician.id: physician
        for physician in Physician.objects.filter(id__in=physician_ids).select_related('user')
    }
    contract_assignments = apply_block_user_plans(
        ContractUserAssignment.objects.filter(
            domain=version.domain,
            physician_id__in=physician_ids,
            contract__active=True,
        )
        .select_related('contract')
        .prefetch_related('contract__facilities'),
        version.schedule_block,
    )
    contracts_by_physician = {
        assignment.physician_id: assignment.contract
        for assignment in contract_assignments
    }
    template_names_by_id = {
        str(instance.shift_template_id): instance.shift_template.generated_name()
        for instance in instances
    }

    def decimal_or_none(value):
        if value in (None, ''):
            return None
        try:
            return Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None

    def merge_limit(
        limits,
        key,
        minimum=None,
        maximum=None,
        *,
        rule_name,
        scope,
        units,
    ):
        minimum = decimal_or_none(minimum)
        maximum = decimal_or_none(maximum)
        if minimum is None and maximum is None:
            return
        current = limits.get(key, {
            'minimum': None,
            'maximum': None,
            'rules': [],
        })
        current_minimum = decimal_or_none(current.get('minimum'))
        current_maximum = decimal_or_none(current.get('maximum'))
        if minimum is not None:
            current_minimum = (
                minimum
                if current_minimum is None
                else max(current_minimum, minimum)
            )
        if maximum is not None:
            current_maximum = (
                maximum
                if current_maximum is None
                else min(current_maximum, maximum)
            )
        limits[key] = {
            'minimum': (
                float(current_minimum) if current_minimum is not None else None
            ),
            'maximum': (
                float(current_maximum) if current_maximum is not None else None
            ),
            'rules': [
                *(current.get('rules') or []),
                {
                    'name': rule_name,
                    'scope': scope,
                    'units': units,
                    'minimum': float(minimum) if minimum is not None else None,
                    'maximum': float(maximum) if maximum is not None else None,
                },
            ],
        }

    month_windows = {
        start.strftime('%Y-%m'): (start, end)
        for start, end in _period_windows(instances, 'MONTH')
    }

    def statistics_limits(physician_id):
        contract = contracts_by_physician.get(physician_id)
        limits = {
            'monthly_hours': {},
            'shift_counts': {},
            'facility_shift_counts': {},
        }
        if contract is None or contract.manual_assignment_only:
            return limits

        target = _version_contract_target(
            version,
            physician_id,
            contract,
            Decimal('0'),
            Decimal('0'),
        )
        for rule in target.get('rules') or []:
            period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
            units = rule.get('units') or 'HOURS'
            if period_type == 'SCHEDULE_BLOCK':
                key = 'total_shifts' if units == 'SHIFTS' else 'total_hours'
                merge_limit(
                    limits,
                    key,
                    rule.get('min_value'),
                    rule.get('max_value'),
                    rule_name=(
                        'Workload shifts' if units == 'SHIFTS'
                        else 'Workload hours'
                    ),
                    scope='Schedule Block',
                    units=units.title(),
                )
            elif period_type == 'MONTH' and units == 'HOURS':
                for month_key, (window_start, window_end) in month_windows.items():
                    effective = _effective_workload_rule(
                        rule, window_start, window_end,
                    )
                    merge_limit(
                        limits['monthly_hours'],
                        month_key,
                        effective.get('min_value'),
                        effective.get('max_value'),
                        rule_name='Workload hours',
                        scope=window_start.strftime('%b %Y'),
                        units='Hours',
                    )

        night_settings = (
            contract.night_settings
            if isinstance(contract.night_settings, dict) else {}
        )
        for rule in night_settings.get('period_rules') or []:
            if (
                isinstance(rule, dict)
                and (rule.get('period_type') or 'SCHEDULE_BLOCK') == 'SCHEDULE_BLOCK'
            ):
                merge_limit(
                    limits,
                    'night_shifts',
                    rule.get('min_shifts'),
                    rule.get('max_shifts'),
                    rule_name='Night shifts',
                    scope='Schedule Block',
                    units='Shifts',
                )

        weekend_settings = (
            contract.weekend_settings
            if isinstance(contract.weekend_settings, dict) else {}
        )
        for rule in weekend_settings.get('period_rules') or []:
            if (
                isinstance(rule, dict)
                and (rule.get('period_type') or 'SCHEDULE_BLOCK') == 'SCHEDULE_BLOCK'
            ):
                merge_limit(
                    limits,
                    'weekend_shifts',
                    rule.get('min_volume'),
                    rule.get('max_volume'),
                    rule_name='Weekend shifts',
                    scope='Schedule Block',
                    units='Shifts',
                )

        shift_settings = (
            contract.shift_settings
            if isinstance(contract.shift_settings, dict) else {}
        )
        for group in shift_settings.get('rules') or []:
            if not isinstance(group, dict):
                continue
            template_ids = {
                int(template_id)
                for template_id in group.get('shift_template_ids') or []
                if str(template_id).isdigit()
            }
            if len(template_ids) != 1:
                continue
            template_id = str(next(iter(template_ids)))
            for rule in group.get('period_rules') or []:
                if not isinstance(rule, dict):
                    continue
                if (rule.get('period_type') or 'SCHEDULE_BLOCK') != 'SCHEDULE_BLOCK':
                    continue
                if (rule.get('units') or 'HOURS') != 'SHIFTS':
                    continue
                merge_limit(
                    limits['shift_counts'],
                    template_id,
                    rule.get('min_value'),
                    rule.get('max_value'),
                    rule_name=(
                        group.get('label')
                        or template_names_by_id.get(template_id)
                        or f'Shift Template {template_id}'
                    ),
                    scope='Schedule Block',
                    units='Shifts',
                )

        facility_settings = (
            contract.facility_settings
            if isinstance(contract.facility_settings, dict) else {}
        )
        for group in facility_settings.get('rules') or []:
            if not isinstance(group, dict):
                continue
            try:
                facility_id = str(int(group.get('facility_id')))
            except (TypeError, ValueError):
                continue
            facility_name = next(
                (
                    facility.name
                    for facility in contract.facilities.all()
                    if str(facility.id) == facility_id
                ),
                group.get('label') or f'Facility {facility_id}',
            )
            for rule in group.get('period_rules') or []:
                if not isinstance(rule, dict):
                    continue
                if (rule.get('period_type') or 'SCHEDULE_BLOCK') != 'SCHEDULE_BLOCK':
                    continue
                if (rule.get('units') or 'HOURS') != 'SHIFTS':
                    continue
                merge_limit(
                    limits['facility_shift_counts'],
                    facility_id,
                    rule.get('min_value'),
                    rule.get('max_value'),
                    rule_name=facility_name,
                    scope='Schedule Block',
                    units='Shifts',
                )
        return limits

    totals = {
        physician_id: {
            'physician_id': physician_id,
            'display_name': physician.user.get_full_name() or physician.user.username,
            'first_name': physician.user.first_name,
            'last_name': physician.user.last_name,
            'total_hours': Decimal('0'),
            'monthly_hours': defaultdict(Decimal),
            'total_shifts': 0,
            'weekend_shifts': 0,
            'night_shifts': 0,
            'shift_counts': defaultdict(int),
        }
        for physician_id, physician in physicians.items()
    }
    for assignment in assignments:
        row = totals.get(assignment.physician_id)
        if row is None:
            continue
        instance = assignment.shift_instance
        template = instance.shift_template
        assignment_hours = Decimal(str(
            (instance.end_datetime - instance.start_datetime).total_seconds() / 3600
        ))
        row['total_hours'] += assignment_hours
        row['monthly_hours'][instance.date.strftime('%Y-%m')] += assignment_hours
        row['total_shifts'] += 1
        if calendar.day_name[instance.date.weekday()] in (template.weekend_days or []):
            row['weekend_shifts'] += 1
        if template.night_shift:
            row['night_shifts'] += 1
        row['shift_counts'][template.id] += 1

    templates_by_id = {
        instance.shift_template_id: instance.shift_template
        for instance in instances
    }
    shift_columns = []
    for template in sorted(
        templates_by_id.values(),
        key=lambda item: (
            item.facility.sort_order,
            item.facility.name.casefold(),
            item.start_time,
            item.end_time,
            item.id,
        ),
    ):
        shift_columns.append({
            'id': template.id,
            'facility_id': template.facility_id,
            'facility_name': template.facility.name,
            'facility_short_name': template.facility.short_name,
            'facility_sort_order': template.facility.sort_order,
            'name': template.generated_name(),
            'time_label': (
                f'{_format_template_time(template.start_time)}-'
                f'{_format_template_time(template.end_time)}'
            ),
            'start_time': template.start_time.strftime('%H:%M'),
            'end_time': template.end_time.strftime('%H:%M'),
        })

    users = []
    for row in sorted(
        totals.values(),
        key=lambda item: (
            item['last_name'].casefold(),
            item['first_name'].casefold(),
            item['physician_id'],
        ),
    ):
        users.append({
            **row,
            'total_hours': float(row['total_hours']),
            'monthly_hours': {
                month['key']: float(row['monthly_hours'][month['key']])
                for month in month_columns
            },
            'shift_counts': {
                str(template_id): count
                for template_id, count in row['shift_counts'].items()
            },
            'limits': statistics_limits(row['physician_id']),
        })

    return Response({
        'optimizer_run': {
            'id': optimizer_run.id,
            'run_number': optimizer_run.run_number,
            'final_score': optimizer_run.final_score,
        },
        'schedule_block': {
            'id': version.schedule_block_id,
            'name': version.schedule_block.generated_name,
            'start_date': version.schedule_block.start_date,
            'end_date': version.schedule_block.end_date,
        },
        'month_columns': month_columns,
        'shift_columns': shift_columns,
        'users': users,
    })


def _schedule_version_assignment_summary(version, message, cleared_count=0):
    active_run = _active_optimizer_run(version)
    instances = list(
        ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            date__gte=version.schedule_block.start_date,
            date__lte=version.schedule_block.end_date,
        )
        .prefetch_related('assignments')
    )
    unfilled_shift_count = sum(
        max(instance.required_staffing - instance.assignments.filter(visible_assignment_filter(active_run)).count(), 0)
        for instance in instances
    )
    return {
        'message': message,
        'assignments_cleared': cleared_count,
        'total_score': 0,
        'unfilled_shift_count': unfilled_shift_count,
        'assignments_made': 0,
        'request_violations_summary': {
            'violations': 0,
            'rewards': 0,
        },
        'rest_violations_blocked': 0,
        'debug': {
            'schedule_version_id': version.id,
            'schedule_block_id': version.schedule_block_id,
            'schedule_block_start_date': version.schedule_block.start_date.isoformat(),
            'schedule_block_end_date': version.schedule_block.end_date.isoformat(),
            'shift_instances_considered': len(instances),
        },
        'workload_summary': [],
    }


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_clear_optimizer_assignments(request, block_id, version_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
        schedule_block=block,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(block)
    if pending_conflict is not None:
        return pending_conflict
    if (
        block.build_status != ScheduleBlock.BuildStatus.BUILD
        or version.status != ScheduleVersion.Status.BUILD
    ):
        return Response(
            {'detail': 'Assignments can only be cleared in a BUILD Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        active_run = _active_optimizer_run(version)
        if active_run is None:
            return Response(
                _schedule_version_assignment_summary(
                    version,
                    'No active optimizer run assignments to clear.',
                    0,
                )
            )
        affected_instance_ids = list(
            ScheduleShiftInstance.objects.filter(
                schedule_version=version,
                assignments__assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                assignments__optimizer_run=active_run,
            )
            .distinct()
            .values_list('id', flat=True)
        )
        affected_instances = list(
            ScheduleShiftInstance.objects.select_for_update()
            .filter(id__in=affected_instance_ids)
        )
        cleared_count, _ = ScheduleShiftAssignment.objects.filter(
            shift_instance__schedule_version=version,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=active_run,
        ).delete()
        for instance in affected_instances:
            _sync_shift_instance_status(instance)
        active_run.is_active = False
        active_run.notes = (active_run.notes + '\n' if active_run.notes else '') + 'Active optimizer assignments were cleared.'
        active_run.save(update_fields=['is_active', 'notes'])
        version.optimizer_summary = {}
        version.save(update_fields=['optimizer_summary', 'updated_at'])

    return Response(
        _schedule_version_assignment_summary(
            version,
            f'Cleared {cleared_count} optimizer-generated assignment(s).',
            cleared_count,
        )
    )


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_clear_all_assignments(request, block_id, version_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
        schedule_block=block,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(block)
    if pending_conflict is not None:
        return pending_conflict
    if (
        block.build_status != ScheduleBlock.BuildStatus.BUILD
        or version.status != ScheduleVersion.Status.BUILD
    ):
        return Response(
            {'detail': 'Assignments can only be cleared in a BUILD Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        affected_instance_ids = list(
            ScheduleShiftInstance.objects
            .filter(schedule_version=version, assignments__isnull=False)
            .distinct()
            .values_list('id', flat=True)
        )
        affected_instances = list(
            ScheduleShiftInstance.objects.select_for_update()
            .filter(id__in=affected_instance_ids)
        )
        cleared_count, _ = ScheduleShiftAssignment.objects.filter(
            shift_instance__schedule_version=version,
        ).delete()
        for instance in affected_instances:
            _sync_shift_instance_status(instance)
        OptimizerRun.objects.filter(schedule_version=version, is_active=True).update(is_active=False)
        version.optimizer_summary = {}
        version.save(update_fields=['optimizer_summary', 'updated_at'])

    return Response(
        _schedule_version_assignment_summary(
            version,
            f'Cleared {cleared_count} assignment(s).',
            cleared_count,
        )
    )


def _sync_shift_instance_status(instance):
    assigned_count = instance.assignments.filter(
        visible_assignment_filter(_active_optimizer_run(instance.schedule_version))
    ).count()
    next_status = (
        ScheduleShiftInstance.Status.ASSIGNED
        if assigned_count >= instance.required_staffing
        else ScheduleShiftInstance.Status.OPEN
    )
    if instance.status != next_status:
        instance.status = next_status
        instance.save(update_fields=['status', 'updated_at'])


def _format_shift_instance_assignment_label(shift_instance):
    start_label = shift_instance.start_datetime.strftime('%I:%M%p').lstrip('0').lower()
    end_label = shift_instance.end_datetime.strftime('%I:%M%p').lstrip('0').lower()
    start_label = start_label.replace(':00', '')
    end_label = end_label.replace(':00', '')
    start_label = start_label.replace('am', 'a').replace('pm', 'p')
    end_label = end_label.replace('am', 'a').replace('pm', 'p')
    facility_label = shift_instance.facility.short_name or shift_instance.facility.name
    return f'{facility_label} {start_label}-{end_label}'


def _physician_display_name(physician):
    return physician.display_name or physician.user.get_full_name() or physician.user.username


def _overlapping_assignment_for_physician(physician, shift_instance, exclude_assignment_id=None):
    active_run = _active_optimizer_run(shift_instance.schedule_version)
    query = ScheduleShiftAssignment.objects.filter(
            visible_assignment_filter(active_run),
            physician=physician,
            shift_instance__schedule_version=shift_instance.schedule_version,
            shift_instance__start_datetime__lt=shift_instance.end_datetime,
            shift_instance__end_datetime__gt=shift_instance.start_datetime,
        )
    if exclude_assignment_id is not None:
        query = query.exclude(id=exclude_assignment_id)
    else:
        query = query.exclude(shift_instance=shift_instance)
    return (
        query
        .select_related(
            'shift_instance__facility',
            'shift_instance__schedule_version',
            'physician__user',
        )
        .order_by('shift_instance__start_datetime', 'shift_instance__id')
        .first()
    )


def _overlapping_assignment_message(physician, overlapping_assignment):
    physician_name = _physician_display_name(physician)
    shift_label = _format_shift_instance_assignment_label(
        overlapping_assignment.shift_instance
    )
    return (
        f'{physician_name} is already assigned to {shift_label}, '
        f'which overlaps this shift.'
    )


def _physician_assignment_eligibility(physician, shift_instance):
    contract_assignment = (
        ContractUserAssignment.objects.filter(
            physician=physician,
            domain=shift_instance.schedule_version.domain,
            contract__active=True,
        )
        .select_related('contract', 'domain')
        .prefetch_related('contract__facilities')
        .first()
    )
    domain_eligible = contract_assignment is not None
    facility_eligible = bool(
        contract_assignment
        and contract_assignment.contract.facilities.filter(
            id=shift_instance.facility_id,
        ).exists()
    )
    unavailable_dates = set(
        (shift_instance.schedule_block.user_planning_settings or {}).get(
            str(physician.id), {},
        ).get('unavailable_dates') or ()
    )
    block_date_eligible = shift_instance.date.isoformat() not in unavailable_dates
    can_assign = (
        physician.active and domain_eligible and facility_eligible
        and block_date_eligible
    )

    if not physician.active:
        reason = 'Physician is inactive.'
    elif not domain_eligible:
        reason = (
            f'No active Contract assignment in '
            f'{shift_instance.schedule_version.domain.name}.'
        )
    elif not facility_eligible:
        reason = f'Contract does not include {shift_instance.facility.name}.'
    elif not block_date_eligible:
        reason = 'User is unavailable on this date under their Temporary Partial Block Contract.'
    else:
        overlapping_assignment = _overlapping_assignment_for_physician(
            physician,
            shift_instance,
        )
        if overlapping_assignment:
            reason = _overlapping_assignment_message(physician, overlapping_assignment)
            can_assign = False
        else:
            reason = ''

    return {
        'domain_eligible': domain_eligible,
        'facility_eligible': facility_eligible,
        'block_date_eligible': block_date_eligible,
        'can_assign': can_assign,
        'ineligibility_reason': reason,
    }


def _assignment_context_payload(shift_instance):
    active_run = _active_optimizer_run(shift_instance.schedule_version)
    shift_instance = (
        ScheduleShiftInstance.objects.select_related(
            'facility',
            'shift_template',
            'schedule_version__domain',
            'schedule_block',
        )
        .prefetch_related('assignments__physician__user')
        .get(id=shift_instance.id)
    )
    assigned_physician_ids = set(
        shift_instance.assignments.filter(
            visible_assignment_filter(active_run)
        ).values_list('physician_id', flat=True)
    )
    eligible_physicians = []
    for physician in Physician.objects.filter(active=True).select_related('user').order_by(
        'user__last_name',
        'user__first_name',
        'id',
    ):
        display_name = _physician_display_name(physician)
        eligibility = _physician_assignment_eligibility(physician, shift_instance)
        eligible_physicians.append(
            {
                'id': physician.id,
                'name': display_name,
                'already_assigned': physician.id in assigned_physician_ids,
                **eligibility,
            }
        )
    listed_ids = {item['id'] for item in eligible_physicians}
    for assignment in shift_instance.assignments.filter(visible_assignment_filter(active_run)):
        physician = assignment.physician
        if physician.id not in listed_ids:
            eligibility = _physician_assignment_eligibility(physician, shift_instance)
            eligible_physicians.append({
                'id': physician.id,
                'name': _physician_display_name(physician),
                'already_assigned': True,
                **eligibility,
            })

    return {
        'shift_instance': ScheduleShiftInstanceSerializer(
            shift_instance,
            context={'optimizer_run_id': active_run.id if active_run else None},
        ).data,
        'eligible_physicians': eligible_physicians,
    }


@api_view(['GET', 'POST', 'PATCH'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_shift_assignments(request, block_id, shift_instance_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    shift_instance = get_object_or_404(
        ScheduleShiftInstance.objects.select_related(
            'facility',
            'schedule_version__domain',
        ),
        id=shift_instance_id,
        schedule_block=block,
    )
    if not _can_manage_build_workspace(request.user, shift_instance.schedule_version.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(block)
    if pending_conflict is not None:
        return pending_conflict

    if request.method == 'GET':
        return Response(_assignment_context_payload(shift_instance))

    if (
        block.build_status != ScheduleBlock.BuildStatus.BUILD
        or shift_instance.schedule_version.status != ScheduleVersion.Status.BUILD
    ):
        return Response(
            {'detail': 'Physicians can only be assigned in a BUILD Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    viewed_run, run_error = _requested_editable_run(request, shift_instance.schedule_version)
    if run_error:
        return run_error

    if request.method == 'PATCH' and request.data.get('physician_id') is None:
        with transaction.atomic():
            locked_instance = ScheduleShiftInstance.objects.select_for_update().get(id=shift_instance.id)
            active_run = _active_optimizer_run(locked_instance.schedule_version)
            _ensure_manual_edit_snapshot(active_run)
            locked_instance.assignments.filter(visible_assignment_filter(active_run)).delete()
            locked_instance.is_locked_open = bool(request.data.get('is_locked_open', False))
            locked_instance.save(update_fields=['is_locked_open', 'updated_at'])
            _set_active_run_locked_open(locked_instance, locked_instance.is_locked_open)
            _sync_shift_instance_status(locked_instance)
            _mark_schedule_score_stale(locked_instance.schedule_version, viewed_run)
        return Response(_assignment_context_payload(locked_instance))

    try:
        physician_id = int(request.data.get('physician_id'))
    except (TypeError, ValueError):
        return Response(
            {'physician_id': 'physician_id is required and must be a valid integer.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    physician = get_object_or_404(
        Physician.objects.select_related('user'),
        id=physician_id,
    )
    if not physician.active:
        return Response(
            {'physician_id': 'Physician is inactive.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    eligibility = _physician_assignment_eligibility(physician, shift_instance)
    if not eligibility['can_assign']:
        return Response(
            {
                'physician_id': eligibility['ineligibility_reason']
                or 'Physician is not eligible for this shift instance.'
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        locked_instance = ScheduleShiftInstance.objects.select_for_update().get(
            id=shift_instance.id
        )
        active_run = _active_optimizer_run(locked_instance.schedule_version)
        if locked_instance.assignments.filter(
            visible_assignment_filter(active_run),
            shift_instance=locked_instance,
            physician=physician,
        ).exists():
            return Response(
                {'physician_id': 'Physician is already assigned to this shift instance.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if locked_instance.assignments.filter(visible_assignment_filter(active_run)).count() >= locked_instance.required_staffing:
            return Response(
                {'detail': 'This shift instance is already fully staffed.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        overlapping_assignment = _overlapping_assignment_for_physician(
            physician,
            locked_instance,
        )
        if overlapping_assignment:
            return Response(
                {'physician_id': _overlapping_assignment_message(
                    physician,
                    overlapping_assignment,
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        _ensure_manual_edit_snapshot(active_run)
        ScheduleShiftAssignment.objects.create(
            shift_instance=locked_instance,
            physician=physician,
            created_by=request.user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=active_run,
            is_locked=bool(request.data.get('is_locked', False)),
        )
        if locked_instance.is_locked_open:
            locked_instance.is_locked_open = False
            locked_instance.save(update_fields=['is_locked_open', 'updated_at'])
            _set_active_run_locked_open(locked_instance, False)
        _sync_shift_instance_status(locked_instance)
        _mark_schedule_score_stale(locked_instance.schedule_version, viewed_run)

    return Response(
        _assignment_context_payload(locked_instance),
        status=status.HTTP_201_CREATED,
    )


@api_view(['PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_shift_assignment_detail(request, block_id, shift_instance_id, assignment_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    shift_instance = get_object_or_404(
        ScheduleShiftInstance.objects.select_related('schedule_version__domain'),
        id=shift_instance_id,
        schedule_block=block,
    )
    if not _can_manage_build_workspace(request.user, shift_instance.schedule_version.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(block)
    if pending_conflict is not None:
        return pending_conflict
    if (
        block.build_status != ScheduleBlock.BuildStatus.BUILD
        or shift_instance.schedule_version.status != ScheduleVersion.Status.BUILD
    ):
        return Response(
            {'detail': 'Physicians can only be removed in a BUILD Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    viewed_run, run_error = _requested_editable_run(request, shift_instance.schedule_version)
    if run_error:
        return run_error

    assignment = get_object_or_404(
        ScheduleShiftAssignment.objects.filter(visible_assignment_filter(viewed_run)),
        id=assignment_id,
        shift_instance=shift_instance,
    )
    if request.method == 'PATCH':
        try:
            physician_id = int(request.data.get('physician_id'))
        except (TypeError, ValueError):
            return Response(
                {'physician_id': 'physician_id is required and must be a valid integer.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        physician = get_object_or_404(Physician.objects.select_related('user'), id=physician_id)
        if not physician.active:
            return Response(
                {'physician_id': 'Physician is inactive.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        eligibility = _physician_assignment_eligibility(physician, shift_instance)
        if not eligibility['can_assign']:
            return Response(
                {'physician_id': eligibility['ineligibility_reason'] or 'Physician is not eligible for this shift instance.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            locked_assignment = ScheduleShiftAssignment.objects.select_for_update().get(id=assignment.id)
            active_run = _active_optimizer_run(shift_instance.schedule_version)
            duplicate = ScheduleShiftAssignment.objects.filter(
                visible_assignment_filter(active_run),
                shift_instance=shift_instance,
                physician=physician,
            ).exclude(id=locked_assignment.id).exists()
            if duplicate:
                return Response(
                    {'physician_id': 'Physician is already assigned to this shift instance.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            overlapping_assignment = _overlapping_assignment_for_physician(
                physician,
                shift_instance,
                exclude_assignment_id=locked_assignment.id,
            )
            if overlapping_assignment:
                return Response(
                    {'physician_id': _overlapping_assignment_message(physician, overlapping_assignment)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            _ensure_manual_edit_snapshot(active_run)
            locked_assignment.physician = physician
            locked_assignment.assignment_source = ScheduleShiftAssignment.AssignmentSource.MANUAL
            locked_assignment.optimizer_run = active_run
            locked_assignment.is_locked = bool(request.data.get('is_locked', False))
            locked_assignment.created_by = request.user
            locked_assignment.save()
            if shift_instance.is_locked_open:
                shift_instance.is_locked_open = False
                shift_instance.save(update_fields=['is_locked_open', 'updated_at'])
                _set_active_run_locked_open(shift_instance, False)
            _mark_schedule_score_stale(shift_instance.schedule_version, viewed_run)
        return Response(_assignment_context_payload(shift_instance))
    with transaction.atomic():
        _ensure_manual_edit_snapshot(viewed_run)
        assignment.delete()
        _sync_shift_instance_status(shift_instance)
        _mark_schedule_score_stale(shift_instance.schedule_version, viewed_run)
    return Response(_assignment_context_payload(shift_instance))


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_version_unlock_physician_assignments(request, version_id, physician_id):
    version = get_object_or_404(
        ScheduleVersion.objects.select_related('schedule_block', 'domain'),
        id=version_id,
    )
    if not _can_manage_build_workspace(request.user, version.domain):
        return _build_workspace_forbidden_response()
    if (
        version.schedule_block.build_status != ScheduleBlock.BuildStatus.BUILD
        or version.status != ScheduleVersion.Status.BUILD
    ):
        return Response(
            {'detail': 'Assignments can only be unlocked in a BUILD Schedule Version.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    viewed_run, run_error = _requested_editable_run(request, version)
    if run_error:
        return run_error

    physician = get_object_or_404(
        Physician.objects.select_related('user'),
        id=physician_id,
    )
    with transaction.atomic():
        locked_assignments = ScheduleShiftAssignment.objects.select_for_update().filter(
            visible_assignment_filter(viewed_run),
            shift_instance__schedule_version=version,
            physician=physician,
            is_locked=True,
        )
        if locked_assignments.exists():
            _ensure_manual_edit_snapshot(viewed_run)
        unlocked_count = locked_assignments.update(
            is_locked=False,
            updated_at=timezone.now(),
        )
        if unlocked_count:
            _mark_schedule_score_stale(version, viewed_run)

    return Response({
        'detail': (
            f'Unlocked {unlocked_count} locked shift'
            f'{"" if unlocked_count == 1 else "s"} for {_physician_display_name(physician)}.'
        ),
        'physician_id': physician.id,
        'physician_name': _physician_display_name(physician),
        'unlocked_count': unlocked_count,
        'optimizer_run_id': viewed_run.id if viewed_run else None,
    })


def _synchronize_build_versions_to_shift_configuration(block):
    templates = list(
        ShiftTemplate.objects.filter(
            active=True,
            facility__active=True,
            domain=block.domain,
        ).select_related('facility').order_by(*SHIFT_TEMPLATE_DISPLAY_ORDER)
    )
    current_revision = (
        DomainShiftConfiguration.objects.filter(domain=block.domain)
        .values_list('revision', flat=True)
        .first()
        or 0
    )
    template_fingerprint = _shift_template_fingerprint(block, templates)
    created_count = updated_count = removed_count = 0
    versions = list(ScheduleVersion.objects.select_for_update().filter(
        schedule_block=block,
        domain=block.domain,
        status=ScheduleVersion.Status.BUILD,
    ))
    for version in versions:
        expected_ids = set()
        current_date = block.start_date
        while current_date <= block.end_date:
            for template in templates:
                if not template.occurs_on(current_date):
                    continue
                zone = _facility_timezone(template.facility)
                end_date = current_date + timedelta(days=1) if template.end_time <= template.start_time else current_date
                instance = ScheduleShiftInstance.objects.filter(
                    schedule_version=version,
                    date=current_date,
                    shift_template=template,
                    split_parent__isnull=True,
                ).order_by('id').first()
                expected_values = {
                    'schedule_block': block,
                    'facility': template.facility,
                    'start_datetime': datetime.combine(current_date, template.start_time, tzinfo=zone),
                    'end_datetime': datetime.combine(end_date, template.end_time, tzinfo=zone),
                    'required_staffing': template.default_staffing_count,
                }
                if instance is None:
                    instance = ScheduleShiftInstance.objects.create(
                        schedule_version=version,
                        date=current_date,
                        shift_template=template,
                        status=ScheduleShiftInstance.Status.OPEN,
                        **expected_values,
                    )
                    created_count += 1
                else:
                    changed_fields = []
                    for field, value in expected_values.items():
                        if getattr(instance, field) != value:
                            setattr(instance, field, value)
                            changed_fields.append(field)
                    if changed_fields:
                        instance.save(update_fields=[*changed_fields, 'updated_at'])
                        updated_count += 1
                expected_ids.add(instance.id)
            current_date += timedelta(days=1)

        obsolete_roots = list(
            ScheduleShiftInstance.objects.filter(
                schedule_version=version,
                date__gte=block.start_date,
                date__lte=block.end_date,
                split_parent__isnull=True,
            ).exclude(id__in=expected_ids).values_list('id', flat=True)
        )
        if obsolete_roots:
            obsolete_ids = list(ScheduleShiftInstance.objects.filter(
                Q(id__in=obsolete_roots) | Q(split_parent_id__in=obsolete_roots),
            ).values_list('id', flat=True))
            now = timezone.now()
            ShiftTrade.objects.filter(
                Q(offered_assignment__shift_instance_id__in=obsolete_ids)
                | Q(requested_assignment__shift_instance_id__in=obsolete_ids),
                status__in=[
                    ShiftTrade.Status.PENDING_RECIPIENT,
                    ShiftTrade.Status.PENDING_SCHEDULER,
                ],
            ).update(
                status=ShiftTrade.Status.CANCELLED,
                note='Cancelled because Shift Builder changed this Build workspace shift.',
                updated_at=now,
            )
            ScheduleShiftInstance.objects.filter(split_parent_id__in=obsolete_roots).delete()
            removed_count += ScheduleShiftInstance.objects.filter(id__in=obsolete_roots).count()
            ScheduleShiftInstance.objects.filter(id__in=obsolete_roots).delete()

        version.shift_template_fingerprint = template_fingerprint
        version.shift_configuration_revision = current_revision
        version.score_is_stale = True
        version.save(update_fields=[
            'shift_template_fingerprint', 'shift_configuration_revision',
            'score_is_stale', 'updated_at',
        ])
        version.optimizer_runs.update(score_is_stale=True)
    return current_revision, created_count, updated_count, removed_count


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_acknowledge_shift_changes(request, block_id):
    block = get_object_or_404(
        ScheduleBlock.objects.select_related('domain'), id=block_id,
    )
    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()
    if block.build_status != ScheduleBlock.BuildStatus.BUILD or block.published_at is not None:
        return Response(
            {'detail': 'Shift changes can only be acknowledged in an unpublished Build workspace.'},
            status=status.HTTP_409_CONFLICT,
        )
    with transaction.atomic():
        block = ScheduleBlock.objects.select_for_update().select_related('domain').get(id=block.id)
        pending = _pending_shift_change_rows(block).select_for_update()
        pending_ids = list(pending.values_list('id', flat=True))
        if not pending_ids:
            return Response({'detail': 'There are no pending Shift Builder changes.'})
        revision, created, updated, removed = _synchronize_build_versions_to_shift_configuration(block)
        now = timezone.now()
        ScheduleBlockShiftChange.objects.filter(id__in=pending_ids).update(
            acknowledged_at=now,
            acknowledged_by=request.user,
        )
        block.shift_configuration_revision = revision
        block.save(update_fields=['shift_configuration_revision', 'updated_at'])
    return Response({
        'detail': 'Shift Builder changes were acknowledged and applied.',
        'created_count': created,
        'updated_count': updated,
        'removed_count': removed,
        'shift_configuration_revision': revision,
    })


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_generate_shift_instances(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(block)
    if pending_conflict is not None:
        return pending_conflict
    if block.build_status not in {
        ScheduleBlock.BuildStatus.PRE_BUILD,
        ScheduleBlock.BuildStatus.BUILD,
    }:
        return Response(
            {'detail': 'Shift instances can only be generated for PRE_BUILD or BUILD Schedule Blocks.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        domain_id = int(request.data.get('domain_id', block.domain_id))
    except (TypeError, ValueError):
        return Response(
            {'domain_id': 'domain_id is required and must be a valid integer.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if domain_id != block.domain_id:
        return Response(
            {'domain_id': 'This Schedule Block belongs to a different Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    domain = get_object_or_404(Domain, id=block.domain_id, active=True)

    with transaction.atomic():
        version = (
            ScheduleVersion.objects.select_for_update()
            .filter(
                schedule_block=block,
                domain=domain,
                status=ScheduleVersion.Status.BUILD,
            )
            .order_by('-version_number')
            .first()
        )
        if version is None:
            latest_version_number = (
                ScheduleVersion.objects.filter(schedule_block=block, domain=domain)
                .order_by('-version_number')
                .values_list('version_number', flat=True)
                .first()
                or 0
            )
            version = ScheduleVersion.objects.create(
                schedule_block=block,
                domain=domain,
                version_number=latest_version_number + 1,
                name=f'Build {latest_version_number + 1}',
                status=ScheduleVersion.Status.BUILD,
                shift_configuration_revision=block.shift_configuration_revision,
            )

        templates = list(
            ShiftTemplate.objects.filter(active=True, facility__active=True, domain=domain)
            .select_related('facility')
            .order_by(*SHIFT_TEMPLATE_DISPLAY_ORDER)
        )
        template_fingerprint = _shift_template_fingerprint(block, templates)
        current_revision = (
            DomainShiftConfiguration.objects.filter(domain=domain)
            .values_list('revision', flat=True)
            .first()
            or 0
        )
        if (
            version.shift_template_fingerprint == template_fingerprint
            and version.shift_configuration_revision == current_revision
        ):
            total_count = ScheduleShiftInstance.objects.filter(schedule_version=version).count()
            return Response({
                'message': 'Schedule shifts are already up to date.',
                'created_count': 0,
                'updated_count': 0,
                'total_count': total_count,
                'schedule_block': ScheduleBlockSerializer(block).data,
                'schedule_version': ScheduleVersionWorkspaceSerializer(version).data,
            })
        created_count = 0
        updated_count = 0
        current_date = block.start_date
        while current_date <= block.end_date:
            for template in templates:
                if not template.occurs_on(current_date):
                    continue

                timezone_info = _facility_timezone(template.facility)
                end_date = current_date
                if template.end_time <= template.start_time:
                    end_date = current_date + timedelta(days=1)

                shift_instance, created = ScheduleShiftInstance.objects.get_or_create(
                    schedule_version=version,
                    date=current_date,
                    shift_template=template,
                    defaults={
                        'schedule_block': block,
                        'facility': template.facility,
                        'start_datetime': datetime.combine(
                            current_date,
                            template.start_time,
                            tzinfo=timezone_info,
                        ),
                        'end_datetime': datetime.combine(
                            end_date,
                            template.end_time,
                            tzinfo=timezone_info,
                        ),
                        'required_staffing': template.default_staffing_count,
                        'status': ScheduleShiftInstance.Status.OPEN,
                    },
                )
                if created:
                    created_count += 1
                else:
                    expected_values = {
                        'facility': template.facility,
                        'start_datetime': datetime.combine(
                            current_date, template.start_time, tzinfo=timezone_info,
                        ),
                        'end_datetime': datetime.combine(
                            end_date, template.end_time, tzinfo=timezone_info,
                        ),
                        'required_staffing': template.default_staffing_count,
                    }
                    updated_fields = []
                    for field, expected_value in expected_values.items():
                        if getattr(shift_instance, field) != expected_value:
                            setattr(shift_instance, field, expected_value)
                            updated_fields.append(field)
                    if updated_fields:
                        shift_instance.save(update_fields=[*updated_fields, 'updated_at'])
                        updated_count += 1
            current_date += timedelta(days=1)

        version.shift_template_fingerprint = template_fingerprint
        version.shift_configuration_revision = current_revision
        version_update_fields = [
            'shift_template_fingerprint', 'shift_configuration_revision', 'updated_at',
        ]
        if created_count or updated_count:
            version.score_is_stale = True
            version_update_fields.append('score_is_stale')
            version.optimizer_runs.update(score_is_stale=True)
        version.save(update_fields=version_update_fields)

        if block.build_status == ScheduleBlock.BuildStatus.PRE_BUILD:
            block.build_status = ScheduleBlock.BuildStatus.BUILD
            block.shift_configuration_revision = current_revision
            block.save(update_fields=[
                'build_status', 'shift_configuration_revision', 'updated_at',
            ])

    total_count = ScheduleShiftInstance.objects.filter(schedule_version=version).count()
    return Response(
        {
            'message': (
                f'Added {created_count} and updated {updated_count} schedule shifts.'
                if created_count or updated_count
                else 'Schedule shifts are already up to date.'
            ),
            'created_count': created_count,
            'updated_count': updated_count,
            'total_count': total_count,
            'schedule_block': ScheduleBlockSerializer(block).data,
            'schedule_version': ScheduleVersionWorkspaceSerializer(version).data,
        }
    )


def _planning_decimal_text(value):
    if value in (None, ''):
        return ''
    number = Decimal(str(value))
    text = format(number, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _planning_contract_defaults(contract, block):
    settings, _adjusted = generated_partial_settings(contract, block, [])
    rules = (settings.get('workload_settings') or {}).get('period_rules') or []
    original_rules = (contract.workload_settings or {}).get('period_rules') or []
    result = {}
    for units, prefix in (('HOURS', 'hours'), ('SHIFTS', 'shifts')):
        matching_indexes = [
            index for index, row in enumerate(original_rules)
            if row.get('units') == units
        ]
        if not matching_indexes:
            continue
        priority = {'SCHEDULE_BLOCK': 0, 'MONTH': 1, 'WEEK': 2}
        selected_index = min(
            matching_indexes,
            key=lambda index: priority.get(
                original_rules[index].get('period_type'), 3,
            ),
        )
        rule = rules[selected_index]
        minimum = rule.get('min_value', '')
        maximum = rule.get('max_value', '')
        values = [Decimal(str(value)) for value in (minimum, maximum) if value not in (None, '')]
        target = (
            (sum(values) / Decimal(len(values))).to_integral_value(
                rounding=ROUND_HALF_UP,
            )
            if values else None
        )
        result.update({
            f'target_{prefix}': _planning_decimal_text(target),
            f'minimum_{prefix}': _planning_decimal_text(minimum),
            f'maximum_{prefix}': _planning_decimal_text(maximum),
            f'min_{prefix}_adjustment': (
                _planning_decimal_text(target - Decimal(str(minimum)))
                if target is not None and minimum not in (None, '') else ''
            ),
            f'max_{prefix}_adjustment': (
                _planning_decimal_text(Decimal(str(maximum)) - target)
                if target is not None and maximum not in (None, '') else ''
            ),
        })
    return result


def _previous_published_block_for_planning(block):
    return (
        ScheduleBlock.objects.filter(
            domain=block.domain,
            end_date__lt=block.start_date,
            published_at__isnull=False,
        )
        .order_by('-end_date', '-published_at', '-id')
        .first()
    )


def _previous_planned_block_for_planning(block):
    return (
        ScheduleBlock.objects.filter(
            domain=block.domain,
            end_date__lt=block.start_date,
        )
        .exclude(user_planning_settings={})
        .order_by('-end_date', '-updated_at', '-id')
        .first()
    )


def _previous_published_totals(block):
    previous = _previous_published_block_for_planning(block)
    if previous is None:
        return None, {}
    version = (
        previous.schedule_versions.filter(
            published_optimizer_run__isnull=False,
        ).order_by('-version_number', '-id').first()
    )
    if version is None:
        return previous, {}
    rows = (version.original_published_snapshot or {}).get('assignments') or []
    instance_ids = [row.get('shift_instance_id') for row in rows if row.get('shift_instance_id')]
    instances = {
        instance.id: instance
        for instance in ScheduleShiftInstance.objects.filter(id__in=instance_ids)
    }
    totals = {}
    for row in rows:
        physician_id = row.get('physician_id')
        instance = instances.get(row.get('shift_instance_id'))
        if physician_id is None or instance is None:
            continue
        physician_totals = totals.setdefault(physician_id, {'hours': Decimal('0'), 'shifts': 0})
        physician_totals['hours'] += Decimal(str(
            (instance.end_datetime - instance.start_datetime).total_seconds() / 3600
        ))
        physician_totals['shifts'] += 1
    return previous, totals


def _normalized_carried_plan(block, previous, previous_plan):
    carried_fields = (
        'target_hours', 'min_hours_adjustment', 'max_hours_adjustment',
        'minimum_hours', 'maximum_hours',
        'target_shifts', 'min_shifts_adjustment', 'max_shifts_adjustment',
        'minimum_shifts', 'maximum_shifts',
    )
    carry_source = (
        previous_plan.get('partial_block_base_values')
        or previous_plan.get('workload_adjustment_base_values')
        or previous_plan
    )
    result = {field: carry_source.get(field, '') for field in carried_fields}
    if previous and block_month_count(previous) != block_month_count(block):
        ratio = Decimal(block_month_count(block)) / Decimal(block_month_count(previous))
        for field in ('target_hours', 'target_shifts'):
            value = result.get(field)
            if value not in (None, ''):
                result[field] = _planning_decimal_text(
                    (Decimal(str(value)) * ratio).to_integral_value(
                        rounding=ROUND_HALF_UP,
                    )
                )
        result['normalization_note'] = (
            f'Previous block: {block_month_count(previous)} months; current block: '
            f'{block_month_count(block)} months; proportional target applied.'
        )
    for prefix in ('hours', 'shifts'):
        target = result.get(f'target_{prefix}')
        lower = result.get(f'min_{prefix}_adjustment')
        upper = result.get(f'max_{prefix}_adjustment')
        if target not in (None, ''):
            target_decimal = Decimal(str(target))
            if lower not in (None, ''):
                result[f'minimum_{prefix}'] = _planning_decimal_text(
                    max(Decimal('0'), target_decimal - Decimal(str(lower)))
                )
            if upper not in (None, ''):
                result[f'maximum_{prefix}'] = _planning_decimal_text(
                    target_decimal + Decimal(str(upper))
                )
    return result


def _mark_block_planning_change(block, user):
    block.user_planning_updated_by = user
    block.user_planning_updated_at = timezone.now()
    block.save(update_fields=[
        'user_planning_settings', 'user_planning_updated_by',
        'user_planning_updated_at', 'updated_at',
    ])
    block.schedule_versions.update(score_is_stale=True)
    OptimizerRun.objects.filter(schedule_version__schedule_block=block).update(
        score_is_stale=True,
    )


def _block_planning_eligible_user_ids(domain):
    """Users clinically active in this domain, regardless of memberships elsewhere."""
    return (
        DomainMembership.objects.filter(
            domain=domain,
            active=True,
            clinically_active=True,
        )
        .exclude(role=DomainMembership.Role.VIEW_ONLY)
        .values_list('user_id', flat=True)
    )


@api_view(['GET', 'PATCH'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_users(request, block_id):
    block = get_object_or_404(
        ScheduleBlock.objects.select_related('domain__region'), id=block_id,
    )
    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()
    read_only = block.build_status in {
        ScheduleBlock.BuildStatus.PREVIEW, ScheduleBlock.BuildStatus.ARCHIVE,
    } or block.published_at is not None
    eligible_user_ids = _block_planning_eligible_user_ids(block.domain)

    assignments = list(
        ContractUserAssignment.objects.filter(
            domain=block.domain,
            contract__active=True,
            physician__active=True,
            physician__user_id__in=eligible_user_ids,
        )
        .select_related('contract', 'physician__user', 'domain')
        .prefetch_related('contract__facilities')
        .distinct()
        .order_by('physician__user__last_name', 'physician__user__first_name', 'physician_id')
    )
    assigned_physician_ids = {assignment.physician_id for assignment in assignments}
    missing_contract_users = list(
        Physician.objects.filter(
            active=True,
            user_id__in=eligible_user_ids,
        )
        .exclude(id__in=assigned_physician_ids)
        .order_by('user__last_name', 'user__first_name', 'id')
        .values_list('display_name', 'user__first_name', 'user__last_name')
    )
    if missing_contract_users:
        names = [
            display_name or f'{first_name} {last_name}'.strip()
            for display_name, first_name, last_name in missing_contract_users
        ]
        return Response(
            {
                'detail': (
                    'Every clinically active user must have an active Contract before '
                    f'block planning can continue: {", ".join(names)}.'
                ),
                'missing_contract_users': names,
            },
            status=status.HTTP_409_CONFLICT,
        )

    planning_previous = _previous_planned_block_for_planning(block)
    planning_previous_settings = (
        planning_previous.user_planning_settings if planning_previous else {}
    )

    if request.method == 'PATCH':
        if read_only:
            return Response(
                {'detail': 'Published and Preview Schedule Block user plans are read only.'},
                status=status.HTTP_409_CONFLICT,
            )
        allowed_ids = {assignment.physician_id for assignment in assignments}
        assignment_by_physician = {
            assignment.physician_id: assignment for assignment in assignments
        }
        rows = request.data.get('users')
        if not isinstance(rows, list):
            return Response({'users': 'Provide a list of user planning rows.'}, status=status.HTTP_400_BAD_REQUEST)
        settings = copy.deepcopy(block.user_planning_settings or {})
        numeric_fields = (
            'target_hours', 'min_hours_adjustment', 'max_hours_adjustment',
            'minimum_hours', 'maximum_hours', 'target_shifts',
            'min_shifts_adjustment', 'max_shifts_adjustment',
            'minimum_shifts', 'maximum_shifts',
        )
        errors = {}
        for row in rows:
            try:
                physician_id = int(row.get('physician_id'))
            except (TypeError, ValueError):
                errors['physician_id'] = 'Every row requires a valid user.'
                continue
            if physician_id not in allowed_ids:
                errors[str(physician_id)] = 'User is not clinically active with an applicable Contract in this Domain.'
                continue
            current = copy.deepcopy(settings.get(str(physician_id), {}))
            previous_plan = (planning_previous_settings or {}).get(
                str(physician_id), {},
            )
            carried_from_partial_block = bool(
                previous_plan.get('temporary_contract_source')
                or previous_plan.get('unavailable_dates')
            )
            if carried_from_partial_block and not current.get(
                'carry_forward_confirmed', False,
            ):
                if row.get('carry_forward_confirmed') is not True:
                    errors[f'{physician_id}.carry_forward_confirmed'] = (
                        'This user was partial in the preceding block. Confirm or '
                        'adjust the carried full-block hours before saving.'
                    )
                    continue
                current['carry_forward_confirmed'] = True
            if row.get('clear_workload_adjustment') is True:
                current.pop('workload_adjusted', None)
                current.pop('workload_adjustment_base_values', None)
            if row.get('apply_workload_adjustment') is True:
                raw_base = row.get('workload_adjustment_base_values')
                if not isinstance(raw_base, dict):
                    errors[f'{physician_id}.workload_adjustment'] = 'The original Block Hours values are required.'
                elif not current.get('workload_adjustment_base_values'):
                    base_values = {}
                    for field in (
                        'target_hours', 'min_hours_adjustment', 'max_hours_adjustment',
                        'minimum_hours', 'maximum_hours',
                    ):
                        value = raw_base.get(field, '')
                        if value in (None, ''):
                            continue
                        try:
                            number = Decimal(str(value))
                        except (InvalidOperation, TypeError, ValueError):
                            errors[f'{physician_id}.workload_adjustment_base_values.{field}'] = 'Enter a valid nonnegative number.'
                            continue
                        if not number.is_finite() or number < 0:
                            errors[f'{physician_id}.workload_adjustment_base_values.{field}'] = 'Enter a valid nonnegative number.'
                            continue
                        base_values[field] = _planning_decimal_text(number)
                    current['workload_adjustment_base_values'] = base_values
                current['workload_adjusted'] = True
            for field in numeric_fields:
                value = row.get(field, '')
                if value in (None, ''):
                    current.pop(field, None)
                    continue
                try:
                    number = Decimal(str(value))
                except (InvalidOperation, TypeError, ValueError):
                    errors[f'{physician_id}.{field}'] = 'Enter a valid nonnegative number.'
                    continue
                if not number.is_finite() or number < 0:
                    errors[f'{physician_id}.{field}'] = 'Enter a valid nonnegative number.'
                    continue
                if 'shifts' in field and number != number.to_integral_value():
                    errors[f'{physician_id}.{field}'] = 'Shift values must be whole numbers.'
                    continue
                current[field] = _planning_decimal_text(number)
            for prefix in ('hours', 'shifts'):
                minimum = current.get(f'minimum_{prefix}')
                maximum = current.get(f'maximum_{prefix}')
                if minimum not in (None, '') and maximum not in (None, '') and Decimal(minimum) > Decimal(maximum):
                    errors[f'{physician_id}.{prefix}'] = 'Minimum cannot exceed maximum.'
            current['updated_by'] = request.user.get_full_name() or request.user.username
            current['updated_at'] = timezone.now().isoformat()
            current['parent_contract_id'] = assignment_by_physician[physician_id].contract_id
            current['parent_contract_updated_at'] = assignment_by_physician[physician_id].contract.updated_at.isoformat()
            settings[str(physician_id)] = current
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)
        block.user_planning_settings = settings
        _mark_block_planning_change(block, request.user)

    previous, actual_totals = _previous_published_totals(block)
    previous_settings = planning_previous_settings
    current_settings = block.user_planning_settings or {}
    user_rows = []
    for assignment in assignments:
        effective_contract = effective_contract_for_assignment(assignment)
        defaults = _planning_contract_defaults(effective_contract, block)
        previous_plan = (previous_settings or {}).get(str(assignment.physician_id), {})
        inherited = (
            _normalized_carried_plan(block, previous, previous_plan)
            if previous_plan else defaults
        )
        stored_plan = copy.deepcopy(current_settings.get(str(assignment.physician_id), {}))
        carried_from_partial_block = bool(
            previous_plan.get('temporary_contract_source')
            or previous_plan.get('unavailable_dates')
        )
        for field in (
            'target_hours', 'min_hours_adjustment', 'max_hours_adjustment',
            'minimum_hours', 'maximum_hours', 'target_shifts',
            'min_shifts_adjustment', 'max_shifts_adjustment',
            'minimum_shifts', 'maximum_shifts',
        ):
            if stored_plan.get(field) in (None, ''):
                stored_plan.pop(field, None)
        plan = {**inherited, **stored_plan}
        source_plan = current_settings.get(str(assignment.physician_id), {}) or previous_plan
        parent_contract_changed = bool(
            source_plan
            and (
                source_plan.get('parent_contract_id') not in (None, assignment.contract_id)
                or (
                    source_plan.get('parent_contract_updated_at')
                    and source_plan.get('parent_contract_updated_at') != assignment.contract.updated_at.isoformat()
                )
            )
        )
        totals = actual_totals.get(assignment.physician_id, {})
        user_rows.append({
            'physician_id': assignment.physician_id,
            'name': assignment.physician.display_name or assignment.physician.user.get_full_name() or assignment.physician.user.username,
            'contract_id': assignment.contract_id,
            'contract_name': assignment.contract.name,
            'contract_updated_at': assignment.contract.updated_at,
            'manual_assignment_only': assignment.contract.manual_assignment_only,
            'previous_hours': _planning_decimal_text(totals.get('hours')),
            'previous_shifts': totals.get('shifts', ''),
            'partial_block': bool(plan.get('temporary_contract_source') or plan.get('unavailable_dates')),
            'carried_from_partial_block': carried_from_partial_block,
            'carry_confirmation_required': bool(
                carried_from_partial_block
                and not stored_plan.get('carry_forward_confirmed', False)
            ),
            'carry_forward_confirmed': bool(
                stored_plan.get('carry_forward_confirmed', False)
            ),
            'excluded': len(plan.get('unavailable_dates') or []) == (block.end_date - block.start_date).days + 1,
            'parent_contract_changed': parent_contract_changed,
            'parent_defaults': defaults,
            'workload_adjusted': bool(plan.get('workload_adjusted')),
            'workload_adjustment_base_values': plan.get('workload_adjustment_base_values') or {},
            **plan,
        })
    return Response({
        'schedule_block': ScheduleBlockSerializer(block).data,
        'read_only': read_only,
        'previous_block': (
            {'id': previous.id, 'name': previous.generated_name, 'months': block_month_count(previous)}
            if previous else None
        ),
        'planning_source_block': (
            {
                'id': planning_previous.id,
                'name': planning_previous.generated_name,
                'months': block_month_count(planning_previous),
            }
            if planning_previous else None
        ),
        'current_block_months': block_month_count(block),
        'users': user_rows,
    })


@api_view(['GET', 'PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_partial_user(request, block_id, physician_id):
    block = get_object_or_404(
        ScheduleBlock.objects.select_related('domain__region'), id=block_id,
    )
    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()
    assignment = get_object_or_404(
        ContractUserAssignment.objects.select_related(
            'contract', 'domain__region', 'physician__user',
        ).prefetch_related('contract__facilities'),
        domain=block.domain,
        physician_id=physician_id,
        physician__active=True,
        physician__user_id__in=_block_planning_eligible_user_ids(block.domain),
        contract__active=True,
    )
    read_only = block.build_status in {
        ScheduleBlock.BuildStatus.PREVIEW, ScheduleBlock.BuildStatus.ARCHIVE,
    } or block.published_at is not None
    settings = copy.deepcopy(block.user_planning_settings or {})
    plan = copy.deepcopy(settings.get(str(physician_id), {}))

    if request.method == 'DELETE':
        if read_only:
            return Response({'detail': 'Published and Preview Schedule Blocks are read only.'}, status=status.HTTP_409_CONFLICT)
        plan.pop('unavailable_dates', None)
        plan.pop('temporary_rule_overrides', None)
        plan.pop('temporary_contract_source', None)
        base_values = plan.pop('partial_block_base_values', {})
        plan.pop('workload_adjusted', None)
        plan.pop('workload_adjustment_base_values', None)
        for field in BLOCK_VALUE_FIELDS:
            if field in base_values:
                plan[field] = base_values[field]
            else:
                plan.pop(field, None)
        settings[str(physician_id)] = plan
        block.user_planning_settings = settings
        _mark_block_planning_change(block, request.user)

    if request.method == 'PATCH':
        if read_only:
            return Response({'detail': 'Published and Preview Schedule Blocks are read only.'}, status=status.HTTP_409_CONFLICT)
        if 'unavailable_dates' in request.data:
            plan.pop('workload_adjusted', None)
            plan.pop('workload_adjustment_base_values', None)
            raw_dates = request.data.get('unavailable_dates')
            if not isinstance(raw_dates, list):
                return Response({'unavailable_dates': 'Provide a list of dates.'}, status=status.HTTP_400_BAD_REQUEST)
            unavailable_dates = []
            for value in raw_dates:
                try:
                    parsed = date_type.fromisoformat(str(value))
                except ValueError:
                    return Response({'unavailable_dates': f'{value} is not a valid date.'}, status=status.HTTP_400_BAD_REQUEST)
                if parsed < block.start_date or parsed > block.end_date:
                    return Response({'unavailable_dates': f'{value} is outside this Schedule Block.'}, status=status.HTTP_400_BAD_REQUEST)
                unavailable_dates.append(parsed.isoformat())
            plan['unavailable_dates'] = sorted(set(unavailable_dates))
            if 'partial_block_base_values' not in plan:
                plan['partial_block_base_values'] = {
                    field: plan[field]
                    for field in BLOCK_VALUE_FIELDS
                    if plan.get(field) not in (None, '')
                }
            effective_block_values = prorated_block_values(
                plan.get('partial_block_base_values') or {},
                block,
                plan['unavailable_dates'],
            )
            for field in BLOCK_VALUE_FIELDS:
                if field in effective_block_values:
                    plan[field] = effective_block_values[field]
                else:
                    plan.pop(field, None)
            plan.setdefault('temporary_rule_overrides', {})
            plan['temporary_contract_source'] = {
                'contract_id': assignment.contract_id,
                'contract_updated_at': assignment.contract.updated_at.isoformat(),
            }
        if 'overrides' in request.data:
            if not isinstance(request.data.get('overrides'), dict):
                return Response({'overrides': 'Provide rule overrides as an object.'}, status=status.HTTP_400_BAD_REQUEST)
            effective_parent = effective_contract_for_assignment(assignment)
            generated, _paths = generated_partial_settings(
                effective_parent, block, plan.get('unavailable_dates') or [],
            )
            try:
                _settings, normalized = apply_manual_temporary_overrides(
                    effective_parent, generated, request.data.get('overrides') or {},
                )
            except ValueError as exc:
                return Response({'overrides': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            plan['temporary_rule_overrides'] = normalized
        if 'block_values' in request.data:
            block_values = request.data.get('block_values')
            if not isinstance(block_values, dict):
                return Response({'block_values': 'Provide block values as an object.'}, status=status.HTTP_400_BAD_REQUEST)
            for field in (
                'target_hours', 'minimum_hours', 'maximum_hours',
                'target_shifts', 'minimum_shifts', 'maximum_shifts',
            ):
                value = block_values.get(field, '')
                if value in (None, ''):
                    plan.pop(field, None)
                    continue
                try:
                    number = Decimal(str(value))
                except (InvalidOperation, TypeError, ValueError):
                    return Response({f'block_values.{field}': 'Enter a valid nonnegative number.'}, status=status.HTTP_400_BAD_REQUEST)
                if not number.is_finite() or number < 0 or ('shifts' in field and number != number.to_integral_value()):
                    return Response({f'block_values.{field}': 'Enter a valid nonnegative whole number for shifts.'}, status=status.HTTP_400_BAD_REQUEST)
                plan[field] = _planning_decimal_text(number)
            for prefix in ('hours', 'shifts'):
                minimum = plan.get(f'minimum_{prefix}')
                maximum = plan.get(f'maximum_{prefix}')
                if minimum not in (None, '') and maximum not in (None, '') and Decimal(minimum) > Decimal(maximum):
                    return Response({f'block_values.{prefix}': 'Minimum cannot exceed maximum.'}, status=status.HTTP_400_BAD_REQUEST)
        plan['updated_by'] = request.user.get_full_name() or request.user.username
        plan['updated_at'] = timezone.now().isoformat()
        settings[str(physician_id)] = plan
        block.user_planning_settings = settings
        _mark_block_planning_change(block, request.user)

    effective_parent = effective_contract_for_assignment(assignment)
    unavailable_dates = plan.get('unavailable_dates') or []
    generated, adjusted_paths = generated_partial_settings(
        effective_parent, block, unavailable_dates,
    )
    generated, manual = apply_manual_temporary_overrides(
        effective_parent, generated, plan.get('temporary_rule_overrides') or {},
    )
    temporary = copy.copy(effective_parent)
    for field, value in generated.items():
        setattr(temporary, field, value)
    parent_values = contract_rule_values(effective_parent)
    effective_values = contract_rule_values(temporary)
    rules = []
    for path, parent_value in parent_values.items():
        if path not in effective_values:
            continue
        rules.append({
            'path': path,
            'section': path.split('.', 1)[0],
            'label': _contract_rule_path_label(effective_parent, path),
            'parent_value': parent_value,
            'effective_value': effective_values[path],
            'atlas_adjusted': path in adjusted_paths,
            'overridden': path in manual,
        })
    return Response({
        'physician_id': assignment.physician_id,
        'user_name': assignment.physician.display_name or assignment.physician.user.get_full_name() or assignment.physician.user.username,
        'contract_id': assignment.contract_id,
        'contract_name': assignment.contract.name,
        'domain_name': block.domain.name,
        'region_name': block.domain.region.name,
        'schedule_block': ScheduleBlockSerializer(block).data,
        'read_only': read_only,
        'unavailable_dates': unavailable_dates,
        'block_values': {
            field: plan.get(field, '')
            for field in (
                'target_hours', 'minimum_hours', 'maximum_hours',
                'target_shifts', 'minimum_shifts', 'maximum_shifts',
            )
        },
        'rules': rules,
        'adjusted_sections': sorted({path.split('.', 1)[0] for path in adjusted_paths}),
        'manual_override_count': len(manual),
    })


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_blocks_list_create(request):
    if request.method == 'GET':
        full_access_domain_ids = (
            permitted_domain_ids(request.user, 'manage_build_workspace')
            | permitted_domain_ids(request.user, 'administer_requests')
            | permitted_domain_ids(request.user, 'approve_pickups_trades')
        )
        regular_block_ids = _request_blocks_for_regular_user(request.user).values_list('id', flat=True)
        blocks = ScheduleBlock.objects.filter(
            Q(domain_id__in=full_access_domain_ids) | Q(id__in=regular_block_ids),
        ).distinct()
        blocks = blocks.select_related('domain__region')
        domain_id = request.query_params.get('domain')
        region_id = request.query_params.get('region')
        if domain_id:
            blocks = blocks.filter(domain_id=domain_id)
        elif region_id:
            blocks = blocks.filter(domain__region_id=region_id)
        blocks = list(blocks)
        payload = [_serialize_schedule_block_for_user(request.user, block) for block in blocks]
        physician = _resolve_self_physician(request.user)
        requests_by_block = {}
        if physician is not None:
            own_requests = (
                ScheduleRequest.objects.filter(
                    schedule_block__in=blocks,
                    physician=physician,
                    request_scope=ScheduleRequest.RequestScope.USER,
                )
                .select_related('physician__user')
                .prefetch_related('shift_templates__facility')
                .order_by('date')
            )
            for schedule_request in own_requests:
                requests_by_block.setdefault(schedule_request.schedule_block_id, []).append(schedule_request)
        for block_payload in payload:
            block_payload['my_requests'] = ScheduleRequestSerializer(
                requests_by_block.get(block_payload['id'], []),
                many=True,
            ).data
        return Response(payload)

    serializer = ScheduleBlockSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    start_date = serializer.validated_data['start_date']
    end_date = serializer.validated_data['end_date']
    domain = serializer.validated_data['domain']
    if not _can_manage_build_workspace(request.user, domain):
        return _build_workspace_forbidden_response()
    acknowledged_overlap = bool(request.data.get('acknowledge_overlap', False))

    if _has_published_overlap(domain, start_date, end_date) and not acknowledged_overlap:
        return Response(
            {
                'warning': (
                    'A published Schedule Block already exists for one or more dates in this period. '
                    'If this Schedule Block is later published it will replace the existing Live '
                    'Schedule for those dates.'
                ),
                'requires_acknowledgement': True,
            },
            status=status.HTTP_409_CONFLICT,
        )

    configuration_revision = (
        DomainShiftConfiguration.objects.filter(domain=domain)
        .values_list('revision', flat=True)
        .first()
        or 0
    )
    block = serializer.save(
        build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        shift_configuration_revision=configuration_revision,
    )
    return Response(ScheduleBlockSerializer(block).data, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_detail(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain__region'), id=block_id)

    if request.method == 'GET':
        if not _can_access_schedule_block(request.user, block):
            return _build_workspace_forbidden_response()
        return Response(_serialize_schedule_block_for_user(request.user, block))

    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()

    if request.method == 'PATCH':
        partial = True
        serializer = ScheduleBlockSerializer(block, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    if block.published_at is not None:
        return Response(
            {'detail': 'Unpublish this Schedule Block before deleting it.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        ShiftTrade.objects.filter(
            Q(offered_assignment__shift_instance__schedule_block=block)
            | Q(requested_assignment__shift_instance__schedule_block=block)
        ).delete()
        ScheduleShiftAssignment.objects.filter(
            shift_instance__schedule_block=block,
        ).delete()
        # Applied imports intentionally protect their Schedule Block for audit
        # purposes. Once the scheduler explicitly deletes the entire unpublished
        # block, those block-specific import records no longer have a schedule to
        # audit and must be removed with it.
        ScheduleImportBatch.objects.filter(schedule_block=block).delete()
        # Split segments protect their parent instance. Both instances belong to
        # this block and will be deleted below, so release the intra-block link
        # first instead of allowing PROTECT to abort the block deletion.
        ScheduleShiftInstance.objects.filter(
            schedule_block=block,
            split_parent__isnull=False,
        ).update(split_parent=None)
        block.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_enter_preview(request, block_id):
    block = get_object_or_404(
        ScheduleBlock.objects.select_related('domain', 'preview_optimizer_run'), id=block_id,
    )
    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()
    pending_conflict = _pending_shift_change_conflict(block)
    if pending_conflict is not None:
        return pending_conflict

    if block.build_status == ScheduleBlock.BuildStatus.ARCHIVE:
        return Response({'detail': 'Archived Schedule Blocks cannot enter preview.'}, status=status.HTTP_400_BAD_REQUEST)

    optimizer_run_id = request.data.get('optimizer_run_id')
    if optimizer_run_id in (None, ''):
        return Response(
            {'optimizer_run_id': 'Select the completed optimizer run to preview.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        optimizer_run_id = int(optimizer_run_id)
    except (TypeError, ValueError):
        return Response(
            {'optimizer_run_id': 'optimizer_run_id must be a valid optimizer run ID.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    preview_run = get_object_or_404(
        OptimizerRun,
        id=optimizer_run_id,
        schedule_version__schedule_block=block,
        schedule_version__domain=block.domain,
    )
    if preview_run.status != OptimizerRun.Status.COMPLETED:
        return Response(
            {'optimizer_run_id': 'Only a completed optimizer run can enter preview.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if optimizer_run_score_is_stale(preview_run):
        return Response(
            {'optimizer_run_id': 'This run was scored under prior schedule or scoring rules and cannot be previewed or published. Start a new optimizer run from it first.'},
            status=status.HTTP_409_CONFLICT,
        )

    if block.build_status == ScheduleBlock.BuildStatus.PREVIEW:
        if block.preview_optimizer_run_id != preview_run.id:
            return Response(
                {'detail': 'Move the Schedule Block back to BUILD before previewing a different run.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(ScheduleBlockSerializer(block).data)

    # Request intake is out of scope; allow PRE_BUILD to progress into PREVIEW for lifecycle testing.
    if block.build_status in {ScheduleBlock.BuildStatus.PRE_BUILD, ScheduleBlock.BuildStatus.BUILD}:
        block.build_status = ScheduleBlock.BuildStatus.PREVIEW
        block.preview_optimizer_run = preview_run
        block.save(update_fields=['build_status', 'preview_optimizer_run', 'updated_at'])
        return Response(ScheduleBlockSerializer(block).data)

    return Response({'detail': 'Schedule Block cannot enter preview from its current state.'}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_move_back_to_build(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not _can_manage_build_workspace(request.user, block.domain):
        return _build_workspace_forbidden_response()
    if block.build_status != ScheduleBlock.BuildStatus.PREVIEW:
        return Response(
            {'detail': 'Only PREVIEW Schedule Blocks can move back to BUILD.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    block.build_status = ScheduleBlock.BuildStatus.BUILD
    block.preview_optimizer_run = None
    block.save(update_fields=['build_status', 'preview_optimizer_run', 'updated_at'])
    return Response(ScheduleBlockSerializer(block).data)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_publish(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not (
        _can_manage_build_workspace(request.user, block.domain)
        and has_permission(request.user, 'publish_schedule', domain=block.domain)
    ):
        return Response(
            {'detail': 'Publish schedule permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if block.build_status != ScheduleBlock.BuildStatus.PREVIEW:
        return Response({'detail': 'Only PREVIEW Schedule Blocks can be published.'}, status=status.HTTP_400_BAD_REQUEST)

    optimizer_run_id = request.data.get('optimizer_run_id')
    if optimizer_run_id in (None, ''):
        return Response(
            {'optimizer_run_id': 'Select the completed optimizer run to publish.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        optimizer_run_id = int(optimizer_run_id)
    except (TypeError, ValueError):
        return Response(
            {'optimizer_run_id': 'optimizer_run_id must be a valid optimizer run ID.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    published_run = get_object_or_404(
        OptimizerRun.objects.select_related('schedule_version'),
        id=optimizer_run_id,
        schedule_version__schedule_block=block,
        schedule_version__domain=block.domain,
    )
    if published_run.status != OptimizerRun.Status.COMPLETED:
        return Response(
            {'optimizer_run_id': 'Only a completed optimizer run can be published.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if optimizer_run_score_is_stale(published_run):
        return Response(
            {'optimizer_run_id': 'This run was scored under prior schedule or scoring rules and cannot be published. Start a new optimizer run from it first.'},
            status=status.HTTP_409_CONFLICT,
        )
    if block.preview_optimizer_run_id != published_run.id:
        return Response(
            {'optimizer_run_id': 'Only the optimizer run currently in Preview can be published.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    acknowledged_overlap = bool(request.data.get('acknowledge_overlap', False))
    if _has_published_overlap(
        block.domain,
        block.start_date,
        block.end_date,
        exclude_id=block.id,
    ) and not acknowledged_overlap:
        return Response(
            {
                'warning': (
                    'You are about to replace an existing Live Schedule for one or more dates.\n\n'
                    'The previous published Schedule Block will remain archived as the historical '
                    'schedule of record.\n\n'
                    'Continue?'
                ),
                'requires_acknowledgement': True,
            },
            status=status.HTTP_409_CONFLICT,
        )

    version = published_run.schedule_version
    report = build_violation_report(version, optimizer_run=published_run)
    frozen_report = json.loads(json.dumps(report, cls=DjangoJSONEncoder))
    published_assignments = assignments_for_viewed_run(version, published_run).order_by(
        'shift_instance_id', 'physician_id', 'id',
    )
    original_published_snapshot = {
        'published_at': timezone.now().isoformat(),
        'optimizer_run_id': published_run.id,
        'optimizer_run_number': published_run.run_number,
        'assignments': [
            {
                'shift_instance_id': assignment.shift_instance_id,
                'physician_id': assignment.physician_id,
                'assignment_source': assignment.assignment_source,
                'is_locked': assignment.is_locked,
            }
            for assignment in published_assignments
        ],
        'locked_open_shift_instance_ids': list(
            published_run.locked_open_shift_instance_ids or []
        ),
    }
    frozen_snapshot = json.loads(json.dumps(
        original_published_snapshot, cls=DjangoJSONEncoder,
    ))

    with transaction.atomic():
        block = ScheduleBlock.objects.select_for_update().get(id=block.id)
        block.published_at = timezone.now()
        block.build_status = ScheduleBlock.BuildStatus.ARCHIVE
        block.preview_optimizer_run = None
        block.save(update_fields=[
            'published_at', 'build_status', 'preview_optimizer_run', 'updated_at',
        ])
        ScheduleVersion.objects.filter(
            schedule_block=block,
            domain=block.domain,
        ).exclude(id=version.id).update(
            published_optimizer_run=None,
            published_violation_report={},
            original_published_snapshot={},
        )
        ScheduleVersion.objects.filter(id=version.id).update(
            published_optimizer_run=published_run,
            published_violation_report=frozen_report,
            original_published_snapshot=frozen_snapshot,
            score_is_stale=False,
        )
        OptimizerRun.objects.filter(id=published_run.id).update(score_is_stale=False)
    return Response(ScheduleBlockSerializer(block).data)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_unpublish(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not (
        _can_manage_build_workspace(request.user, block.domain)
        and has_permission(request.user, 'unpublish_schedule', domain=block.domain)
    ):
        return Response(
            {'detail': 'Unpublish schedule permission is required for this Domain.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if block.build_status != ScheduleBlock.BuildStatus.ARCHIVE or block.published_at is None:
        return Response(
            {'detail': 'Only a published Schedule Block can be returned to BUILD.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        block.published_at = None
        block.build_status = ScheduleBlock.BuildStatus.BUILD
        block.save(update_fields=['published_at', 'build_status', 'updated_at'])
        versions = ScheduleVersion.objects.filter(schedule_block=block)
        version_ids = list(versions.values_list('id', flat=True))
        versions.update(
            score_is_stale=True,
        )
        OptimizerRun.objects.filter(schedule_version_id__in=version_ids).update(
            score_is_stale=True,
        )
    return Response(ScheduleBlockSerializer(block).data)


def _published_backdate_authority(block):
    published_blocks, authority = _published_schedule_authority([block.domain_id])
    blocks_by_id = {row.id: row for row in published_blocks}
    authoritative_dates = sorted(
        candidate_date
        for (domain_id, candidate_date), block_id in authority.items()
        if domain_id == block.domain_id and block_id in blocks_by_id
    )
    return blocks_by_id, authority, authoritative_dates


def _published_version_and_run(block):
    version = (
        ScheduleVersion.objects.filter(
            schedule_block=block,
            domain=block.domain,
            published_optimizer_run__isnull=False,
        ).select_related('published_optimizer_run').order_by('-version_number').first()
    )
    if version is None:
        version = (
            ScheduleVersion.objects.filter(schedule_block=block, domain=block.domain)
            .select_related('published_optimizer_run').order_by('-version_number').first()
        )
    run = version.published_optimizer_run if version else None
    if version is not None and run is None:
        run = version.optimizer_runs.filter(status=OptimizerRun.Status.COMPLETED).order_by(
            '-is_active', '-run_number',
        ).first()
    return version, run


def _parse_backdate_request(block, data):
    raw_template_ids = data.get('shift_template_ids')
    if not isinstance(raw_template_ids, list) or not raw_template_ids:
        return None, Response(
            {'shift_template_ids': 'Select at least one Shift.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        template_ids = list(dict.fromkeys(int(value) for value in raw_template_ids))
    except (TypeError, ValueError):
        return None, Response(
            {'shift_template_ids': 'One or more selected Shifts are invalid.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    templates = list(
        ShiftTemplate.objects.filter(
            id__in=template_ids,
            domain=block.domain,
        ).select_related('facility').order_by(*SHIFT_TEMPLATE_DISPLAY_ORDER)
    )
    if len(templates) != len(template_ids):
        return None, Response(
            {'shift_template_ids': 'Select Shifts from this Domain.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    start_date = _parse_request_date(data.get('start_date'))
    end_date = _parse_request_date(data.get('end_date')) if data.get('end_date') else None
    if start_date is None:
        return None, Response(
            {'start_date': 'Select the first date to change.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    blocks_by_id, authority, authoritative_dates = _published_backdate_authority(block)
    today = timezone.localdate()
    future_dates = [candidate for candidate in authoritative_dates if candidate >= today]
    if not future_dates:
        return None, Response(
            {'detail': 'This Domain has no current or future published shifts to change.'},
            status=status.HTTP_409_CONFLICT,
        )
    horizon_end = max(future_dates)
    if start_date < today:
        return None, Response(
            {'start_date': 'Backdate Shifts cannot change a date before today.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if start_date > horizon_end:
        return None, Response(
            {'start_date': 'The starting date is after the current published schedule.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    effective_end = end_date or horizon_end
    if effective_end < start_date:
        return None, Response(
            {'end_date': 'The ending date must be on or after the starting date.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if effective_end > horizon_end:
        return None, Response(
            {'end_date': 'The ending date cannot extend past the current published schedule.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return {
        'templates': templates,
        'start_date': start_date,
        'end_date': effective_end,
        'published_end_date': horizon_end,
        'blocks_by_id': blocks_by_id,
        'authority': authority,
    }, None


def _backdate_shift_label(facility, start_time, end_time):
    return f'{facility.short_name} {_format_template_time(start_time)}-{_format_template_time(end_time)}'


def _latest_shift_template_revisions(template_ids):
    revisions = {}
    for template_id, revision in (
        ShiftTemplateChange.objects.filter(shift_template_id__in=template_ids)
        .order_by('shift_template_id', '-revision')
        .values_list('shift_template_id', 'revision')
    ):
        revisions.setdefault(template_id, revision)
    return revisions


def _actionable_backdate_templates(
    block,
    templates,
    *,
    blocks_by_id,
    authority,
    start_date,
    end_date,
):
    """Return only templates that differ from the current published schedule.

    This comparison intentionally uses the dated published instances rather
    than the change log. It therefore remains accurate for schedules and Shift
    Builder edits created before revision tracking was introduced, and removes
    a template from the picker immediately after its changes are applied.
    """
    templates = list(templates)
    if not templates or start_date is None or end_date is None:
        return []

    version_run_by_block = {}
    relevant_dates = []
    current_date = start_date
    while current_date <= end_date:
        authoritative_block_id = authority.get((block.domain_id, current_date))
        authoritative_block = blocks_by_id.get(authoritative_block_id)
        if authoritative_block is not None:
            if authoritative_block.id not in version_run_by_block:
                version_run_by_block[authoritative_block.id] = _published_version_and_run(
                    authoritative_block,
                )
            version, published_run = version_run_by_block[authoritative_block.id]
            if version is not None and published_run is not None:
                relevant_dates.append((current_date, version, published_run))
        current_date += timedelta(days=1)

    version_ids = {version.id for _candidate_date, version, _run in relevant_dates}
    instances_by_key = {}
    if version_ids:
        instances = (
            ScheduleShiftInstance.objects.filter(
                schedule_version_id__in=version_ids,
                date__gte=start_date,
                date__lte=end_date,
                shift_template_id__in=[template.id for template in templates],
                split_parent__isnull=True,
            )
            .select_related('facility')
            .prefetch_related('split_segments')
            .order_by('id')
        )
        for instance in instances:
            instances_by_key.setdefault(
                (instance.schedule_version_id, instance.date, instance.shift_template_id),
                [],
            ).append(instance)

    actionable_ids = set()
    latest_revisions = _latest_shift_template_revisions(
        [template.id for template in templates],
    )
    now = timezone.now()
    for candidate_date, version, published_run in relevant_dates:
        day_name = candidate_date.strftime('%A')
        for template in templates:
            if template.id in actionable_ids:
                continue
            zone = _facility_timezone(template.facility)
            proposed_end_date = (
                candidate_date + timedelta(days=1)
                if template.end_time <= template.start_time
                else candidate_date
            )
            proposed_start = datetime.combine(candidate_date, template.start_time, tzinfo=zone)
            proposed_end = datetime.combine(proposed_end_date, template.end_time, tzinfo=zone)
            if proposed_start <= now:
                continue
            matches = instances_by_key.get(
                (version.id, candidate_date, template.id),
                [],
            )
            suppressed_ids = set(published_run.suppressed_shift_instance_ids or [])
            visible_matches = [match for match in matches if match.id not in suppressed_ids]
            occurrence_key = f'{candidate_date.isoformat()}:{template.id}'
            applied_revision = int(
                (published_run.backdated_shift_template_revisions or {}).get(
                    occurrence_key,
                    published_run.shift_configuration_revision,
                )
                or 0
            )
            revision_pending = latest_revisions.get(template.id, 0) > applied_revision
            should_exist = bool(
                template.active
                and template.facility.active
                and template.occurs_on(candidate_date)
            )
            if not should_exist:
                if visible_matches:
                    actionable_ids.add(template.id)
                continue
            if matches and not visible_matches:
                actionable_ids.add(template.id)
                continue
            matches = visible_matches
            if not matches:
                actionable_ids.add(template.id)
                continue
            # Split or duplicate occurrences require the dedicated published
            # schedule tools and are not valid Backdate Shift choices.
            if len(matches) != 1 or matches[0].split_segments.all():
                continue
            instance = matches[0]
            if any((
                instance.facility_id != template.facility_id,
                instance.start_datetime != proposed_start,
                instance.end_datetime != proposed_end,
                instance.required_staffing != template.default_staffing_count,
            )) or revision_pending:
                actionable_ids.add(template.id)

    return [template for template in templates if template.id in actionable_ids]


def _build_backdate_plan(block, parsed):
    plan = []
    warnings = []
    skipped_started = []
    now = timezone.now()
    version_run_by_block = {}
    latest_revisions = _latest_shift_template_revisions(
        [template.id for template in parsed['templates']],
    )
    current_date = parsed['start_date']
    while current_date <= parsed['end_date']:
        authoritative_block_id = parsed['authority'].get((block.domain_id, current_date))
        authoritative_block = parsed['blocks_by_id'].get(authoritative_block_id)
        if authoritative_block is None:
            current_date += timedelta(days=1)
            continue
        if authoritative_block.id not in version_run_by_block:
            version_run_by_block[authoritative_block.id] = _published_version_and_run(authoritative_block)
        version, published_run = version_run_by_block[authoritative_block.id]
        if version is None or published_run is None:
            current_date += timedelta(days=1)
            continue
        day_name = current_date.strftime('%A')
        for template in parsed['templates']:
            zone = _facility_timezone(template.facility)
            end_date = current_date + timedelta(days=1) if template.end_time <= template.start_time else current_date
            proposed_start = datetime.combine(current_date, template.start_time, tzinfo=zone)
            proposed_end = datetime.combine(end_date, template.end_time, tzinfo=zone)
            if proposed_start <= now:
                skipped_started.append({
                    'date': current_date.isoformat(),
                    'shift_template_id': template.id,
                    'shift': template.generated_name(),
                })
                continue
            instances = list(ScheduleShiftInstance.objects.filter(
                schedule_version=version,
                date=current_date,
                shift_template=template,
                split_parent__isnull=True,
            ).select_related('facility', 'shift_template').order_by('id'))
            suppressed_ids = set(published_run.suppressed_shift_instance_ids or [])
            visible_instances = [instance for instance in instances if instance.id not in suppressed_ids]
            should_exist = bool(
                template.active
                and template.facility.active
                and template.occurs_on(current_date)
            )
            if not should_exist and not visible_instances:
                continue
            restoring = bool(should_exist and not visible_instances and instances)
            if restoring:
                # A previously removed occurrence is being restored.
                visible_instances = [instances[0]]
            instances = visible_instances
            if len(instances) > 1 or any(instance.split_segments.exists() for instance in instances):
                warnings.append(
                    f'{current_date.isoformat()} {template.generated_name()} is split or duplicated and must be corrected through the published schedule tools.'
                )
                continue
            instance = instances[0] if instances else None
            assignment_rows = list(
                ScheduleShiftAssignment.objects.filter(
                    visible_assignment_filter(published_run),
                    shift_instance__schedule_version=version,
                    shift_instance=instance,
                ).select_related('physician__user')
            ) if instance else []
            before = None
            action = 'ADD'
            if instance is not None:
                action = 'RESTORE' if restoring else 'UPDATE'
                before = {
                    'shift_instance_id': instance.id,
                    'facility_id': instance.facility_id,
                    'facility_name': instance.facility.name,
                    'start_datetime': instance.start_datetime.isoformat(),
                    'end_datetime': instance.end_datetime.isoformat(),
                    'required_staffing': instance.required_staffing,
                    'label': _backdate_shift_label(
                        instance.facility,
                        instance.start_datetime.astimezone(_facility_timezone(instance.facility)).time().replace(tzinfo=None),
                        instance.end_datetime.astimezone(_facility_timezone(instance.facility)).time().replace(tzinfo=None),
                    ),
                    'assigned_users': [_physician_display_name(row.physician) for row in assignment_rows],
                    'assigned_physician_ids': [row.physician_id for row in assignment_rows],
                }
            if not should_exist:
                plan.append({
                    'action': 'REMOVE',
                    'date': current_date.isoformat(),
                    'shift_template_id': template.id,
                    'schedule_block_id': authoritative_block.id,
                    'schedule_version_id': version.id,
                    'published_run_id': published_run.id,
                    'shift_instance_id': instance.id,
                    'before': before,
                    'after': None,
                    'replacement_options': [],
                    'suggested_replacement_shift_template_id': None,
                    'shift_template_revision': latest_revisions.get(
                        template.id, published_run.shift_configuration_revision,
                    ),
                })
                continue
            after = {
                'facility_id': template.facility_id,
                'facility_name': template.facility.name,
                'start_datetime': proposed_start.isoformat(),
                'end_datetime': proposed_end.isoformat(),
                'required_staffing': template.default_staffing_count,
                'label': template.generated_name(),
                'assigned_users': [_physician_display_name(row.physician) for row in assignment_rows],
                'open': instance is None,
            }
            occurrence_key = f'{current_date.isoformat()}:{template.id}'
            applied_revision = int(
                (published_run.backdated_shift_template_revisions or {}).get(
                    occurrence_key,
                    published_run.shift_configuration_revision,
                )
                or 0
            )
            revision_pending = latest_revisions.get(template.id, 0) > applied_revision
            changed = instance is None or restoring or revision_pending or any((
                instance.facility_id != template.facility_id,
                instance.start_datetime != proposed_start,
                instance.end_datetime != proposed_end,
                instance.required_staffing != template.default_staffing_count,
            ))
            if not changed:
                continue
            if instance is not None and len(assignment_rows) > template.default_staffing_count:
                warnings.append(
                    f'{current_date.isoformat()} {template.generated_name()} retains {len(assignment_rows)} assigned users but staffing is {template.default_staffing_count}.'
                )
            plan.append({
                'action': action,
                'date': current_date.isoformat(),
                'shift_template_id': template.id,
                'schedule_block_id': authoritative_block.id,
                'schedule_version_id': version.id,
                'published_run_id': published_run.id,
                'shift_instance_id': instance.id if instance else None,
                'before': before,
                'after': after,
                'shift_template_revision': latest_revisions.get(
                    template.id, published_run.shift_configuration_revision,
                ),
            })
        current_date += timedelta(days=1)
    additions_by_date = {}
    for item in plan:
        if item['action'] in {'ADD', 'RESTORE'}:
            additions_by_date.setdefault(item['date'], []).append(item)
    remaining_capacity = {
        (item['date'], item['shift_template_id'], item['published_run_id']): max(
            item['after']['required_staffing']
            - len(item['after'].get('assigned_users') or []),
            0,
        )
        for item in plan if item['action'] in {'ADD', 'RESTORE'}
    }
    plan_runs = {
        run.id: run
        for run in OptimizerRun.objects.filter(
            id__in={item['published_run_id'] for item in plan},
        )
    }
    proposed_intervals_by_physician = {}
    for item in sorted(
        plan,
        key=lambda row: (
            row['date'],
            (row.get('before') or {}).get('start_datetime', ''),
            row['shift_template_id'],
        ),
    ):
        if item['action'] != 'REMOVE':
            continue
        assigned_count = len((item.get('before') or {}).get('assigned_users') or [])
        assigned_physician_ids = (item.get('before') or {}).get('assigned_physician_ids') or []
        options = []
        for candidate in additions_by_date.get(item['date'], []):
            after = candidate['after']
            available_positions = max(
                after['required_staffing'] - len(after.get('assigned_users') or []),
                0,
            )
            if available_positions < assigned_count:
                continue
            if assigned_physician_ids:
                eligible_physician_ids = set(
                    ContractUserAssignment.objects.filter(
                        physician_id__in=assigned_physician_ids,
                        domain_id=block.domain_id,
                        contract__active=True,
                        contract__facilities__id=after['facility_id'],
                    ).values_list('physician_id', flat=True)
                )
                if eligible_physician_ids != set(assigned_physician_ids):
                    continue
            proposed_start = datetime.fromisoformat(after['start_datetime'])
            proposed_end = datetime.fromisoformat(after['end_datetime'])
            published_run = plan_runs[item['published_run_id']]
            suppressed_ids = set(published_run.suppressed_shift_instance_ids or [])
            has_conflict = ScheduleShiftAssignment.objects.filter(
                visible_assignment_filter(published_run),
                physician_id__in=assigned_physician_ids,
                shift_instance__schedule_version_id=item['schedule_version_id'],
                shift_instance__start_datetime__lt=proposed_end,
                shift_instance__end_datetime__gt=proposed_start,
            ).exclude(shift_instance_id=item['shift_instance_id']).exclude(
                shift_instance_id__in=suppressed_ids,
            ).exists()
            if has_conflict:
                continue
            same_facility = after['facility_id'] == item['before']['facility_id']
            start_distance = abs(
                proposed_start.timestamp()
                - datetime.fromisoformat(item['before']['start_datetime']).timestamp()
            )
            options.append({
                'shift_template_id': candidate['shift_template_id'],
                'label': after['label'],
                'facility_id': after['facility_id'],
                'required_staffing': after['required_staffing'],
                'recommendation_reason': (
                    'Same facility and closest compatible time'
                    if same_facility
                    else 'Closest compatible added shift on this date'
                ),
                '_rank': (0 if same_facility else 1, start_distance, candidate['shift_template_id']),
                '_start_datetime': proposed_start,
                '_end_datetime': proposed_end,
            })
        options.sort(key=lambda option: option['_rank'])
        suggested = None
        if assigned_count > 0:
            for option in options:
                if remaining_capacity.get(
                    (item['date'], option['shift_template_id'], item['published_run_id']), 0,
                ) < assigned_count:
                    continue
                conflicts_with_proposal = any(
                    existing_start < option['_end_datetime']
                    and existing_end > option['_start_datetime']
                    for physician_id in assigned_physician_ids
                    for existing_start, existing_end in proposed_intervals_by_physician.get(
                        physician_id, []
                    )
                )
                if not conflicts_with_proposal:
                    suggested = option
                    break
        if suggested is not None:
            capacity_key = (
                item['date'], suggested['shift_template_id'], item['published_run_id'],
            )
            remaining_capacity[capacity_key] -= assigned_count
            for physician_id in assigned_physician_ids:
                proposed_intervals_by_physician.setdefault(physician_id, []).append((
                    suggested['_start_datetime'], suggested['_end_datetime'],
                ))
        for option in options:
            option.pop('_rank', None)
            option.pop('_start_datetime', None)
            option.pop('_end_datetime', None)
        item['replacement_options'] = options
        item['suggested_replacement_shift_template_id'] = (
            suggested['shift_template_id'] if suggested else None
        )
    return plan, warnings, skipped_started


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def schedule_block_backdate_context(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not (
        _can_manage_build_workspace(request.user, block.domain)
        and has_permission(request.user, 'batch_update_published_shifts', domain=block.domain)
    ):
        return _build_workspace_forbidden_response()
    if block.published_at is None or block.build_status != ScheduleBlock.BuildStatus.ARCHIVE:
        return Response(
            {'detail': 'Backdate Shifts is available from a published historical schedule.'},
            status=status.HTTP_409_CONFLICT,
        )
    blocks_by_id, authority, authoritative_dates = _published_backdate_authority(block)
    today = timezone.localdate()
    future_dates = [candidate for candidate in authoritative_dates if candidate >= today]
    published_end_date = max(future_dates) if future_dates else None
    templates = list(
        _ordered_shift_templates().filter(
            domain=block.domain,
        )
    )
    actionable_templates = _actionable_backdate_templates(
        block,
        templates,
        blocks_by_id=blocks_by_id,
        authority=authority,
        start_date=today,
        end_date=published_end_date,
    )
    return Response({
        'domain_id': block.domain_id,
        'domain_name': block.domain.name,
        'earliest_date': today.isoformat(),
        'published_end_date': published_end_date.isoformat() if published_end_date else None,
        'shift_templates': ShiftTemplateSerializer(
            actionable_templates,
            many=True,
        ).data,
    })


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
@notification_action
def schedule_block_backdate_shifts(request, block_id):
    block = get_object_or_404(ScheduleBlock.objects.select_related('domain'), id=block_id)
    if not (
        _can_manage_build_workspace(request.user, block.domain)
        and has_permission(request.user, 'batch_update_published_shifts', domain=block.domain)
    ):
        return _build_workspace_forbidden_response()
    if block.published_at is None or block.build_status != ScheduleBlock.BuildStatus.ARCHIVE:
        return Response(
            {'detail': 'Backdate Shifts is available from a published historical schedule.'},
            status=status.HTTP_409_CONFLICT,
        )
    parsed, error_response = _parse_backdate_request(block, request.data)
    if error_response:
        return error_response
    plan, warnings, skipped_started = _build_backdate_plan(block, parsed)
    payload = {
        'start_date': parsed['start_date'].isoformat(),
        'end_date': parsed['end_date'].isoformat(),
        'published_end_date': parsed['published_end_date'].isoformat(),
        'changes': plan,
        'warnings': warnings,
        'skipped_started_shifts': skipped_started,
    }
    if not request.data.get('apply'):
        return Response(payload)
    if not plan:
        return Response(
            {'detail': 'No future published shifts would change.', **payload},
            status=status.HTTP_400_BAD_REQUEST,
        )
    cancelled_trade_ids = []
    applied_changes = []
    raw_transfers = request.data.get('assignment_transfers') or {}
    if not isinstance(raw_transfers, dict):
        return Response(
            {'assignment_transfers': 'Assignment transfers must be keyed by the removed shift occurrence.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    transfer_choices = {}
    for source_id, target_template_id in raw_transfers.items():
        try:
            transfer_choices[int(source_id)] = int(target_template_id)
        except (TypeError, ValueError):
            return Response(
                {'assignment_transfers': 'One or more assignment transfer choices are invalid.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    with transaction.atomic():
        # Rebuild the plan inside the transaction so confirmation never applies a stale preview.
        plan, warnings, skipped_started = _build_backdate_plan(block, parsed)
        remove_items = {
            item['shift_instance_id']: item for item in plan if item['action'] == 'REMOVE'
        }
        for source_id, target_template_id in transfer_choices.items():
            remove_item = remove_items.get(source_id)
            valid_targets = {
                option['shift_template_id']
                for option in (remove_item or {}).get('replacement_options', [])
            }
            if target_template_id not in valid_targets:
                return Response(
                    {'assignment_transfers': 'A selected replacement is no longer available. Review the preview again.'},
                    status=status.HTTP_409_CONFLICT,
                )

        created_by_key = {}
        # Create or update replacement occurrences before processing removals,
        # so a whole batch can transfer assignments in one confirmation.
        for item in sorted(plan, key=lambda row: row['action'] == 'REMOVE'):
            template = ShiftTemplate.objects.select_related('facility').get(id=item['shift_template_id'])
            published_run = OptimizerRun.objects.select_for_update().get(id=item['published_run_id'])
            if item['action'] == 'REMOVE':
                continue
            if item['shift_instance_id'] is None:
                proposed_start = datetime.fromisoformat(item['after']['start_datetime'])
                proposed_end = datetime.fromisoformat(item['after']['end_datetime'])
                instance = ScheduleShiftInstance.objects.create(
                    schedule_version_id=item['schedule_version_id'],
                    schedule_block_id=item['schedule_block_id'],
                    date=date_type.fromisoformat(item['date']),
                    shift_template=template,
                    facility=template.facility,
                    start_datetime=proposed_start,
                    end_datetime=proposed_end,
                    required_staffing=template.default_staffing_count,
                    status=ScheduleShiftInstance.Status.OPEN,
                    is_locked_open=True,
                )
                locked_ids = set(published_run.locked_open_shift_instance_ids or [])
                locked_ids.add(instance.id)
                published_run.locked_open_shift_instance_ids = sorted(locked_ids)
                published_run.save(update_fields=['locked_open_shift_instance_ids'])
                item['shift_instance_id'] = instance.id
            else:
                instance = ScheduleShiftInstance.objects.select_for_update().get(
                    id=item['shift_instance_id'],
                )
                assignment_ids = list(assignments_for_viewed_run(
                    instance.schedule_version, published_run,
                ).filter(shift_instance=instance).values_list('id', flat=True))
                trades = list(ShiftTrade.objects.filter(
                    Q(offered_assignment_id__in=assignment_ids)
                    | Q(requested_assignment_id__in=assignment_ids),
                    status__in=[
                        ShiftTrade.Status.PENDING_RECIPIENT,
                        ShiftTrade.Status.PENDING_SCHEDULER,
                    ],
                ).select_related('requester__user'))
                trade_ids = [trade.id for trade in trades]
                cancelled_trade_ids.extend(trade_ids)
                ShiftTrade.objects.filter(id__in=trade_ids).update(
                    status=ShiftTrade.Status.CANCELLED,
                    note=BACKDATE_TRADE_CANCEL_NOTE,
                    updated_at=timezone.now(),
                )
                for trade in trades:
                    ShiftTradeView.objects.filter(
                        trade_id=trade.id,
                        user_id=trade.requester.user_id,
                    ).delete()
                instance.facility = template.facility
                instance.start_datetime = datetime.fromisoformat(item['after']['start_datetime'])
                instance.end_datetime = datetime.fromisoformat(item['after']['end_datetime'])
                instance.required_staffing = template.default_staffing_count
                instance.save(update_fields=[
                    'facility', 'start_datetime', 'end_datetime',
                    'required_staffing', 'updated_at',
                ])
                suppressed_ids = set(published_run.suppressed_shift_instance_ids or [])
                if instance.id in suppressed_ids:
                    suppressed_ids.discard(instance.id)
                    published_run.suppressed_shift_instance_ids = sorted(suppressed_ids)
                    published_run.save(update_fields=['suppressed_shift_instance_ids'])
            created_by_key[(item['date'], item['shift_template_id'], item['published_run_id'])] = instance
            applied_revisions = dict(published_run.backdated_shift_template_revisions or {})
            applied_revisions[f"{item['date']}:{item['shift_template_id']}"] = item[
                'shift_template_revision'
            ]
            published_run.backdated_shift_template_revisions = applied_revisions
            published_run.save(update_fields=['backdated_shift_template_revisions'])
            applied_changes.append(item)

        for item in [row for row in plan if row['action'] == 'REMOVE']:
            published_run = OptimizerRun.objects.select_for_update().get(id=item['published_run_id'])
            instance = ScheduleShiftInstance.objects.select_for_update().select_related(
                'schedule_version__domain', 'facility', 'shift_template',
            ).get(id=item['shift_instance_id'])
            assignment_rows = list(assignments_for_viewed_run(
                instance.schedule_version, published_run,
            ).filter(shift_instance=instance).select_related('physician__user'))
            assignment_ids = [assignment.id for assignment in assignment_rows]
            trades = list(ShiftTrade.objects.filter(
                Q(offered_assignment_id__in=assignment_ids)
                | Q(requested_assignment_id__in=assignment_ids),
                status__in=[
                    ShiftTrade.Status.PENDING_RECIPIENT,
                    ShiftTrade.Status.PENDING_SCHEDULER,
                ],
            ).select_related('requester__user'))
            trade_ids = [trade.id for trade in trades]
            cancelled_trade_ids.extend(trade_ids)
            ShiftTrade.objects.filter(id__in=trade_ids).update(
                status=ShiftTrade.Status.CANCELLED,
                note=BACKDATE_TRADE_CANCEL_NOTE,
                updated_at=timezone.now(),
            )
            for trade in trades:
                ShiftTradeView.objects.filter(
                    trade_id=trade.id,
                    user_id=trade.requester.user_id,
                ).delete()
            ShiftPosting.objects.filter(assignment_id__in=assignment_ids).delete()

            target_template_id = transfer_choices.get(instance.id)
            transferred_users = []
            if target_template_id is not None:
                target = created_by_key.get((item['date'], target_template_id, item['published_run_id']))
                if target is None:
                    raise ValidationError({
                        'assignment_transfers': 'The selected replacement shift was not created.',
                    })
                existing_count = assignments_for_viewed_run(
                    target.schedule_version, published_run,
                ).filter(shift_instance=target).count()
                if existing_count + len(assignment_rows) > target.required_staffing:
                    raise ValidationError({
                        'assignment_transfers': f'{target.shift_template.generated_name()} no longer has enough positions.',
                    })
                suppressed_ids = set(published_run.suppressed_shift_instance_ids or [])
                for source_assignment in assignment_rows:
                    physician = source_assignment.physician
                    if not _physician_is_active_in_domain(physician, target.schedule_version.domain):
                        raise ValidationError({
                            'assignment_transfers': f'{_physician_display_name(physician)} is not clinically active in this Domain.',
                        })
                    facility_eligible = ContractUserAssignment.objects.filter(
                        physician=physician,
                        domain=target.schedule_version.domain,
                        contract__active=True,
                        contract__facilities=target.facility,
                    ).exists()
                    if not facility_eligible:
                        raise ValidationError({
                            'assignment_transfers': (
                                f'{_physician_display_name(physician)} is not eligible '
                                f'for {target.facility.name}.'
                            ),
                        })
                    overlap = assignments_for_viewed_run(
                        target.schedule_version, published_run,
                    ).filter(
                        physician=physician,
                        shift_instance__start_datetime__lt=target.end_datetime,
                        shift_instance__end_datetime__gt=target.start_datetime,
                    ).exclude(shift_instance=instance).exclude(
                        shift_instance_id__in=suppressed_ids,
                    ).exists()
                    if overlap:
                        raise ValidationError({
                            'assignment_transfers': f'{_physician_display_name(physician)} has an overlapping assignment.',
                        })
                    ScheduleShiftAssignment.objects.get_or_create(
                        shift_instance=target,
                        physician=physician,
                        optimizer_run=published_run,
                        defaults={
                            'assignment_source': ScheduleShiftAssignment.AssignmentSource.MANUAL,
                            'created_by': request.user,
                            'is_locked': True,
                        },
                    )
                    transferred_users.append(_physician_display_name(physician))
                assigned_count = assignments_for_viewed_run(
                    target.schedule_version, published_run,
                ).filter(shift_instance=target).count()
                remains_open = assigned_count < target.required_staffing
                target.is_locked_open = remains_open
                target.status = (
                    ScheduleShiftInstance.Status.OPEN
                    if remains_open else ScheduleShiftInstance.Status.ASSIGNED
                )
                target.save(update_fields=['is_locked_open', 'status', 'updated_at'])
                locked_ids = set(published_run.locked_open_shift_instance_ids or [])
                if remains_open:
                    locked_ids.add(target.id)
                else:
                    locked_ids.discard(target.id)
                published_run.locked_open_shift_instance_ids = sorted(locked_ids)

            suppressed_ids = set(published_run.suppressed_shift_instance_ids or [])
            suppressed_ids.add(instance.id)
            locked_ids = set(published_run.locked_open_shift_instance_ids or [])
            locked_ids.discard(instance.id)
            published_run.suppressed_shift_instance_ids = sorted(suppressed_ids)
            published_run.locked_open_shift_instance_ids = sorted(locked_ids)
            applied_revisions = dict(published_run.backdated_shift_template_revisions or {})
            applied_revisions[f"{item['date']}:{item['shift_template_id']}"] = item[
                'shift_template_revision'
            ]
            published_run.backdated_shift_template_revisions = applied_revisions
            published_run.save(update_fields=[
                'suppressed_shift_instance_ids', 'locked_open_shift_instance_ids',
                'backdated_shift_template_revisions',
            ])
            item['transferred_users'] = transferred_users
            item['replacement_shift_template_id'] = target_template_id
            applied_changes.append(item)
        audit = PublishedShiftBackdate.objects.create(
            domain=block.domain,
            initiated_from_block=block,
            start_date=parsed['start_date'],
            end_date=parsed['end_date'],
            shift_template_ids=[template.id for template in parsed['templates']],
            changes=applied_changes,
            cancelled_trade_ids=sorted(set(cancelled_trade_ids)),
            created_by=request.user,
        )
    return Response({
        **payload,
        'changes': applied_changes,
        'warnings': warnings,
        'skipped_started_shifts': skipped_started,
        'cancelled_trade_ids': sorted(set(cancelled_trade_ids)),
        'audit_id': audit.id,
        'detail': f'Backdated {len(applied_changes)} published shift occurrence(s).',
    })


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contracts_list_create(request):
    if request.method == 'GET':
        allowed_domain_ids = permitted_domain_ids(request.user, 'manage_build_workspace')
        contracts = Contract.objects.select_related('domain__region__organization').prefetch_related(
            'facilities',
            'user_assignments__physician__user',
            'shared_rule_links__shared_rule__shift_templates__facility',
        ).filter(domain_id__in=allowed_domain_ids)

        domain_id = request.query_params.get('domain')
        region_id = request.query_params.get('region')
        include_inactive = request.query_params.get('include_inactive') == 'true'
        search = (request.query_params.get('search') or '').strip()

        if domain_id:
            contracts = contracts.filter(domain_id=domain_id)
        elif region_id:
            contracts = contracts.filter(domain__region_id=region_id)

        if not include_inactive:
            contracts = contracts.filter(active=True)

        if search:
            contracts = contracts.filter(name__icontains=search)

        serializer = ContractSerializer(contracts, many=True)
        return Response(serializer.data)

    serializer = ContractSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    domain = serializer.validated_data['domain']
    if not _can_manage_build_workspace(request.user, domain):
        return _build_workspace_forbidden_response()
    contract = serializer.save()
    _mark_contract_domain_scores_stale(contract)
    return Response(ContractSerializer(contract).data, status=status.HTTP_201_CREATED)


REQUEST_PENALTY_FIELDS = (
    'weight_fixed', 'weight_high', 'weight_medium', 'weight_low',
)


def _request_penalty_value(value):
    if value in (None, ''):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValidationError('Penalty values must be whole numbers.')
    if parsed < 0:
        raise ValidationError('Penalty values cannot be negative.')
    return parsed


def _request_penalty_payload(domain):
    policy = DomainRequestPenaltyPolicy.objects.filter(domain=domain).first()
    penalties = {
        field: '' if policy is None or getattr(policy, field) is None else str(getattr(policy, field))
        for field in REQUEST_PENALTY_FIELDS
    }
    contracts = Contract.objects.filter(domain=domain).order_by('name', 'id')
    return {
        'domain': domain.id,
        'domain_name': domain.name,
        'configured': policy is not None,
        'penalties': penalties,
        'contracts': [{
            'id': contract.id,
            'name': contract.name,
            'active': contract.active,
            'shared_fields': [
                field for field in contract.request_penalty_shared_fields
                if field in REQUEST_PENALTY_FIELDS
            ],
            'penalties': {
                field: str((contract.request_settings or {}).get(field, '') or '')
                for field in REQUEST_PENALTY_FIELDS
            },
        } for contract in contracts],
    }


@api_view(['GET', 'PUT'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_request_penalties(request):
    domain_id = request.query_params.get('domain') or request.data.get('domain')
    domain = get_object_or_404(Domain, id=domain_id, active=True)
    if not _can_manage_build_workspace(request.user, domain):
        return _build_workspace_forbidden_response()
    if request.method == 'GET':
        return Response(_request_penalty_payload(domain))

    raw_penalties = request.data.get('penalties')
    rows = request.data.get('contracts')
    if not isinstance(raw_penalties, dict) or not isinstance(rows, list):
        return Response(
            {'detail': 'Penalties and contract selections are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        penalties = {
            field: _request_penalty_value(raw_penalties.get(field))
            for field in REQUEST_PENALTY_FIELDS
        }
    except ValidationError as exc:
        return Response({'detail': str(exc.detail[0])}, status=status.HTTP_400_BAD_REQUEST)

    contracts = {
        contract.id: contract
        for contract in Contract.objects.filter(domain=domain)
    }
    submitted_ids = {int(row.get('id', 0)) for row in rows if isinstance(row, dict)}
    if submitted_ids != set(contracts):
        return Response(
            {'detail': 'Every contract in this domain must be included.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        policy, _ = DomainRequestPenaltyPolicy.objects.update_or_create(
            domain=domain,
            defaults=penalties,
        )
        for row in rows:
            contract = contracts[int(row['id'])]
            shared_fields = [
                field for field in row.get('shared_fields', [])
                if field in REQUEST_PENALTY_FIELDS
            ]
            settings = dict(contract.request_settings or {})
            for field in shared_fields:
                settings[field] = '' if penalties[field] is None else str(penalties[field])
            contract.request_settings = settings
            contract.request_penalty_shared_fields = shared_fields
            contract.save(update_fields=[
                'request_settings', 'request_penalty_shared_fields', 'updated_at',
            ])
        first_contract = next(iter(contracts.values()), None)
        if first_contract:
            _mark_contract_domain_scores_stale(first_contract)
    return Response(_request_penalty_payload(domain))


def _contract_user_override_payload(assignment, *, include_rules=False):
    physician = assignment.physician
    user = physician.user
    differences = override_differences(assignment)
    payload = {
        'id': assignment.id,
        'physician_id': physician.id,
        'user_name': (
            physician.display_name or user.get_full_name() or user.username
        ),
        'first_name': user.first_name,
        'last_name': user.last_name,
        'contract_id': assignment.contract_id,
        'contract_name': assignment.contract.name,
        'domain_id': assignment.domain_id,
        'domain_name': assignment.domain.name,
        'region_id': assignment.domain.region_id,
        'region_name': assignment.domain.region.name,
        'override_count': len(differences),
        'overrides_updated_at': assignment.overrides_updated_at,
        'overrides_updated_by': (
            assignment.overrides_updated_by.get_full_name()
            or assignment.overrides_updated_by.username
            if assignment.overrides_updated_by_id else None
        ),
    }
    if include_rules:
        payload['facilities'] = [
            {'id': facility.id, 'name': facility.name}
            for facility in assignment.contract.facilities.all()
        ]
        parent_values = contract_rule_values(assignment.contract)
        overrides = normalized_rule_overrides(
            assignment.contract, assignment.rule_overrides,
        )
        effective = effective_contract_for_assignment(assignment)
        effective_values = contract_rule_values(effective)
        payload['rules'] = [
            {
                'path': path,
                'section': path.split('.', 1)[0],
                'label': _contract_rule_path_label(
                    assignment.contract, path,
                ),
                'parent_value': parent_value,
                'effective_value': effective_values.get(path, parent_value),
                'overridden': path in overrides,
            }
            for path, parent_value in parent_values.items()
        ]
    return payload


def _contract_rule_path_label(contract, path):
    parts = path.split('.')
    current = getattr(contract, parts[0], {})
    context = []
    for part in parts[1:-1]:
        if isinstance(current, list):
            current = current[int(part)]
        elif isinstance(current, dict):
            current = current.get(part, {})
        else:
            current = {}
        if isinstance(current, dict):
            if current.get('facility_id'):
                facility = contract.facilities.filter(
                    id=current['facility_id'],
                ).first()
                if facility:
                    context.append(facility.name)
            if current.get('label'):
                context.append(str(current['label']))
            if current.get('period_type'):
                context.append(
                    str(current['period_type']).replace('_', ' ').title()
                )
    field_label = parts[-1].replace('_', ' ').title()
    return ' · '.join([*dict.fromkeys(context), field_label])


def _contract_user_override_queryset(user):
    return (
        ContractUserAssignment.objects
        .filter(domain_id__in=permitted_domain_ids(user, 'manage_build_workspace'))
        .select_related(
            'contract', 'domain__region', 'physician__user',
            'overrides_updated_by',
        )
        .prefetch_related('contract__facilities')
        .order_by(
            'physician__user__last_name', 'physician__user__first_name',
            'physician__display_name', 'physician_id',
        )
    )


@api_view(['GET'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_user_overrides_list(request):
    assignments = _contract_user_override_queryset(request.user)
    domain_id = request.query_params.get('domain')
    region_id = request.query_params.get('region')
    if domain_id:
        assignments = assignments.filter(domain_id=domain_id)
    elif region_id:
        assignments = assignments.filter(domain__region_id=region_id)
    return Response([
        _contract_user_override_payload(assignment)
        for assignment in assignments
        if override_differences(assignment)
    ])


@api_view(['GET', 'PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_user_override_detail(request, assignment_id):
    assignment = get_object_or_404(
        _contract_user_override_queryset(request.user), id=assignment_id,
    )
    if request.method == 'GET':
        return Response(_contract_user_override_payload(
            assignment, include_rules=True,
        ))

    raw_overrides = {} if request.method == 'DELETE' else request.data.get(
        'overrides', {},
    )
    if not isinstance(raw_overrides, dict):
        return Response(
            {'overrides': 'Overrides must be supplied as rule paths and values.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    unknown_paths = sorted(
        set(raw_overrides) - set(contract_rule_values(assignment.contract))
    )
    if unknown_paths:
        return Response(
            {'overrides': f'Unknown or structural rule: {unknown_paths[0]}.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        overrides = normalized_rule_overrides(
            assignment.contract, raw_overrides,
        )
    except ValueError as exc:
        return Response(
            {'overrides': str(exc)}, status=status.HTTP_400_BAD_REQUEST,
        )

    assignment.rule_overrides = overrides
    assignment.overrides_updated_by = request.user
    assignment.overrides_updated_at = timezone.now()
    assignment.save(update_fields=[
        'rule_overrides', 'overrides_updated_by', 'overrides_updated_at',
        'updated_at',
    ])
    _mark_contract_domain_scores_stale(assignment.contract)
    return Response(_contract_user_override_payload(
        assignment, include_rules=True,
    ))


def _shared_rule_queryset():
    return (
        SharedRule.objects.select_related('domain__region__organization')
        .prefetch_related(
            'shift_templates__facility',
            'contract_links__contract',
        )
    )


def _shared_rule_change_acknowledged(request):
    return str(request.query_params.get('acknowledge_affected_contracts', '')).lower() == 'true'


def _shared_rule_affected_contracts(shared_rule):
    return [
        {'id': link.contract_id, 'name': link.contract.name}
        for link in shared_rule.contract_links.select_related('contract').all()
    ]


@api_view(['GET', 'POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shared_rules_list_create(request):
    if request.method == 'GET':
        queryset = _shared_rule_queryset().filter(
            domain_id__in=permitted_domain_ids(request.user, 'manage_build_workspace'),
        )
        domain_id = request.query_params.get('domain')
        region_id = request.query_params.get('region')
        active_view = request.query_params.get('status', 'active')
        if domain_id:
            queryset = queryset.filter(domain_id=domain_id)
        elif region_id:
            queryset = queryset.filter(domain__region_id=region_id)
        queryset = queryset.filter(active=active_view != 'inactive')
        return Response(SharedRuleSerializer(queryset, many=True).data)

    serializer = SharedRuleSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    domain = serializer.validated_data['domain']
    if not _can_manage_build_workspace(request.user, domain):
        return _build_workspace_forbidden_response()
    with transaction.atomic():
        shared_rule = serializer.save()
        first_link = shared_rule.contract_links.select_related('contract').first()
        if first_link:
            _mark_contract_domain_scores_stale(first_link.contract)
    shared_rule = _shared_rule_queryset().get(id=shared_rule.id)
    return Response(
        SharedRuleSerializer(shared_rule).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shared_rule_detail(request, shared_rule_id):
    shared_rule = get_object_or_404(
        _shared_rule_queryset(), id=shared_rule_id,
    )
    if not _can_manage_build_workspace(request.user, shared_rule.domain):
        return _build_workspace_forbidden_response()
    if request.method == 'GET':
        return Response(SharedRuleSerializer(shared_rule).data)
    if request.method == 'DELETE':
        affected_contracts = _shared_rule_affected_contracts(shared_rule)
        if affected_contracts and not _shared_rule_change_acknowledged(request):
            return Response({
                'detail': (
                    'Deleting this Shared Rule affects the listed contracts. '
                    'Explicit acknowledgment is required.'
                ),
                'affected_contracts': affected_contracts,
            }, status=status.HTTP_409_CONFLICT)
        with transaction.atomic():
            contract_ids = list(
                shared_rule.contract_links.values_list('contract_id', flat=True)
            )
            first_contract = Contract.objects.filter(
                id__in=contract_ids,
            ).first()
            remove_shared_rule_from_contracts(shared_rule.id, contract_ids)
            shared_rule.delete()
            if first_contract:
                _mark_contract_domain_scores_stale(first_contract)
        return Response(status=status.HTTP_204_NO_CONTENT)

    requested_active = request.data.get('active', shared_rule.active)
    deactivating = shared_rule.active and requested_active in (False, 0, '0', 'false', 'False')
    if deactivating:
        affected_contracts = _shared_rule_affected_contracts(shared_rule)
        if affected_contracts and not _shared_rule_change_acknowledged(request):
            return Response({
                'detail': (
                    'Deactivating this Shared Rule affects the listed contracts. '
                    'Explicit acknowledgment is required.'
                ),
                'affected_contracts': affected_contracts,
            }, status=status.HTTP_409_CONFLICT)

    serializer = SharedRuleSerializer(
        shared_rule,
        data=request.data,
        partial=request.method == 'PATCH',
    )
    serializer.is_valid(raise_exception=True)
    with transaction.atomic():
        shared_rule = serializer.save()
        first_link = shared_rule.contract_links.select_related('contract').first()
        if first_link:
            _mark_contract_domain_scores_stale(first_link.contract)
    shared_rule = _shared_rule_queryset().get(id=shared_rule.id)
    return Response(SharedRuleSerializer(shared_rule).data)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def shared_rule_duplicate(request, shared_rule_id):
    source = get_object_or_404(
        _shared_rule_queryset(), id=shared_rule_id,
    )
    target_domain_id = request.data.get('domain')
    target_domain = get_object_or_404(
        Domain.objects.select_related('region'), id=target_domain_id, active=True,
    )
    if not (
        _can_manage_build_workspace(request.user, source.domain)
        and _can_manage_build_workspace(request.user, target_domain)
    ):
        return _build_workspace_forbidden_response()
    base_name = f'{source.name} (Copy)'
    next_name = base_name
    suffix = 2
    while SharedRule.objects.filter(domain=target_domain, name=next_name).exists():
        next_name = f'{base_name} {suffix}'
        suffix += 1

    reference_contract_settings = [{
        'contract_name': link.contract.name,
        'enabled': link.enabled,
        'min_value': link.min_value,
        'max_value': link.max_value,
        'min_penalty_weight': link.min_penalty_weight,
        'max_penalty_weight': link.max_penalty_weight,
        'max_same_shifts_in_row': link.max_same_shifts_in_row,
        'max_same_shifts_in_row_penalty_weight': (
            link.max_same_shifts_in_row_penalty_weight
        ),
        'spread_violations': link.spread_violations,
    } for link in source.contract_links.select_related('contract').all()]
    reference_shift_templates = [
        template.generated_name()
        for template in source.shift_templates.select_related('facility').all()
    ]
    duplicate = SharedRule.objects.create(
        domain=target_domain,
        name=next_name,
        active=True,
        period_type=source.period_type,
        units=source.units,
        reference_contract_settings=reference_contract_settings,
        reference_shift_templates=reference_shift_templates,
    )
    return Response(
        SharedRuleSerializer(_shared_rule_queryset().get(id=duplicate.id)).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_detail(request, contract_id):
    contract = get_object_or_404(
        Contract.objects.select_related('domain').prefetch_related(
            'facilities',
            'user_assignments__physician__user',
            'shared_rule_links__shared_rule__shift_templates__facility',
        ),
        id=contract_id,
    )
    if not _can_manage_build_workspace(request.user, contract.domain):
        return _build_workspace_forbidden_response()

    if request.method == 'DELETE':
        with transaction.atomic():
            contract = Contract.objects.select_for_update().get(id=contract.id)
            if contract.user_assignments.exists():
                return Response(
                    {'detail': 'Remove all assigned users before deleting this Contract.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            contract.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    if request.method == 'GET':
        serializer = ContractSerializer(contract)
        return Response(serializer.data)

    partial = request.method == 'PATCH'
    serializer = ContractSerializer(contract, data=request.data, partial=partial)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    contract.refresh_from_db()
    _mark_contract_domain_scores_stale(contract)
    return Response(ContractSerializer(contract).data)


@api_view(['PATCH'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_baseline_rules(request):
    """Atomically update baseline rule families for multiple Contracts."""
    domain = get_object_or_404(Domain, id=request.data.get('domain'))
    if not _can_manage_build_workspace(request.user, domain):
        return _build_workspace_forbidden_response()

    rows = request.data.get('contracts')
    if not isinstance(rows, list) or not rows:
        return Response(
            {'detail': 'Select at least one Contract to update.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    allowed_fields = {
        'facility_ids', 'facility_settings', 'workload_settings', 'shift_settings',
        'night_settings', 'weekend_settings', 'request_settings',
        'request_penalty_shared_fields',
    }
    row_ids = [row.get('id') for row in rows if isinstance(row, dict)]
    if len(row_ids) != len(rows) or len(set(row_ids)) != len(row_ids):
        return Response(
            {'detail': 'Each Contract must be listed once.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        contracts = {
            contract.id: contract
            for contract in Contract.objects.select_for_update().filter(
                id__in=row_ids, domain=domain,
            )
        }
        if len(contracts) != len(rows):
            return Response(
                {'detail': 'Every Contract must belong to the selected Domain.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializers = []
        for row in rows:
            payload = {key: value for key, value in row.items() if key in allowed_fields}
            if 'facility_ids' in payload and not payload['facility_ids']:
                return Response(
                    {'detail': 'Every Contract must remain eligible for at least one Facility.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            serializer = ContractSerializer(
                contracts[row['id']], data=payload, partial=True,
            )
            serializer.is_valid(raise_exception=True)
            serializers.append(serializer)
        saved = [serializer.save() for serializer in serializers]
        _mark_contract_domain_scores_stale(saved[0])

    refreshed = Contract.objects.filter(id__in=row_ids).select_related(
        'domain__region__organization',
    ).prefetch_related(
        'facilities', 'user_assignments__physician__user',
        'shared_rule_links__shared_rule__shift_templates__facility',
    )
    by_id = {contract.id: contract for contract in refreshed}
    return Response(ContractSerializer([by_id[row_id] for row_id in row_ids], many=True).data)


def _copy_json_dict(source_value):
    if isinstance(source_value, dict):
        return copy.deepcopy(source_value)
    return {}


def _build_duplicate_contract_name(source_contract, target_domain=None):
    target_domain = target_domain or source_contract.domain
    base_name = f'{source_contract.name} (Copy)'
    next_name = base_name
    suffix = 2

    while Contract.objects.filter(domain=target_domain, name=next_name).exists():
        next_name = f'{base_name} {suffix}'
        suffix += 1

    return next_name


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_duplicate(request, contract_id):
    source_contract = get_object_or_404(
        Contract.objects.select_related('domain__region').prefetch_related(
            'facilities', 'user_assignments',
            'shared_rule_links__shared_rule',
        ),
        id=contract_id,
    )

    target_domain_id = request.data.get('domain') or source_contract.domain_id
    target_domain = get_object_or_404(
        Domain.objects.select_related('region'), id=target_domain_id, active=True,
    )
    if not (
        _can_manage_build_workspace(request.user, source_contract.domain)
        and _can_manage_build_workspace(request.user, target_domain)
    ):
        return _build_workspace_forbidden_response()
    cross_region_copy = target_domain.region_id != source_contract.domain.region_id
    source_facilities = list(source_contract.facilities.all())
    if not cross_region_copy:
        target_facilities = source_facilities
    else:
        target_facilities = []

    shift_settings = _copy_json_dict(source_contract.shift_settings)
    if cross_region_copy:
        shift_settings['rules'] = []
    facility_settings = (
        {} if cross_region_copy
        else _copy_json_dict(source_contract.facility_settings)
    )
    source_template_ids = {
        int(template_id)
        for rule in shift_settings.get('rules', [])
        if isinstance(rule, dict)
        for template_id in (rule.get('shift_template_ids') or [])
    }
    template_id_map = {}
    if source_template_ids and target_domain.id != source_contract.domain_id:
        source_templates = ShiftTemplate.objects.filter(
            id__in=source_template_ids,
        ).select_related('facility')
        target_templates = ShiftTemplate.objects.filter(
            domain=target_domain,
        ).select_related('facility')
        targets_by_signature = {
            (
                template.facility.short_name.strip().casefold(),
                template.start_time,
                template.end_time,
            ): template.id
            for template in target_templates
        }
        missing_templates = []
        for template in source_templates:
            signature = (
                template.facility.short_name.strip().casefold(),
                template.start_time,
                template.end_time,
            )
            target_template_id = targets_by_signature.get(signature)
            if target_template_id is None:
                missing_templates.append(template.generated_name())
            else:
                template_id_map[template.id] = target_template_id
        if missing_templates:
            return Response({
                'detail': (
                    'Create matching destination Shift Templates before copying this Contract: '
                    f'{", ".join(sorted(missing_templates))}.'
                ),
            }, status=status.HTTP_400_BAD_REQUEST)
        for rule in shift_settings.get('rules', []):
            if isinstance(rule, dict) and rule.get('shift_template_ids'):
                rule['shift_template_ids'] = [
                    template_id_map[int(template_id)]
                    for template_id in rule['shift_template_ids']
                ]

    source_links = (
        [] if cross_region_copy
        else list(source_contract.shared_rule_links.select_related('shared_rule'))
    )
    target_shared_rules_by_name = {
        rule.name.strip().casefold(): rule
        for rule in SharedRule.objects.filter(domain=target_domain, active=True)
    }
    missing_shared_rules = [
        link.shared_rule.name for link in source_links
        if link.shared_rule.name.strip().casefold() not in target_shared_rules_by_name
    ]
    if target_domain.id != source_contract.domain_id and missing_shared_rules:
        return Response({
            'detail': (
                'Create matching destination Shared Rules before copying this Contract: '
                f'{", ".join(sorted(missing_shared_rules))}.'
            ),
        }, status=status.HTTP_400_BAD_REQUEST)
    shared_rule_id_map = {
        link.shared_rule_id: (
            link.shared_rule_id if target_domain.id == source_contract.domain_id
            else target_shared_rules_by_name[link.shared_rule.name.strip().casefold()].id
        )
        for link in source_links
    }
    for rule in shift_settings.get('rules', []):
        if isinstance(rule, dict) and rule.get('shared_rule_id'):
            rule['shared_rule_id'] = shared_rule_id_map[int(rule['shared_rule_id'])]

    with transaction.atomic():
        duplicate = Contract.objects.create(
            domain=target_domain,
            name=_build_duplicate_contract_name(source_contract, target_domain),
            active=True,
            manual_assignment_only=source_contract.manual_assignment_only,
            facility_settings=facility_settings,
            workload_settings=_copy_json_dict(source_contract.workload_settings),
            shift_settings=shift_settings,
            night_settings=_copy_json_dict(source_contract.night_settings),
            weekend_settings=_copy_json_dict(source_contract.weekend_settings),
            request_settings=_copy_json_dict(source_contract.request_settings),
        )
        duplicate.facilities.set(target_facilities)
        SharedRuleContract.objects.bulk_create([
            SharedRuleContract(
                shared_rule_id=shared_rule_id_map[link.shared_rule_id],
                contract=duplicate,
                enabled=link.enabled,
                min_value=link.min_value,
                max_value=link.max_value,
                min_penalty_weight=link.min_penalty_weight,
                max_penalty_weight=link.max_penalty_weight,
                max_same_shifts_in_row=link.max_same_shifts_in_row,
                max_same_shifts_in_row_penalty_weight=(
                    link.max_same_shifts_in_row_penalty_weight
                ),
                spread_violations=link.spread_violations,
            )
            for link in source_contract.shared_rule_links.select_related(
                'shared_rule',
            )
        ])
        for shared_rule in duplicate.shared_rules.all():
            sync_shared_rule_contract_settings(shared_rule)

    serializer = ContractSerializer(duplicate)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_deactivate(request, contract_id):
    contract = get_object_or_404(Contract.objects.select_related('domain'), id=contract_id)
    if not _can_manage_build_workspace(request.user, contract.domain):
        return _build_workspace_forbidden_response()
    contract.active = False
    contract.save(update_fields=['active', 'updated_at'])
    _mark_contract_domain_scores_stale(contract)
    return Response(ContractSerializer(contract).data)


@api_view(['POST'])
@authentication_classes([CsrfProtectedSessionAuthentication])
@permission_classes([IsAuthenticated])
def contract_reactivate(request, contract_id):
    contract = get_object_or_404(Contract.objects.select_related('domain'), id=contract_id)
    if not _can_manage_build_workspace(request.user, contract.domain):
        return _build_workspace_forbidden_response()
    contract.active = True
    contract.save(update_fields=['active', 'updated_at'])
    _mark_contract_domain_scores_stale(contract)
    return Response(ContractSerializer(contract).data)
