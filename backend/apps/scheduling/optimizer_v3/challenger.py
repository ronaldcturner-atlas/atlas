"""Fresh construction, certified request-only day bounds, and joint whole-block search."""
from collections import defaultdict
from time import monotonic
from ortools.sat.python import cp_model
from apps.scheduling import optimizer as score
from .global_assignment import GlobalAssignment, DAY


def cents(weight):
    return round(float(weight)*6000)


class Challenger(GlobalAssignment):
    def __init__(self,*args):
        super().__init__(*args)
        self.best=None
        self.best_result=None
        self.request_prices=defaultdict(list)
        self.request_indices=set()
        self.request_by_day=defaultdict(list)
        self.points=[]
        self.stage="construction"
        self.request_hint={}
        self.daily_floors={}
        self.stats={}
        self.run_start=0
        self.on_improvement=None
        self.on_candidate=None

    def request_terms(self,p,c):
        old=len(self.prices)
        super().request_terms(p,c)
        # The original list may contain constants for requests outside eligibility.
        self.request_prices[p].extend(self.prices[old:])
        self.request_indices.update(range(old,len(self.prices)))
        for (owner, day), requests in self.requests.items():
            if owner != p:
                continue
            for request in requests:
                if request.weight != "HIGH":
                    continue
                templates = {t.id for t in request.shift_templates.all()} if request.request_type.startswith("SHIFT") else None
                if not self.protect_request(p, day, templates, request.request_type.endswith("_ON")):
                    continue
                terms = [self.x[s.id, owner] for s in self.by_day[day]
                         if (s.id, owner) in self.x and (templates is None or s.shift_template_id in templates)]
                self.model.add(sum(terms) >= 1 if request.request_type.endswith("_ON") else sum(terms) == 0)


    def daily(self,day,previous,with_previous,budget,forecast=None,*,require_fixed=True,require_high=True,keep_source=False):
        m=cp_model.CpModel()
        plants=self.by_day[day]
        x={}
        prices=[]
        for s in plants:
            for p in self.cohort:
                if not score._is_instance_eligible(s,p,self.elig):continue
                earlier=self.history.get(p,())
                if with_previous:earlier=(*earlier,*previous.get(p,()))
                if forecast:earlier=(*earlier,*(v for v in forecast.future_locks[p] if v.date>day))
                if any(v.start_datetime<s.end_datetime and s.start_datetime<v.end_datetime for v in earlier):continue
                x[s.id,p]=m.new_bool_var("")
                if p in self.fixed[s.id] or (keep_source and p in self.source[s.id]):m.add(x[s.id,p]==1)
            if any((s.id,p) not in x for p in self.fixed[s.id] if p in self.cohort):return None
            m.add(sum(x[s.id,p] for p in self.cohort if (s.id,p) in x)==s.required_staffing-len(self.fixed[s.id]-set(self.cohort)))
        for p in self.cohort:
            for j,s in enumerate(plants):
                for t in plants[j+1:]:
                    if (s.id,p) in x and (t.id,p) in x and s.start_datetime<t.end_datetime and t.start_datetime<s.end_datetime:
                        m.add(x[s.id,p]+x[t.id,p]<=1)
            for req in self.requests.get((p,day),()):
                selected={t.id for t in req.shift_templates.all()} if req.request_type.startswith("SHIFT") else None
                ls=[x[s.id,p] for s in plants if (s.id,p) in x and (selected is None or s.shift_template_id in selected)]
                if req.request_type.endswith("_OFF"):dev=sum(ls)
                else:
                    granted=m.new_bool_var("")
                    if ls:m.add_max_equality(granted,ls)
                    else:m.add(granted==0)
                    dev=1-granted
                if (req.weight=="FIXED" and require_fixed) or (req.weight=="HIGH" and require_high):m.add(dev==0)
                else:prices.append(cents(score._request_weight(self.contracts[p],req.weight))*dev)
        m.minimize(sum(prices))
        solver=cp_model.CpSolver()
        solver.parameters.max_time_in_seconds=budget
        solver.parameters.num_search_workers=1
        solver.parameters.random_seed=self.seed%2147483647
        stat=solver.solve(m)
        if stat == cp_model.INFEASIBLE and require_high and any(
                req.weight == "HIGH" for p in self.cohort for req in self.requests.get((p, day), ())):
            return self.daily(day,previous,with_previous,budget,forecast,require_fixed=require_fixed,
                              require_high=False,keep_source=keep_source)
        if stat == cp_model.INFEASIBLE and require_fixed and any(
                req.weight == "FIXED" for p in self.cohort for req in self.requests.get((p, day), ())):
            return self.daily(day,previous,with_previous,budget,forecast,require_fixed=False,
                              require_high=False,keep_source=keep_source)
        if stat not in (cp_model.OPTIMAL,cp_model.FEASIBLE):return None
        req_bound=round(solver.best_objective_bound)
        req_value=round(solver.objective_value)
        if forecast:
            m.add(sum(prices)<=req_value)
            m.minimize(sum(round(forecast.price(p,self.index[i])*100)*v for (i,p),v in x.items()))
            for v in x.values():m.add_hint(v,solver.value(v))
            second=cp_model.CpSolver()
            second.parameters.num_search_workers=1
            second.parameters.max_time_in_seconds=budget
            second.parameters.random_seed=self.seed%2147483647
            if second.solve(m) in (cp_model.OPTIMAL,cp_model.FEASIBLE):solver=second
        solution={s.id:sorted(self.fixed[s.id]|{p for p in self.cohort if (s.id,p) in x and solver.value(x[s.id,p])}) for s in plants}
        return solution,req_bound,req_value

    def consider(self,state,metrics=None):
        if self.interrupted():return
        res=self.authoritative(state) if metrics is None else metrics
        if self.interrupted():return
        rank=(res["score"],res.get("spread_priority_score",0),res.get("proportionality_priority_score",0))
        if self.on_candidate:self.on_candidate(res,state)
        if self.best_result is None or rank<self.rank:
            self.best=state
            self.best_result=res
            self.rank=rank
            self.points.append((round(monotonic()-self.run_start,4),float(rank[0]),self.stage))
            if self.on_improvement:self.on_improvement(self.points[-1],state)

    def solve_stage(self,model,limit,stage,deadline):
        self.stage=stage
        engine=self
        class Observe(cp_model.CpSolverSolutionCallback):
            def __init__(self):
                super().__init__()
                self.hits=0
            def on_solution_callback(self):
                if engine.interrupted() or monotonic()>=deadline:
                    self.stop_search()
                    return
                state={s.id:set(engine.fixed[s.id]) for s in engine.shifts}
                for (i,p),v in engine.x.items():
                    if self.value(v):state[i].add(p)
                engine.consider({i:sorted(ps) for i,ps in state.items()})
                self.hits+=1
                if monotonic()>=deadline:self.stop_search()
        cb=Observe()
        solver=cp_model.CpSolver()
        solver.parameters.num_search_workers=1
        solver.parameters.random_seed=self.seed%2147483647
        solver.parameters.max_time_in_seconds=max(.001,min(limit,deadline-monotonic()))
        solver.parameters.linearization_level=2
        solver.parameters.symmetry_level=1
        solver.parameters.max_presolve_iterations=2
        err=model.validate()
        if err:raise RuntimeError(err)
        stat=solver.solve(model,cb)
        self.solves.append(dict(stage=stage,status=solver.status_name(stat),solutions=cb.hits,seconds=round(solver.wall_time,3),
                                branches=solver.num_branches,conflicts=solver.num_conflicts))
        return cb.hits

    def search(self,seconds,continuation=False,clock_start=None):
        self.run_start=clock_start or monotonic()
        deadline=self.run_start+seconds
        if continuation:
            self.consider({i:sorted(ps) for i,ps in self.source.items()})
        prior=defaultdict(list)
        fresh={}
        for day in self.days:
            if monotonic()>=deadline or self.interrupted():break
            o=self.daily(day,{},False,min(1,max(.001,deadline-monotonic())))
            if o is None:break
            solution,lower,_=o
            self.daily_floors[day]=lower
            if any(any(s.start_datetime<v.end_datetime and v.start_datetime<s.end_datetime for v in prior[p])
                   for s in self.by_day[day] for p in solution[s.id] if p in self.cohort):
                o=self.daily(day,prior,True,min(1,max(.001,deadline-monotonic())))
                if o is None:break
                solution=o[0]
            for s in self.by_day[day]:
                for p in solution[s.id]:prior[p].append(s)
            fresh.update(solution)
        if len(fresh)==len(self.shifts):self.consider(fresh)
        if self.best_result and (self.best_result["score"]==0 or getattr(self,"focus","STANDARD")=="DISTRIBUTION"):return self.best
        if monotonic()>=deadline:return self.best
        self.prepare()
        self.stats['prepared_at_seconds']=round(monotonic()-self.run_start,3)
        other=[(expr,cents(w)) for j,(expr,w) in enumerate(self.prices) if j not in self.request_indices]
        request_floor=sum(self.daily_floors.values())
        self.stats['request_only_bound']=request_floor/6000
        # Day-level request bounds make unavoidable penalties explicit. Without
        # this substitution the budget also appears available on unrelated days.
        residuals=[]
        for d,terms in self.request_by_day.items():
            floor=self.daily_floors.get(d,0)
            cap=sum(cents(w)*max(1,len(self.by_day[d])) for _,w in terms)
            residual=self.model.new_int_var(0,cap,"")
            self.model.add(residual==sum(cents(w)*expr for expr,w in terms)-floor)
            residuals.append(residual)
        remaining=deadline-monotonic()
        if remaining<=0:return self.best
        sum_other=sum(w*expr for expr,w in other)
        widths=sorted(cents(w) for _,w in self.prices if w>=1)
        unit=widths[len(widths)//2] if widths else 6000
        for multiple,fraction in ((0,.09),(1,.13),(3,.20),(8,.21)):
            extra=unit*multiple
            strict=self.model.clone()
            strict.clear_objective()
            for expr,w in other:
                if w>extra:strict.add(expr==0)
            strict.add(sum(residuals)+sum_other<=extra)
            if self.best_result and float(self.best_result["score"])*6000<=request_floor+extra:break
            self.solve_stage(strict,remaining*fraction,"joint budget "+str(extra/6000),deadline)
            if self.best_result and float(self.best_result["score"])*6000<=request_floor+.00001:return self.best
        # Preserve full scheduling freedom in the second pass. The first pass is
        # a feasibility heuristic; all accepted schedules use the full ATLAS cost.
        bounded=self.model.clone()
        if self.best:
            for (i,p),v in self.x.items():bounded.add_hint(v,int(p in self.best[i]))
        self.solve_stage(bounded,deadline-monotonic(),"weighted joint search",deadline)
        return self.best
