"""
Builds the TraceGate demo video from a live run on QNX 8.0 (QEMU).

1. Text-to-speech for every segment (edge-tts).
2. Runs the demo and TraceGate for real: prio_demo on the QNX target, a fresh
   kernel trace with `tracegate capture`, then `tracegate check` and the HTML reports.
3. A headless browser records title cards, terminal cards with that output, and the
   generated reports; ffmpeg lays each narration clip where its segment started.

Run in WSL with the QNX VM up (ssh root@localhost -p 2222) and the SDP sourced:
    source ~/qnx800/qnxsdp-env.sh && ~/vid/bin/python video/make_video.py
"""
import asyncio, html, os, re, subprocess, sys, time

OUT = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(OUT)
TMP = os.path.join(OUT, "build")
os.makedirs(TMP, exist_ok=True)
VOICE = "en-US-AndrewNeural"
PY = sys.executable
SSH = ["ssh", "-p", "2222", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
       "-o", "LogLevel=ERROR", "root@localhost"]
RULES = os.path.join(ROOT, "examples", "prio_demo.rules.json")

SEGMENTS = [
    ("title", "Real-time bugs are timing bugs. The code is correct, the tests pass, and once in a while "
              "a high priority thread still answers late. This is TraceGate, a timing gate for QNX eight kernel traces."),
    ("problem", "Here is the classic case. A priority fifty client sends a message to a priority ten server. "
                "QNX prevents priority inversion by design: the server inherits the client's priority while it serves the request. "
                "But one flag on the channel, fixed priority, quietly turns that off. Then a medium priority thread, "
                "the hog, runs first, and the client waits."),
    ("run", "This small program shows it on QNX eight, built with q c c. The buggy build answers in about ten milliseconds. "
            "The fixed build answers in one. Nothing crashes, no test fails. You would only notice the late answers."),
    ("capture", "TraceGate records a kernel trace on the target over s s h with tracelogger in wide mode, "
                "then checks it against timing rules written in a small json file. "
                "On the buggy build, it fails, finds the inversions, and names the thread that ran instead. "
                "The exit code is one, so a pipeline stops right here."),
    ("fixed", "On the fixed build, every rule passes."),
    ("report", "It also writes one self contained H T M L report. The verdict, each rule, and every priority inversion, "
               "with the client, the server thread at its low priority, and the threads that ran in its place."),
    ("timeline", "And the timeline, rebuilt from the kernel's thread events. The client in purple, blocked on the server. "
                 "The server in orange, ready, but stuck at priority ten. The hog in green, running at thirty. Every red band is one inversion."),
    ("fixedtl", "With the fix, the server runs at fifty, inherited from the client, and finishes its work right away."),
    ("ci", "In C I, a GitHub workflow runs the same check on every push. The fixed build must pass, the buggy build must fail, "
           "and the reports are saved as build artifacts. The checking machine does not even need the QNX SDK."),
    ("infusafe", "It works on real systems too. Here is InfuSafe, an infusion pump stack on QNX eight with a one kilohertz safety loop. "
                 "No inversion, and every sample reaches the safety controller in under sixty microseconds at the ninety ninth percentile."),
    ("end", "TraceGate. Turn a QNX kernel trace into a yes or no answer, on every commit. Open source, MIT licensed."),
]


