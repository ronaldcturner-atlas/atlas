"""Detached ATLAS candidate. Solves dated assignment variables jointly across physicians."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from time import monotonic

from ortools.sat.python import cp_model

from apps.scheduling import optimizer as scoring

DAY=timedelta(days=1)


class SearchStopped(Exception):
    pass


class GlobalAssignment:
    """An in-memory candidate generator. Persistence and acceptance belong to ATLAS."""
    def __init__(self,context,locks,seed,scope=None):
        self.shifts,self.physicians,self.source,self.targets,self.contracts,self.requests,self.elig,self.rest=context
        self.locks=set(locks)
        self.seed=seed
        self.context=context
        self.scope=scope
        self.model=cp_model.CpModel()
        self.x={}
        self.by_day=defaultdict(list)
        self.prices=[]
        self.days=sorted({s.date for s in self.shifts})
        self.history=scoring._published_boundary_context(self.shifts)
        self.cohort=[p.id for p in self.physicians if p.active and self.contracts.get(p.id) and
                     not getattr(self.contracts[p.id],"manual_assignment_only",False)]
        self.fixed=defaultdict(set)
        for i,p in locks:self.fixed[i].add(p)
        for s in self.shifts:
            frozen={p for p in self.source.get(s.id,()) if p not in self.cohort}
            self.fixed[s.id].update(frozen)
            self.by_day[s.date].append(s)
        self.weekends={s.id for s in self.shifts if scoring._is_weekend_designated(s)}
        self.hours={s.id:scoring._shift_hours(s) for s in self.shifts}
        self.max_hours=max(self.hours.values(),default=Decimal(1))
        self.index={s.id:s for s in self.shifts}
        self.bounds={}
        self.solves=[]
        self.interrupted=lambda:False

    def any_of(self,terms):
        if any(isinstance(t,int) and t==1 for t in terms):return 1
        terms=[t for t in terms if not isinstance(t,int)]
        if not terms:return 0
        if len(terms)==1:return terms[0]
        y=self.model.new_bool_var("")
        self.model.add_max_equality(y,terms)
        return y

    def price(self,violation,weight):
        if weight and float(weight)>0 and violation is not None:self.prices.append((violation,float(weight)))

    def positive(self,v,cap):
        if isinstance(v,int):return max(0,v)
        y=self.model.new_int_var(0,cap,"")
        self.model.add(y>=v)
        return y

    def forbidden(self,terms,weight):
        if not weight:return
        if any(isinstance(t,int) and t==0 for t in terms):return
        terms=[t for t in terms if not isinstance(t,int)]
        if not terms:
            self.price(1,weight)
            return
        if len(terms)==1:
            self.price(terms[0],weight)
            return
        # Penalize a conjunction of literals. All terms are binary expressions.
        self.price(self.positive(sum(terms)-len(terms)+1,1),weight)

    def volumes(self,p,shifts,rules):
        usable=[s for s in shifts if (s.id,p) in self.x]
        for rule in rules:
            period=rule.get("period_type") or "SCHEDULE_BLOCK"
            if period not in self.bounds:self.bounds[period]=scoring._period_windows(self.shifts,period)
            for lo,hi in self.bounds[period]:
                rr=scoring._effective_workload_rule(rule,lo,hi)
                hours=rr['units']!='SHIFTS'
                scale=60 if hours else 1
                amount=sum((round(self.hours[s.id]*scale) if hours else 1)*self.x[s.id,p]
                           for s in usable if lo<=s.date<=hi)
                for side in ('min','max'):
                    limit=rr.get(side+'_value')
                    w=rr.get(side+'_penalty_weight')
                    if limit is None or not w:continue
                    lim=round(Decimal(str(limit))*scale)
                    delta=lim-amount if side=='min' else amount-lim
                    cap=int(abs(lim))+max(len(usable),1)*max(1,int(self.max_hours*scale)+1)
                    self.price(self.positive(delta,cap),float(w)/scale)

    def request_terms(self,p,c):
        for (who,date),reqs in self.requests.items():
            if who!=p:continue
            for req in reqs:
                typ=req.request_type
                tids={t.id for t in req.shift_templates.all()} if typ.startswith("SHIFT") else None
                ls=[self.x[s.id,p] for s in self.by_day[date] if (s.id,p) in self.x and (tids is None or s.shift_template_id in tids)]
                on=typ.endswith("_ON")
                if req.weight=="FIXED" and self.protect_request(p, date, tids, on):
                    if on:self.model.add(sum(ls)>=1)
                    else:self.model.add(sum(ls)==0)
                else:
                    expr=1-self.any_of(ls) if on else sum(ls)
                    weight=scoring._request_weight(c,req.weight)
                    if weight>0:
                        self.price(expr,weight)
                        self.request_by_day[date].append((expr,weight))

    def protect_request(self, physician, day, templates, wants_work):
        incumbent = getattr(self, "best", None)
        if incumbent is None:
            return True
        works = any(physician in incumbent[s.id] for s in self.by_day[day]
                    if templates is None or s.shift_template_id in templates)
        return works == wants_work

    def assignments(self):
        for s in self.shifts:
            terms=[]
            fixed=self.fixed[s.id]
            for p in self.cohort:
                if self.scope is not None and p not in self.scope.get(s.id,()):
                    if p in self.source[s.id]:
                        self.x[s.id,p]=1
                        terms.append(1)
                    continue
                if not scoring._is_instance_eligible(s,p,self.elig):continue
                if any(v.start_datetime<s.end_datetime and s.start_datetime<v.end_datetime for v in self.history.get(p,())):continue
                x=self.model.new_bool_var("")
                self.x[s.id,p]=x
                terms.append(x)
                if p in fixed:self.model.add(x==1)
            if any(p in self.cohort and (s.id,p) not in self.x for p in fixed):
                raise ValueError("Locked assignment outside the eligible decision domain")
            self.model.add(sum(terms)==s.required_staffing-len(fixed-set(self.cohort)))

    def sequence(self,p,c):
        all_days=[self.days[0]+i*DAY for i in range((self.days[-1]-self.days[0]).days+1)]
        series={}
        for kind in ("work","night","weekend","non_night"):
            flags={}
            for day in all_days:
                group=[s for s in self.by_day[day] if (s.id,p) in self.x and
                       (kind=="work" or kind=="night" and s.shift_template.night_shift or
                        kind=="non_night" and not s.shift_template.night_shift or kind=="weekend" and s.id in self.weekends)]
                flags[day]=self.any_of([self.x[s.id,p] for s in group])
            series[kind]=flags
        for prior in self.history.get(p,()):
            if prior.date>=all_days[0]:continue
            for k,applies in (("work",True),("night",prior.shift_template.night_shift),("weekend",scoring._is_weekend_designated(prior)),("non_night",not prior.shift_template.night_shift)):
                if applies:series[k][prior.date]=1
        w=c.workload_settings or {};n=c.night_settings or {};e=c.weekend_settings or {}
        def streaks(flags,lower,upper,wmin,wmax,days=all_days,step=DAY):
            for d in days:
                here=flags.get(d,0)
                if lower and wmin:
                    for count in range(1,int(lower)):
                        if d+(count-1)*step>days[-1]:break
                        self.forbidden([1-flags.get(d-step,0),*[flags.get(d+k*step,0) for k in range(count)],1-flags.get(d+count*step,0)],wmin)
                if upper and wmax:
                    length=int(upper)+1
                    if d+(length-1)*step<=days[-1]:
                        self.forbidden([1-flags.get(d-step,0),*[flags.get(d+k*step,0) for k in range(length)]],wmax)
        streaks(series['night'],n.get('min_consecutive_night_shifts'),n.get('max_consecutive_night_shifts'),
                n.get('min_consecutive_night_shifts_penalty_weight',0),n.get('max_consecutive_night_shifts_penalty_weight',0))
        streaks(series['weekend'],e.get('min_consecutive_weekend_shifts'),e.get('max_consecutive_weekend_shifts'),
                e.get('min_consecutive_weekend_shifts_penalty_weight',0),e.get('max_consecutive_weekend_shifts_penalty_weight',0))
        streaks(series['work'],w.get('min_days_in_row'),w.get('max_days_in_row'),
                w.get('min_days_in_row_penalty_weight',0),w.get('max_days_in_row_penalty_weight',0))
        frames=defaultdict(list)
        for d,flag in series['weekend'].items():frames[scoring._weekend_anchor(d)].append(flag)
        weekly={d:self.any_of(ls) for d,ls in frames.items()}
        ordered=sorted({scoring._weekend_anchor(d) for d in all_days})
        streaks(weekly,e.get('min_consecutive_weekends'),None,
                e.get('min_consecutive_weekends_penalty_weight',0),0,ordered,7*DAY)
        mw=int(e.get('max_consecutive_weekends') or 0)
        if mw:
            for d in ordered:self.forbidden([weekly.get(d-k*7*DAY,0) for k in range(mw+1)],e.get('max_consecutive_weekends_penalty_weight',0))
        recovery=int(n.get("days_off_after_night_block") or 0)
        for d in all_days:
            for distance in range(1,recovery+1):
                if d+distance*DAY>all_days[-1]:break
                self.forbidden([series["night"][d],1-series["night"].get(d+DAY,0),
                                *[1-series["non_night"].get(d+k*DAY,0) for k in range(1,distance)],
                                series["non_night"][d+distance*DAY]],float(n.get("days_off_after_night_block_penalty_weight") or 0)*(recovery-distance+1))
        before=int(n.get("days_off_before_next_night_shift") or 0)
        for d in all_days:
            for distance in range(2,before+1):
                self.forbidden([series["night"].get(d-distance*DAY,0),*[1-series["night"].get(d-k*DAY,0) for k in range(1,distance)],
                                series["night"][d]],float(n.get("days_off_before_next_night_shift_penalty_weight") or 0)*(before-distance+1))
        if e.get('block_friday_night_before_weekend_off'):
            for friday in sorted(series['night']):
                if friday.weekday()!=4 or friday+2*DAY<all_days[0] or friday+2*DAY>all_days[-1]:continue
                if friday<all_days[0] and not getattr(self.shifts[0],'_published_boundary_date_range',None):continue
                self.forbidden([series['night'][friday],1-series['weekend'].get(friday+DAY,0),1-series['weekend'].get(friday+2*DAY,0)],
                               e.get('block_friday_night_before_weekend_off_penalty_weight',0))
        same=scoring._same_shift_rule(c)
        if same:
            for occurrences in scoring._instances_by_template(self.shifts).values():
                flags={j:self.x.get((s.id,p),0) for j,s in enumerate(occurrences)}
                streaks(flags,None,same[0],0,same[1],list(range(len(occurrences))),1)

    def economics(self,p):
        c=self.contracts[p]
        self.request_terms(p,c)
        self.volumes(p,self.shifts,self.targets.get(p,{}).get("rules",()))
        for is_site,settings in ((False,c.shift_settings or {}),(True,getattr(c,"facility_settings",{}) or {})):
            for group in settings.get('rules',[]):
                ids={int(k) for k in group.get('shift_template_ids',[])}
                matching=[s for s in self.shifts if (s.facility_id==int(group.get('facility_id') or 0) if is_site else s.shift_template_id in ids)]
                rules=[]
                for q in group.get("period_rules",[]):
                    rules.append(dict(period_type=q.get("period_type") or "SCHEDULE_BLOCK",units=q.get("units") or "HOURS",
                       **{k:scoring._decimal_or_none(q.get(k)) for k in ("min_value","max_value")},
                       **{k:scoring._decimal_or_none(q.get(k)) or Decimal(0) for k in ("min_penalty_weight","max_penalty_weight")}))
                self.volumes(p,matching,rules)
        for kind,settings,selected,key in (("night",c.night_settings,[s for s in self.shifts if s.shift_template.night_shift],"shifts"),
                      ("weekend",c.weekend_settings,[s for s in self.shifts if s.id in self.weekends],"volume")):
            for rule in (settings or {}).get("period_rules",[]):
                period=rule.get("period_type") or "SCHEDULE_BLOCK"
                for lo,hi in scoring._period_windows(self.shifts,period):
                    num=sum(self.x[s.id,p] for s in selected if (s.id,p) in self.x and lo<=s.date<=hi)
                    for side in ("min","max"):
                        limit=rule.get(side+"_"+key)
                        if limit is not None:
                            v=int(Decimal(str(limit)))
                            self.price(self.positive(v-num if side=="min" else num-v,len(self.shifts)+abs(v)),rule.get(side+"_penalty_weight",0))
        self.sequence(p,c)
        eligible=[s for s in self.shifts if (s.id,p) in self.x]
        prior=list(self.history.get(p,()))
        ordered=sorted([(s,self.x[s.id,p]) for s in eligible]+[(s,1) for s in prior],key=lambda v:v[0].start_datetime)
        for j,(s,left) in enumerate(ordered):
            required=scoring._required_rest_hours_after(self.rest[p],s)
            cutoff=max(s.start_datetime+timedelta(hours=23),s.end_datetime+timedelta(hours=float(required)))
            for k in range(j+1,len(ordered)):
                t,right=ordered[k]
                if t.start_datetime>=cutoff:break
                if t in prior:continue
                if t.start_datetime<s.end_datetime:
                    self.model.add(left+right<=1)
                else:
                    gap=t.start_datetime-s.end_datetime
                    if gap.total_seconds()<float(required)*3600:
                        _,pen=scoring._rest_violation_penalty(self.rest[p],required,gap)
                        self.forbidden([left,right],pen)
                    w=c.workload_settings or {}
                    if w.get("circadian_enabled") and t.date!=s.date and t.start_datetime<s.start_datetime+timedelta(hours=23):
                        self.forbidden([left,right,*[1-x for _,x in ordered[j+1:k]]],w.get("circadian_penalty_weight",0))

    def prepare(self):
        if self.interrupted():raise SearchStopped()
        self.assignments()
        active=set(self.cohort) if self.scope is None else set().union(*self.scope.values())
        for p in self.cohort:
            if self.interrupted():raise SearchStopped()
            if p in active:self.economics(p)
        objective = sum(weight * expr for expr, weight in self.prices)
        # A fixed neighborhood may have only constant penalties. CP-SAT accepts
        # floating offsets on expressions, but rejects a bare floating objective.
        if isinstance(objective, float):
            objective = self.model.new_constant(0) + objective
        self.model.minimize(objective)
        error=self.model.validate()
        if error:raise ValueError(error)

    def authoritative(self,state):
        s,d,_,*tail=self.context
        actual=scoring._score_schedule(getattr(s, "for_scoring", s),d,state,*tail)
        bd=actual["breakdown"]
        if bd["coverage_score"] != getattr(s, "expected_coverage", 0) or bd["overlap_score"] or bd["invalid_assignment_score"]:
            raise ValueError("Candidate failed authoritative hard validity")
        if not all(p in state[i] for i,ps in self.fixed.items() for p in ps):
            raise ValueError("Lost fixed assignment")
        return actual
