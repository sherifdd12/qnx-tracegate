"""tracegate: real-time timing checks for QNX 8.0 kernel traces.

  tracegate capture --target root@192.168.1.20 --seconds 2 -o run.kev
  tracegate report  run.kev -o report.html [--rules timing.json]
  tracegate check   run.kev --rules timing.json [--junit tracegate.xml] [--html report.html]
  tracegate summary run.kev
"""
from __future__ import annotations

import argparse
import shlex
import subprocess
import sys

from . import __version__
from .analysis import analyze, percentile
from .parser import load
from .report import render
from .rules import FastModeTraceError, check, junit, load_rules


def _ssh_opts(port: int) -> list:
    return ["-p", str(port), "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR"]


def cmd_capture(a) -> int:
    remote = f"/tmp/tracegate-{a.seconds}s.kev"
    tl = f"tracelogger -w -n 0 -s {a.seconds} -f {remote}"
    if a.run:
        # start the workload, give it a moment, then trace while it runs
        tl = f"({a.run}) > /dev/null 2>&1 & sleep {a.settle}; {tl}"
    print(f"capturing {a.seconds} s on {a.target}: {tl}")
    r = subprocess.run(["ssh", *_ssh_opts(a.port), a.target, tl], capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr or r.stdout, file=sys.stderr)
        return 2
    scp = ["scp", "-q", "-P", str(a.port), "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR",
           f"{a.target}:{remote}", a.output]
    if subprocess.run(scp).returncode != 0:
        return 2
    print(f"saved {a.output}")
    return 0


def cmd_report(a) -> int:
    an = analyze(load(a.trace))
    try:
        results = check(an, load_rules(a.rules)) if a.rules else None
    except FastModeTraceError as exc:
        print(f"tracegate: error: {a.trace}: {exc}", file=sys.stderr)
        return 2
    with open(a.output, "w", encoding="utf-8") as f:
        f.write(render(an, a.trace, results))
    print(f"wrote {a.output}")
    return 0


def _print_results(results) -> None:
    w = max(len(r.id) for r in results)
    for r in results:
        val = "n/a" if r.value_us is None else f"{r.value_us:,.0f} us"
        print(f"  {'PASS' if r.passed else 'FAIL'}  {r.id:<{w}}  {val:>12} (limit {r.limit_us:,.0f} us)  {r.detail}")


def cmd_check(a) -> int:
    an = analyze(load(a.trace))
    try:
        results = check(an, load_rules(a.rules))
    except FastModeTraceError as exc:
        print(f"tracegate: error: {a.trace}: {exc}", file=sys.stderr)
        return 2
    print(f"tracegate {__version__}: {a.trace}: {len(an.trace.events):,} events, "
          f"{an.us(an.t1 - an.t0) / 1000:.0f} ms, {an.trace.num_cpus} CPUs")
    _print_results(results)
    if a.junit:
        with open(a.junit, "w", encoding="utf-8") as f:
            f.write(junit(results, a.trace))
    if a.html:
        with open(a.html, "w", encoding="utf-8") as f:
            f.write(render(an, a.trace, results))
    bad = sum(not r.passed for r in results)
    print(f"{'FAIL' if bad else 'PASS'}: {len(results) - bad}/{len(results)} timing rules met")
    return 1 if bad else 0


def cmd_summary(a) -> int:
    an = analyze(load(a.trace))
    print(f"{a.trace}: {len(an.trace.events):,} events over {an.us(an.t1 - an.t0) / 1000:.1f} ms, "
          f"{an.trace.num_cpus} CPUs, {len(an.threads)} threads, {len(an.exchanges):,} message exchanges")
    inv = sorted((x for x in an.exchanges if x.inversion_cycles > 0), key=lambda x: -x.inversion_cycles)
    print(f"priority inversions: {len(inv)}")
    for x in inv[: a.top]:
        who = ", ".join(f"{an.tname(k)} {an.us(c):.0f} us" for k, c in sorted(x.blockers.items(), key=lambda kv: -kv[1])[:3])
        print(f"  {an.tname(x.client)} (prio {x.client_prio}) waited on {an.tname(x.server_thread)} "
              f"(prio {x.server_ready_prio}); ran instead: {who}")
    print("slowest wakeups (ready -> running):")
    rows = []
    for k, t in an.threads.items():
        if t.wakeups and not (k[0] == 1 and t.name.startswith("idle")):
            w = sorted(an.us(lat) for _, lat in t.wakeups)
            rows.append((w[-1], percentile(w, 99), an.tname(k), t.max_prio, len(w)))
    for mx, p99, name, prio, n in sorted(rows, reverse=True)[: a.top]:
        print(f"  {name:<40} prio {prio:>3}  max {mx:>9,.0f} us  p99 {p99:>8,.0f} us  ({n} wakeups)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="tracegate", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"tracegate {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("capture", help="record a wide-mode kernel trace on a QNX target over ssh")
    c.add_argument("--target", required=True, help="user@host of the QNX target")
    c.add_argument("--port", type=int, default=22)
    c.add_argument("--seconds", type=int, default=1)
    c.add_argument("--run", help="command to start on the target before tracing (e.g. './app')")
    c.add_argument("--settle", type=float, default=1.0, help="seconds between --run and the trace")
    c.add_argument("-o", "--output", default="trace.kev")
    c.set_defaults(fn=cmd_capture)

    r = sub.add_parser("report", help="write a self-contained HTML report")
    r.add_argument("trace", help=".kev (needs traceprinter on PATH) or traceprinter text (.txt/.txt.gz)")
    r.add_argument("-o", "--output", default="tracegate-report.html")
    r.add_argument("--rules", help="also evaluate a rules file and show the verdict")
    r.set_defaults(fn=cmd_report)

    k = sub.add_parser("check", help="evaluate timing rules; exit 1 if any is broken (for CI)")
    k.add_argument("trace")
    k.add_argument("--rules", required=True)
    k.add_argument("--junit", help="write JUnit XML (most CI systems show it as test results)")
    k.add_argument("--html", help="also write the HTML report")
    k.set_defaults(fn=cmd_check)

    s = sub.add_parser("summary", help="print the main findings as text")
    s.add_argument("trace")
    s.add_argument("--top", type=int, default=8)
    s.set_defaults(fn=cmd_summary)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
