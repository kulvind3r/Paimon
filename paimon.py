#!/usr/bin/env python3
"""
paimon.py — macOS system monitor + file tail over HTTP
Usage:  python paimon.py [tail_file] [port]
Deps:   pip install psutil
"""

import json, os, re, socket, subprocess, sys, threading, time
from socketserver import ThreadingMixIn
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

try:
    import psutil
except ImportError:
    sys.exit("Missing dep: pip install psutil")

# ── Config ─────────────────────────────────────────────────────────────────────
PORT       = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
TAIL_FILE  = os.path.expanduser(sys.argv[1]) if len(sys.argv) > 1 else "/var/log/system.log"
TAIL_LINES = 10

_cfg      = {"refresh": 2, "tail_file": TAIL_FILE, "tail_lines": TAIL_LINES}
_cfg_lock = threading.Lock()
_cache    = {}
_cache_cond = threading.Condition()

# ── Collectors ─────────────────────────────────────────────────────────────────

def _sh(cmd, timeout=4):
    try:
        return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=timeout).decode()
    except Exception:
        return ""

_gpu_name      = "GPU"   # placeholder; real name filled by background thread
_gpu_name_lock = threading.Lock()

def _fetch_gpu_name():
    """Runs once in a daemon thread — system_profiler is slow (5-15 s)."""
    global _gpu_name
    out = _sh(["system_profiler", "SPDisplaysDataType"], timeout=15)
    m   = re.search(r'Chipset Model:\s*(.+)', out)
    if m:
        with _gpu_name_lock:
            _gpu_name = m.group(1).strip()

threading.Thread(target=_fetch_gpu_name, daemon=True, name="gpu-name").start()

