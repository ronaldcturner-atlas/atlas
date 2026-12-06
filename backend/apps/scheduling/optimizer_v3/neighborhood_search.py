"""Fix-and-optimize on intersecting physician, calendar, and shift neighborhoods."""
import random
from collections import Counter,defaultdict
from time import monotonic
from .challenger import Challenger, DAY


class NeighborhoodSearch(Challenger):
    source_note="PATAT 2018, Wickert, Kummer Neto & Buriol, Algorithm 1"

    def distribution_step(self,deadline,rng):
        # Compare cross-category exchanges using the scorer's actual secondary
        # priorities, including exemptions for explicitly governed templates.
        from apps.scheduling import optimizer as op
        self.stats["distribution_attempts"] = self.stats.get("distribution_attempts", 0) + 1
        pairs=[(s,p) for s in self.shifts for p in self.best[s.id]
               if p in self.cohort and p not in self.fixed[s.id]]
        if len(pairs)<2:return False
        changed=False
        for _ in range(min(24,len(pairs))):
            if monotonic()>=deadline or self.interrupted():break
            (a,p),(b,q)=rng.sample(pairs,2)
            if p==q or a.id==b.id or p in self.best[b.id] or q in self.best[a.id]:continue
            if (a.facility_id,a.shift_template.start_time)==(b.facility_id,b.shift_template.start_time):continue
            if not op._is_instance_eligible(a,q,self.elig) or not op._is_instance_eligible(b,p,self.elig):continue
            state=dict(self.best)
            state[a.id]=[q if v==p else v for v in state[a.id]]
            state[b.id]=[p if v==q else v for v in state[b.id]]
            def fixed_ok(doc,day):
                templates={s.shift_template_id for s in self.by_day[day] if doc in state[s.id]}
                for req in self.requests.get((doc,day),()):
                    if req.weight not in ('FIXED', 'HIGH'):continue
                    matched=bool(templates if req.request_type.startswith('DAY') else templates & {t.id for t in req.shift_templates.all()})
                    if matched==req.request_type.endswith('_OFF'):return False
                return True
            if not all(fixed_ok(doc,day) for doc in (p,q) for day in (a.date,b.date)):continue
            exact=op._score_schedule(getattr(self.shifts, "for_scoring", self.shifts),self.physicians,state,*self.context[3:])
            if (exact['breakdown']['coverage_score'] != getattr(self.shifts, "expected_coverage", 0)
                    or exact['breakdown']['overlap_score'] or exact['breakdown']['invalid_assignment_score']):continue
            old=self.rank
            self.stage="verified distribution exchange"
            self.consider(state,exact)
            if self.rank<old:
                if self.rank[0] == old[0] and self.rank[-1] < old[-1]:
                    self.stats['distribution_neutral_improvements'] = self.stats.get('distribution_neutral_improvements', 0) + 1
                changed=True
                break
        return changed

    def window(self,step,rng):
        people=self.cohort
        mode=step%5
        days=self.days
        center=rng.choice(days)
        physicians=set(people)
        slots=list(self.shifts)
        if mode==0:
            width=min(len(days),max(2,250//max(1,len(people)*len(self.shifts)//len(days))))
            dates=set(days[max(0,days.index(center)-width//2):days.index(center)+(width+1)//2])
            slots=[s for s in slots if s.date in dates]
        elif mode==1:
            physicians=set(rng.sample(people,min(len(people),max(3,min(8,90//len(days)+3)))))
            # Only populated shifts within a physician group can change hands.
            slots=[s for s in slots if set(self.best[s.id]) & physicians]
        elif mode==2:
            template=rng.choice(slots).shift_template_id
            slots=[s for s in slots if s.shift_template_id==template]
            if len(slots)*len(people)>1400:
                slots=[s for s in slots if abs((s.date-center).days)<15]
        elif mode==3:
            width=min(14,len(days))
            dates=set(days[max(0,days.index(center)-width//2):days.index(center)+(width+1)//2])
            population=[s for s in slots if s.date in dates]
            physicians=set(rng.sample(people,min(len(people),8)))
            slots=[s for s in population if set(self.best[s.id])&physicians]
        else:
            # Noncontiguous days allow movements across pay periods and staffing cycles.
            dates=set(rng.sample(days,min(len(days),max(2,min(8,420//max(1,len(people)*len(slots)//len(days)))))))
            slots=[s for s in slots if s.date in dates]
        return {s.id:physicians for s in slots}

    def improve(self,deadline):
        rng=random.Random(self.seed)
        step=0
        counts=Counter()
        gains=Counter()
        peak_model=0
        distribution=getattr(self,"focus","STANDARD")=="DISTRIBUTION"
        renew=distribution
        from .attribution import opportunities,anchored_window
        last_refresh=0
        anchors=[]
        while monotonic()<deadline-0.25 and not self.interrupted() and self.best_result and self.best_result["score"]>0:
            if distribution and (renew or step%5==0):
                renew=self.distribution_step(deadline,rng)
                if renew:continue
            scope=self.window(step,rng)
            family=("days","physicians","template","fortnight_group","scattered_days")[step%5]
            if step%3==2:
                if monotonic()-last_refresh>45:
                    anchors=opportunities(self)
                    last_refresh=monotonic()
                proposed=anchored_window(self,rng,anchors)
                if proposed:
                    family="overlapping_rule_opportunities"
                    scope=proposed
            step+=1
            if not scope:continue
            ctx=(*self.context[:2],self.best,*self.context[3:])
            local=Challenger(ctx,self.locks,self.seed+step,scope)
            local.interrupted=self.interrupted
            local.on_improvement=self.on_improvement
            local.on_candidate=self.on_candidate
            local.run_start=self.run_start
            local.best=self.best
            local.best_result=self.best_result
            local.rank=self.rank
            from .global_assignment import SearchStopped
            try:local.prepare()
            except SearchStopped:break
            if monotonic()>=deadline:break
            for (i,p),v in local.x.items():
                if not isinstance(v,int):local.model.add_hint(v,int(p in self.best[i]))
            before=self.best_result['score']
            limit=min(3.5,max(.35,len(scope)*len(next(iter(scope.values())))/500))
            local.solve_stage(local.model,limit,"fix-and-optimize "+family,deadline)
            counts[family]+=1
            peak_model=max(peak_model,len(local.model.proto.variables))
            if local.rank<self.rank:
                renew=distribution and local.rank[0]==self.rank[0]
                self.best,self.best_result,self.rank=local.best,local.best_result,local.rank
                self.points.extend(local.points)
                gains[family]+=float(before-local.rank[0])
        self.stats.update(neighborhoods=dict(counts),gain=dict(gains),peak_neighborhood_variables=peak_model)

    def run(self,seconds,continuation=False,clock_start=None):
        start=clock_start or monotonic()
        self.run_start=start
        if all(len(self.fixed[s.id]) == s.required_staffing for s in self.shifts):
            self.consider({s.id: sorted(self.fixed[s.id]) for s in self.shifts})
            return self.best
        if continuation:
            self.stage="saved incumbent"
            self.consider({s.id:sorted(self.source[s.id]) for s in self.shifts})
        else:
            # Seed local search with a short global pass for ordinary-sized models.
            # On very large instances, the independent date constructor supplies the incumbent.
            if len(self.shifts)*len(self.cohort)<22000:
                super().search(min(seconds*0.22,95),clock_start=start)
            else:
                from .resource_guidance import Forecast
                from .date_matching import assign_date
                forecast=Forecast(self)
                rng=random.Random(self.seed)
                prev=defaultdict(list)
                state={}
                for d in self.days:
                    if monotonic()>=start+seconds or self.interrupted():break
                    daily_state=assign_date(self,forecast,d,rng)
                    if daily_state is None:
                        answer=self.daily(d,prev,True,min(2,max(.001,start+seconds-monotonic())),forecast)
                        if not answer:break
                        daily_state=answer[0]
                    for s in self.by_day[d]:
                        state[s.id]=daily_state[s.id]
                        for p in state[s.id]:prev[p].append(s)
                    forecast.commit(daily_state)
                if len(state)==len(self.shifts):self.consider(state)
        if self.best:self.improve(start+seconds)
        return self.best