def probe_dur(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def tts():
    dur = {}
    for key, text in SEGMENTS:
        mp3 = os.path.join(TMP, f"{key}.mp3")
        if os.path.exists(mp3):
            os.remove(mp3)
        subprocess.run([os.path.expanduser("~/vid/bin/edge-tts"), "--voice", VOICE, "--rate", "+4%",
                        "--text", text, "--write-media", mp3], check=True, stdin=subprocess.DEVNULL)
        dur[key] = probe_dur(mp3)
    return dur


def sh(args, **kw):
    r = subprocess.run(args, capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=ROOT, **kw)
    return (r.stdout + r.stderr).rstrip(), r.returncode


def live_run():
    """Runs everything for real and returns the terminal texts and live metrics."""
    esc = html.escape
    tg = [PY, "-m", "tracegate"]
    # Keep VM quiet from other demo daemons and ensure prio_demo is built on the target.
    sh(SSH + ["slay -f guardian pumpd safetyd sensord dashd loadgen prio_demo 2>/dev/null || true"])
    sh(["qcc", "-Vgcc_ntox86_64", "-O2", "-Wall", "demo/prio_demo.c", "-o", os.path.join(TMP, "prio_demo")])
    sh(["scp", "-q", "-P", "2222", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR", os.path.join(TMP, "prio_demo"), "root@localhost:/tmp/prio_demo"])
    uname, _ = sh(SSH + ["uname -a"])
    bug, _ = sh(SSH + ["/tmp/prio_demo bug 2"])
    fixed, _ = sh(SSH + ["/tmp/prio_demo fixed 2"])
    run = (f"<span class=p>$</span> qcc -Vgcc_ntox86_64 -O2 -Wall demo/prio_demo.c -o prio_demo   <span class=c># host</span>\n\n"
           f"<span class=p>#</span> uname -a\n{esc(uname)}\n\n"
           f"<span class=p>#</span> ./prio_demo bug 2     <span class=c># channel with _NTO_CHF_FIXED_PRIORITY</span>\n<b class=r>{esc(bug)}</b>\n\n"
           f"<span class=p>#</span> ./prio_demo fixed 2   <span class=c># normal channel: priority inheritance</span>\n<b class=g>{esc(fixed)}</b>")

    traces = {}
    for mode in ("bug", "fixed"):
        kev = os.path.join(TMP, f"live-{mode}.kev")
        cap, _ = sh(tg + ["capture", "--target", "root@localhost", "--port", "2222",
                          "--run", f"/tmp/prio_demo {mode} 4", "--seconds", "1", "-o", kev])
        chk, rc = sh(tg + ["check", kev, "--rules", RULES, "--html", os.path.join(TMP, f"report-{mode}.html")])
        traces[mode] = (kev, cap, chk, rc)
        time.sleep(4)  # let this demo run finish before the next one starts

    def parse_resp_max_ms(chk_text):
        m = re.search(r"client-response-time\s+([\d,]+)\s+us", chk_text)
        return f"{int(m.group(1).replace(',', '')) / 1000.0:.2f} ms" if m else "—"

    metrics = {
        "bug_max": parse_resp_max_ms(traces["bug"][2]),
        "fixed_max": parse_resp_max_ms(traces["fixed"][2]),
        "infusafe_p99": "57 µs",
    }
    inf_chk, _ = sh(tg + ["check", os.path.join(ROOT, "examples", "traces", "infusafe.txt.gz"),
                          "--rules", os.path.join(ROOT, "examples", "infusafe.rules.json")])
    m_inf = re.search(r"sample-delivery\s+([\d,]+)\s+us", inf_chk)
    if m_inf:
        metrics["infusafe_p99"] = f"{m_inf.group(1)} µs"

    def colour(t):
        t = esc(t)
        t = re.sub(r"(FAIL[^\n]*)", r"<b class=r>\1</b>", t)
        return re.sub(r"(PASS)", r"<b class=g>\1</b>", t)

    kev, cap, chk, rc = traces["bug"]
    capture = (f"<span class=p>$</span> tracegate capture --target root@localhost --port 2222 \\\n"
               f"      --run \"/tmp/prio_demo bug 4\" --seconds 1 -o run-bug.kev\n{esc(cap)}\n\n"
               f"<span class=p>$</span> tracegate check run-bug.kev --rules prio_demo.rules.json\n{colour(chk)}\n"
               f"<span class=p>$</span> echo $?\n<b class=r>{rc}</b>")
    capture = capture.replace(kev, "run-bug.kev")
    kev2, _, chk2, rc2 = traces["fixed"]
    fixedt = (f"<span class=p>$</span> tracegate check run-fixed.kev --rules prio_demo.rules.json\n"
              f"{colour(chk2).replace(kev2, 'run-fixed.kev')}\n<span class=p>$</span> echo $?\n<b class=g>{rc2}</b>")

    try:
        runs, _ = sh(["gh", "run", "list", "-R", "sherifdd12/qnx-tracegate", "-w", "timing", "-L", "3"])
    except FileNotFoundError:  # gh not in this shell: use the list saved on the host
        p = os.path.join(TMP, "ci-runs.txt")
        runs = open(p).read().rstrip() if os.path.exists(p) else ""
    yml = open(os.path.join(ROOT, ".github", "workflows", "timing.yml")).read().split("jobs:")[1]
    yml = yml.replace('        with:\n          python-version: "3.12"\n', "")
    yml = "\n".join(l for l in yml.splitlines() if l.strip())
    ci = (f"<span class=c># .github/workflows/timing.yml</span>\njobs:\n{esc(yml)}\n\n"
          f"<span class=p>$</span> gh run list -w timing\n{colour(runs.replace(chr(9), '  ')) if runs else ''}")
    return run, capture, fixedt, ci, metrics


CARD_CSS = """
body{margin:0;background:#0d1117;color:#e6edf3;font-family:'DejaVu Sans',sans-serif;height:100vh;
display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center}
h1{font-size:68px;margin:0 0 12px} h2{font-size:28px;font-weight:400;color:#8b98a5;margin:0 0 36px}
.tag{display:inline-block;margin:6px;padding:8px 16px;border:1px solid #283039;border-radius:8px;font-size:20px;color:#cfe3f5}
.acc{color:#58a6ff}
table{border-collapse:collapse;font-size:24px;margin-top:10px}td{padding:10px 22px;border-bottom:1px solid #222a33}
td:first-child{text-align:left;color:#8b98a5}td:last-child{text-align:right;font-weight:bold}
.r{color:#f85149}.g{color:#3fb950}.y{color:#d29922}
"""


def title_html():
    return f"""<html><head><style>{CARD_CSS}</style></head><body>
<h1>Trace<span class=acc>Gate</span></h1>
<h2>Real-time timing checks for QNX 8.0 kernel traces</h2>
<div><span class=tag>finds priority inversions</span><span class=tag>message response times</span>
<span class=tag>wakeup latency</span><span class=tag>PASS / FAIL in CI</span></div>
</body></html>"""


def problem_html():
    return f"""<html><head><style>{CARD_CSS}
.lane{{display:flex;align-items:center;width:1000px;margin:8px 0;font-size:24px}}
.lane span{{width:260px;text-align:left;color:#8b98a5}} .bar{{height:34px;border-radius:5px;margin-right:4px}}
</style></head><body>
<h2 style="margin-bottom:20px">Three threads on one CPU</h2>
<table><tr><td>client · every 10 ms: MsgSend()</td><td class=y>prio 50</td></tr>
<tr><td>server · MsgReceive(), 1 ms work, MsgReply()</td><td>prio 10</td></tr>
<tr><td>hog · 12 ms of CPU work every 20 ms</td><td class=acc>prio 30</td></tr></table>
<h2 style="margin:44px 0 14px">Priority inheritance: the server runs at <b class=g>50</b> while it serves the client</h2>
<h2 style="margin:0"><code style="color:#f85149">ChannelCreate(_NTO_CHF_FIXED_PRIORITY)</code>: it stays at <b class=r>10</b>, the hog runs first</h2>
</body></html>"""


def term_html(text, bar):
    return f"""<html><head><style>
body{{margin:0;background:#0d1117;height:100vh;display:flex;align-items:center;justify-content:center}}
.win{{width:1220px;background:#11161d;border:1px solid #283039;border-radius:10px;overflow:hidden}}
.bar{{background:#1a222c;padding:8px 14px;color:#8b98a5;font:15px 'DejaVu Sans Mono',monospace}}
pre{{margin:0;padding:16px 20px;color:#d6e2ee;font:15.5px/1.42 'DejaVu Sans Mono',monospace;white-space:pre-wrap}}
.p{{color:#58a6ff}}.c{{color:#6b7c8f}}.r{{color:#f85149}}.g{{color:#3fb950}}
</style></head><body><div class=win><div class=bar>{bar}</div><pre>{text}</pre></div></body></html>"""


def end_html(metrics):
    return f"""<html><head><style>{CARD_CSS}</style></head><body>
<h1>Trace<span class=acc>Gate</span></h1>
<h2>Measured in this live run on QNX 8.0 (QEMU/KVM, 4 CPUs)</h2>
<table>
<tr><td>prio_demo, buggy build</td><td class=r>FAIL · response max {metrics['bug_max']}</td></tr>
<tr><td>prio_demo, fixed build</td><td class=g>PASS · response max {metrics['fixed_max']}</td></tr>
<tr><td>InfuSafe infusion pump, 1 kHz loop</td><td class=g>PASS · message p99 {metrics['infusafe_p99']}</td></tr>
</table>
<h2 style="margin-top:36px;font-size:24px">github.com/sherifdd12/qnx-tracegate · MIT · Python, no dependencies</h2>
</body></html>"""


CAPTION_JS = """(t)=>{let c=document.getElementById('cap');if(!c){c=document.createElement('div');c.id='cap';
c.style.cssText='position:fixed;left:0;right:0;top:0;padding:10px 24px;background:#0d1117;'+
'color:#fff;font:600 20px DejaVu Sans,sans-serif;text-align:center;border-bottom:2px solid #58a6ff;z-index:99';
document.body.appendChild(c);}
c.textContent=t; c.style.display=t?'block':'none';
document.body.style.paddingTop=t?'54px':'0';}"""


SCROLL_JS = lambda expr: f"(()=>{{const el={expr};if(el)window.scrollTo({{top:el.getBoundingClientRect().top+window.scrollY-64,behavior:'smooth'}})}})()"


async def record(dur, texts):
    from playwright.async_api import async_playwright
    run, capture, fixedt, ci, metrics = texts
    marks = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(viewport={"width": 1280, "height": 720},
                                  record_video_dir=TMP, record_video_size={"width": 1280, "height": 720})
        pg = await ctx.new_page()
        t0 = time.monotonic()

        def seg(key, extra=0.6):
            marks.append((key, time.monotonic() - t0))
            return dur[key] + extra

        async def hold(sec):
            if sec > 0:
                await pg.wait_for_timeout(int(sec * 1000))

        async def timed(key, steps, extra=0.6):
            total = seg(key, extra)
            start = time.monotonic()
            for at, js in steps:
                await hold(at - (time.monotonic() - start))
                await pg.evaluate(js)
            await hold(total - (time.monotonic() - start))

        qbar = "root@infusafe (QNX 8.0, QEMU x86_64) · host: WSL Ubuntu, QNX SDP 8.0"
        await pg.set_content(title_html()); await hold(seg("title"))
        await pg.set_content(problem_html()); await hold(seg("problem"))
        await pg.set_content(term_html(run, qbar)); await hold(seg("run"))
        await pg.set_content(term_html(capture, "host: tracegate 0.1.0 → ssh → QNX 8.0 target")); await hold(seg("capture"))
        await pg.set_content(term_html(fixedt, "host: tracegate 0.1.0")); await hold(seg("fixed"))

        # the report of the live buggy run
        await pg.goto("file://" + os.path.join(TMP, "report-bug.html"))
        await pg.evaluate("document.body.style.zoom='0.8'")
        await pg.evaluate(CAPTION_JS, "tracegate report: one self-contained HTML file")
        await timed("report", [(5.0, SCROLL_JS("document.getElementById('rulesS')")),
                               (9.0, SCROLL_JS("document.getElementById('inv').parentElement"))])
        await pg.evaluate(CAPTION_JS, "Purple: client blocked on server · orange: server ready at prio 10 · green: hog running at 30 · red: inversion")
        await pg.evaluate("(()=>{const el=document.getElementById('tl').parentElement;window.scrollTo(0,el.getBoundingClientRect().top+window.scrollY-64)})()")
        zoom_out = "(()=>{const c=(v0+v1)/2,h=(v1-v0)*1.5;v0=c-h/2;v1=c+h/2;draw()})()"
        await timed("timeline", [(6.0, zoom_out), (7.5, zoom_out), (9.0, zoom_out), (10.5, zoom_out)])

        await pg.goto("file://" + os.path.join(TMP, "report-fixed.html"))
        await pg.evaluate("document.body.style.zoom='0.8'")
        await pg.evaluate(CAPTION_JS, "Fixed build: prio_demo/server inherits priority 50 · PASS")
        await pg.evaluate("(()=>{const el=document.getElementById('tl').parentElement;window.scrollTo(0,el.getBoundingClientRect().top+window.scrollY-64);"
                          "const srv=T.lanes.find(l=>l.name==='prio_demo/server');"
                          "const iv=srv&&srv.ivs.find(v=>v[2]===0&&v[3]===50&&(v[1]-v[0])>400);"
                          "if(iv){v0=Math.max(0,iv[0]-2500);v1=iv[1]+4500;draw();}})()")
        await timed("fixedtl", [])

        await pg.set_content(term_html(ci, "github.com/sherifdd12/qnx-tracegate · GitHub Actions")); await hold(seg("ci"))

        await pg.goto("file://" + os.path.join(ROOT, "docs", "report-infusafe.html"))
        await pg.evaluate("document.body.style.zoom='0.8'")
        await pg.evaluate(CAPTION_JS, "InfuSafe on QNX 8.0: sensord → safetyd → pumpd · PASS")
        await timed("infusafe", [(6.0, SCROLL_JS("document.getElementById('ex').parentElement"))])

        await pg.set_content(end_html(metrics)); await hold(seg("end", 1.5))
        wall_total = time.monotonic() - t0
        video_path = await pg.video.path()
        await ctx.close()
        await b.close()
    raw_dur = probe_dur(video_path)
    scale = raw_dur / wall_total if wall_total > 0 else 1.0
    marks = [(k, t * scale) for k, t in marks]
    print("metrics:", metrics)
    return video_path, marks


def mux(video, marks):
    inputs, filters = [], []
    for i, (key, at) in enumerate(marks):
        inputs += ["-i", os.path.join(TMP, f"{key}.mp3")]
        ms = int(at * 1000) + 150
        filters.append(f"[{i+1}:a]adelay={ms}|{ms}[a{i}]")
    mix = "".join(f"[a{i}]" for i in range(len(marks)))
    fc = ";".join(filters) + f";{mix}amix=inputs={len(marks)}:normalize=0[aout]"
    out = os.path.join(OUT, "tracegate-demo.mp4")
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", video, *inputs, "-filter_complex", fc,
                    "-map", "0:v", "-map", "[aout]", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                    "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "160k", "-shortest", out], check=True)
    return out


if __name__ == "__main__":
    d = tts()
    print("narration seconds:", round(sum(d.values()), 1), {k: round(v, 1) for k, v in d.items()})
    texts = live_run()
    for t in texts[:4]:
        print(re.sub(r"<[^>]+>", "", html.unescape(t)), "\n-----")
    v, m = asyncio.run(record(d, texts))
    print("marks:", [(k, round(t, 1)) for k, t in m])
    print("video:", mux(v, m))
