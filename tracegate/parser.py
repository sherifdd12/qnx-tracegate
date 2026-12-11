"""Read a QNX 8.0 kernel trace.

Input is either a binary .kev file from `tracelogger` (decoded with the SDP's
`traceprinter`, which must be on PATH) or the text that `traceprinter` already
printed (.txt or .txt.gz), so a CI runner without the SDP can still check
traces that were dumped on the build machine.

Capture traces in wide mode (`tracelogger -w`): only wide mode records thread
priorities, which TraceGate needs to find priority inversions.
"""
from __future__ import annotations

import gzip
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Iterator

EVENT_RE = re.compile(r"^t:0x([0-9a-f]+) CPU:(\d+) (\S+)\s+:(\S+)\s*(.*)$")
KV_RE = re.compile(r"(\w+):(\S+)")
HEADER_RE = re.compile(r"^\s*(TRACE_\w+):: (.*)$")


@dataclass
class Event:
    t: int              # ClockCycles() timestamp
    cpu: int
    cls: str            # THREAD, COMM, PROCESS, KER_CALL, ...
    name: str           # THRUNNING, SND_MESSAGE, ...
    args: dict = field(default_factory=dict)


@dataclass
class Trace:
    header: dict
    events: list

    @property
    def cycles_per_sec(self) -> int:
        return int(self.header.get("TRACE_CYCLES_PER_SEC", "1000000000"))

    @property
    def num_cpus(self) -> int:
        return int(self.header.get("TRACE_CPU_NUM", "1"))


def _lines(path: str) -> Iterator[str]:
    if path.endswith(".kev"):
        exe = shutil.which("traceprinter")
        if not exe:
            raise SystemExit("traceprinter not found: source qnxsdp-env.sh first, "
                             "or pass the text that traceprinter printed (.txt / .txt.gz)")
        proc = subprocess.Popen([exe, "-f", path], stdout=subprocess.PIPE, text=True,
                                errors="replace")
        assert proc.stdout is not None
        yield from proc.stdout
        if proc.wait() != 0:
            raise SystemExit(f"traceprinter failed on {path}")
    elif path.endswith(".gz"):
        with gzip.open(path, "rt", errors="replace") as f:
            yield from f
    else:
        with open(path, errors="replace") as f:
            yield from f


def load(path: str) -> Trace:
    if not os.path.exists(path):
        raise SystemExit(f"no such file: {path}")
    header: dict = {}
    events: list = []
    cur: Event | None = None
    for line in _lines(path):
        m = EVENT_RE.match(line)
        if m:
            t, cpu, cls, name, rest = m.groups()
            cur = Event(int(t, 16), int(cpu), cls, name.split("/")[0], dict(KV_RE.findall(rest)))
            events.append(cur)
            continue
        if cur is None:
            h = HEADER_RE.match(line)
            if h:
                header[h.group(1)] = h.group(2).strip()
            continue
        # continuation line of a multi-line (wide) event: "   key:value"
        s = line.strip()
        if s and ":" in s and not s.startswith("--"):
            k, _, v = s.partition(":")
            if k and " " not in k:
                cur.args.setdefault(k, v.strip())
    events.sort(key=lambda e: e.t)   # per-CPU buffers are interleaved
    return Trace(header, events)
