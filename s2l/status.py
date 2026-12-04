"""Read-only status monitor: a tiny web page served by the booth itself.

    http://<pi>:8080/                          live page (polls /status.json twice a second)
    http://<pi>:8080/status.json               the same data as JSON
    http://<pi>:8080/sessions.csv?day=YYYYMMDD one row per session (?all=1 for every day)

Shows numbers only: the live state (state, stage, replies, LED level, echo and murmur on or
off), handset up/down, today's analytics (funnel, times, endings, stages, pickups per hour),
the murmur pool, disk, CPU temperature and the service log. It never serves audio and has no
controls. Off with [status] enabled = false.

The engine reports its live state by calling Status.set(state=..., stage=..., ...) whenever
something changes; anything it never sets is read from the engine's attributes of the same
name instead (state, state_t, call_t, stage, replies, led, echo, murmur, sid).
"""
import collections
import json
import logging
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .analytics import Analytics

log = logging.getLogger("s2l.status")
STARTED = time.time()
LIVE = ("state", "stage", "replies", "led", "echo", "murmur", "sid")


class LogTail(logging.Handler):
    def __init__(self, n=200):
        super().__init__(logging.INFO)
        self.lines = collections.deque(maxlen=n)
        # own lock: logging.Handler.handle() already holds self.lock while calling emit()
        self._mu = threading.Lock()

    def emit(self, record):
        try:
            line = (time.strftime("%H:%M:%S", time.localtime(record.created)),
                    record.levelname, record.name.replace("s2l.", ""), record.getMessage())
        except Exception:
            return
        with self._mu:
            self.lines.append(line)

    def tail(self, n=80):
        with self._mu:
            return list(self.lines)[-n:]


def _cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read()) / 1000, 1)
    except OSError:
        return None


def murmur_pool(data_dir):
    """The murmur module's own pool summary, or None if it is missing or fails."""
    try:
        from . import murmur
        return murmur.status(Path(data_dir))
    except Exception as e:   # module not there yet, or no pool: the page just skips it
        log.debug("murmur status unavailable: %s", e)
        return None


class Status:
    def __init__(self, cfg, engine=None, store=None, hook=None, tail=None, analytics=None):
        self.engine, self.hook, self.tail = engine, hook, tail
        self.controls = bool((cfg.get("status") or {}).get("controls", False))
        self.data_dir = Path(cfg["paths"]["data_dir"])
        self.analytics = analytics or Analytics(self.data_dir)
        self.live = {}
        self._mu = threading.Lock()
        self._cache = {}   # name -> (time, value), so twice-a-second polling stays cheap

    def set(self, **fields):
        """Called by the engine: any of state, stage, replies, led (0..1), echo, murmur
        (True/False), sid. A new state also restarts the "in this state for" clock."""
        now = time.monotonic()
        with self._mu:
            if "state" in fields and fields["state"] != self.live.get("state"):
                self.live["state_t"] = now
                if fields["state"] == "IDLE":
                    self.live["call_t"] = None
                elif self.live.get("state") in (None, "IDLE"):
                    self.live["call_t"] = now
            self.live.update(fields)

    def _get(self, k, default=None):
        with self._mu:
            if k in self.live:
                return self.live[k]
        return getattr(self.engine, k, default)

    def _cached(self, name, max_age, fn):
        t, v = self._cache.get(name, (0, None))
        if time.monotonic() - t > max_age:
            try:
                v = fn()
            except Exception as e:
                log.warning("status %s failed: %s", name, e)
                v = None
            self._cache[name] = (time.monotonic(), v)
        return v

    def snapshot(self):
        now = time.monotonic()
        try:
            pressed = self.hook.read_pressed()
        except Exception:
            pressed = None
        call_t = self._get("call_t")
        try:
            free_mb = shutil.disk_usage(self.data_dir).free // (1024 * 1024)
        except OSError:
            free_mb = None
        snap = {k: self._get(k) for k in LIVE}
        snap.update({
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "state": snap["state"] or "IDLE",
            "state_s": round(now - self._get("state_t", now), 1),
            "call_s": round(now - call_t, 1) if call_t else None,
            "handset": None if pressed is None else ("down" if pressed else "up"),
            "today": self._cached("today", 5, self.analytics.daily),
            "pool": self._cached("pool", 30, lambda: murmur_pool(self.data_dir)),
            "free_mb": free_mb,
            "cpu_c": _cpu_temp(),
            "uptime_s": int(time.time() - STARTED),
            "log": self.tail.tail() if self.tail else [],
            "controls": self.controls,
        })
        return snap


