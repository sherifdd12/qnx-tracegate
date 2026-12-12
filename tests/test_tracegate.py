"""Run with:  python3 -m pytest -q   (or plain:  python3 tests/test_tracegate.py)

Uses the two real QNX 8.0 traces in examples/traces (traceprinter text, so no
SDP is needed)."""
import io
import os
import sys
import tempfile
from contextlib import redirect_stderr

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tracegate.analysis import analyze  # noqa: E402
from tracegate.cli import main  # noqa: E402
from tracegate.parser import load  # noqa: E402
from tracegate.report import render  # noqa: E402
from tracegate.rules import FastModeTraceError, check, load_rules  # noqa: E402

BUG = os.path.join(ROOT, "examples", "traces", "prio_demo-bug.txt.gz")
FIXED = os.path.join(ROOT, "examples", "traces", "prio_demo-fixed.txt.gz")
RULES = os.path.join(ROOT, "examples", "prio_demo.rules.json")

_cache = {}


def an(path):
    if path not in _cache:
        _cache[path] = analyze(load(path))
    return _cache[path]


def test_header_and_names():
    a = an(BUG)
    assert a.trace.num_cpus == 4
    assert a.trace.cycles_per_sec > 1_000_000
    names = {a.tname(k) for k in a.threads}
    assert {"prio_demo/client", "prio_demo/server", "prio_demo/hog"} <= names


def test_bug_trace_shows_inversion_by_hog():
    a = an(BUG)
    inv = [x for x in a.exchanges if x.inversion_cycles > 0 and a.tname(x.client) == "prio_demo/client"]
    assert len(inv) > 10
    worst = max(inv, key=lambda x: x.inversion_cycles)
    assert worst.client_prio == 50 and worst.server_ready_prio == 10
    top = max(worst.blockers, key=worst.blockers.get)
    assert a.tname(top) == "prio_demo/hog"
    assert a.us(worst.inversion_cycles) > 5000


def test_fixed_trace_inherits_priority():
    a = an(FIXED)
    assert not [x for x in a.exchanges if x.inversion_cycles > 0 and a.tname(x.client) == "prio_demo/client"]
    server = next(t for k, t in a.threads.items() if a.tname(k) == "prio_demo/server")
    assert server.max_prio == 50      # ran at the client's priority


def test_rules_fail_on_bug_pass_on_fixed():
    rules = load_rules(RULES)
    bug = {r.id: r.passed for r in check(an(BUG), rules)}
    fixed = {r.id: r.passed for r in check(an(FIXED), rules)}
    assert bug["no-priority-inversion"] is False and bug["client-response-time"] is False
    assert all(fixed.values())


def test_cli_exit_codes_and_report(tmp_path=None):
    out = os.path.join(tmp_path or HERE, "r.html")
    assert main(["check", BUG, "--rules", RULES]) == 1
    assert main(["check", FIXED, "--rules", RULES, "--html", out]) == 0
    html = open(out, encoding="utf-8").read()
    assert "PASS" in html and "prio_demo/client" in html
    if tmp_path is None:
        os.remove(out)


def test_report_renders_without_rules():
    assert "<canvas" in render(an(BUG), BUG)


def test_fast_mode_trace_exits_2_on_priority_inversion_rule():
    sample = (
        "TRACE_CYCLES_PER_SEC:: 1000000000\n"
        "TRACE_CPU_NUM:: 1\n"
        "t:0x00001000 CPU:00 PROCESS :PROCCREATE_NAME pid:10 name:prio_demo\n"
        "t:0x00001100 CPU:00 PROCESS :PROCTHREAD_NAME pid:10 tid:1 name:client\n"
        "t:0x00002000 CPU:00 THREAD  :THREADY pid:10 tid:1\n"
        "t:0x00003000 CPU:00 THREAD  :THRUNNING pid:10 tid:1\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write(sample)
        path = f.name
    try:
        a = analyze(load(path))
        assert not a.has_priorities
        try:
            check(a, [{"id": "no-inv", "type": "priority_inversion", "max_us": 100}])
            assert False, "expected FastModeTraceError"
        except FastModeTraceError as exc:
            assert "tracelogger -w" in str(exc)

        err = io.StringIO()
        with redirect_stderr(err):
            rc = main(["check", path, "--rules", RULES])
        assert rc == 2
        assert "tracelogger -w" in err.getvalue()

        # Non-priority rules (e.g. wakeup_latency) still run cleanly on fast-mode traces.
        res = check(a, [{"id": "wake", "type": "wakeup_latency", "thread": "prio_demo/client", "max_us": 500}])
        assert len(res) == 1 and res[0].passed
    finally:
        os.remove(path)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
