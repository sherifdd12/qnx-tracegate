"""Self-contained HTML report (no network, no external files): one file you
can attach to a CI run or a bug ticket."""
from __future__ import annotations

import html
import json
import os
from collections import defaultdict

from .analysis import Analysis, percentile

STATE_CODE = {"RUNNING": 0, "READY": 1, "REPLY": 2, "SEND": 2, "RECEIVE": 3}
MAX_LANES = 40
MAX_IVS_PER_LANE = 30000


def _is_idle(a: Analysis, k) -> bool:
    return k[0] == 1 and a.threads[k].name.startswith("idle")


def _inversion_groups(a: Analysis) -> list:
    g: dict = {}
    for x in a.exchanges:
        if x.inversion_cycles <= 0:
            continue
        k = (x.client, x.server_thread)
        d = g.setdefault(k, {"client": a.tname(x.client), "client_prio": x.client_prio,
                             "server": a.tname(x.server_thread), "server_prio": x.server_ready_prio,
                             "count": 0, "total_us": 0.0, "worst_us": 0.0, "worst": None,
                             "blockers": defaultdict(float)})
        us = a.us(x.inversion_cycles)
        d["count"] += 1
        d["total_us"] += us
        d["server_prio"] = min(d["server_prio"], x.server_ready_prio)
        for bk, c in x.blockers.items():
            d["blockers"][a.tname(bk)] += a.us(c)
        if us > d["worst_us"]:
            d["worst_us"] = us
            d["worst"] = [a.us(x.t_send - a.t0), a.us(x.t_reply - a.t0)]
    out = []
    for d in g.values():
        d["blockers"] = sorted(([n, round(v)] for n, v in d["blockers"].items()), key=lambda kv: -kv[1])[:5]
        d["total_us"] = round(d["total_us"])
        d["worst_us"] = round(d["worst_us"])
        out.append(d)
    return sorted(out, key=lambda d: -d["worst_us"])


def _exchange_groups(a: Analysis) -> list:
    g: dict = defaultdict(list)
    for x in a.exchanges:
        g[(a.tname(x.client), a.pname(x.server_pid))].append(a.us(x.response))
    out = []
    for (c, s), v in g.items():
        v.sort()
        out.append({"client": c, "server": s, "count": len(v), "p50": round(percentile(v, 50), 1),
                    "p99": round(percentile(v, 99), 1), "max": round(v[-1], 1)})
    return sorted(out, key=lambda d: -d["max"])


def _threads(a: Analysis) -> list:
    dur = max(1, a.t1 - a.t0) * a.trace.num_cpus
    out = []
    for k, t in a.threads.items():
        if (t.run_cycles == 0 and not t.wakeups) or _is_idle(a, k):
            continue
        w = sorted(a.us(lat) for _, lat in t.wakeups)
        out.append({"name": a.tname(k), "pid": k[0], "tid": k[1], "prio": t.max_prio,
                    "cpu": round(100.0 * t.run_cycles / dur, 2), "wakeups": len(w),
                    "p50": round(percentile(w, 50), 1), "p99": round(percentile(w, 99), 1),
                    "max": round(w[-1], 1) if w else 0})
    return sorted(out, key=lambda d: (-d["prio"], -d["cpu"]))