def _macmon_temp():
    """Read CPU/GPU temp via `macmon pipe -s 1` (brew install macmon).
    Spawns the process, reads one JSON line, then kills it immediately."""
    try:
        proc = subprocess.Popen(
            ["macmon", "pipe", "-s", "1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            line = proc.stdout.readline()
        finally:
            proc.kill()
            proc.wait()
        if line:
            data = json.loads(line.decode())
            return {
                "available": True,  
                "cpu": round(data.get("temp", {}).get("cpu_temp_avg"), 1) if data.get("temp", {}).get("cpu_temp_avg") is not None else None,
                "gpu": round(data.get("temp", {}).get("gpu_temp_avg"), 1) if data.get("temp", {}).get("gpu_temp_avg") is not None else None,
            }
    except Exception:
        pass
    return {"available": False}


def _collect():
    # CPU
    cpu_pct = psutil.cpu_percent(interval=None)
    freq    = psutil.cpu_freq()

    # RAM
    mem = psutil.virtual_memory()

    # Battery
    bat = psutil.sensors_battery()

    # GPU — ioreg IOAccelerator (no sudo needed)
    gpu = {}
    raw = _sh(["ioreg", "-rc", "IOAccelerator"])
    pm  = re.search(r'"PerformanceStatistics"\s*=\s*\{([^}]+)\}', raw)
    if pm:
        body = pm.group(1)
        for key, pat in [
            ("util",         r'"Device Utilization %"\s*=\s*(\d+)'),
            ("vram_used_mb", r'"VRAM,usedBytes"\s*=\s*(\d+)'),
            ("vram_free_mb", r'"VRAM,freeBytes"\s*=\s*(\d+)'),
        ]:
            m = re.search(pat, body)
            if m:
                v = int(m.group(1))
                gpu[key] = v if key == "util" else round(v / 1e6, 0)
    with _gpu_name_lock:
        gpu["name"] = _gpu_name

    # Temperature — macmon pipe -s 1 (brew install macmon)
    temp = _macmon_temp()

    # Tail
    with _cfg_lock:
        tf    = _cfg["tail_file"]
        tl    = _cfg["tail_lines"]
    lines = _tail(tf, tl)

    return {
        "cpu": {
            "pct":      cpu_pct,
            "freq_ghz": round(freq.current / 1000, 2) if freq else None,
            "cores":    psutil.cpu_count(logical=False),
            "threads":  psutil.cpu_count(logical=True),
        },
        "ram": {
            "pct":      mem.percent,
            "used_gb":  round(mem.used  / 1e9, 1),
            "total_gb": round(mem.total / 1e9, 1),
        },
        "gpu": gpu,
        "temp": temp,
        "battery": {
            "pct":      round(bat.percent, 1),
            "plugged":  bat.power_plugged,
            "mins_left": round(bat.secsleft / 60) if bat.secsleft > 0 else None,
        } if bat else None,
        "tail":      lines,
        "tail_file": tf,
        "tail_lines": tl,
        "ts":        time.strftime("%H:%M:%S"),
    }

def _tail(path, n=TAIL_LINES):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            buf, pos, chunk = b"", f.tell(), 4096
            while pos > 0 and buf.count(b"\n") < n + 1:
                step = min(chunk, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
        return buf.decode(errors="replace").splitlines()[-n:]
    except Exception as e:
        return [f"[error reading file: {e}]"]

def _update_loop():
    psutil.cpu_percent(interval=None)  # prime first call (always returns 0)
    while True:
        snap = _collect()
        with _cache_cond:
            _cache.update(snap)
            _cache_cond.notify_all()
        with _cfg_lock:
            interval = _cfg["refresh"]
        time.sleep(interval)

threading.Thread(target=_update_loop, daemon=True, name="collector").start()

# ── Favicon SVG ────────────────────────────────────────────────────────────────
_FAVICON = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
  <rect width="32" height="32" rx="6" fill="#0d1117"/>
  <path d="M9 30 Q5 18 8 5 Q12 14 13 28Z" fill="#e03030"/>
  <path d="M23 30 Q27 18 24 5 Q20 14 19 28Z" fill="#e03030"/>
</svg>"""

# ── Dashboard HTML (self-contained) ────────────────────────────────────────────
_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Paimon</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{
  --bg:#0d1117;--card:#161b22;--border:#30363d;
  --accent:#58a6ff;--green:#3fb950;--yellow:#d29922;--red:#f85149;
  --text:#e6edf3;--muted:#8b949e;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%;overflow:hidden}
body{background:var(--bg);color:var(--text);font-family:'SF Pro Display',system-ui,sans-serif;padding:1.5rem 1rem;display:flex;flex-direction:column}
.wrap{max-width:1100px;margin:0 auto;width:100%;flex:1;min-height:0;display:flex;flex-direction:column}
h1{font-size:1.3rem;font-weight:700;letter-spacing:.4px;margin-bottom:.3rem;display:flex;align-items:center;gap:.7rem}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--green);animation:pulse 1.6s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.25}}
.ts{margin-left:auto;font-size:.7rem;color:var(--muted)}
.tagline{font-size:.7rem;color:var(--muted);margin-bottom:1.2rem;padding-left:.1rem}
/* Controls */
.controls{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap;margin-bottom:1.4rem;padding:.7rem 1rem;background:var(--card);border:1px solid var(--border);border-radius:10px}
.controls label{font-size:.75rem;color:var(--muted)}
.controls input[type=number]{width:60px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:.28rem .5rem;font-size:.8rem}
.controls input[type=text]{flex:1;min-width:160px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--text);padding:.28rem .5rem;font-size:.8rem}
.controls button{background:var(--accent);border:none;border-radius:6px;color:#000;padding:.3rem .75rem;font-size:.78rem;font-weight:600;cursor:pointer;transition:opacity .15s}
.controls button:hover{opacity:.8}
.sep{width:1px;height:20px;background:var(--border);margin:0 .2rem}
/* Cards */
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:1rem;margin-bottom:1.2rem}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1rem 1.2rem}
.card-title{font-size:.65rem;text-transform:uppercase;letter-spacing:1.2px;color:var(--muted);margin-bottom:.5rem}
.card-val{font-size:2.1rem;font-weight:700;line-height:1;transition:color .3s}
.card-sub{font-size:.72rem;color:var(--muted);margin-top:.35rem;white-space:pre-line;line-height:1.5}
.card-warn{font-size:.68rem;color:var(--muted);margin-top:.5rem;line-height:1.6}
.card-warn code{color:var(--accent);font-family:'SF Mono',monospace;font-size:.67rem}
.bar{height:5px;border-radius:3px;background:var(--border);margin-top:.65rem;overflow:hidden}
.bar-fill{height:100%;border-radius:3px;transition:width .5s ease,background .3s}
/* Colors */
.c-green{color:var(--green)}.c-yellow{color:var(--yellow)}.c-red{color:var(--red)}
.b-green{background:var(--green)}.b-yellow{background:var(--yellow)}.b-red{background:var(--red)}
/* Tail */
.tail-card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1rem 1.2rem;flex:1;min-height:0;display:flex;flex-direction:column}
.tail-hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:.65rem;flex-shrink:0}
.tail-title{font-size:.65rem;text-transform:uppercase;letter-spacing:1.2px;color:var(--muted)}
.tail-path{font-size:.68rem;color:var(--accent);font-family:'SF Mono',monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:55%}
pre{font-family:'SF Mono',monospace;font-size:.7rem;line-height:1.65;color:#cdd9e5;white-space:pre-wrap;word-break:break-word;overflow-wrap:anywhere;overflow-x:hidden;overflow-y:auto;flex:1;min-height:0}
pre::-webkit-scrollbar{width:4px;height:4px}
pre::-webkit-scrollbar-thumb{background:var(--border);border-radius:2px}
</style>
</head>
<body>
<div class="wrap">

<h1>&#x26A1; Paimon <span class="dot"></span> <span class="ts" id="ts">--:--:--</span></h1>
<p class="tagline">Lightweight Python Monitoring Server for OSx</p>

<div class="controls">
  <label>Refresh</label>
  <input type="number" id="inp-refresh" min="1" max="60" value="2"> <span style="font-size:.75rem;color:var(--muted)">s</span>
  <button onclick="applyRefresh()">Apply</button>
  <div class="sep"></div>
  <label>Tail file</label>
  <input type="text" id="inp-tail" placeholder="/var/log/system.log">
  <button onclick="applyTail()">Apply</button>
  <div class="sep"></div>
  <label>Lines</label>
  <input type="number" id="inp-lines" min="1" max="200" value="10">
  <button onclick="applyLines()">Apply</button>
</div>

<div class="grid">
  <div class="card">
    <div class="card-title">CPU</div>
    <div class="card-val" id="cpu-val">–</div>
    <div class="card-sub" id="cpu-sub"></div>
    <div class="bar"><div class="bar-fill" id="cpu-bar"></div></div>
  </div>
  <div class="card">
    <div class="card-title">Memory</div>
    <div class="card-val" id="ram-val">–</div>
    <div class="card-sub" id="ram-sub"></div>
    <div class="bar"><div class="bar-fill" id="ram-bar"></div></div>
  </div>
  <div class="card">
    <div class="card-title">GPU</div>
    <div class="card-val" id="gpu-val">–</div>
    <div class="card-sub" id="gpu-sub"></div>
    <div class="bar"><div class="bar-fill" id="gpu-bar"></div></div>
  </div>
  <!-- shown when macmon is NOT installed -->
  <div class="card" id="temp-missing">
    <div class="card-title">Temperature</div>
    <div class="card-val c-red">N/A</div>
    <div class="card-warn">Install dependency:<br><code>brew install macmon</code></div>
  </div>
  <!-- shown when macmon IS installed -->
  <div class="card" id="temp-cpu-card" style="display:none">
    <div class="card-title">CPU Temp</div>
    <div class="card-val" id="temp-cpu-val">–</div>
    <div class="card-sub" id="temp-cpu-sub"></div>
  </div>
  <div class="card" id="temp-gpu-card" style="display:none">
    <div class="card-title">GPU Temp</div>
    <div class="card-val" id="temp-gpu-val">–</div>
    <div class="card-sub" id="temp-gpu-sub"></div>
  </div>
  <div class="card">
    <div class="card-title">Battery</div>
    <div class="card-val" id="bat-val">–</div>
    <div class="card-sub" id="bat-sub"></div>
    <div class="bar"><div class="bar-fill" id="bat-bar"></div></div>
  </div>
</div>

<div class="tail-card">
  <div class="tail-hdr">
    <span class="tail-title">&#x1F4C4; Log tail &mdash; last <span id="tail-lines-label">10</span> lines</span>
    <span class="tail-path" id="tail-path"></span>
  </div>
  <pre id="tail-pre">Connecting…</pre>
</div>

</div><!-- /.wrap -->

<script>
function clr(p){return p<60?'green':p<85?'yellow':'red'}
function tclr(t){return t>90?'red':t>75?'yellow':'green'}
function setVal(id,v,c){const e=document.getElementById(id);e.textContent=v;if(c)e.className='card-val c-'+c}
function setBar(id,p){const e=document.getElementById(id);e.style.width=p+'%';e.className='bar-fill b-'+clr(p)}
function setBarInv(id,p){const e=document.getElementById(id);e.style.width=p+'%';e.className='bar-fill b-'+clr(100-p)}
function show(id,v){document.getElementById(id).style.display=v?'':'none'}

let es=null;
function connect(){
  if(es)es.close();
  es=new EventSource('/stream');
  es.onmessage=function(e){
    const d=JSON.parse(e.data);
    document.getElementById('ts').textContent=d.ts;

    // CPU
    const cp=d.cpu.pct;
    setVal('cpu-val',cp+'%',clr(cp));
    document.getElementById('cpu-sub').textContent=
      (d.cpu.cores||'?')+'c / '+(d.cpu.threads||'?')+'t'+(d.cpu.freq_ghz?' \u2022 '+d.cpu.freq_ghz+' GHz':'');
    setBar('cpu-bar',cp);

    // RAM
    const rp=d.ram.pct;
    setVal('ram-val',rp+'%',clr(rp));
    document.getElementById('ram-sub').textContent=d.ram.used_gb+' / '+d.ram.total_gb+' GB';
    setBar('ram-bar',rp);

    // GPU
    const gu=d.gpu.util!=null?d.gpu.util:null;
    setVal('gpu-val',gu!=null?gu+'%':'N/A',gu!=null?clr(gu):'');
    let gsub=d.gpu.name||'';
    if(d.gpu.vram_used_mb!=null)gsub+='\n'+d.gpu.vram_used_mb+' MB VRAM used';
    document.getElementById('gpu-sub').textContent=gsub;
    if(gu!=null)setBar('gpu-bar',gu);

    // Temperature
    const t=d.temp||{};
    const avail=t.available===true;
    show('temp-missing',!avail);
    show('temp-cpu-card',avail);
    show('temp-gpu-card',avail);
    if(avail){
      const ct=t.cpu,gt=t.gpu;
      setVal('temp-cpu-val',ct!=null?ct+'\u00b0C':'N/A',ct!=null?tclr(ct):'');
      document.getElementById('temp-cpu-sub').textContent=ct!=null?'CPU die temperature':'';
      setVal('temp-gpu-val',gt!=null?gt+'\u00b0C':'N/A',gt!=null?tclr(gt):'');
      document.getElementById('temp-gpu-sub').textContent=gt!=null?'GPU die temperature':'';
    }

    // Battery
    if(d.battery){
      const bp=d.battery.pct;
      setVal('bat-val',bp+'%',clr(100-bp));
      document.getElementById('bat-sub').textContent=
        d.battery.plugged?'\u26a1 Charging':(d.battery.mins_left?d.battery.mins_left+' min left':'On battery');
      setBarInv('bat-bar',bp);
    } else {
      setVal('bat-val','N/A','');
      document.getElementById('bat-sub').textContent='No battery';
    }

    // Tail
    document.getElementById('tail-path').textContent=d.tail_file||'';
    if(d.tail_lines)document.getElementById('tail-lines-label').textContent=d.tail_lines;
    const pre=document.getElementById('tail-pre');
    pre.textContent=(d.tail||[]).join('\n');
    pre.scrollTop=pre.scrollHeight;
  };
  es.onerror=function(){setTimeout(connect,3000)};
}

function applyRefresh(){
  const v=parseInt(document.getElementById('inp-refresh').value)||2;
  fetch('/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({refresh:v})});
}
function applyTail(){
  const v=document.getElementById('inp-tail').value.trim();
  if(v)fetch('/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tail_file:v})});
}
function applyLines(){
  const v=parseInt(document.getElementById('inp-lines').value)||10;
  fetch('/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tail_lines:v})});
}

connect();
</script>
</body>
</html>
""".encode("utf-8")

# ── HTTP Server ─────────────────────────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # suppress access log noise

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", len(_HTML))
            self.end_headers()
            self.wfile.write(_HTML)

        elif path == "/favicon.svg":
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", len(_FAVICON))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(_FAVICON)

        elif path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                while True:
                    with _cache_cond:
                        # block until new data is available (up to 30 s)
                        _cache_cond.wait(timeout=30)
                        snap = dict(_cache)
                    if snap:
                        payload = json.dumps(snap, separators=(",", ":"))
                        self.wfile.write(f"data: {payload}\n\n".encode())
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/config":
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length))
            except Exception:
                self.send_response(400)
                self.end_headers()
                return
            with _cfg_lock:
                if "refresh" in body:
                    _cfg["refresh"] = max(1, int(body["refresh"]))
                if "tail_file" in body:
                    _cfg["tail_file"] = os.path.expanduser(str(body["tail_file"]))
                if "tail_lines" in body:
                    _cfg["tail_lines"] = max(1, min(200, int(body["tail_lines"])))
            self.send_response(204)
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


class _ThreadingServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ── Entry ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    try:
        # UDP trick: no packet sent, but reveals which local IP routes outbound
        _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _s.connect(("8.8.8.8", 80))
        lan_ip = _s.getsockname()[0]
        _s.close()
    except Exception:
        lan_ip = "0.0.0.0"

    server = _ThreadingServer(("0.0.0.0", PORT), _Handler)
    print(f"Paimon  →  http://{lan_ip}:{PORT}")
    print(f"Tailing  →  {_cfg['tail_file']}")
    print("Ctrl+C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
