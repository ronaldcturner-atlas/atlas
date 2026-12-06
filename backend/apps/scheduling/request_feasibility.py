"""Read-only placement checks for High and Fixed requests before optimization."""

from collections import defaultdict
from time import monotonic

from ortools.sat.python import cp_model

from .block_user_planning import apply_block_user_plans
from .models import ContractUserAssignment, OptimizerRun, ScheduleRequest
from .optimizer import (
    _attach_published_boundary_context, _eligibility_map, _is_instance_eligible,
    _physician_display_name,
)


def review_request_placements(version, instances, assignments, manual_requests, start_mode, source_run):
    block = version.schedule_block
    contracts = apply_block_user_plans(
        ContractUserAssignment.objects.filter(
            domain=version.domain, contract__active=True, physician__active=True,
        ).select_related('contract', 'physician__user').prefetch_related('contract__facilities'),
        block,
    )
    eligibility = _eligibility_map(contracts)
    contract_by_physician = {row.physician_id: row.contract for row in contracts}
    names = {row.physician_id: _physician_display_name(row.physician) for row in contracts}
    requests = ScheduleRequest.objects.filter(
        schedule_block=block, date__range=(block.start_date, block.end_date),
        weight__in=[ScheduleRequest.Weight.HIGH, ScheduleRequest.Weight.FIXED],
    ).select_related('physician__user').prefetch_related('shift_templates').order_by('date', 'id')
    if start_mode == OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE:
        locked_open = set((version.original_published_snapshot or {}).get('locked_open_shift_instance_ids', []))
        suppressed = set()
    elif source_run is not None:
        locked_open = set(source_run.locked_open_shift_instance_ids or [])
        suppressed = set(source_run.suppressed_shift_instance_ids or [])
    else:
        locked_open = {shift.id for shift in instances if shift.is_locked_open}
        suppressed = set()

    by_date = defaultdict(list)
    immutable = defaultdict(list)
    occupied = defaultdict(set)
    reservations = defaultdict(list)
    visible = {}
    for shift in instances:
        if shift.id in suppressed:
            continue
        by_date[shift.date].append(shift)
        visible[shift.id] = shift
    for assignment in assignments:
        contract = contract_by_physician.get(assignment.physician_id)
        fixed = assignment.is_locked or (contract and contract.manual_assignment_only)
        if fixed and assignment.shift_instance_id in visible:
            occupied[assignment.shift_instance_id].add(assignment.physician_id)
            names[assignment.physician_id] = _physician_display_name(assignment.physician)

    # Authoritative manual-only Shift On entries on unavailable dates are
    # inert. A suppressed first choice may leave a different dated shift.
    plans = block.user_planning_settings or {}
    for request in manual_requests:
        if request.date.isoformat() in (plans.get(str(request.physician_id), {}).get('unavailable_dates') or ()):
            continue
        ids = {template.id for template in request.shift_templates.all()}
        matches = (s for s in by_date[request.date] if s.shift_template_id in ids)
        shift = min(matches, key=lambda s: (s.start_datetime, s.end_datetime, s.id), default=None)
        if shift is not None:
            occupied[shift.id].add(request.physician_id)
            reservations[(shift.id, request.physician_id)].append(
                f'{request.get_weight_display()} Shift On #{request.id}'
            )
    for shift_id, physician_ids in occupied.items():
        for physician_id in physician_ids:
            immutable[physician_id].append(visible[shift_id])
    prior = _attach_published_boundary_context(version, instances, contract_by_physician)
    if instances:
        earliest = min(shift.start_datetime for shift in instances)
        for physician_id, shifts in prior.items():
            immutable[physician_id].extend(shift for shift in shifts if shift.end_datetime > earliest)

    on_types = {ScheduleRequest.RequestType.DAY_ON, ScheduleRequest.RequestType.SHIFT_ON}
    day_types = {ScheduleRequest.RequestType.DAY_ON, ScheduleRequest.RequestType.DAY_OFF}
    placements = {}
    slots = defaultdict(list)
    choices_by_physician = defaultdict(list)
    pending = []
    conflicts = []
    model = cp_model.CpModel()

    def request_info(request):
        return {
            'id': request.id, 'date': request.date.isoformat(),
            'physician': _physician_display_name(request.physician),
            'weight': request.get_weight_display(), 'type': request.get_request_type_display(),
            'shifts': [template.name for template in request.shift_templates.all()],
        }

    def conflict(rows, reason, blockers):
        dates = {request.date for request in rows}
        dates.update(shift.date for shift, label in blockers)
        conflicts.append({
            'dates': [day.isoformat() for day in sorted(dates)], 'reason': reason,
            'requests': [request_info(request) for request in sorted(rows, key=lambda r: (r.date, r.id))],
            'related_shifts': [
                {'date': shift.date.isoformat(), 'shift': shift.shift_template.name, 'detail': label}
                for shift, label in sorted(blockers, key=lambda pair: (pair[0].start_datetime, pair[0].id, pair[1]))
            ],
        })

    # A placement can grant both a user request and an admin request for the
    # same person. Open variables only for shifts needed by a request on.
    for request in requests:
        pid = request.physician_id
        if request.date.isoformat() in (plans.get(str(pid), {}).get('unavailable_dates') or ()):
            continue
        template_ids = {template.id for template in request.shift_templates.all()}
        matches = [s for s in by_date[request.date]
                   if request.request_type in day_types or s.shift_template_id in template_ids]
        is_on = request.request_type in on_types
        committed = {s for s in matches if pid in occupied[s.id]}
        if committed:
            if not is_on:
                conflict([request], 'A fixed assignment falls on the requested time off.',
                         {(s, 'Fixed assignment') for s in committed})
            continue
        if not is_on:
            pending.append((request, matches, False, set()))
            continue

        choices = []
        blockers = set()
        contract = contract_by_physician.get(pid)
        for shift in matches:
            if not contract or contract.manual_assignment_only or not _is_instance_eligible(shift, pid, eligibility):
                continue
            if shift.id in locked_open:
                blockers.add((shift, 'Locked open'))
                continue
            if len(occupied[shift.id]) >= shift.required_staffing:
                for owner in occupied[shift.id]:
                    detail = f'Position reserved for {names[owner]}'
                    sources = reservations[(shift.id, owner)]
                    if sources:
                        detail += f" ({', '.join(sources)})"
                    blockers.add((shift, detail))
                if not occupied[shift.id]:
                    blockers.add((shift, 'No staffed positions'))
                continue
            overlaps = {s for s in immutable[pid] if s.start_datetime < shift.end_datetime
                        and shift.start_datetime < s.end_datetime}
            if overlaps:
                blockers.update((s, f'Overlaps {_physician_display_name(request.physician)}’s requested shift')
                                for s in overlaps)
                continue
            key = (pid, shift.id)
            if key not in placements:
                var = placements[key] = model.new_bool_var(f'p{pid}s{shift.id}')
                slots[shift].append(var)
                choices_by_physician[pid].append((shift, var))
            choices.append(shift)
        if choices:
            pending.append((request, choices, True, blockers))
        else:
            reason = ('The listed shifts rule out every eligible placement for this request.'
                      if blockers else 'There is no eligible assignment for this request in the selected schedule.')
            conflict([request], reason, blockers)

    for shift, variables in slots.items():
        model.add(sum(variables) <= shift.required_staffing - len(occupied[shift.id]))
    for choices in choices_by_physician.values():
        choices.sort(key=lambda item: item[0].start_datetime)
        for index, (shift, var) in enumerate(choices):
            for other, other_var in choices[index + 1:]:
                if other.start_datetime >= shift.end_datetime:
                    break
                model.add_at_most_one(var, other_var)

    assumptions = {}
    single_option = {}
    for request, matches, is_on, blockers in pending:
        variables = [placements[(request.physician_id, s.id)] for s in matches
                     if (request.physician_id, s.id) in placements]
        if not variables:
            continue
        flag = model.new_bool_var(f'r{request.id}')
        constraint = model.add_bool_or(variables) if is_on else model.add(sum(variables) == 0)
        constraint.only_enforce_if(flag)
        assumptions[flag.index] = (flag, request, blockers)
        if is_on and len(matches) == 1:
            single_option[flag.index] = matches[0]

    # Each infeasible core proves these requests cannot coexist. Removing a
    # whole reported group from the diagnostic finds independent conflicts
    # without designating any request for rejection.
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    deadline = monotonic() + 2
    complete = True
    while assumptions:
        remaining = deadline - monotonic()
        if remaining <= 0:
            complete = False
            break
        solver.parameters.max_time_in_seconds = remaining
        model.clear_assumptions()
        model.add_assumptions([entry[0] for entry in assumptions.values()])
        status = solver.solve(model)
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        if status != cp_model.INFEASIBLE:
            complete = False
            break
        indices = solver.sufficient_assumptions_for_infeasibility()
        if not indices:
            complete = False
            break
        reason = 'These requests cannot all fit the available shift positions and times.'
        shift = single_option.get(indices[0])
        if shift is not None and all(single_option.get(i) == shift for i in indices):
            indices = [i for i in assumptions if single_option.get(i) == shift]
            people = len({assumptions[i][1].physician_id for i in indices})
            places = shift.required_staffing - len(occupied[shift.id])
            position = 'position' if places == 1 else 'positions'
            reason = f'{people} physicians need {shift.shift_template.name}, which has {places} available {position}.'
        core = [assumptions.pop(index) for index in indices]
        conflict([entry[1] for entry in core], reason, set().union(*(entry[2] for entry in core)))
    conflicts.sort(key=lambda row: (row['dates'], row['requests'][0]['id']))
    return {'conflicts': conflicts, 'complete': complete}