def _timeline(a: Analysis, inv: list) -> dict:
    want: list = []
    for x in sorted((x for x in a.exchanges if x.inversion_cycles > 0), key=lambda x: -x.inversion_cycles)[:1]:
        want += [x.client, x.server_thread] + sorted(x.blockers, key=lambda k: -x.blockers[k])
    # Promote application threads (custom-named non-system processes involved in exchanges)
    # so fixed/passing traces also display the workload threads at the top of the timeline.
    sys_prefixes = ("procnto", "devb-", "io-", "fs-", "sshd", "tracelogger", "slogger", "pipe", "random", "dumper", "ksh", "sh")
    app_pids = {
        k[0] for x in a.exchanges for k in (x.client, x.server_thread)
        if k is not None and not a.pname(k[0]).startswith(sys_prefixes)
    }
    app_threads = sorted(
        (k for k, t in a.threads.items() if k[0] in app_pids and t.run_cycles > 0 and not _is_idle(a, k)),
        key=lambda k: (-a.threads[k].max_prio, -a.threads[k].run_cycles),
    )
    want += app_threads
    rest = sorted((k for k, t in a.threads.items()
                   if t.run_cycles > 0 and not _is_idle(a, k)),
                  key=lambda k: (-a.threads[k].max_prio, -a.threads[k].run_cycles))
    lanes = []
    seen = set()
    for k in want + rest:
        if k in seen or k not in a.threads or len(lanes) >= MAX_LANES:
            continue
        seen.add(k)
        t = a.threads[k]
        ivs = [[round(a.us(iv.start - a.t0), 1), round(a.us(iv.end - a.t0), 1),
                STATE_CODE.get(iv.state, 4), iv.prio] for iv in t.intervals][:MAX_IVS_PER_LANE]
        lanes.append({"name": a.tname(k), "prio": t.max_prio, "ivs": ivs})
    marks = [g["worst"] for g in inv if g["worst"]]
    if marks:
        lo, hi = marks[0]
        pad = max(2000.0, (hi - lo) * 1.5)
        view = [max(0.0, lo - pad), hi + pad]
    else:
        # Center on an early application exchange (if any) at a readable ~15 ms span.
        app_ex = [x for x in a.exchanges if x.client[0] in app_pids]
        if app_ex:
            mid = a.us(app_ex[min(2, len(app_ex) - 1)].t_send - a.t0)
            view = [max(0.0, mid - 3000.0), min(a.us(a.t1 - a.t0), mid + 12000.0)]
        else:
            view = [0.0, min(a.us(a.t1 - a.t0), 50000.0)]
    return {"lanes": lanes, "marks": marks, "view": view, "end": a.us(a.t1 - a.t0)}


def render(a: Analysis, source: str, results: list | None = None) -> str:
    h = a.trace.header
    inv = _inversion_groups(a)
    data = {
        "meta": {"file": os.path.basename(source), "system": f'{h.get("TRACE_SYSNAME", "QNX")} {h.get("TRACE_SYS_RELEASE", "")}',
                 "node": h.get("TRACE_NODENAME", ""), "machine": h.get("TRACE_MACHINE", ""),
                 "cpus": a.trace.num_cpus, "date": h.get("TRACE_DATE", ""),
                 "duration_ms": round(a.us(a.t1 - a.t0) / 1000, 1), "events": len(a.trace.events),
                 "threads": len(a.threads), "exchanges": len(a.exchanges),
                 "wide": a.has_priorities},
        "results": [r.__dict__ for r in (results or [])],
        "inversions": inv,
        "exchanges": _exchange_groups(a)[:200],
        "threads": _threads(a),
        "timeline": _timeline(a, inv),
    }
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    return TEMPLATE.replace("__TITLE__", html.escape(os.path.basename(source))).replace("__DATA__", blob)


