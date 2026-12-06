"""Cost-attributed neighborhoods derived from scorer rows, independent of rule weights or IDs."""
from collections import defaultdict
from datetime import date,timedelta
from math import sqrt
from apps.scheduling import optimizer as official


def opportunities(engine):
    shifts,docs,_,tar,contracts,requests,elig,rest=engine.context
    state=engine.best
    eligible={p:contracts[p] for p in engine.cohort}
    clinicians=[d for d in docs if d.id in eligible]
    snap=engine.best_result
    raw=[]
    for row in snap.get("workload_score_rows",()):
        raw.extend(dict(x,physician_id=row["physician_id"],penalty=x.get("score_contribution",0))
                   for x in row.get("rule_rows",()) if x.get("score_contribution",0))
    raw.extend(official._request_scoring_rows(shifts,clinicians,state,eligible,requests))
    raw.extend(official._validate_schedule(shifts,docs,state,elig,rest,set(contracts)-set(eligible),details=True).get("violations",[]))
    raw.extend(official._night_violation_report(shifts,clinicians,state,eligible).get("night_violations",[]))
    raw.extend(official._weekend_volume_report(shifts,clinicians,state,eligible,details=True).get("violations",[]))
    raw.extend(official._shift_period_report(shifts,clinicians,state,eligible,details=True).get("violations",[]))
    raw.extend(official._circadian_violation_report(shifts,clinicians,state,eligible,details=True).get("violations",[]))
    raw.extend(official._consecutive_day_violation_rows(shifts,clinicians,state,eligible))
    raw.extend(snap.get("same_shift_violations",[]))
    anchors=[]
    def asdate(v):return v if isinstance(v,date) else date.fromisoformat(str(v)[:10])
    for r in raw:
        p=r.get("physician_id")
        price=float(r.get("penalty") or r.get("penalty_amount") or 0)
        if p not in eligible or price<=0:continue
        dates={asdate(d) for d in r.get("dates_involved",()) if d}
        dates.update(engine.index[i].date for i in r.get("shift_instance_ids",()) if i in engine.index)
        if not dates and r.get("date"):dates.add(asdate(r["date"]))
        lo=asdate(r["period_start"]) if r.get("period_start") else engine.days[0]
        hi=asdate(r["period_end"]) if r.get("period_end") else engine.days[-1]
        dates=sorted(d for d in dates if engine.days[0]<=d<=engine.days[-1])
        anchors.append((p,price,dates,lo,hi))
    return anchors


def anchored_window(engine,rng,anchors):
    if not anchors:return {}
    p,price,dates,lo,hi=rng.choices(anchors,weights=[sqrt(r[1]) for r in anchors])[0]
    inside=[d for d in engine.days if lo<=d<=hi]
    center=rng.choice(dates or inside or engine.days)
    n=len(engine.cohort)
    width=rng.choice((5,9,14))
    # Place the event inside the reopened window, with choices on either side.
    left=center-timedelta(days=rng.randrange(width))
    working={d for d in engine.days if left<=d<left+timedelta(days=width)}
    if dates and rng.randrange(2):
        for d in rng.sample(dates,min(3,len(dates))):working.add(d)
    pool=[s for d in sorted(working) for s in engine.by_day[d]]
    partners=defaultdict(int)
    for s in pool:
        if official._is_instance_eligible(s,p,engine.elig):
            for other in engine.best[s.id]:
                if other in engine.cohort and other!=p:partners[other]+=1
    selected={p}
    k=min(len(engine.cohort),max(6,min(14,1500//max(1,len(pool)))))
    for other in sorted(partners,key=lambda q:rng.random()**(1/max(1,partners[q])),reverse=True)[:max(1,k-3)]:selected.add(other)
    extras=[q for q in engine.cohort if q not in selected]
    selected.update(rng.sample(extras,min(k-len(selected),len(extras))))
    return {s.id:selected for s in pool if selected.intersection(engine.best[s.id])}
