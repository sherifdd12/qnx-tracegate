# TraceGate: real-time timing checks for QNX 8.0 kernel traces

**TraceGate turns a QNX kernel trace into a timing verdict.** It finds priority inversions, measures wakeup latency and message response times for every thread, draws an interactive timeline, and returns PASS or FAIL against timing rules you write, so a CI pipeline can stop a build that breaks real-time behaviour before it reaches a robot, a car or a medical device.

```
$ tracegate check run.kev --rules timing.json
  FAIL  no-priority-inversion      8,779 us (limit 100 us)  47 inverted exchanges; worst: prio_demo/client (prio 50)
                                                            waited while prio_demo/server sat at prio 10 and prio_demo/hog ran 8779 us
  FAIL  client-response-time      11,398 us (limit 2,500 us)  47 exchanges; p50 10120 us, max 11398 us
  PASS  client-wakeup-p99             66 us (limit 500 us)  95 wakeups; p50 17 us, max 87 us
FAIL: 1/3 timing rules met
$ echo $?
1
```

Example reports, generated from real QNX 8.0 traces:
[buggy build](https://sherifdd12.github.io/qnx-tracegate/report-bug.html) ·
[fixed build](https://sherifdd12.github.io/qnx-tracegate/report-fixed.html) ·
[InfuSafe infusion pump](https://sherifdd12.github.io/qnx-tracegate/report-infusafe.html)

![The timeline in the report: the priority-50 client is blocked while its server waits at priority 10 and the priority-30 hog runs](docs/timeline.png)

## The problem

Real-time bugs are timing bugs. The code is correct, every unit test passes, and the system still misses a deadline once in a while, because a high-priority thread was kept waiting.

QNX gives you a precise record of what happened: the instrumented kernel logs every thread state change, every message and every interrupt (`tracelogger`), and the QNX tools can show it. What is missing is the step after that: turning a 100,000-event trace into a **yes/no answer** that runs on every commit, without someone opening a GUI and knowing where to look.

The classic case is **priority inversion**. QNX prevents it by design with *priority inheritance*: a server thread that receives a message runs at the priority of the client that sent it. But the protection can be lost without anyone noticing, for example:

- a channel created with `_NTO_CHF_FIXED_PRIORITY`,
- a server that sets its own priority after `MsgReceive()`,
- work handed off to a worker thread with a fixed priority, or driven by pulses.

The program still works. It just answers late when a medium-priority thread is busy. TraceGate catches exactly this.

## What it does

| Command | What you get |
|---|---|
| `tracegate capture --target root@board --seconds 2 -o run.kev` | Records a wide-mode kernel trace on the target over ssh (optionally starts your program first with `--run`). |
| `tracegate summary run.kev` | The main findings as text: inversions, slowest wakeups. |
| `tracegate report run.kev -o report.html` | One self-contained HTML file: verdict, inversion table, message response times, thread table, zoomable timeline. No network needed. |
| `tracegate check run.kev --rules timing.json --junit out.xml` | PASS/FAIL per rule, exit code 1 on failure (exit code 2 if a `priority_inversion` rule runs on a fast-mode trace without priorities), JUnit XML for CI. |

What it measures, per thread and per message channel:

- **Priority inversion**: a client blocked on a server (SEND/REPLY blocked) while the server thread handling its request waits *ready* at a lower priority, and threads with a priority between the two run instead. TraceGate reports who was blocked, which server, at what priority, and which threads ran in its place and for how long.
- **Response time** of every `MsgSend()` → `MsgReply()` exchange, by client thread and server process (p50, p99, max).
- **Wakeup latency**: from *ready* to *running*, i.e. how long a thread that could run waited for a CPU.
- CPU share of every thread.

## Timing rules

```json
{
  "rules": [
    {"id": "no-priority-inversion", "type": "priority_inversion", "max_us": 100},
    {"id": "client-response-time", "type": "response_time",
     "client": "prio_demo/client", "server": "prio_demo", "percentile": 100, "max_us": 2500},
    {"id": "client-wakeup-p99", "type": "wakeup_latency",
     "thread": "prio_demo/client", "percentile": 99, "max_us": 500}
  ]
}
```

Threads are matched with shell globs on `process/thread` (the thread name set with `pthread_setname_np()`, or the tid), servers on the process name. `priority_inversion` also accepts optional `client` and `server` filters.

## Quick start

TraceGate is plain Python 3.9+ with no dependencies.

```sh
git clone https://github.com/sherifdd12/qnx-tracegate && cd qnx-tracegate
pip install .                       # or run in place: python3 -m tracegate ...

# try it on the traces in this repo (no QNX needed)
tracegate check examples/traces/prio_demo-bug.txt.gz   --rules examples/prio_demo.rules.json   # FAIL
tracegate check examples/traces/prio_demo-fixed.txt.gz --rules examples/prio_demo.rules.json   # PASS
tracegate report examples/traces/prio_demo-bug.txt.gz -o report.html
```

### With your own QNX 8.0 target

Requirements: QNX SDP 8.0 on the host (for `traceprinter`), and a target running the instrumented kernel (`procnto-smp-instr`, the default in images built with `mkqnximage`) with `tracelogger` and ssh.

```sh
source ~/qnx800/qnxsdp-env.sh
tracegate capture --target root@192.168.1.20 --run "/data/myapp" --seconds 2 -o run.kev
tracegate check run.kev --rules timing.json --html report.html
```

A `.kev` file is decoded with the SDP's `traceprinter`. TraceGate also reads the text that `traceprinter` prints (`.txt` or `.txt.gz`), so the CI machine that checks the rules does not need the SDP: dump the trace where it is recorded, check it anywhere. Always record in **wide mode** (`tracelogger -w`, which `capture` uses): only wide mode records thread priorities. If you run `tracegate check` with a `priority_inversion` rule on a fast-mode trace, it refuses to silently pass and exits with code `2`, telling you to re-record with `tracelogger -w`.

### In CI

[.github/workflows/timing.yml](.github/workflows/timing.yml) runs the unit tests, requires the fixed build to pass the timing gate and the buggy build to fail it, and uploads the HTML reports as build artifacts.

## The demo program

[demo/prio_demo.c](demo/prio_demo.c) is a 150-line QNX program with three threads pinned to one CPU:

| Thread | Priority | Work |
|---|---|---|
| `client` | 50 | every 10 ms: `MsgSend()` a request, wait for the reply |
| `server` | 10 | `MsgReceive()`, 1 ms of work, `MsgReply()` |
| `hog` | 30 | every 20 ms: 12 ms of CPU work |

`./prio_demo bug` creates the server's channel with `_NTO_CHF_FIXED_PRIORITY`, `./prio_demo fixed` with no flags. Measured on QNX 8.0 (QEMU/KVM, 4 vCPUs), by the program itself and by TraceGate from the kernel trace:

| | Response time p50 | Max | Server priority while serving | TraceGate |
|---|---|---|---|---|
| `bug` | 10.1 ms | 11.4 ms | 10 | FAIL: 47 inversions, `hog` ran 8.8 ms in the worst one |
| `fixed` | 1.0 ms | 1.75 ms | 50 (inherited) | PASS |

The report's timeline shows it at a glance: the client (50) blocked, the server ready but stuck at 10, the hog (30) running.

## A real system: InfuSafe

[InfuSafe](https://github.com/sherifdd12/infusafe-qnx) is an infusion-pump safety stack on QNX 8.0 with a 1 kHz sensor → safety controller → pump driver chain. Checked with [examples/infusafe.rules.json](examples/infusafe.rules.json) on a 1 s trace while the pump runs: **PASS**, no priority inversion; sensor-to-safety-controller message p99 57 µs over 979 exchanges; sensor thread wakeup p99 117 µs over 3,079 wakeups.

## How it works

1. **Parse** ([tracegate/parser.py](tracegate/parser.py)): reads `traceprinter` output: the header (`TRACE_CYCLES_PER_SEC`, CPU count), and each event with its class, name and arguments, including multi-line wide-mode events. Per-CPU buffers are merged by `ClockCycles()` timestamp.
2. **Rebuild thread states** ([tracegate/analysis.py](tracegate/analysis.py)): the `THREAD` class events (`THRUNNING`, `THREADY`, `THREPLY`, `THSEND`, `THRECEIVE`, ...) carry the pid, tid and, in wide mode, the priority. TraceGate turns them into intervals per thread. `PROCCREATE_NAME` and `PROCTHREAD_NAME` give the names.
3. **Pair messages**: a `COMM SND_MESSAGE` event is emitted on the CPU of the sending thread and names the server process; `REPLY_MESSAGE` names the client being replied to and is emitted on the CPU of the replying server thread. Tracking which thread runs on each CPU links the two into one exchange with its client, server thread and response time.
4. **Find inversions**: for every exchange, look at the server thread's intervals between send and reply: time spent *ready* at a priority below the client's. Then look at which threads ran in that window with a priority between the two. Their run time is the inversion.
5. **Check and report** ([tracegate/rules.py](tracegate/rules.py), [tracegate/report.py](tracegate/report.py)).

## Build and run instructions (summary)

- **QNX version**: QNX SDP 8.0 (QNX OS 8.0), free non-commercial license.
- **Target**: x86_64 QEMU/KVM image made with `mkqnximage --type=qemu --arch=x86_64` (instrumented kernel, `tracelogger` included). Any QNX 8.0 target with `tracelogger` works.
- **Toolchain**: `qcc -Vgcc_ntox86_64` (GCC 12.2) for the demo: `qcc -Vgcc_ntox86_64 -O2 -Wall demo/prio_demo.c -o prio_demo`. TraceGate itself is Python 3.9+ on the host and uses the SDP's `traceprinter` to decode `.kev` files.

## Tests

```sh
python3 tests/test_tracegate.py     # or: python3 -m pytest -q
```

The tests run on the real traces in `examples/traces`.

## Limits

- The inversion check covers message passing, the main IPC on QNX. Inversions on mutexes and semaphores (`THMUTEX`, `THSEM`) are not analysed yet.
- Times come from a QEMU/KVM guest in nested virtualization; on real hardware the tails are tighter, and the same rules apply.
- Very long traces are loaded in memory (about 1 s of a busy 4-CPU system = 100,000 events, parsed in under a second).

## License

MIT, see [LICENSE](LICENSE).
