"""Turn kernel events into timing facts.

From the THREAD state events (wide mode carries the priority) TraceGate
rebuilds, for every thread, the list of intervals it spent in each state
(RUNNING, READY, REPLY, SEND, RECEIVE, ...). From the COMM events it pairs
every MsgSend() with its MsgReply(). On top of that it measures:

  * wakeup latency: READY -> RUNNING, i.e. how long a thread that could run
    waited for a CPU;
  * response time of every client -> server message exchange;
  * priority inversion: while a client waits for a reply, the server thread
    that handles the request sits READY at a priority *below* the client's,
    and other threads of intermediate priority run instead. The inversion
    time is how long those intermediate threads ran. This is exactly
    the case that QNX priority inheritance prevents, so finding it means
    inheritance was defeated (for example by _NTO_CHF_FIXED_PRIORITY, a
    server that receives on a pool at a fixed priority, or a pulse-driven
    design).
"""
from __future__ import annotations

import bisect
import heapq
import os
from collections import defaultdict
from dataclasses import dataclass, field

from .parser import Trace

BLOCKED_ON_SERVER = {"SEND", "REPLY"}


@dataclass
class Interval:
    start: int
    end: int
    state: str
    prio: int
    cpu: int


@dataclass
class Thread:
    pid: int
    tid: int
    name: str = ""
    intervals: list = field(default_factory=list)
    wakeups: list = field(default_factory=list)        # (t_ready, latency_cycles)
    prio: int = -1
    max_prio: int = -1
    run_cycles: int = 0

    @property
    def key(self) -> tuple:
        return (self.pid, self.tid)


@dataclass
class Exchange:
    client: tuple
    server_pid: int
    server_thread: tuple | None
    t_send: int
    t_reply: int
    client_prio: int
    inversion_cycles: int = 0      # time lower-than-client threads ran while the server waited at low priority
    server_wait_cycles: int = 0    # time the server sat READY below the client's priority
    server_ready_prio: int = -1
    blockers: dict = field(default_factory=dict)       # thread key -> cycles it ran meanwhile

    @property
    def response(self) -> int:
        return self.t_reply - self.t_send


@dataclass
class Analysis:
    trace: Trace
    threads: dict
    procs: dict
    exchanges: list
    t0: int
    t1: int

    def us(self, cycles: float) -> float:
        return cycles * 1e6 / self.trace.cycles_per_sec

    def tname(self, key) -> str:
        if key is None:
            return "?"
        pid, tid = key
        proc = self.procs.get(pid, str(pid))
        th = self.threads.get(key)
        return f"{proc}/{th.name if th and th.name else tid}"

    def pname(self, pid: int) -> str:
        return self.procs.get(pid, str(pid))

    @property
    def has_priorities(self) -> bool:
        return any(t.max_prio >= 0 for t in self.threads.values())


def _short(path: str) -> str:
    return os.path.basename(path.strip().lstrip("./")) or path


def analyze(trace: Trace) -> Analysis:
    threads: dict = {}
    procs: dict = {}
    state: dict = {}            # key -> (state, since, prio, cpu)
    running: dict = {}          # cpu -> key
    pending: dict = {}          # client key -> (t_send, server_pid, client_prio)
    exchanges: list = []

    def th(pid: int, tid: int) -> Thread:
        k = (pid, tid)
        t = threads.get(k)
        if t is None:
            t = threads[k] = Thread(pid, tid)
        return t

    def close(k, t_now):
        st = state.get(k)
        if st is None:
            return
        s, since, prio, cpu = st
        if t_now > since:
            threads[k].intervals.append(Interval(since, t_now, s, prio, cpu))
            if s == "RUNNING":
                threads[k].run_cycles += t_now - since

    events = trace.events
    t0 = events[0].t if events else 0
    t1 = events[-1].t if events else 0

    for e in events:
        a = e.args
        if e.cls == "THREAD" and e.name.startswith("TH") and "pid" in a and "tid" in a:
            s = e.name[2:]
            if s in ("CREATE", "TRACEBUFFER"):
                continue
            pid, tid = int(a["pid"]), int(a["tid"])
            t = th(pid, tid)
            prio = int(a["priority"]) if "priority" in a else t.prio
            k = t.key
            prev = state.get(k)
            if s == "RUNNING":
                other = running.get(e.cpu)
                if other is not None and other != k and state.get(other, ("",))[0] == "RUNNING":
                    # the CPU switched without an explicit state event for the old thread
                    close(other, e.t)
                    state[other] = ("READY", e.t, state[other][2], e.cpu)
                running[e.cpu] = k
                if prev and prev[0] == "READY":
                    t.wakeups.append((prev[1], e.t - prev[1]))
            elif running.get(e.cpu) == k:
                running.pop(e.cpu, None)
            close(k, e.t)
            state[k] = (s, e.t, prio, e.cpu)
            t.prio = prio
            t.max_prio = max(t.max_prio, prio)
        elif e.cls == "PROCESS" and e.name == "PROCCREATE_NAME" and "pid" in a:
            procs[int(a["pid"])] = _short(a.get("name", ""))
        elif e.cls == "PROCESS" and e.name == "PROCTHREAD_NAME" and "pid" in a:
            th(int(a["pid"]), int(a["tid"])).name = a.get("name", "")
        elif e.cls == "COMM" and e.name == "SND_MESSAGE" and "pid" in a:
            client = running.get(e.cpu)
            if client is not None:
                prio = state.get(client, ("", 0, -1, 0))[2]
                pending[client] = (e.t, int(a["pid"]), prio)
        elif e.cls == "COMM" and e.name == "REPLY_MESSAGE" and "pid" in a:
            client = (int(a["pid"]), int(a["tid"]))
            p = pending.pop(client, None)
            if p is not None:
                exchanges.append(Exchange(client, p[1], running.get(e.cpu), p[0], e.t, p[2]))

    for k in list(state):
        close(k, t1)

    a = Analysis(trace, threads, procs, exchanges, t0, t1)
    _find_inversions(a)
    return a


