"""Choose existing repair families by recent official improvement per wall second."""
from collections import deque
from math import sqrt
from random import Random
from time import monotonic

from .challenger import Challenger
from .attribution import anchored_window, opportunities
from .global_assignment import SearchStopped
from .neighborhood_search import NeighborhoodSearch

FAMILIES=("days","physicians","template","fortnight_group","scattered_days","overlapping_rule_opportunities")
WINDOW_SECONDS=300
EXPLORATION_SHARE=0.18
PROBE_CYCLES=4

class Selector:
    def __init__(self,seed):
        self.rng=Random(seed ^ 0x76B5A22B)
        self.probes=[]
        for _ in range(PROBE_CYCLES):
            cycle=list(range(len(FAMILIES)))
            self.rng.shuffle(cycle)
            self.probes.extend(cycle)
        self.history=deque()
        self.counts=[0]*len(FAMILIES)
        self.seconds=[0.0]*len(FAMILIES)
        self.gains=[0.0]*len(FAMILIES)
        self.totals=[dict(attempts=0,improvements=0,seconds=0.0,gain=0.0) for _ in FAMILIES]

    def choose(self,now):
        if self.probes:return self.probes.pop()
        while self.history and self.history[0][0]<now-WINDOW_SECONDS:
            _,k,duration,gain=self.history.popleft()
            self.counts[k]-=1
            self.seconds[k]-=duration
            self.gains[k]-=gain
        total_time=max(sum(self.seconds),0.001)
        mean_rate=sum(self.gains)/total_time
        mean_cost=total_time/max(1,sum(self.counts))
        costs=[max(0.015,(max(0,seconds)+mean_cost)/(count+1)) for seconds,count in zip(self.seconds,self.counts)]
        # One second of pooled experience regularizes rarely attempted families.
        utility=[sqrt((max(0,gain)+mean_rate)/(max(0,seconds)+1)) for gain,seconds in zip(self.gains,self.seconds)]
        total=sum(utility)
        shares=[EXPLORATION_SHARE/len(FAMILIES)+(1-EXPLORATION_SHARE)*u/total if total else 1/len(FAMILIES) for u in utility]
        # Convert the desired time shares into probabilities of starting a solve.
        weights=[share/cost for share,cost in zip(shares,costs)]
        return self.rng.choices(range(len(FAMILIES)),weights=weights,k=1)[0]

    def record(self,k,started,ended,gain):
        seconds=ended-started
        self.history.append((ended,k,seconds,gain))
        self.counts[k]+=1
        self.seconds[k]+=seconds
        self.gains[k]+=gain
        row=self.totals[k]
        row["attempts"]+=1
        row["improvements"]+=int(gain>0)
        row["seconds"]+=seconds
        row["gain"]+=gain

class Adaptive(NeighborhoodSearch):
    def improve(self,deadline):
        if getattr(self, "focus", "STANDARD") == "DISTRIBUTION":
            return super().improve(deadline)
        rng=Random(self.seed)
        selector=Selector(self.seed)
        self.selection=selector
        step=0
        anchors=[]
        refreshed=0.0
        while monotonic()<deadline-0.25 and not self.interrupted() and self.best_result["score"]>0:
            started=monotonic()
            k=selector.choose(started)
            if k==5:
                if started-refreshed>45:
                    anchors=opportunities(self)
                    refreshed=monotonic()
                scope=anchored_window(self,rng,anchors)
            else:
                scope=self.window(k,rng)
            step+=1
            before=self.rank[0]
            if scope:
                local=Challenger((*self.context[:2],self.best,*self.context[3:]),self.locks,self.seed+step,scope)
                local.interrupted=self.interrupted
                local.on_improvement=self.on_improvement
                local.on_candidate=self.on_candidate
                local.run_start=self.run_start
                local.best=self.best
                local.best_result=self.best_result
                local.rank=self.rank
                try:local.prepare()
                except SearchStopped:break
                if monotonic()>=deadline:break
                for (i,p),var in local.x.items():
                    if not isinstance(var,int):
                        local.model.add_hint(var,int(p in self.best[i]))
                limit=min(3.5,max(.35,len(scope)*len(next(iter(scope.values())))/500))
                local.solve_stage(local.model,limit,"fix-and-optimize "+FAMILIES[k],deadline)
                if local.rank<self.rank:
                    self.best,self.best_result,self.rank=local.best,local.best_result,local.rank
                    self.points.extend(local.points)
            selector.record(k,started,monotonic(),float(before-self.rank[0]))
