# Devpost submission: TraceGate

**Project name:** TraceGate

**Tagline (short):** Turns a QNX 8.0 kernel trace into a PASS/FAIL timing verdict: finds priority inversions, measures response times and wakeup latency, and stops a CI build that breaks real-time behaviour.

**Category:** Developer Tooling & Host Tools

**Also fits:** Best Use of QNX-specific Technologies (instrumented kernel, tracelogger/traceprinter, priority inheritance through message passing).

**Repository:** https://github.com/sherifdd12/qnx-tracegate

**Example reports (live):** https://sherifdd12.github.io/qnx-tracegate/

**Video:** https://youtu.be/gfl6Y7ZLYgc

**Built with:** qnx, qnx-sdp-8.0, tracelogger, traceprinter, python, c, qemu, github-actions, html, javascript

---

## Inspiration

Real-time bugs are timing bugs. The code is correct, every unit test passes, and the system still misses a deadline once in a while because a high-priority thread was kept waiting.

QNX already records exactly what happened: the instrumented kernel logs every thread state change, every message and every interrupt. But reading a 100,000-event trace is a job for an expert with a GUI and an afternoon. Nobody does that on every commit. So timing regressions reach the robot, the car or the medical device, and are found there.

We wanted the step after the trace: a tool that reads it and answers one question, **did this build keep its timing promises?**, as an exit code a CI pipeline can act on.

## What it does

TraceGate is a command-line tool (plain Python, no dependencies) with four commands:

| Command | What you get |
|---|---|
| `tracegate capture --target root@board --run ./app --seconds 2` | Records a wide-mode kernel trace on the QNX target over ssh with `tracelogger -w` and copies it back. |
| `tracegate summary run.kev` | The main findings as text. |
| `tracegate report run.kev -o report.html` | One self-contained HTML report: verdict, priority inversions, message response times, per-thread wakeup latency and CPU share, and a zoomable timeline of every thread. |
| `tracegate check run.kev --rules timing.json --junit out.xml` | PASS/FAIL per timing rule, exit code 1 on failure (exit code 2 if a `priority_inversion` rule runs on a fast-mode trace), JUnit XML for CI. |

What it finds:

- **Priority inversion**: a high-priority client blocked on a server while the server thread handling its request sits *ready* at a lower priority, and threads with a priority between the two run instead. TraceGate names the client, the server thread and its priority, and every thread that ran in its place and for how long.
- **Response time** of every `MsgSend()` → `MsgReply()` exchange (p50, p99, max), per client thread and server process.
- **Wakeup latency**: from *ready* to *running*, per thread.

Timing rules are a small JSON file (`priority_inversion`, `response_time`, `wakeup_latency`, with shell-glob thread matching).

**The demo.** `demo/prio_demo.c` is a 150-line QNX program: a priority-50 client sends a request every 10 ms to a priority-10 server (1 ms of work), while a priority-30 "hog" burns 12 ms every 20 ms. Normally QNX priority inheritance lifts the server to 50 while it serves the client. Create the channel with `_NTO_CHF_FIXED_PRIORITY` and that protection is gone, silently:

| Build | Response p50 / max | TraceGate |
|---|---|---|
| `bug` (`_NTO_CHF_FIXED_PRIORITY`) | 10.1 ms / 11.4 ms | **FAIL**: 47 inversions, the hog ran 8.8 ms in the worst one; exit code 1 |
| `fixed` (normal channel) | 1.0 ms / 1.75 ms | **PASS** 3/3 |