def serve(status, host="0.0.0.0", port=8080):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            q = parse_qs(url.query)
            if url.path == "/status.json":
                body = json.dumps(status.snapshot(), default=str).encode()
                ctype = "application/json"
            elif url.path == "/sessions.csv":
                day = (q.get("day") or [None])[0]
                if day and not (day.isdigit() and len(day) == 8):
                    self.send_error(400)
                    return
                body = status.analytics.sessions_csv(day, all_days="all" in q).encode()
                ctype = "text/csv; charset=utf-8"
            elif url.path in ("/", "/index.html"):
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            if ctype.startswith("text/csv"):
                name = "sessions-all.csv" if "all" in q else f"sessions-{day or time.strftime('%Y%m%d')}.csv"
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            url = urlsplit(self.path)
            act = (parse_qs(url.query).get("do") or [""])[0]
            if url.path != "/control" or not status.controls or status.engine is None:
                self.send_error(404)
                return
            try:
                status.engine.test(act)
            except ValueError:
                self.send_error(400)
                return
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):  # keep the journal clean
            pass

    try:
        srv = ThreadingHTTPServer((host, port), H)
    except OSError as e:
        log.warning("status page not started on %s:%s: %s", host, port, e)
        return None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="status", daemon=True).start()
    log.info("status page on http://%s:%d/", host if host != "0.0.0.0" else os.uname().nodename, port)
    return srv


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Speak to Listen monitor</title>
<style>
:root{--bg:#0e0f12;--card:#17191e;--line:#262a31;--fg:#e8e6e1;--mute:#8a8f98;
--idle:#5b6270;--call:#e0b341;--rec:#e5484d;--wait:#7c6cf0;--play:#3fb37f;--warn:#f08a3c}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:980px;margin:0 auto;padding:20px 16px 40px}
h1{font-size:13px;letter-spacing:.14em;text-transform:uppercase;color:var(--mute);margin:0 0 14px;font-weight:600}
.top{display:grid;grid-template-columns:2fr 1fr;gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.state{display:flex;align-items:center;gap:14px}
.dot{width:16px;height:16px;border-radius:50%;background:var(--idle);flex:none}
.dot.live{animation:p 1.2s ease-in-out infinite}@keyframes p{50%{opacity:.35}}
.sname{font-size:34px;font-weight:700;letter-spacing:.02em}
.sub{color:var(--mute);margin-top:4px}
.big{font-size:28px;font-weight:700}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:12px}
.k{color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.08em}
.v{font-size:20px;font-weight:650;margin-top:2px;font-variant-numeric:tabular-nums}
.ok{color:var(--play)}.bad{color:var(--rec)}.mute{color:var(--mute)}
#log{margin-top:12px;font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;
max-height:46vh;overflow:auto;white-space:pre-wrap}
#log .WARNING{color:var(--warn)}#log .ERROR{color:var(--rec)}#log .t{color:var(--mute)}
.two{display:grid;grid-template-columns:repeat(2,1fr);gap:12px;margin-top:12px}
table{width:100%;border-collapse:collapse;margin-top:6px;font-variant-numeric:tabular-nums}
td{padding:2px 0;border-bottom:1px solid var(--line)}td+td{text-align:right}
a{color:var(--mute)}.bar{height:6px;background:var(--line);border-radius:3px;margin-top:8px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--call)}
#ctl{display:none;margin-top:12px}#ctl .row{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
#ctl button{background:var(--line);color:var(--fg);border:1px solid #333944;border-radius:8px;
padding:10px 14px;font:inherit;font-weight:600;cursor:pointer;min-width:44px}
#ctl button:hover{border-color:var(--call)}#ctl button:active{transform:translateY(1px)}
#ctl button.go{background:#2a2410;border-color:var(--call)}#ctl button.end{background:#2a1314;border-color:var(--rec)}
#ctl .on{outline:2px solid var(--call)}
.stale{position:fixed;top:0;left:0;right:0;background:var(--rec);color:#fff;text-align:center;padding:6px;display:none}
@media (max-width:700px){.top{grid-template-columns:1fr}.grid{grid-template-columns:repeat(2,1fr)}.two{grid-template-columns:1fr}.sname{font-size:26px}}
</style></head><body>
<div class="stale" id="stale">Lost contact with the booth: retrying…</div>
<main>
<h1>Speak to Listen · booth monitor</h1>
<div class="top">
 <div class="card"><div class="state"><div class="dot" id="dot"></div>
  <div><div class="sname" id="state">…</div><div class="sub" id="ssub"></div></div></div></div>
 <div class="card"><div class="k">Handset</div><div class="big" id="hs">…</div>
  <div class="sub" id="call"></div></div>
</div>
<div class="grid">
 <div class="card"><div class="k">Stage</div><div class="v" id="stage">-</div><div class="sub" id="replies"></div></div>
 <div class="card"><div class="k">Light</div><div class="v" id="led">-</div><div class="bar"><i id="ledbar"></i></div></div>
 <div class="card"><div class="k">Echo · murmur</div><div class="v" id="em">-</div><div class="sub" id="sid"></div></div>
 <div class="card"><div class="k">Pi</div><div class="v" id="temp">-</div><div class="sub" id="pi"></div></div>
</div>
<div class="card" id="ctl"><div class="k">Test buttons · jump straight to a state</div>
 <div class="row">
  <button class="go" data-do="pickup" title="Start a call: consent, then intro">Pick up</button>
  <button data-do="talk" title="Skip consent and intro: the call is now listening">Skip to talking</button>
  <button data-do="reply" title="Play the next reply now, at the current stage">Reply now</button>
 </div>
 <div class="row"><span class="sub" style="align-self:center;margin:0 4px 0 0">Stage</span>
  <button data-do="stage0">0</button><button data-do="stage1">1</button><button data-do="stage2">2</button>
  <button data-do="stage3">3</button><button data-do="stage4">4</button>
  <button data-do="ending" title="Lights out, then the echo, then the murmur">Ending</button>
  <button data-do="murmur" title="In the ending: bring the murmur in now">Murmur now</button>
  <button class="end" data-do="hangup" title="Hang up and reset">Hang up</button>
 </div>
 <div class="sub" id="ctlmsg">Stage n = n replies used. Stage, Reply and Ending start a call and skip to talking if needed.</div>
</div>
<h1 style="margin-top:22px">Today <span id="day"></span> · <a href="sessions.csv" id="csv">sessions.csv</a> · <a href="sessions.csv?all=1">all days</a></h1>
<div class="grid">
 <div class="card"><div class="k">Pickups</div><div class="v" id="pick">-</div><div class="sub" id="pick2"></div></div>
 <div class="card"><div class="k">Started talking</div><div class="v" id="starts">-</div><div class="sub" id="starts2"></div></div>
 <div class="card"><div class="k">Session length</div><div class="v" id="dur">-</div><div class="sub" id="dur2"></div></div>
 <div class="card"><div class="k">Murmur pool</div><div class="v" id="pool">-</div><div class="sub" id="pool2"></div></div>
</div>
<div class="two">
 <div class="card"><div class="k">Funnel</div><table id="funnel"></table></div>
 <div class="card"><div class="k">Times (median · longest)</div><table id="times"></table></div>
 <div class="card"><div class="k">Furthest stage · hung up at</div><table id="stages"></table></div>
 <div class="card"><div class="k">Endings · pickups per hour</div><table id="ends"></table></div>
</div>
<div class="card" style="margin-top:12px"><div class="k">Log</div><div id="log"></div></div>
</main>
<script>
const C={IDLE:'idle',CONSENT:'call',INTRO:'call',WAIT_PRESS:'wait',TALKING:'rec',ECHO_MURMUR:'play',PARKED:'idle',RESET:'warn'};
const L={IDLE:'Waiting for a visitor',CONSENT:'Playing the consent line',INTRO:'Playing intro',
WAIT_PRESS:'Waiting for a paddle press',TALKING:'In conversation with the listener',
ECHO_MURMUR:'Hearing their echo and the murmur',PARKED:'Handset left off: parked',RESET:'Hung up: resetting'};
const FN={pickups:'Picked up',consent:'Heard consent line',heard_intro:'Heard whole intro',pressed:'Pressed',spoke:'Spoke',
stage_5:'Reached stage 5',stage_9:'Reached stage 9 (dark)',echo_30s:'Stayed in echo > 30 s'};
const TN={session_s:'Session',press_delay_s:'Press delay',talk_s:'Talk time',echo_s:'In the echo'};
const $=id=>document.getElementById(id);
const fmt=s=>s==null?'-':s<60?s.toFixed(0)+' s':Math.floor(s/60)+' min '+Math.round(s%60)+' s';
const esc=t=>String(t).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const rows=o=>Object.entries(o||{}).map(([k,v])=>`<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join('')||'<tr><td class=mute>none yet</td></tr>';
let fails=0,stick=true;$('log').addEventListener('scroll',e=>{const l=e.target;stick=l.scrollTop+l.clientHeight>=l.scrollHeight-20});
document.querySelectorAll('#ctl button').forEach(b=>b.onclick=async()=>{
 const m=$('ctlmsg');try{const r=await fetch('control?do='+b.dataset.do,{method:'POST'});
 m.textContent=r.ok?'Sent: '+b.textContent:'Refused ('+r.status+')';}catch(e){m.textContent='Not sent: '+e;}tick();});
async function tick(){
 try{const r=await fetch('status.json',{cache:'no-store'});const d=await r.json();fails=0;$('stale').style.display='none';
 $('ctl').style.display=d.controls?'block':'none';
  const cls=C[d.state]||'idle';const dot=$('dot');dot.style.background=`var(--${cls})`;dot.className='dot'+(cls==='idle'?'':' live');
  $('state').textContent=d.state;$('ssub').textContent=(L[d.state]||'')+' · '+fmt(d.state_s);
  $('hs').textContent=d.handset==null?'?':d.handset==='up'?'UP':'DOWN';$('hs').className='big '+(d.handset==='up'?'ok':'mute');
  $('call').textContent=d.call_s!=null?'in call for '+fmt(d.call_s):'no call';
  $('stage').textContent=d.stage??'-';$('replies').textContent=d.replies!=null?d.replies+' replies so far':'';
  const led=d.led==null?null:Math.round(d.led*100);$('led').textContent=led==null?'-':led+' %';$('ledbar').style.width=(led||0)+'%';
  $('em').innerHTML=(d.echo?'<span class=ok>echo</span>':'<span class=mute>echo</span>')+' · '+(d.murmur?'<span class=ok>murmur</span>':'<span class=mute>murmur</span>');
  $('sid').textContent=d.sid?'session '+d.sid:'';
  $('temp').textContent=d.cpu_c!=null?d.cpu_c+' °C':'-';$('pi').textContent=`${d.free_mb!=null?(d.free_mb/1024).toFixed(1)+' GB free · ':''}up ${fmt(d.uptime_s)}`;
  const t=d.today;if(t){$('day').textContent=t.day;$('csv').href='sessions.csv?day='+t.day;
   $('pick').textContent=t.pickups;$('pick2').textContent=t.open?t.open+' in progress':'';
   $('starts').textContent=t.starts;$('starts2').textContent=t.pickups?Math.round(100*t.starts/t.pickups)+' % of pickups':'';
   $('dur').textContent=fmt(t.median_duration_s);$('dur2').textContent='median · longest '+fmt(t.times.session_s.max);
   $('funnel').innerHTML=Object.entries(t.funnel).map(([k,v])=>`<tr><td>${FN[k]||k}</td><td>${v}</td></tr>`).join('');
   $('times').innerHTML=Object.entries(t.times).map(([k,v])=>`<tr><td>${TN[k]||k}</td><td>${fmt(v.median)} · ${fmt(v.max)}</td></tr>`).join('');
   const hs=t.hangup_stage||{};$('stages').innerHTML='<tr><td class=mute>stage</td><td class=mute>reached</td><td class=mute>hung up</td></tr>'+
    [...new Set([...Object.keys(t.stages),...Object.keys(hs)])].map(k=>`<tr><td>${k}</td><td>${t.stages[k]||0}</td><td>${hs[k]||0}</td></tr>`).join('');
   $('ends').innerHTML=rows(t.endings)+'<tr><td colspan=2 class=mute>per hour</td></tr>'+rows(t.by_hour);}
  const p=d.pool,mb=t&&t.murmur_bed,mi=t&&t.murmur_ingest;
  $('pool').textContent=p&&p.fragments!=null?p.fragments+' fragments':'-';
  $('pool2').textContent=[p&&p.sessions!=null?p.sessions+' sessions':'',p&&p.beds!=null?p.beds+' beds':'',
   mi?'ingest '+mi.ts.slice(11,16):'',mb?'check '+mb.check:''].filter(Boolean).join(' · ');
  const lg=$('log');lg.innerHTML=d.log.map(l=>`<div class="${l[1]}"><span class=t>${l[0]}</span> ${esc(l[2])}: ${esc(l[3])}</div>`).join('');
  if(stick)lg.scrollTop=lg.scrollHeight;
 }catch(e){if(++fails>3)$('stale').style.display='block'}
}
tick();setInterval(tick,500);
</script></body></html>
"""