TEMPLATE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TraceGate · __TITLE__</title>
<style>
:root{--bg:#0d1117;--p:#161b22;--l:#283039;--t:#e6edf3;--d:#8b98a5;--ok:#3fb950;--bad:#f85149;--warn:#d29922;--a:#58a6ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--t);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
header{padding:16px 24px;border-bottom:1px solid var(--l);display:flex;gap:16px;align-items:baseline;flex-wrap:wrap}
header h1{margin:0;font-size:20px}header .m{color:var(--d);font-size:13px}
main{padding:16px 24px;display:grid;gap:16px}
section{background:var(--p);border:1px solid var(--l);border-radius:10px;padding:14px 16px}
h2{margin:0 0 10px;font-size:13px;text-transform:uppercase;letter-spacing:1px;color:var(--d)}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--l);vertical-align:top}
th{color:var(--d);font-weight:500;font-size:12px;cursor:pointer;user-select:none}
td.n,th.n{text-align:right;white-space:nowrap}
#rules td:first-child,#rules td:nth-child(2){white-space:nowrap}
.pass{color:var(--ok);font-weight:700}.fail{color:var(--bad);font-weight:700}
.cards{display:flex;gap:12px;flex-wrap:wrap}.card{background:#0f141a;border:1px solid var(--l);border-radius:8px;padding:10px 14px;min-width:130px}
.card .v{font-size:22px;font-weight:700}.card .k{color:var(--d);font-size:12px}
.verdict{font-size:18px;font-weight:700;padding:10px 14px;border-radius:8px;margin-bottom:10px}
.verdict.pass{background:rgba(63,185,80,.12);border:1px solid var(--ok)}.verdict.fail{background:rgba(248,81,73,.12);border:1px solid var(--bad)}
.hint{color:var(--d);font-size:13px;margin-top:8px}
code{background:#0f141a;padding:1px 5px;border-radius:4px}
#tl{width:100%;display:block;background:#0f141a;border-radius:6px;cursor:grab}
.legend span{display:inline-flex;align-items:center;gap:6px;margin-right:14px;color:var(--d);font-size:12px}
.legend i{width:12px;height:12px;border-radius:2px;display:inline-block}
input{background:#0f141a;color:var(--t);border:1px solid var(--l);border-radius:6px;padding:6px 8px;font:inherit}
#tip{position:fixed;pointer-events:none;background:#000c;border:1px solid var(--l);border-radius:6px;padding:6px 8px;font-size:12px;display:none}
.bad{color:var(--bad)}.dim{color:var(--d)}a{color:var(--a)}
</style></head><body>
<header><h1>TraceGate</h1><span class="m" id="meta"></span></header>
<main>
<section id="sumS"><h2>Summary</h2><div id="verdict"></div><div class="cards" id="cards"></div><div class="hint" id="widehint"></div></section>
<section id="rulesS" hidden><h2>Timing rules</h2><table id="rules"></table></section>
<section><h2>Priority inversions</h2><div id="inv"></div></section>
<section><h2>Timeline</h2>
<div class="legend"><span><i style="background:#3fb950"></i>running</span><span><i style="background:#d29922"></i>ready (waiting for a CPU)</span><span><i style="background:#a371f7"></i>blocked on a server (SEND/REPLY)</span><span><i style="background:#30363d"></i>waiting for a message</span><span><i style="background:#1f2a36"></i>other blocked</span><span><i style="background:rgba(248,81,73,.35)"></i>inversion</span></div>
<canvas id="tl" height="300"></canvas><div class="hint">Wheel: zoom · drag: pan · double-click: whole trace. Numbers in a bar are the thread's priority while in that state.</div></section>
<section><h2>Message exchanges (MsgSend → MsgReply)</h2><table id="ex"></table></section>
<section><h2>Threads</h2><input id="flt" placeholder="filter threads…"><table id="th"></table></section>
</main><div id="tip"></div>
<script>
const D=__DATA__;
const $=id=>document.getElementById(id), esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const us=v=>v==null?'—':v>=1000?(v/1000).toFixed(2)+' ms':Math.round(v)+' µs';
const m=D.meta;
$('meta').textContent=`${m.file} · ${m.system} · ${m.node} ${m.machine} · ${m.cpus} CPUs · ${m.date}`;
$('cards').innerHTML=[['Trace length',m.duration_ms+' ms'],['Kernel events',m.events.toLocaleString()],['Threads',m.threads],['Message exchanges',m.exchanges.toLocaleString()],['Priority inversions',D.inversions.reduce((s,g)=>s+g.count,0)]].map(([k,v])=>`<div class="card"><div class="v">${v}</div><div class="k">${k}</div></div>`).join('');
if(!m.wide)$('widehint').innerHTML='⚠ This trace has no thread priorities. Capture with <code>tracelogger -w</code> (wide mode) to detect priority inversions.';
if(D.results.length){
  $('rulesS').hidden=false;const bad=D.results.filter(r=>!r.passed).length;
  $('verdict').innerHTML=`<div class="verdict ${bad?'fail':'pass'}">${bad?`FAIL · ${bad} of ${D.results.length} timing rules broken`:`PASS · all ${D.results.length} timing rules met`}</div>`;
  $('rules').innerHTML='<tr><th>Rule</th><th>Type</th><th class="n">Measured</th><th class="n">Limit</th><th>Result</th><th>Detail</th></tr>'+D.results.map(r=>`<tr><td>${esc(r.id)}</td><td>${r.type}</td><td class="n">${us(r.value_us)}</td><td class="n">${us(r.limit_us)}</td><td class="${r.passed?'pass':'fail'}">${r.passed?'PASS':'FAIL'}</td><td>${esc(r.detail)}</td></tr>`).join('');
}
$('inv').innerHTML=D.inversions.length?'<table><tr><th>High-priority client</th><th>Server thread</th><th class="n">Times</th><th class="n">Worst</th><th class="n">Total</th><th>Ran instead (lower priority than the client)</th></tr>'+D.inversions.map((g,i)=>`<tr><td>${esc(g.client)} <span class="dim">prio ${g.client_prio}</span></td><td>${esc(g.server)} <span class="bad">prio ${g.server_prio}</span></td><td class="n">${g.count}</td><td class="n"><a href="#" onclick="zoomTo(${i});return false">${us(g.worst_us)}</a></td><td class="n">${us(g.total_us)}</td><td>${g.blockers.map(b=>esc(b[0])+' '+us(b[1])).join(', ')}</td></tr>`).join('')+'</table><div class="hint">The client was blocked on a server that ran at a <b>lower</b> priority, so middle-priority threads ran first. QNX normally prevents this with priority inheritance: a server thread runs at the priority of the client it serves. Look for <code>_NTO_CHF_FIXED_PRIORITY</code> on the channel, a server thread that sets its own priority after <code>MsgReceive()</code>, or work handed to a fixed-priority worker thread. Click a worst value to see it on the timeline.</div>':'<span class="pass">None found.</span> <span class="dim">No client waited on a lower-priority server while other threads ran.</span>';
function table(el,cols,rows){let key=null,dir=-1;const draw=()=>{const r=key?[...rows].sort((a,b)=>(a[key]>b[key]?1:-1)*dir):rows;el.innerHTML='<tr>'+cols.map(c=>`<th class="${c[2]||''}" data-k="${c[0]}">${c[1]}</th>`).join('')+'</tr>'+r.slice(0,300).map(x=>'<tr>'+cols.map(c=>`<td class="${c[2]||''}">${c[3]?c[3](x[c[0]]):esc(x[c[0]])}</td>`).join('')+'</tr>').join('');el.querySelectorAll('th').forEach(th=>th.onclick=()=>{dir=key===th.dataset.k?-dir:-1;key=th.dataset.k;draw()})};draw();return r=>{rows=r;draw()}}
table($('ex'),[['client','Client thread'],['server','Server process'],['count','Count','n'],['p50','p50','n',us],['p99','p99','n',us],['max','Max','n',us]],D.exchanges);
const setTh=table($('th'),[['name','Thread'],['prio','Max prio','n'],['cpu','CPU %','n'],['wakeups','Wakeups','n'],['p50','Wakeup p50','n',us],['p99','Wakeup p99','n',us],['max','Wakeup max','n',us]],D.threads);
$('flt').oninput=e=>setTh(D.threads.filter(t=>t.name.toLowerCase().includes(e.target.value.toLowerCase())));
// timeline
const T=D.timeline,cv=$('tl'),g=cv.getContext('2d'),LH=20,LW=230,COL=['#3fb950','#d29922','#a371f7','#30363d','#1f2a36'];
let v0=T.view[0],v1=T.view[1];
function size(){cv.width=cv.clientWidth*devicePixelRatio;cv.height=(T.lanes.length*LH+24)*devicePixelRatio;cv.style.height=(T.lanes.length*LH+24)+'px';draw()}
function X(t){return LW+(t-v0)/(v1-v0)*(cv.clientWidth-LW)}
function draw(){const W=cv.clientWidth;g.setTransform(devicePixelRatio,0,0,devicePixelRatio,0,0);g.clearRect(0,0,W,cv.height);g.font='12px system-ui';
 T.marks.forEach(([a,b])=>{g.fillStyle='rgba(248,81,73,.18)';g.fillRect(Math.max(LW,X(a)),0,Math.max(1,X(b)-X(a)),T.lanes.length*LH)});
 T.lanes.forEach((l,i)=>{const y=i*LH;g.fillStyle='#8b98a5';g.fillText((l.name.length>30?'…'+l.name.slice(-29):l.name)+'  '+l.prio,6,y+14);
  for(const iv of l.ivs){if(iv[1]<v0||iv[0]>v1)continue;const x0=Math.max(LW,X(iv[0])),x1=Math.min(W,X(iv[1]));if(x1-x0<.3)continue;g.fillStyle=COL[iv[2]];g.fillRect(x0,y+3,Math.max(.6,x1-x0),LH-6);
   if(x1-x0>22&&iv[2]<3){g.fillStyle='#0d1117';g.fillText(iv[3],x0+3,y+14)}}});
 g.fillStyle='#8b98a5';const raw=(v1-v0)*110/Math.max(1,W-LW),p10=Math.pow(10,Math.floor(Math.log10(raw))),step=[1,2,5,10].map(k=>k*p10).find(s=>s>=raw),y=T.lanes.length*LH+16;
 const lab=t=>step>=1000?(t/1000).toFixed(step>=10000?0:step>=1000?1:2)+' ms':Math.round(t)+' µs';
 for(let t=Math.ceil(v0/step)*step;t<v1;t+=step){const x=X(t);if(x<LW)continue;g.fillRect(x,y-12,1,4);g.fillText(lab(t),x+2,y)}}
cv.onwheel=e=>{e.preventDefault();const r=cv.getBoundingClientRect(),x=e.clientX-r.left;if(x<LW)return;const t=v0+(x-LW)/(r.width-LW)*(v1-v0),f=e.deltaY>0?1.25:0.8;v0=t-(t-v0)*f;v1=t+(v1-t)*f;draw()};
let drag=null;cv.onmousedown=e=>drag=[e.clientX,v0,v1];window.onmouseup=()=>drag=null;
window.onmousemove=e=>{if(drag){const d=(e.clientX-drag[0])/(cv.clientWidth-LW)*(drag[2]-drag[1]);v0=drag[1]-d;v1=drag[2]-d;draw();return}
 const r=cv.getBoundingClientRect(),x=e.clientX-r.left,y=e.clientY-r.top,tip=$('tip');const li=Math.floor(y/LH);
 if(x<LW||y<0||li>=T.lanes.length||x>r.width){tip.style.display='none';return}const t=v0+(x-LW)/(r.width-LW)*(v1-v0);
 const iv=T.lanes[li].ivs.find(v=>v[0]<=t&&t<=v[1]);if(!iv){tip.style.display='none';return}
 tip.style.display='block';tip.style.left=e.clientX+12+'px';tip.style.top=e.clientY+12+'px';
 tip.innerHTML=`<b>${esc(T.lanes[li].name)}</b><br>${['running','ready','blocked on server','waiting for message','blocked'][iv[2]]} · prio ${iv[3]}<br>${us(iv[1]-iv[0])} (at ${us(iv[0])})`};
cv.ondblclick=()=>{v0=0;v1=T.end;draw()};
function zoomTo(i){const w=D.inversions[i].worst;if(!w)return;const p=Math.max(2000,(w[1]-w[0])*1.5);v0=w[0]-p;v1=w[1]+p;draw();cv.scrollIntoView({behavior:'smooth',block:'center'})}
window.onresize=size;size();
</script></body></html>"""
