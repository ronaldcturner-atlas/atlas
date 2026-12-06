"""Time-distributed marginal costs for a chronological primal construction."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from apps.scheduling import optimizer as official


class Forecast:
    def __init__(self,engine):
        self.engine=engine
        self.loads=[]
        self.by_assignment=defaultdict(list)
        self.past=defaultdict(list)
        self.tie={}
        self.night={}
        self.future_locks=defaultdict(list)
        for s in engine.shifts:
            for p in engine.fixed[s.id]:
                self.future_locks[p].append(s)
        for p in engine.cohort:
            c=engine.contracts[p]
            eligible=[s for s in engine.shifts if official._is_instance_eligible(s,p,engine.elig)]
            self.rules(p,eligible,engine.targets.get(p,{}).get("rules",()))
            for facility,settings in ((False,c.shift_settings or {}),(True,getattr(c,'facility_settings',{}) or {})):
                for group in settings.get('rules',()):
                    templates={int(k) for k in group.get('shift_template_ids',())}
                    match=[s for s in eligible if (s.facility_id==int(group.get('facility_id') or 0) if facility else s.shift_template_id in templates)]
                    rs=[]
                    for rule in group.get('period_rules',()):
                        rs.append(dict(period_type=rule.get('period_type') or 'SCHEDULE_BLOCK',units=rule.get('units') or 'HOURS',
                            **{k:official._decimal_or_none(rule.get(k)) for k in ('min_value','max_value')},
                            **{k:official._decimal_or_none(rule.get(k)) or Decimal(0) for k in ('min_penalty_weight','max_penalty_weight')}))
                    self.rules(p,match,rs)
            for typ,units,settings,match in (('night','shifts',c.night_settings,[s for s in eligible if s.shift_template.night_shift]),
                                             ('weekend','volume',c.weekend_settings,[s for s in eligible if s.id in engine.weekends])):
                for r in (settings or {}).get('period_rules',()):
                    for lo,hi in official._period_windows(engine.shifts,r.get('period_type') or 'SCHEDULE_BLOCK'):
                        self.resource(p,match,lo,hi,False,r.get('min_'+units),r.get('max_'+units),r.get('min_penalty_weight'),r.get('max_penalty_weight'))
            self.past[p]=list(engine.history.get(p,()))
            self.night[p]=c.night_settings or {}

    def rules(self,p,shifts,rules):
        for rule in rules:
            for lo,hi in official._period_windows(self.engine.shifts,rule.get('period_type') or 'SCHEDULE_BLOCK'):
                rr=official._effective_workload_rule(rule,lo,hi)
                self.resource(p,shifts,lo,hi,rr['units']!='SHIFTS',rr['min_value'],rr['max_value'],rr['min_penalty_weight'],rr['max_penalty_weight'])

    def resource(self,p,shifts,lo,hi,ishours,minimum,maximum,wlow,whigh):
        if not (wlow or whigh):return
        members=[s for s in shifts if lo<=s.date<=hi]
        if not members:return
        lower=float(minimum or 0);upper=float(maximum) if maximum is not None else None
        target=lower if upper is None else 0. if minimum is None or lower==0 else (upper+lower)/2
        if target<=0 and upper is None:return
        ix=len(self.loads)
        self.loads.append(0.0)
        length=(hi-lo).days+1
        # Remaining eligible dates account for time away and template frequency.
        dates=sorted({s.date for s in members})
        portions={d:(k+1)/len(dates) for k,d in enumerate(dates)}
        locked=[s for s in members if p in self.engine.fixed[s.id]]
        amount=lambda s: float(self.engine.hours[s.id]) if ishours else 1.
        reserved=sum(amount(s) for s in locked)
        for s in members:
            future=sum(amount(old) for old in locked if old.date>s.date)
            progress=portions[s.date]
            rem=(1-progress)*max(0.,target-reserved)+future
            # Highly overlapping rolling limits should guide without magnifying a
            # single assignment by a factor of seven early in every week.
            self.by_assignment[s.id,p].append((ix,amount(s),rem,lower,upper,float(wlow or 0),float(whigh or 0),length))

    def price(self,p,s):
        value=0.
        for ix,units,rem,lo,hi,wl,wh,length in self.by_assignment[s.id,p]:
            now=self.loads[ix]+rem
            penalty=lambda a:wl*max(0.,lo-a)+(wh*max(0.,a-hi) if hi is not None else 0.)
            value+=penalty(now+units)-penalty(now)
            if hi is not None and hi>lo and lo>0:
                midpoint=(lo+hi)*.5
                value+=.08*(wl+wh)*units*max(-1.,min(1.,(now+units*.5-midpoint)/max(units,hi-lo)))
        # Immediate temporal costs and continuation value of uncompleted runs.
        prior=self.past[p]
        last=max(prior,key=lambda v:v.start_datetime,default=None)
        c=self.engine.contracts[p]
        ws=c.workload_settings or {}
        ns=self.night[p]
        for other in ([last] if last else [])+[v for v in self.future_locks[p] if 0<(v.date-s.date).days<=2]:
            a,b=(other,s) if other.start_datetime<s.start_datetime else (s,other)
            gap=b.start_datetime-a.end_datetime
            required=official._required_rest_hours_after(self.engine.rest[p],a)
            if gap.total_seconds()<float(required)*3600 and gap.total_seconds()>=0:
                _,pen=official._rest_violation_penalty(self.engine.rest[p],required,gap)
                value+=float(pen)
            if a.date!=b.date and b.start_datetime<a.start_datetime+timedelta(hours=23) and ws.get('circadian_enabled'):
                value+=float(ws.get('circadian_penalty_weight') or 0)
        if last:
            distance=(s.date-last.date).days
            if last.shift_template.night_shift and not s.shift_template.night_shift:
                missing=max(0,int(ns.get('days_off_after_night_block') or 0)-max(0,distance-1))
                value+=missing*float(ns.get('days_off_after_night_block_penalty_weight') or 0)
            if s.shift_template.night_shift:
                nights=[v for v in prior if v.shift_template.night_shift]
                if nights:
                    lastnight=max(nights,key=lambda v:v.date)
                    gap=(s.date-lastnight.date).days
                    if gap==1:
                        run=1;days={v.date for v in nights}
                        while lastnight.date-timedelta(days=run) in days:run+=1
                        if run<int(ns.get('min_consecutive_night_shifts') or 0):
                            value-=float(ns.get('min_consecutive_night_shifts_penalty_weight') or 0)
                        if run>=int(ns.get('max_consecutive_night_shifts') or 10000):
                            value+=float(ns.get('max_consecutive_night_shifts_penalty_weight') or 0)
                    elif gap>1:
                        value+=max(0,int(ns.get('days_off_before_next_night_shift') or 0)-gap+1)*float(ns.get('days_off_before_next_night_shift_penalty_weight') or 0)
            if s.id in self.engine.weekends and last.date==s.date-timedelta(days=1) and official._is_weekend_designated(last):
                value-=.6*float((c.weekend_settings or {}).get('min_consecutive_weekend_shifts_penalty_weight') or 0)
        return value

    def commit(self,state):
        for i,owners in state.items():
            s=self.engine.index[i]
            for p in owners:
                self.past[p].append(s)
                for ix,units,*_ in self.by_assignment[i,p]:self.loads[ix]+=units
