"""A one-date primal assignment step, including off-duty alternatives and contract prices."""
from collections import defaultdict
from datetime import timedelta
from ortools.graph.python import linear_sum_assignment
from apps.scheduling import optimizer as official


def assign_date(engine,forecast,day,rng):
    slots=[];already={}
    state={s.id:list(engine.fixed[s.id]) for s in engine.by_day[day]}
    for s in engine.by_day[day]:
        for p in state[s.id]:
            if p in already:return None
            already[p]=s
        slots.extend([s]*(s.required_staffing-len(state[s.id])))
    docs=[p for p in engine.cohort if p not in already]
    if len(slots)>len(docs):return None
    rows=slots+[None]*(len(docs)-len(slots))
    if not rows:return state
    effects={}
    def requests(p,s):
        key=(p,s.id if s else None)
        if key not in effects:
            denied=0;cost=0.;obligation=False
            for req in engine.requests.get((p,day),()):
                hits=bool(s and (req.request_type.startswith('DAY') or s.shift_template_id in {t.id for t in req.shift_templates.all()}))
                miss=hits==req.request_type.endswith('_OFF')
                if miss:
                    obligation |= req.weight in ('FIXED', 'HIGH')
                    denied+=req.weight=='HIGH'
                    cost+=float(official._request_weight(engine.contracts[p],req.weight))
            effects[key]=(obligation,denied,cost)
        return effects[key]
    if any(requests(p,s)[0] for p,s in already.items() if p in engine.cohort):return None
    matrix={}
    recent={p:[v for v in forecast.past[p] if (day-v.date).days<=4]+[v for v in forecast.future_locks[p] if 0<(v.date-day).days<=4] for p in docs}
    for p in docs:
        for s in [*engine.by_day[day],None]:
            fixed,miss,fee=requests(p,s)
            if fixed:continue
            rest=0.
            if s:
                if not official._is_instance_eligible(s,p,engine.elig):continue
                bad=False
                for other in recent[p]:
                    if s.start_datetime<other.end_datetime and other.start_datetime<s.end_datetime:
                        bad=True;break
                    left,right=(s,other) if s.start_datetime<other.start_datetime else (other,s)
                    required=official._required_rest_hours_after(engine.rest[p],left)
                    gap=right.start_datetime-left.end_datetime
                    if gap.total_seconds()<float(required)*3600:
                        rest+=float(official._rest_violation_penalty(engine.rest[p],required,gap)[1])
                if bad:continue
            guide=forecast.price(p,s) if s else 0.
            # Forecast includes nearest-neighbor rest. All-pair rest below is
            # also used as a first-pass admissibility test.
            val=round((guide+fee)*10)+rng.randrange(4)
            matrix[(s.id if s else None,p)]=(rest,miss,val)
    max_cost=max((abs(v[-1]) for v in matrix.values()),default=1)
    priority=(2*max_cost+1)*(len(docs)+1)
    for allow_short_rest in (False,True):
        match=linear_sum_assignment.SimpleLinearSumAssignment()
        for i,s in enumerate(rows):
            key=s.id if s else None
            for j,p in enumerate(docs):
                edge=matrix.get((key,p))
                if edge is None:continue
                rest,miss,guide=edge
                if rest and not allow_short_rest:continue
                cost=miss*priority+guide
                match.add_arc_with_cost(i,j,int(cost))
        status=match.solve()
        if status!=match.OPTIMAL:continue
        if match.num_nodes()!=len(rows):continue
        out={i:list(ps) for i,ps in state.items()}
        for i,s in enumerate(slots):out[s.id].append(docs[match.right_mate(i)])
        return out
    return None