def _union_cycles(spans: list) -> int:
    """Total wall-clock cycles covered by a list of (start, end) spans."""
    if not spans:
        return 0
    spans.sort()
    total = 0
    cur_s, cur_e = spans[0]
    for s, e in spans[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    return total + (cur_e - cur_s)


def _find_inversions(a: Analysis) -> None:
    """For each exchange: time the handling server thread was READY at a
    priority below the client's, and who ran instead."""
    by_start: dict = {}
    for k, t in a.threads.items():
        t.intervals.sort(key=lambda iv: iv.start)
        by_start[k] = [iv.start for iv in t.intervals]

    running_ivs = []      # all RUNNING intervals: (start, end, prio, thread_key)
    for k, t in a.threads.items():
        for iv in t.intervals:
            if iv.state == "RUNNING" and iv.end > iv.start:
                running_ivs.append((iv.start, iv.end, iv.prio, k))
    running_ivs.sort()

    # Collect all server READY windows across exchanges for a sweep-line pass.
    # Each entry: (lo, hi, sprio, exchange)
    all_windows = []
    blockers_by_ex: dict = {}
    for x in a.exchanges:
        s = x.server_thread
        if s is None or s not in a.threads:
            continue
        ivs = a.threads[s].intervals
        i = max(0, bisect.bisect_right(by_start[s], x.t_send) - 1)
        windows = []
        while i < len(ivs) and ivs[i].start < x.t_reply:
            iv = ivs[i]
            lo, hi = max(iv.start, x.t_send), min(iv.end, x.t_reply)
            if hi > lo and iv.state == "READY" and 0 <= iv.prio < x.client_prio:
                windows.append((lo, hi, iv.prio))
            i += 1
        if not windows:
            continue
        x.server_wait_cycles = sum(hi - lo for lo, hi, _ in windows)
        x.server_ready_prio = min(p for _, _, p in windows)
        blockers_by_ex[id(x)] = (x, defaultdict(int))
        for lo, hi, sprio in windows:
            all_windows.append((lo, hi, sprio, x))

    all_windows.sort(key=lambda w: w[0])

    # Sweep-line: `active` holds RUNNING intervals with start < lo and end > lo
    # (min-heap keyed by end). At most one per CPU is active at any instant.
    active: list = []
    r_idx = 0
    n_run = len(running_ivs)

    for lo, hi, sprio, x in all_windows:
        while r_idx < n_run and running_ivs[r_idx][0] < lo:
            rs, re_, rp, rk = running_ivs[r_idx]
            if re_ > lo:
                heapq.heappush(active, (re_, rs, rp, rk))
            r_idx += 1
        while active and active[0][0] <= lo:
            heapq.heappop(active)

        s = x.server_thread
        bmap = blockers_by_ex[id(x)][1]
        spans = []

        for re_, rs, rp, rk in active:
            if sprio < rp < x.client_prio and rk not in (x.client, s):
                ov_s = lo if rs < lo else rs
                ov_e = hi if re_ > hi else re_
                if ov_e > ov_s:
                    bmap[rk] += ov_e - ov_s
                    spans.append((ov_s, ov_e))

        k = r_idx
        while k < n_run and running_ivs[k][0] < hi:
            rs, re_, rp, rk = running_ivs[k]
            if sprio < rp < x.client_prio and rk not in (x.client, s):
                ov_s = lo if rs < lo else rs
                ov_e = hi if re_ > hi else re_
                if ov_e > ov_s:
                    bmap[rk] += ov_e - ov_s
                    spans.append((ov_s, ov_e))
            k += 1

        if spans:
            # Union of blocker spans within this READY window cannot exceed (hi - lo),
            # so summed across disjoint windows x.inversion_cycles <= x.server_wait_cycles.
            x.inversion_cycles += _union_cycles(spans)

    for x, bmap in blockers_by_ex.values():
        x.blockers = dict(bmap)
        if x.inversion_cycles > x.server_wait_cycles:
            x.inversion_cycles = x.server_wait_cycles


def percentile(sorted_vals: list, p: float) -> float:
    if not sorted_vals:
        return 0.0
    i = min(len(sorted_vals) - 1, max(0, int(round(p / 100.0 * (len(sorted_vals) - 1)))))
    return sorted_vals[i]
