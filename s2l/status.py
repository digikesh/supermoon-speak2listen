"""Read-only status monitor: a tiny web page served by the booth itself.

    http://<pi>:8080/            live page (polls /status.json twice a second)
    http://<pi>:8080/status.json the same data as JSON

Shows numbers only: state, handset up/down, the last take's length/voice/verdict, message
counts, disk, CPU temperature, and the service log. It never serves recordings and has
no controls. Off with [status] enabled = false.
"""
import collections
import json
import logging
import os
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .store import audio_files

log = logging.getLogger("s2l.status")
STARTED = time.time()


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


class Status:
    def __init__(self, cfg, engine, store, hook, tail):
        self.cfg, self.engine, self.store, self.hook, self.tail = cfg, engine, store, hook, tail

    def snapshot(self):
        e, st = self.engine, self.store
        now = time.monotonic()
        state, since = getattr(e, "state", "IDLE"), getattr(e, "state_t", now)
        try:
            pressed = self.hook.read_pressed()
        except Exception:
            pressed = None
        msgs = sorted(p.name for p in audio_files(st.messages))
        today = time.strftime("%Y%m%d")
        du = shutil.disk_usage(st.root)
        return {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "state": state,
            "state_s": round(now - since, 1),
            "call_s": round(now - e.call_t, 1) if getattr(e, "call_t", None) else None,
            "handset": None if pressed is None else ("down" if pressed else "up"),
            "last_take": getattr(e, "last_take", None),
            "calls_today": getattr(e, "calls_today", 0),
            "messages": len(msgs),
            "messages_today": sum(1 for m in msgs if m.startswith(today)),
            "seeds": len(list(st.seeds.glob("*.wav"))),
            "free_mb": du.free // (1024 * 1024),
            "cpu_c": _cpu_temp(),
            "uptime_s": int(time.time() - STARTED),
            "min_length_s": self.cfg["message"]["min_length_s"],
            "log": self.tail.tail(),
        }


def serve(status, host="0.0.0.0", port=8080):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/status.json"):
                body = json.dumps(status.snapshot()).encode()
                ctype = "application/json"
            elif self.path in ("/", "/index.html"):
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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
.stale{position:fixed;top:0;left:0;right:0;background:var(--rec);color:#fff;text-align:center;padding:6px;display:none}
@media (max-width:700px){.top{grid-template-columns:1fr}.grid{grid-template-columns:repeat(2,1fr)}.sname{font-size:26px}}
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
 <div class="card"><div class="k">Last take</div><div class="v" id="lt">-</div><div class="sub" id="ltsub"></div></div>
 <div class="card"><div class="k">Messages</div><div class="v" id="msgs">-</div><div class="sub" id="msub"></div></div>
 <div class="card"><div class="k">Calls today</div><div class="v" id="calls">-</div><div class="sub" id="seeds"></div></div>
 <div class="card"><div class="k">Pi</div><div class="v" id="temp">-</div><div class="sub" id="pi"></div></div>
</div>
<div class="card" style="margin-top:12px"><div class="k">Log</div><div id="log"></div></div>
</main>
<script>
const C={IDLE:'idle',HANGUP:'idle',CALL:'call',LEAD_IN:'call',GREETING:'call',HOLD_HINT:'warn',RELEASED:'call',
RECORDING:'rec',SENT:'wait',VOID_WAIT:'wait',OUTRO:'play',REPLY:'play',ECHO:'play',NOTHING:'warn',PARKED:'idle',
NUDGE:'warn',FAULT:'warn',WAIT_NOTE:'call',PRESSED:'call'};
const L={IDLE:'Waiting for a visitor',HANGUP:'Hung up',CALL:'Picked up',LEAD_IN:'Void fading in',GREETING:'Playing intro',
HOLD_HINT:'“Release the paddle”',RELEASED:'Paddle released',RECORDING:'Recording a message',SENT:'Message sent',
VOID_WAIT:'In the void (processing)',OUTRO:'Playing outro',REPLY:'Playing a stranger’s message',ECHO:'Playing their echo',
NOTHING:'Nothing to play',PARKED:'Handset left off: parked',NUDGE:'Speaking a nudge',
FAULT:'Call failed: holding the line until hang-up',
WAIT_NOTE:'Line open: waiting for a paddle press',PRESSED:'Paddle pressed: new note'};
const $=id=>document.getElementById(id);
const fmt=s=>s==null?'':s<60?s.toFixed(0)+' s':Math.floor(s/60)+' min '+Math.round(s%60)+' s';
const esc=t=>t.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
let fails=0,stick=true;$('log').addEventListener('scroll',e=>{const l=e.target;stick=l.scrollTop+l.clientHeight>=l.scrollHeight-20});
async function tick(){
 try{const r=await fetch('status.json',{cache:'no-store'});const d=await r.json();fails=0;$('stale').style.display='none';
  const cls=C[d.state]||'idle';const dot=$('dot');dot.style.background=`var(--${cls})`;dot.className='dot'+(cls==='idle'?'':' live');
  $('state').textContent=d.state;$('ssub').textContent=(L[d.state]||'')+' · '+fmt(d.state_s);
  $('hs').textContent=d.handset==null?'?':d.handset==='up'?'UP':'DOWN';$('hs').className='big '+(d.handset==='up'?'ok':'mute');
  $('call').textContent=d.call_s!=null?'in call for '+fmt(d.call_s):'no call';
  const t=d.last_take;if(t){$('lt').innerHTML=t.stored?'<span class=ok>saved</span>':'<span class=bad>discarded</span>';
   $('ltsub').textContent=`${t.length_s!=null?t.length_s.toFixed(1)+' s':''} · voice ${t.voiced_s!=null?t.voiced_s.toFixed(1)+' s':'?'}`+(t.why?` · ${t.why}`:'')+` · ${t.at}`;}
  $('msgs').textContent=d.messages;$('msub').textContent=`${d.messages_today} today`+(d.min_length_s>0?` · min ${d.min_length_s} s`:'');
  $('calls').textContent=d.calls_today;$('seeds').textContent=`${d.seeds} seeds`;
  $('temp').textContent=d.cpu_c!=null?d.cpu_c+' °C':'-';$('pi').textContent=`${(d.free_mb/1024).toFixed(1)} GB free · up ${fmt(d.uptime_s)}`;
  const lg=$('log');lg.innerHTML=d.log.map(l=>`<div class="${l[1]}"><span class=t>${l[0]}</span> ${esc(l[2])}: ${esc(l[3])}</div>`).join('');
  if(stick)lg.scrollTop=lg.scrollHeight;
 }catch(e){if(++fails>3)$('stale').style.display='block'}
}
tick();setInterval(tick,500);
</script></body></html>
"""
