"""Support-led import of structured external published schedules."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from openpyxl import load_workbook
from python_calamine import CalamineWorkbook

from apps.domains.models import AuditEvent, DomainMembership, OrganizationMembership

from .models import (
    ContractUserAssignment,
    DomainShiftConfiguration,
    OptimizerRun,
    ScheduleBlock,
    ScheduleImportBatch,
    ScheduleImportProfile,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
    ScheduleVersion,
    ShiftTemplate,
)
from .optimizer import recalculate_schedule_version_score


MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_ROWS = 10000
REQUIRED_FIELDS = ('date', 'facility', 'shift', 'user')
OPEN_USER_VALUE = '__OPEN__'
FLAT_TABLE_LAYOUT = 'flat_table'
CALENDAR_GRID_LAYOUT = 'calendar_grid'
CALENDAR_HEADERS = {
    'sun': 6, 'sunday': 6,
    'mon': 0, 'monday': 0,
    'tue': 1, 'tues': 1, 'tuesday': 1,
    'wed': 2, 'wednesday': 2,
    'thu': 3, 'thur': 3, 'thurs': 3, 'thursday': 3,
    'fri': 4, 'friday': 4,
    'sat': 5, 'saturday': 5,
}


def _cell_text(value):
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, 'f')
    return str(value).strip()


def _dedupe_headers(values):
    used = Counter()
    headers = []
    for index, value in enumerate(values, start=1):
        base = _cell_text(value) or f'Column {index}'
        used[base] += 1
        headers.append(base if used[base] == 1 else f'{base} ({used[base]})')
    return headers


def _excel_column(index):
    label = ''
    current = index + 1
    while current:
        current, remainder = divmod(current - 1, 26)
        label = chr(65 + remainder) + label
    return label


def _calendar_header_columns(table):
    for row_index, row in enumerate(table):
        if _cell_text(row[0] if row else '').casefold() not in {'shift', 'shifts'}:
            continue
        columns = {}
        for column_index, value in enumerate(row[1:], start=1):
            weekday = CALENDAR_HEADERS.get(_cell_text(value).casefold())
            if weekday is not None:
                columns[column_index] = weekday
        if len(columns) >= 5:
            return row_index, columns
    return None, {}


def _calendar_day(value):
    text = _cell_text(value)
    try:
        number = int(float(text))
    except (TypeError, ValueError):
        return None
    return number if 1 <= number <= 31 else None


def _clock_text(value):
    digits = value.strip().lower().replace(':', '')
    if not digits.isdigit() or len(digits) not in {3, 4}:
        return None
    hour = int(digits[:-2])
    minute = int(digits[-2:])
    if hour > 23 or minute > 59:
        return None
    return f'{hour:02d}:{minute:02d}'


def _calendar_cell_assignments(value):
    text = _cell_text(value)
    if not text:
        return []
    if text.casefold() in {'open', 'open shift', 'unassigned', 'vacant'}:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    timed = []
    for line in lines:
        match = re.match(r'^(\d{3,4})\s*[-–]\s*(\d{3,4})\s+(.+?)\s*$', line)
        if not match:
            timed = []
            break
        start = _clock_text(match.group(1))
        end = _clock_text(match.group(2))
        if not start or not end:
            timed = []
            break
        timed.append({
            'user': match.group(3).strip(),
            'segment_start_time': start,
            'segment_end_time': end,
        })
    return timed or [{'user': text, 'segment_start_time': '', 'segment_end_time': ''}]


def _calendar_grid_rows(table, start_date, end_date):
    header_index, weekday_columns = _calendar_header_columns(table)
    if header_index is None or not start_date or not end_date:
        return None
    candidates = defaultdict(list)
    pointer = start_date
    while pointer <= end_date:
        candidates[(pointer.day, pointer.weekday())].append(pointer)
        pointer += timedelta(days=1)
    current_dates = {}
    last_header_date = start_date - timedelta(days=1)
    rows = []
    date_header_count = 0
    for row_index, row in enumerate(table[header_index + 1:], start=header_index + 2):
        first = _cell_text(row[0] if row else '')
        day_values = {
            column_index: _calendar_day(row[column_index] if column_index < len(row) else None)
            for column_index in weekday_columns
        }
        if not first and any(value is not None for value in day_values.values()):
            next_dates = {}
            previous = last_header_date
            for column_index in sorted(weekday_columns):
                day_number = day_values[column_index]
                if day_number is None:
                    continue
                possible = [
                    item for item in candidates[(day_number, weekday_columns[column_index])]
                    if item > previous
                ]
                if not possible:
                    continue
                selected = possible[0]
                next_dates[column_index] = selected
                previous = selected
            if next_dates:
                current_dates = next_dates
                last_header_date = max(next_dates.values())
                date_header_count += 1
            continue
        if not first or not current_dates:
            continue
        for column_index, schedule_date in current_dates.items():
            if column_index >= len(row):
                continue
            assignments = _calendar_cell_assignments(row[column_index])
            for segment_index, assignment in enumerate(assignments, start=1):
                source_cell = f'{_excel_column(column_index)}{row_index}'
                source_key = f'{source_cell}:{segment_index}'
                rows.append({
                    'row_number': row_index,
                    'source_key': source_key,
                    'source_cell': source_cell,
                    'segment_index': segment_index,
                    'segment_count': len(assignments),
                    'segment_start_time': assignment['segment_start_time'],
                    'segment_end_time': assignment['segment_end_time'],
                    'cells': {
                        'Date': schedule_date.isoformat(),
                        'Shift': first,
                        'User': assignment['user'],
                    },
                })
    if date_header_count < 1 or not rows:
        return None
    return {
        'source_layout': CALENDAR_GRID_LAYOUT,
        'headers': ['Date', 'Shift', 'User'],
        'rows': rows,
        'column_mapping': {'date': 'Date', 'shift': 'Shift', 'user': 'User'},
    }


def parse_schedule_file(uploaded_file, *, import_start_date=None, import_end_date=None):
    filename = uploaded_file.name or 'schedule'
    suffix = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if suffix not in {'xls', 'xlsx', 'csv'}:
        raise ValueError('Upload an .xls, .xlsx, or .csv schedule export.')
    content = uploaded_file.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise ValueError('Schedule imports cannot exceed 10 MB.')
    if not content:
        raise ValueError('The uploaded schedule is empty.')

    table = []
    if suffix == 'xlsx':
        try:
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError('The Excel file could not be read.') from exc
        worksheet = next((item for item in workbook.worksheets if item.sheet_state == 'visible'), None)
        if worksheet is None:
            raise ValueError('The Excel file has no visible worksheet.')
        table = [list(row) for row in worksheet.iter_rows(values_only=True)]
    elif suffix == 'xls':
        try:
            workbook = CalamineWorkbook.from_filelike(io.BytesIO(content))
            if not workbook.sheet_names:
                raise ValueError('The Excel file has no visible worksheet.')
            table = workbook.get_sheet_by_index(0).to_python()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError('The legacy Excel file could not be read.') from exc
    else:
        try:
            decoded = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            try:
                decoded = content.decode('cp1252')
            except UnicodeDecodeError as exc:
                raise ValueError('The CSV must use UTF-8 or Windows text encoding.') from exc
        table = list(csv.reader(io.StringIO(decoded)))

    calendar_grid = _calendar_grid_rows(table, import_start_date, import_end_date)
    if calendar_grid:
        return {
            'content': content,
            'source_format': suffix,
            'sha256': hashlib.sha256(content).hexdigest(),
            **calendar_grid,
        }

    header_index = next((index for index, row in enumerate(table) if any(_cell_text(value) for value in row)), None)
    if header_index is None:
        raise ValueError('The uploaded schedule has no header row.')
    headers = _dedupe_headers(table[header_index])
    rows = []
    for source_index, row in enumerate(table[header_index + 1:], start=header_index + 2):
        values = [_cell_text(row[index]) if index < len(row) else '' for index in range(len(headers))]
        if not any(values):
            continue
        rows.append({
            'row_number': source_index,
            'cells': dict(zip(headers, values)),
        })
        if len(rows) > MAX_ROWS:
            raise ValueError(f'Schedule imports cannot exceed {MAX_ROWS:,} populated rows.')
    if not rows:
        raise ValueError('The uploaded schedule has headers but no populated rows.')
    return {
        'content': content,
        'source_format': suffix,
        'source_layout': FLAT_TABLE_LAYOUT,
        'sha256': hashlib.sha256(content).hexdigest(),
        'headers': headers,
        'rows': rows,
        'column_mapping': {},
    }


def _parse_schedule_date(value):
    value = _cell_text(value)
    parsed = parse_date(value[:10]) if value else None
    if parsed:
        return parsed
    for pattern in ('%m/%d/%Y', '%m/%d/%y', '%Y/%m/%d', '%b %d %Y', '%B %d %Y'):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    return None


def _display_name(physician, membership=None):
    if membership and membership.display_name:
        return membership.display_name
    return physician.display_name or physician.user.get_full_name().strip() or physician.user.email or physician.user.username


def import_period_name(start_date, end_date):
    start_label = start_date.strftime('%b %Y')
    end_label = end_date.strftime('%b %Y')
    return start_label if start_label == end_label else f'{start_label}-{end_label}'


def mapping_options(batch):
    facilities = list(
        batch.domain.region.facilities.filter(active=True)
        .order_by('sort_order', 'name', 'id')
        .values('id', 'name', 'short_name')
    )
    shifts = [
        {
            'id': template.id,
            'name': template.generated_name(),
            'facility_id': template.facility_id,
            'facility_name': template.facility.name,
            'facility_short_name': template.facility.short_name,
            'start_time': template.start_time.isoformat(timespec='minutes'),
            'end_time': template.end_time.isoformat(timespec='minutes'),
            'availability_type': template.availability_type,
            'active_days': template.active_days_of_week or [],
            'specific_dates': template.specific_dates or [],
            'availability_start_date': (
                template.availability_start_date.isoformat()
                if template.availability_start_date else None
            ),
            'availability_end_date': (
                template.availability_end_date.isoformat()
                if template.availability_end_date else None
            ),
        }
        for template in ShiftTemplate.objects.filter(
            domain=batch.domain, active=True, facility__active=True,
        ).select_related('facility').order_by('facility__sort_order', 'facility__name', 'start_time', 'id')
    ]
    memberships = {
        item.user_id: item
        for item in OrganizationMembership.objects.filter(
            organization=batch.organization,
        )
    }
    physicians = []
    eligible_ids = set(ContractUserAssignment.objects.filter(
        domain=batch.domain,
        contract__active=True,
        physician__active=True,
        physician__user__is_active=True,
    ).values_list('physician_id', flat=True))
    for membership in DomainMembership.objects.filter(
        domain=batch.domain,
        active=True,
        clinically_active=True,
        user__is_active=True,
        user__physician__active=True,
        user__physician__id__in=eligible_ids,
    ).select_related('user', 'user__physician').order_by(
        'user__last_name', 'user__first_name', 'user__email', 'id',
    ):
        physician = membership.user.physician
        physicians.append({
            'id': physician.id,
            'name': _display_name(physician, memberships.get(membership.user_id)),
            'full_name': membership.user.get_full_name().strip(),
            'email': membership.user.email or membership.user.username,
            'first_name': membership.user.first_name,
            'last_name': membership.user.last_name,
        })
    return {'facilities': facilities, 'shifts': shifts, 'users': physicians}


def _mapping_fields(batch):
    return ('shift', 'user') if batch.source_layout == CALENDAR_GRID_LAYOUT else ('facility', 'shift', 'user')


def _unique_source_values(batch, columns):
    values = {field: [] for field in _mapping_fields(batch)}
    seen = {field: set() for field in values}
    counts = {field: Counter() for field in values}
    for source_row in batch.source_rows:
        cells = source_row.get('cells') or {}
        for field in values:
            raw = _cell_text(cells.get(columns.get(field, '')))
            if field == 'user' and not raw:
                raw = 'Open / Unassigned'
            if raw:
                counts[field][raw] += 1
            if raw and raw not in seen[field]:
                values[field].append(raw)
                seen[field].add(raw)
    return values, counts


def _normalized(value):
    return re.sub(r'[^a-z0-9]+', '', _cell_text(value).casefold())


def _parse_shift_clock(value):
    match = re.search(r'(\d{1,2}(?::?\d{2})?[ap])\s*[-–]\s*(\d{1,2}(?::?\d{2})?[ap])\s*$', _cell_text(value).casefold())
    if not match:
        return None

    def convert(text):
        meridiem = text[-1]
        digits = text[:-1].replace(':', '')
        if len(digits) <= 2:
            hour, minute = int(digits), 0
        else:
            hour, minute = int(digits[:-2]), int(digits[-2:])
        if not 1 <= hour <= 12 or minute > 59:
            return None
        hour = hour % 12 + (12 if meridiem == 'p' else 0)
        return f'{hour:02d}:{minute:02d}'

    start, end = convert(match.group(1)), convert(match.group(2))
    return (start, end, _cell_text(value)[:match.start()].strip()) if start and end else None


def _facility_aliases(item):
    words = re.findall(r'[a-z0-9]+', item['facility_name'].casefold())
    aliases = {
        _normalized(item['facility_name']),
        _normalized(item['facility_short_name']),
        ''.join(word[0] for word in words if word),
    }
    if item['facility_name'].casefold().startswith('mt '):
        aliases.add('mp')
    if item['facility_name'].casefold() == 'sawmill':
        aliases.add('sawsm')
    return {alias for alias in aliases if alias}


def _suggest_shift(source_value, options):
    normalized = _normalized(source_value)
    exact = [item['id'] for item in options['shifts'] if normalized == _normalized(item['name'])]
    if len(set(exact)) == 1:
        return exact[0], 'exact'
    parsed = _parse_shift_clock(source_value)
    if not parsed:
        return '', 'unmatched'
    start, end, source_facility = parsed
    source_facility_normalized = _normalized(source_facility)
    candidates = []
    for item in options['shifts']:
        if item['start_time'] != start or item['end_time'] != end:
            continue
        if any(
            alias == source_facility_normalized
            or (len(alias) >= 2 and alias in source_facility_normalized)
            or (len(source_facility_normalized) >= 2 and source_facility_normalized in alias)
            for alias in _facility_aliases(item)
        ):
            candidates.append(item['id'])
    return (candidates[0], 'probable') if len(set(candidates)) == 1 else ('', 'unmatched')


def _suggest_user(source_value, options):
    normalized = _normalized(source_value)
    if normalized in {'open', 'openshift', 'unassigned', 'openunassigned', 'vacant'}:
        return OPEN_USER_VALUE, 'exact'
    exact = []
    for item in options['users']:
        aliases = {_normalized(item['name']), _normalized(item['email']), _normalized(item['full_name'])}
        if normalized in aliases:
            exact.append(item['id'])
    if len(set(exact)) == 1:
        return exact[0], 'exact'

    source_words = re.findall(r'[a-z0-9]+', _cell_text(source_value).casefold())
    source_last = source_words[-1] if source_words else ''
    last_name_matches = [
        item['id'] for item in options['users']
        if source_last and source_last == _normalized(item['last_name'])
    ]
    if len(set(last_name_matches)) == 1:
        return last_name_matches[0], 'probable'

    ranked = []
    for item in options['users']:
        labels = [_normalized(item['name']), _normalized(item['last_name']), _normalized(item['full_name'])]
        score = max((SequenceMatcher(None, normalized, label).ratio() for label in labels if label), default=0)
        ranked.append((score, item['id']))
    ranked.sort(reverse=True)
    if ranked and ranked[0][0] >= 0.84 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 0.08):
        return ranked[0][1], 'probable'
    return '', 'unmatched'


def _exact_suggestion(field, source_value, options):
    normalized = source_value.casefold().strip()
    matches = []
    if field == 'facility':
        for item in options['facilities']:
            if normalized in {item['name'].casefold(), item['short_name'].casefold()}:
                matches.append(item['id'])
        return matches[0] if len(set(matches)) == 1 else ''
    if field == 'shift':
        return _suggest_shift(source_value, options)[0]
    if field == 'user':
        return _suggest_user(source_value, options)[0]
    return ''


def mapping_values(batch, columns, supplied_mappings=None):
    options = mapping_options(batch)
    unique_values, counts = _unique_source_values(batch, columns)
    supplied_mappings = supplied_mappings or {}
    profile_mappings = batch.profile.value_mappings if batch.profile_id else {}
    result = {}
    for field, values in unique_values.items():
        supplied_rows = supplied_mappings.get(field) or {}
        saved_rows = profile_mappings.get(field) or {}
        supplied = (
            {_cell_text(item.get('source')): item.get('mapped_id') for item in supplied_rows}
            if isinstance(supplied_rows, list) else supplied_rows
        )
        saved = (
            {_cell_text(item.get('source')): item.get('mapped_id') for item in saved_rows}
            if isinstance(saved_rows, list) else saved_rows
        )
        result[field] = []
        for value in values:
            if value in supplied:
                mapped_id, match_type = supplied[value], 'confirmed'
            elif value in saved:
                mapped_id, match_type = saved[value], 'saved'
            elif field == 'shift':
                mapped_id, match_type = _suggest_shift(value, options)
            elif field == 'user':
                mapped_id, match_type = _suggest_user(value, options)
            else:
                mapped_id, match_type = _exact_suggestion(field, value, options), 'exact'
            result[field].append({
                'source': value,
                'mapped_id': mapped_id,
                'match_type': match_type if mapped_id else 'unmatched',
                'occurrences': counts[field][value],
            })
        result[field].sort(key=lambda item: (bool(item['mapped_id']), item['match_type'] == 'exact', item['source'].casefold()))
    return result, options


def _mapping_lookup(value_mappings):
    return {
        field: {
            _cell_text(item.get('source')): item.get('mapped_id')
            for item in value_mappings.get(field, [])
        }
        for field in ('facility', 'shift', 'user')
    }


def build_preview(batch, columns, value_mappings):
    headers = set(batch.headers or [])
    errors = []
    required_fields = ('date', 'shift', 'user') if batch.source_layout == CALENDAR_GRID_LAYOUT else REQUIRED_FIELDS
    for field in required_fields:
        header = columns.get(field)
        if not header or header not in headers:
            errors.append({'code': f'missing_{field}_column', 'message': f'Select the source column containing {field}.'})
    if errors:
        return {
            'has_errors': True, 'errors': errors, 'rows': [], 'counts': {'source_rows': len(batch.source_rows)},
            'assignments': [],
        }

    lookups = _mapping_lookup(value_mappings)
    facilities = {item.id: item for item in batch.domain.region.facilities.filter(active=True)}
    templates = {
        item.id: item for item in ShiftTemplate.objects.filter(
            domain=batch.domain, active=True, facility__active=True,
        ).select_related('facility')
    }
    valid_user_ids = set(ContractUserAssignment.objects.filter(
        domain=batch.domain,
        contract__active=True,
        physician__active=True,
        physician__user__is_active=True,
        physician__user__domain_memberships__domain=batch.domain,
        physician__user__domain_memberships__active=True,
        physician__user__domain_memberships__clinically_active=True,
    ).values_list('physician_id', flat=True))
    rows = []
    assignments = []
    open_shifts = []
    staffing_slots = defaultdict(set)
    duplicate_keys = Counter()
    intervals = defaultdict(list)

    for source_row in batch.source_rows:
        cells = source_row.get('cells') or {}
        row_errors = []
        raw = {field: _cell_text(cells.get(columns.get(field, ''))) for field in REQUIRED_FIELDS}
        if not raw['user']:
            raw['user'] = 'Open / Unassigned'
        schedule_date = _parse_schedule_date(raw['date'])
        if schedule_date is None:
            row_errors.append('Date could not be read.')
        elif not batch.import_start_date <= schedule_date <= batch.import_end_date:
            row_errors.append('Date is outside the selected import month range.')

        shift_id = lookups['shift'].get(raw['shift'])
        user_id = lookups['user'].get(raw['user'])
        try:
            shift_id = int(shift_id)
        except (TypeError, ValueError):
            shift_id = None
        if user_id != OPEN_USER_VALUE:
            try:
                user_id = int(user_id)
            except (TypeError, ValueError):
                user_id = None

        template = templates.get(shift_id)
        if template is None:
            row_errors.append(f'Shift “{raw["shift"]}” is not mapped.')
        if batch.source_layout == CALENDAR_GRID_LAYOUT:
            facility = template.facility if template else None
            facility_id = template.facility_id if template else None
            raw['facility'] = template.facility.short_name if template else 'Derived from shift'
        else:
            facility_id = lookups['facility'].get(raw['facility'])
            try:
                facility_id = int(facility_id)
            except (TypeError, ValueError):
                facility_id = None
            facility = facilities.get(facility_id)
            if facility is None:
                row_errors.append(f'Facility “{raw["facility"]}” is not mapped.')
            if template and facility and template.facility_id != facility.id:
                row_errors.append('The mapped shift belongs to a different facility.')
        if schedule_date and template and not template.occurs_on(schedule_date):
            row_errors.append('The mapped shift is not available on this date.')
        if user_id is None:
            row_errors.append(f'User “{raw["user"]}” is not mapped.')
        elif user_id != OPEN_USER_VALUE and user_id not in valid_user_ids:
            row_errors.append('The mapped user is not an active contracted clinician in this Domain.')

        segment_start = _cell_text(source_row.get('segment_start_time'))
        segment_end = _cell_text(source_row.get('segment_end_time'))
        source_key = source_row.get('source_key') or str(source_row['row_number'])
        source_cell = source_row.get('source_cell') or str(source_row['row_number'])
        if bool(segment_start) != bool(segment_end):
            row_errors.append('Timed coverage must include both a start and end time.')

        if not row_errors:
            staffing_slots[(schedule_date.isoformat(), shift_id)].add(source_cell)
            slot = {
                'row_number': source_row['row_number'],
                'source_key': source_key,
                'source_cell': source_cell,
                'date': schedule_date.isoformat(),
                'facility_id': facility_id,
                'shift_template_id': shift_id,
                'segment_start_time': segment_start,
                'segment_end_time': segment_end,
            }
            if user_id == OPEN_USER_VALUE:
                open_shifts.append(slot)
            else:
                assignment_key = (schedule_date.isoformat(), shift_id, user_id, segment_start, segment_end)
                duplicate_keys[assignment_key] += 1
                start_clock = datetime.strptime(segment_start, '%H:%M').time() if segment_start else template.start_time
                end_clock = datetime.strptime(segment_end, '%H:%M').time() if segment_end else template.end_time
                end_date = schedule_date + timedelta(days=1) if end_clock <= start_clock else schedule_date
                start = datetime.combine(schedule_date, start_clock)
                end = datetime.combine(end_date, end_clock)
                intervals[user_id].append((start, end, source_key))
                assignments.append({**slot, 'physician_id': user_id})
        rows.append({
            'row_number': source_row['row_number'],
            'source_key': source_key,
            'source_cell': source_cell,
            'date': raw['date'],
            'facility': raw['facility'],
            'shift': raw['shift'],
            'user': raw['user'],
            'errors': row_errors,
        })

    row_error_map = {row['source_key']: row['errors'] for row in rows}
    for key, count in duplicate_keys.items():
        if count > 1:
            for assignment in assignments:
                assignment_key = (
                    assignment['date'], assignment['shift_template_id'], assignment['physician_id'],
                    assignment['segment_start_time'], assignment['segment_end_time'],
                )
                if assignment_key == key:
                    row_error_map[assignment['source_key']].append('This assignment appears more than once.')
    for (date_value, shift_id), slots in staffing_slots.items():
        template = templates[shift_id]
        if len(slots) > template.default_staffing_count:
            for slot in assignments + open_shifts:
                if slot['date'] == date_value and slot['shift_template_id'] == shift_id:
                    row_error_map[slot['source_key']].append(
                        f'Assignments exceed the shift staffing capacity of {template.default_staffing_count}.'
                    )
    for physician_intervals in intervals.values():
        physician_intervals.sort()
        for left, right in zip(physician_intervals, physician_intervals[1:]):
            if right[0] < left[1]:
                row_error_map[left[2]].append('The user overlaps another imported assignment.')
                row_error_map[right[2]].append('The user overlaps another imported assignment.')

    has_row_errors = any(row['errors'] for row in rows)
    valid_assignments = [item for item in assignments if not row_error_map[item['source_key']]]
    valid_open_shifts = [item for item in open_shifts if not row_error_map[item['source_key']]]
    existing_count = _existing_live_assignment_count(batch)
    return {
        'has_errors': bool(errors or has_row_errors),
        'errors': errors,
        'rows': rows,
        'assignments': valid_assignments,
        'open_shifts': valid_open_shifts,
        'counts': {
            'source_rows': len(rows),
            'assignments': len(valid_assignments),
            'open_rows': len(valid_open_shifts),
            'errors': sum(len(row['errors']) for row in rows) + len(errors),
            'existing_published_assignments': existing_count,
        },
        'replacement_required': bool(existing_count),
    }


def _facility_timezone(facility):
    try:
        return ZoneInfo(facility.timezone or 'UTC')
    except ZoneInfoNotFoundError:
        return ZoneInfo('UTC')


def _existing_live_assignment_count(batch):
    published_blocks = list(ScheduleBlock.objects.filter(
        domain=batch.domain,
        published_at__isnull=False,
        start_date__lte=batch.import_end_date,
        end_date__gte=batch.import_start_date,
    ).order_by('-published_at', '-id'))
    authoritative_block_by_date = {}
    for block in published_blocks:
        pointer = max(block.start_date, batch.import_start_date)
        through = min(block.end_date, batch.import_end_date)
        while pointer <= through:
            authoritative_block_by_date.setdefault(pointer, block.id)
            pointer += timedelta(days=1)
    if not authoritative_block_by_date:
        return 0
    versions = ScheduleVersion.objects.filter(
        schedule_block__in=published_blocks,
        published_optimizer_run__isnull=False,
    ).select_related('published_optimizer_run', 'schedule_block')
    count = 0
    for version in versions:
        assignment_dates = ScheduleShiftAssignment.objects.filter(
            optimizer_run=version.published_optimizer_run,
            shift_instance__schedule_version=version,
            shift_instance__date__gte=batch.import_start_date,
            shift_instance__date__lte=batch.import_end_date,
        ).values_list('shift_instance__date', flat=True)
        count += sum(
            1 for assignment_date in assignment_dates
            if authoritative_block_by_date.get(assignment_date) == version.schedule_block_id
        )
    return count


def _ensure_version_and_instances(block):
    version = ScheduleVersion.objects.filter(
        schedule_block=block,
        domain=block.domain,
        published_optimizer_run__isnull=False,
    ).order_by('-version_number').first()
    if version is None:
        version = ScheduleVersion.objects.filter(
            schedule_block=block, domain=block.domain,
        ).order_by('-version_number').first()
    if version is None:
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=block.domain,
            version_number=1,
            name='Imported Schedule',
            status=ScheduleVersion.Status.BUILD,
        )
    templates = list(ShiftTemplate.objects.filter(
        domain=block.domain, active=True, facility__active=True,
    ).select_related('facility'))
    current_date = block.start_date
    while current_date <= block.end_date:
        for template in templates:
            if not template.occurs_on(current_date):
                continue
            end_date = current_date + timedelta(days=1) if template.end_time <= template.start_time else current_date
            tz = _facility_timezone(template.facility)
            ScheduleShiftInstance.objects.update_or_create(
                schedule_version=version,
                date=current_date,
                shift_template=template,
                split_parent=None,
                defaults={
                    'schedule_block': block,
                    'facility': template.facility,
                    'start_datetime': datetime.combine(current_date, template.start_time, tzinfo=tz),
                    'end_datetime': datetime.combine(end_date, template.end_time, tzinfo=tz),
                    'required_staffing': template.default_staffing_count,
                },
            )
        current_date += timedelta(days=1)
    revision = DomainShiftConfiguration.objects.filter(domain=block.domain).values_list('revision', flat=True).first() or 0
    version.shift_configuration_revision = revision
    version.save(update_fields=['shift_configuration_revision', 'updated_at'])
    return version


def _assignment_instance_map(version, root_instances, assignments):
    grouped = defaultdict(list)
    for item in assignments:
        grouped[(item['date'], item['shift_template_id'])].append(item)
    resolved = {}
    for key, items in grouped.items():
        root = root_instances[key]
        timed = [item for item in items if item.get('segment_start_time') and item.get('segment_end_time')]
        if timed and len(timed) != len(items):
            raise ValueError('A dated shift cannot mix full-shift and timed coverage in one imported slot.')
        if not timed:
            for item in items:
                resolved[item['source_key']] = root
            continue

        tz = _facility_timezone(root.facility)
        specifications = {}
        for item in timed:
            start_clock = datetime.strptime(item['segment_start_time'], '%H:%M').time()
            end_clock = datetime.strptime(item['segment_end_time'], '%H:%M').time()
            schedule_date = date.fromisoformat(item['date'])
            end_date = schedule_date + timedelta(days=1) if end_clock <= start_clock else schedule_date
            start_at = datetime.combine(schedule_date, start_clock, tzinfo=tz)
            end_at = datetime.combine(end_date, end_clock, tzinfo=tz)
            specifications[(item['segment_start_time'], item['segment_end_time'])] = (
                start_clock, end_clock, start_at, end_at,
            )
        ordered = sorted(specifications.items(), key=lambda entry: entry[1][2])
        instances_by_spec = {}
        for index, (spec, values) in enumerate(ordered):
            start_clock, end_clock, start_at, end_at = values
            if index == 0:
                root.start_datetime = start_at
                root.end_datetime = end_at
                root.segment_start_time = start_clock
                root.segment_end_time = end_clock
                root.save(update_fields=[
                    'start_datetime', 'end_datetime', 'segment_start_time',
                    'segment_end_time', 'updated_at',
                ])
                instance = root
            else:
                instance, _created = ScheduleShiftInstance.objects.update_or_create(
                    schedule_version=version,
                    date=root.date,
                    shift_template=root.shift_template,
                    start_datetime=start_at,
                    defaults={
                        'schedule_block': root.schedule_block,
                        'facility': root.facility,
                        'end_datetime': end_at,
                        'required_staffing': root.required_staffing,
                        'status': ScheduleShiftInstance.Status.OPEN,
                        'is_locked_open': False,
                        'split_parent': root,
                        'segment_start_time': start_clock,
                        'segment_end_time': end_clock,
                    },
                )
            instances_by_spec[spec] = instance
        for item in timed:
            spec = (item['segment_start_time'], item['segment_end_time'])
            resolved[item['source_key']] = instances_by_spec[spec]
    return resolved


def apply_import(batch, actor, *, replace_existing=False):
    with transaction.atomic():
        batch = ScheduleImportBatch.objects.select_for_update().select_related(
            'organization', 'domain__region',
        ).get(id=batch.id)
        if batch.status != ScheduleImportBatch.Status.VALIDATED:
            raise ValueError('Only a validated schedule import can be applied.')
        preview = build_preview(batch, batch.column_mapping, batch.value_mappings)
        batch.preview = preview
        if preview['has_errors']:
            batch.save(update_fields=['preview'])
            raise ValueError('The source or ATLAS setup changed. Review the refreshed validation errors.')
        if preview['replacement_required'] and not replace_existing:
            raise ValueError('Confirm that the existing published assignments will be replaced.')

        block = None
        if batch.schedule_block_id:
            block = ScheduleBlock.objects.select_for_update().filter(
                id=batch.schedule_block_id,
                domain=batch.domain,
                start_date=batch.import_start_date,
                end_date=batch.import_end_date,
            ).first()
        if block is None:
            block = ScheduleBlock.objects.select_for_update().filter(
                domain=batch.domain,
                start_date=batch.import_start_date,
                end_date=batch.import_end_date,
            ).order_by('-published_at', '-created_at', '-id').first()
        if block is None:
            now = timezone.now()
            revision = DomainShiftConfiguration.objects.filter(
                domain=batch.domain,
            ).values_list('revision', flat=True).first() or 0
            block = ScheduleBlock.objects.create(
                domain=batch.domain,
                start_date=batch.import_start_date,
                end_date=batch.import_end_date,
                request_open_datetime=now - timedelta(days=2),
                request_close_datetime=now - timedelta(days=1),
                build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
                shift_configuration_revision=revision,
            )
        if batch.schedule_block_id != block.id:
            batch.schedule_block = block
            batch.save(update_fields=['schedule_block'])
        version = _ensure_version_and_instances(block)
        instances = {
            (item.date.isoformat(), item.shift_template_id): item
            for item in ScheduleShiftInstance.objects.filter(
                schedule_version=version,
                split_parent__isnull=True,
            )
        }
        imported_slots = preview['assignments'] + preview.get('open_shifts', [])
        missing = [
            item for item in imported_slots
            if (item['date'], item['shift_template_id']) not in instances
        ]
        if missing:
            raise ValueError('One or more mapped dated shifts could not be established in ATLAS.')
        assignment_instances = _assignment_instance_map(version, instances, imported_slots)
        locked_open_ids = sorted({
            assignment_instances[item['source_key']].id
            for item in preview.get('open_shifts', [])
        })

        next_run_number = (
            OptimizerRun.objects.filter(schedule_version=version)
            .order_by('-run_number').values_list('run_number', flat=True).first() or 0
        ) + 1
        OptimizerRun.objects.filter(schedule_version=version, is_active=True).update(is_active=False)
        imported_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=next_run_number,
            created_by=actor,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
            score_is_stale=False,
            shift_configuration_revision=version.shift_configuration_revision,
            run_kind='IMPORTED',
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            notes=f'Published schedule imported from {batch.source_filename}.',
            locked_open_shift_instance_ids=locked_open_ids,
            suppressed_shift_instance_ids=list(
                ScheduleShiftInstance.objects.filter(
                    schedule_version=version, split_parent__isnull=False,
                ).values_list('id', flat=True)
            ),
        )
        assignment_rows = []
        for item in preview['assignments']:
            assignment_rows.append(ScheduleShiftAssignment(
                shift_instance=assignment_instances[item['source_key']],
                physician_id=item['physician_id'],
                created_by=actor,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
                optimizer_run=imported_run,
                is_locked=False,
            ))
        ScheduleShiftAssignment.objects.bulk_create(assignment_rows, batch_size=1000)

        assignment_counts = Counter(item.shift_instance_id for item in assignment_rows)
        locked_open_id_set = set(locked_open_ids)
        changed_instances = []
        for instance in ScheduleShiftInstance.objects.filter(schedule_version=version):
            next_status = (
                ScheduleShiftInstance.Status.ASSIGNED
                if assignment_counts[instance.id] >= instance.required_staffing
                else ScheduleShiftInstance.Status.OPEN
            )
            next_locked_open = instance.id in locked_open_id_set
            if instance.status != next_status or instance.is_locked_open != next_locked_open:
                instance.status = next_status
                instance.is_locked_open = next_locked_open
                instance.updated_at = timezone.now()
                changed_instances.append(instance)
        if changed_instances:
            ScheduleShiftInstance.objects.bulk_update(
                changed_instances, ['status', 'is_locked_open', 'updated_at'], batch_size=500,
            )

        summary, report = recalculate_schedule_version_score(version, optimizer_run=imported_run)
        imported_run.refresh_from_db()
        imported_run.initial_score = imported_run.final_score
        imported_run.completion_score = imported_run.final_score
        imported_run.completion_score_breakdown = imported_run.score_breakdown
        imported_run.completion_scoring_revision = imported_run.scoring_revision
        imported_run.save(update_fields=[
            'initial_score', 'completion_score', 'completion_score_breakdown',
            'completion_scoring_revision',
        ])
        now = timezone.now()
        snapshot = {
            'published_at': now.isoformat(),
            'optimizer_run_id': imported_run.id,
            'optimizer_run_number': imported_run.run_number,
            'import_batch_id': batch.id,
            'assignments': [
                {
                    'shift_instance_id': row.shift_instance_id,
                    'physician_id': row.physician_id,
                    'assignment_source': row.assignment_source,
                    'is_locked': row.is_locked,
                }
                for row in assignment_rows
            ],
            'locked_open_shift_instance_ids': locked_open_ids,
        }
        ScheduleVersion.objects.filter(schedule_block=block, domain=block.domain).exclude(id=version.id).update(
            published_optimizer_run=None,
            published_violation_report={},
            original_published_snapshot={},
        )
        version.status = ScheduleVersion.Status.ARCHIVED
        version.published_optimizer_run = imported_run
        version.published_violation_report = report
        version.original_published_snapshot = snapshot
        version.score_is_stale = False
        version.save(update_fields=[
            'status', 'published_optimizer_run', 'published_violation_report',
            'original_published_snapshot', 'score_is_stale', 'updated_at',
        ])
        block.build_status = ScheduleBlock.BuildStatus.ARCHIVE
        block.published_at = now
        block.preview_optimizer_run = None
        block.save(update_fields=['build_status', 'published_at', 'preview_optimizer_run', 'updated_at'])
        batch.status = ScheduleImportBatch.Status.APPLIED
        batch.applied_at = now
        batch.result = {
            'optimizer_run_id': imported_run.id,
            'optimizer_run_number': imported_run.run_number,
            'assignment_count': len(assignment_rows),
            'open_shift_count': len(locked_open_ids),
            'replaced_existing': bool(preview['replacement_required']),
            'score': summary.get('total_score'),
        }
        batch.save(update_fields=['status', 'applied_at', 'result', 'preview'])
        AuditEvent.objects.create(
            organization=batch.organization,
            region=batch.domain.region,
            domain=batch.domain,
            actor=actor,
            action='published_schedule_imported',
            details={
                'batch_id': batch.id,
                'schedule_block_id': block.id,
                'source_filename': batch.source_filename,
                'source_sha256': batch.source_sha256,
                **batch.result,
            },
        )
    return batch


def json_safe(value):
    """Normalize nested model-facing data using Django's JSON conventions."""
    import json
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))
