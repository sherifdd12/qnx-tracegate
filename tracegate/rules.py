"""Timing rules: turn a trace into PASS / FAIL, for CI.

A rules file is JSON:

    {
      "rules": [
        {"id": "no-inversion", "type": "priority_inversion", "max_us": 100},
        {"id": "reply-time",   "type": "response_time", "client": "prio_demo/client",
         "server": "prio_demo", "percentile": 100, "max_us": 2500},
        {"id": "wakeup",       "type": "wakeup_latency", "thread": "prio_demo/client",
         "percentile": 99, "max_us": 500}
      ]
    }

Thread patterns are shell globs on "process/thread" (thread name, or tid when
the thread has no name); server patterns are globs on the process name.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from fnmatch import fnmatch
from xml.sax.saxutils import escape

from .analysis import Analysis, percentile


class FastModeTraceError(ValueError):
    """Raised when a priority-dependent rule runs on a trace without thread priorities."""


@dataclass
class Result:
    id: str
    type: str
    passed: bool
    value_us: float | None
    limit_us: float
    detail: str


def _match(name: str, pattern: str | None) -> bool:
    return pattern is None or fnmatch(name, pattern)


def check(a: Analysis, rules: list) -> list:
    out = []
    for r in rules:
        rid, kind, limit = r.get("id", r["type"]), r["type"], float(r["max_us"])
        pct = float(r.get("percentile", 100))
        if kind == "priority_inversion":
            if not a.has_priorities:
                raise FastModeTraceError(
                    "trace has no thread priorities (fast-mode trace); cannot evaluate "
                    f"priority_inversion rule '{rid}'. Record in wide mode with 'tracelogger -w'."
                )
            xs = [x for x in a.exchanges if x.inversion_cycles > 0
                  and _match(a.tname(x.client), r.get("client"))
                  and _match(a.pname(x.server_pid), r.get("server"))]
            worst = max(xs, key=lambda x: x.inversion_cycles, default=None)
            v = a.us(worst.inversion_cycles) if worst else 0.0
            detail = (f"{len(xs)} inverted exchanges; worst: {a.tname(worst.client)} (prio {worst.client_prio}) "
                      f"waited while {a.tname(worst.server_thread)} sat at prio {worst.server_ready_prio} and "
                      + ", ".join(f"{a.tname(k)} ran {a.us(c):.0f} us" for k, c in
                                  sorted(worst.blockers.items(), key=lambda kv: -kv[1])[:3])
                      if worst else "no priority inversion found")
            out.append(Result(rid, kind, v <= limit, v, limit, detail))
        elif kind == "response_time":
            xs = sorted(a.us(x.response) for x in a.exchanges
                        if _match(a.tname(x.client), r.get("client"))
                        and _match(a.pname(x.server_pid), r.get("server")))
            if not xs:
                out.append(Result(rid, kind, False, None, limit, "no matching message exchanges in the trace"))
                continue
            v = percentile(xs, pct)
            out.append(Result(rid, kind, v <= limit, v, limit,
                              f"{len(xs)} exchanges; p50 {percentile(xs, 50):.0f} us, max {xs[-1]:.0f} us"))
        elif kind == "wakeup_latency":
            ws = sorted(a.us(lat) for k, t in a.threads.items() if _match(a.tname(k), r.get("thread"))
                        for _, lat in t.wakeups)
            if not ws:
                out.append(Result(rid, kind, False, None, limit, "no matching thread wakeups in the trace"))
                continue
            v = percentile(ws, pct)
            out.append(Result(rid, kind, v <= limit, v, limit,
                              f"{len(ws)} wakeups; p50 {percentile(ws, 50):.0f} us, max {ws[-1]:.0f} us"))
        else:
            raise SystemExit(f"unknown rule type: {kind}")
    return out


def load_rules(path: str) -> list:
    with open(path) as f:
        return json.load(f)["rules"]


def junit(results: list, name: str) -> str:
    fails = sum(not r.passed for r in results)
    cases = []
    for r in results:
        body = "" if r.passed else f'<failure message="{escape(r.detail, {chr(34): "&quot;"})}"/>'
        cases.append(f'  <testcase classname="tracegate.{r.type}" name="{escape(r.id)}">{body}</testcase>')
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="{escape(name)}" tests="{len(results)}" '
            f'failures="{fails}">\n' + "\n".join(cases) + "\n</testsuite>\n")