**A real system.** On a trace of [InfuSafe](https://github.com/sherifdd12/infusafe-qnx), our infusion-pump safety stack on QNX 8.0 with a 1 kHz sensor → safety controller → pump driver chain: **PASS**, no inversion, sensor-to-controller message p99 57 µs over 979 exchanges, sensor wakeup p99 117 µs over 3,079 wakeups.

**In CI.** The repo's GitHub Actions workflow runs the unit tests, requires the fixed build's trace to pass the gate and the buggy build's trace to fail it, and uploads the HTML reports as artifacts. The machine that checks the rules does not need the QNX SDP: dump the trace with `traceprinter` where it is recorded, check it anywhere.

## How we built it

- **Capture**: `tracelogger -w -n 0 -s N` on the target over ssh (optionally after starting the program under test), then `scp`. Wide mode matters: only wide mode records thread priorities.
- **Parse**: `traceprinter` output: the header (`TRACE_CYCLES_PER_SEC`, CPU count) and every event with its class, name and arguments, including multi-line wide-mode events. Per-CPU buffers are merged by `ClockCycles()` time.
- **Rebuild thread states** from `THREAD` class events (`THRUNNING`, `THREADY`, `THSEND`, `THREPLY`, `THRECEIVE`, ...), each with pid, tid and priority; names from `PROCCREATE_NAME` and `PROCTHREAD_NAME`.
- **Pair messages**: `COMM SND_MESSAGE` is logged on the sending thread's CPU and names the server process; `REPLY_MESSAGE` is logged on the replying server thread's CPU and names the client. Tracking which thread runs on each CPU links them into exchanges with a client, a server thread and a response time.
- **Find inversions**: for each exchange, the time the server thread was ready below the client's priority, and the run time of threads with a priority between the two.
- **Report**: one HTML file with the data embedded and a canvas timeline (zoom, pan, tooltips, inversion bands). No network, no build step.

The demo program and the target image were built with QNX SDP 8.0 (`qcc -Vgcc_ntox86_64`, GCC 12.2) and run on an x86_64 QEMU/KVM image made with `mkqnximage`. Every trace in the repo and every result in the video comes from that QNX 8.0 system; nothing is simulated.

## Challenges we ran into

- **Harmless waits looked like inversions.** Our first metric counted any time a server sat ready below its client's priority. On InfuSafe it flagged the sensor → safety-controller path, where the server simply waits a few microseconds for a CPU that is busy with *higher*-priority work. That is not an inversion. The metric now counts only the run time of threads whose priority lies *between* server and client, which is the actual definition, and InfuSafe passes cleanly.
- **Linking a message to its reply.** A send and its reply are logged on different CPUs, and the reply event names the client process, not the thread. We track the running thread on every CPU to attribute each event to the right thread.
- **Wide mode or nothing.** Fast-mode traces drop the priority field, so the inversion check cannot work. `tracegate check` detects a trace without priorities, exits with code 2 instead of silently passing, and tells you to record with `tracelogger -w` (the HTML report also flags it).
- **Measuring the measurement.** When we recorded two demo runs back to back, the first was still running and disturbed the second. A tool like this is only useful if its inputs are honest, so the capture flow and the docs make the run-under-test explicit.

## Accomplishments that we're proud of

- A real bug class, made visible: one flag on `ChannelCreate()` and the client's response time goes from 1 ms to 10 ms with nothing in the logs. TraceGate catches it, names the thread that ran instead, and fails the build.
- It works on a real multi-process system (InfuSafe) without tuning, and stays quiet when there is nothing wrong.
- No dependencies, under 800 lines of Python, a test suite on real QNX traces, and a working CI example.

## What we learned

QNX's priority inheritance through message passing is easy to take for granted and easy to lose. The kernel trace already has every fact needed to prove it is working; what was missing was a small tool that asks the question on every build.

## What's next for TraceGate

- Inversions on mutexes and semaphores (`THMUTEX`, `THSEM`), not only message passing.
- Interrupt-to-thread latency rules (`INT_ENTR` → handler thread running).
- Comparing two traces: "this commit made the p99 of thread X 30% worse".
- A Momentics / VS Code view of the same report.

---

## Build and run (also in README)

- QNX SDP 8.0 on the host (for `traceprinter`), a QNX 8.0 target with the instrumented kernel (`procnto-smp-instr`, the default in `mkqnximage` images), `tracelogger` and ssh.
- Demo: `qcc -Vgcc_ntox86_64 -O2 -Wall demo/prio_demo.c -o prio_demo`, then `./prio_demo bug` or `./prio_demo fixed` on the target.
- Tool: `pip install .` (Python 3.9+), then `tracegate capture ...`, `tracegate check ...`. Without QNX: `tracegate check examples/traces/prio_demo-bug.txt.gz --rules examples/prio_demo.rules.json`.

## AI tools disclosure

Built with Claude (Anthropic) through Claude Code, which wrote most of the code, ran the experiments on the QNX target and drafted the documentation, under the author's direction.
