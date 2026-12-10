"""The AI tools of an install's machines (the owner, #4976): /ai-tools/ lists them, with Start / Stop / Restart for the
services (the owner alone), and /ai-tools/<id>/howto tells an AI agent how to use one (HTML in a browser, markdown for curl
or with ?raw). Who may see them is who may see the chat; an agent on the chat's machine reads with the chat's local key:
curl -H "X-Lagomchat-Key: $(cat ~/.config/lagomchat/local/<port>)" http://127.0.0.1:<port>/ai-tools/<id>/howto

The list is the install's own, never in git: .lagomchat/ai-tools/ (LAGOMCHAT_HOME/ai-tools), shared by all its chats:
- hosts.json: [{"id": "mac", "name": "Mac mini"}, {"id": "gpu", "name": "GPU box", "ssh": "user@192.168.1.5"}, ...] - the
  machines in their order; one with no "ssh" is the chat's own machine. None: one, "local", this machine.
- <host id>.json: [{"id", "name", "kind", "summary", "where", "url", "gpu", "state", "makes": ["image", "video", ...],
  "service": {"manager": systemd-user | systemd | docker | launchd | brew, "unit", "plist"}}] - a tool with a "service" gets
  its live state and the buttons; "makes" (MAKES) is what it generates: /ai-tools/list.md?makes=<what> is the short list an
  agent reads before it generates a picture, a sound or a video for somebody (`lagomchat ai-tools <what>`, the owner #5028).
- howto/<tool id>.md: the agent's instructions.
A box is reached with ssh in batch mode (a key, no password); systemd units of the system are started with sudo -n.
"""
import asyncio
import html
import json
import os
import re
import shlex
import time
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("LAGOMCHAT_HOME") or HERE / ".lagomchat") / "ai-tools"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,120}$")
SSH_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}(@[A-Za-z0-9_.:-]{1,253})?$")
MANAGERS = ("systemd-user", "systemd", "docker", "launchd", "brew")
MAKES = ("image", "video", "audio", "speech", "music", "voice", "3d", "motion", "svg", "text")   # what a tool generates
STATE_TTL = 8                       # s: the live states of all services are asked once per this, whatever the page count

_viewer_of = None
_local_key_ok = None
_same_page = None
_state: dict = {"at": 0.0, "map": {}, "lock": None}


def hosts() -> dict[str, dict]:
    """{host id: {name, ssh (None: this machine)}} in their order"""
    try:
        raw = json.loads((DATA / "hosts.json").read_text())
    except (OSError, ValueError):
        raw = [{"id": "local", "name": "This machine"}]
    out = {}
    for h in raw if isinstance(raw, list) else []:
        if isinstance(h, dict) and ID_RE.match(str(h.get("id", ""))):
            ssh = str(h.get("ssh") or "") or None
            if ssh and not SSH_RE.match(ssh):
                continue
            out[h["id"]] = {"name": str(h.get("name") or h["id"])[:60], "ssh": ssh}
    return out


def tools() -> list[dict]:
    out = []
    for host in hosts():
        try:
            items = json.loads((DATA / f"{host}.json").read_text())
        except (OSError, ValueError):
            continue
        for t in items if isinstance(items, list) else []:
            if isinstance(t, dict) and ID_RE.match(str(t.get("id", ""))):
                t["host"] = host
                svc = t.get("service")
                if not (isinstance(svc, dict) and svc.get("manager") in MANAGERS and UNIT_RE.match(str(svc.get("unit", "")))):
                    t.pop("service", None)
                t["howto"] = (DATA / "howto" / f"{t['id']}.md").is_file()
                mk = t.get("makes")
                t["makes"] = [m for m in mk if m in MAKES] if isinstance(mk, list) else []
                out.append(t)
    return out


def by_id(tid: str) -> dict | None:
    return next((t for t in tools() if t["id"] == tid), None)


async def run(host: str, cmd: str, timeout: float = 25) -> tuple[int, str]:
    """a shell line here or on a box over ssh; (exit code, output)"""
    ssh = (hosts().get(host) or {}).get("ssh")
    argv = ["/bin/sh", "-c", cmd] if ssh is None else ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", ssh, cmd]
    p = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                             stdin=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "timed out"
    return p.returncode or 0, out.decode("utf-8", "replace")[-2000:]


def _status_line(svc: dict) -> str:
    m, u = svc["manager"], shlex.quote(svc["unit"])
    if m == "systemd-user":
        return f"systemctl --user is-active {u}"
    if m == "systemd":
        return f"systemctl is-active {u}"
    if m == "docker":
        return f"docker inspect -f '{{{{.State.Status}}}}' {u}"
    if m == "launchd":
        return f"launchctl print gui/$(id -u)/{u} 2>/dev/null | awk '/^\\tstate = /{{print $3; f=1}} END{{if(!f) print \"unloaded\"}}'"
    return f"brew services info {u} --json | python3 -c 'import json,sys; print(\"active\" if json.load(sys.stdin)[0].get(\"running\") else \"inactive\")'"


def _norm(m: str, raw: str) -> str:
    raw = raw.strip().splitlines()[-1].strip() if raw.strip() else ""
    if raw in ("active", "running"):
        return "running"
    if raw in ("activating", "reloading", "restarting", "spawn scheduled"):
        return "starting"
    if raw in ("inactive", "exited", "created", "dead", "unloaded", "not running", "waiting"):
        return "stopped"
    if raw == "failed":
        return "failed"
    return "unknown"


async def states() -> dict[str, str]:
    """{tool id: running / stopped / starting / failed / unknown} of every service, one ssh per box"""
    if _state["lock"] is None:
        _state["lock"] = asyncio.Lock()
    async with _state["lock"]:
        if time.time() - _state["at"] < STATE_TTL:
            return _state["map"]
        svcs = [t for t in tools() if t.get("service")]
        res: dict[str, str] = {}

        async def one_host(host):
            mine = [t for t in svcs if t["host"] == host]
            if not mine:
                return
            script = "; ".join(f"echo '@@{t['id']}'; {_status_line(t['service'])} 2>&1 | tail -1" for t in mine)
            code, out = await run(host, script, 20)
            cur = None
            for line in out.splitlines():
                if line.startswith("@@"):
                    cur = line[2:].strip()
                    res[cur] = "unknown"
                elif cur:
                    t = next((x for x in mine if x["id"] == cur), None)
                    if t:
                        res[cur] = _norm(t["service"]["manager"], line)
            for t in mine:
                res.setdefault(t["id"], "unreachable" if code == 255 else "unknown")

        await asyncio.gather(*(one_host(h) for h in hosts()))
        _state.update(at=time.time(), map=res)
        return res


def _action_line(svc: dict, act: str) -> str:
    m, u = svc["manager"], shlex.quote(svc["unit"])
    if m == "systemd-user":
        return f"systemctl --user {act} {u}"
    if m == "systemd":
        return f"sudo -n systemctl {act} {u}"
    if m == "docker":
        return f"docker {act} {u}"
    if m == "brew":
        return f"brew services {act} {u}"
    plist = shlex.quote(os.path.expanduser(str(svc.get("plist") or f"~/Library/LaunchAgents/{svc['unit']}.plist")))
    if act == "start":
        return f"launchctl bootstrap gui/$(id -u) {plist} 2>/dev/null; launchctl kickstart gui/$(id -u)/{u}"
    if act == "restart":                         # bootout only unloads it: Restart left a launchd service stopped (the release audit)
        return f"launchctl kickstart -k gui/$(id -u)/{u}"
    return f"launchctl bootout gui/$(id -u)/{u}"


# ------------------------------------------------------------------ who may
def _local_agent(req) -> bool:
    """the command line of this machine with the chat's local key (an agent here reading a howto)"""
    return bool(_local_key_ok and _local_key_ok(req))


async def who(req) -> str:
    """owner / verified / agent / '' """
    if _local_agent(req):
        return "agent"
    v = await _viewer_of(req)
    return v["role"] if v.get("role") in ("owner", "verified") else ""


async def need(req, owner=False) -> str:
    r = await who(req)
    if not r:
        if "text/html" in req.headers.get("Accept", ""):
            raise web.HTTPFound("/signin?next=" + req.path)
        raise web.HTTPUnauthorized(text='{"error": "signin_required"}', content_type="application/json")
    if owner and r != "owner":
        raise web.HTTPForbidden(text='{"error": "the owner only"}', content_type="application/json")
    return r




NOSTORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"}
CSP = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; " \
      "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"


# ------------------------------------------------------------------ routes
async def api_list(req):
    role = await need(req)
    st = await states()
    out = []
    for t in tools():
        x = {k: t.get(k) for k in ("id", "name", "host", "kind", "summary", "where", "url", "gpu", "state", "howto", "makes")}
        if t.get("service"):
            x["service"] = {"manager": t["service"]["manager"], "unit": t["service"]["unit"]}
            x["live"] = st.get(t["id"], "unknown")
        out.append(x)
    return web.json_response({"tools": out, "hosts": {k: v["name"] for k, v in hosts().items()}, "owner": role == "owner"}, headers=NOSTORE)


async def api_act(req):
    await need(req, owner=True)
    if not _same_page(req):
        raise web.HTTPForbidden(text='{"error": "another site"}', content_type="application/json")
    act, t = req.match_info["act"], by_id(req.match_info["id"])
    if not t or not t.get("service"):
        raise web.HTTPNotFound(text='{"error": "no such service"}', content_type="application/json")
    code, out = await run(t["host"], _action_line(t["service"], act), 60)
    print(f"[ai-tools] {act} {t['id']} ({t['service']['manager']} {t['service']['unit']}): exit {code}", flush=True)
    _state["at"] = 0.0
    await asyncio.sleep(1.5)
    st = (await states()).get(t["id"], "unknown")
    return web.json_response({"ok": code == 0, "live": st, "out": out.strip()[-600:]}, headers=NOSTORE)


def _one_line(v, n: int = 400) -> str:
    return " ".join(str(v or "").split())[:n]


async def list_md(req):
    """the tools that make one kind of thing (?makes=image, image,video; none: every tool that makes something), short, as
    markdown: what an agent reads before it offers somebody a choice of generator (the owner, #5028)"""
    await need(req)
    want = [m for m in req.query.get("makes", "").replace(" ", ",").lower().split(",") if m]
    bad = [m for m in want if m not in MAKES]
    look = set(want) | ({"speech", "music", "voice"} if "audio" in want else set())       # a sound: speech, a voice, music too
    if bad:
        raise web.HTTPBadRequest(text=f"makes: one of {', '.join(MAKES)} (not {', '.join(bad)[:80]})\n")
    st, hs = await states(), hosts()
    ts = [t for t in tools() if t["makes"] and (not want or look & set(t["makes"]))]
    lines = [f"# AI tools that make {' or '.join(want) if want else 'something'} ({len(ts)})", "",
             "Before you generate for somebody: give them this choice in a few lines (what each can do, how fast, how big), ask",
             "which one, then read its howto (`/ai-tools/<id>/howto`). Live: running / stopped / on demand (a script, started per job).", ""]
    for t in ts:
        live = st.get(t["id"], "unknown") if t.get("service") else (t.get("state") or "")
        meta = "; ".join(x for x in (hs.get(t["host"], {}).get("name", t["host"]), t.get("kind"), live and f"live: {live}",
                                    t.get("gpu") and f"GPU {_one_line(t['gpu'], 120)}") if x)
        lines.append(f"- **{_one_line(t.get('name'), 120)}** (`{t['id']}`; makes {', '.join(t['makes'])}; {meta}): "
                     f"{_one_line(t.get('summary'))}" + ("" if t["howto"] else " (no howto)"))
    if not ts:
        lines.append("None: this install lists no such tool.")
    return web.Response(text="\n".join(lines) + "\n", content_type="text/markdown", charset="utf-8", headers=NOSTORE)


async def howto(req):
    await need(req)
    tid = req.match_info["id"]
    t = by_id(tid)
    f = DATA / "howto" / f"{tid}.md"
    if not t or not f.is_file():
        raise web.HTTPNotFound(text="no howto for this tool")
    md = f.read_text(encoding="utf-8")
    if "raw" in req.query or req.path.endswith(".md") or "text/html" not in req.headers.get("Accept", ""):
        return web.Response(text=md, content_type="text/markdown", charset="utf-8", headers=NOSTORE)
    marked = ""
    try:
        marked = (HERE / "vendor" / "marked.min.js").read_text()
    except OSError:
        pass
    body = HOWTO_HTML.replace("{{TITLE}}", html.escape(f"{t.get('name') or tid} - howto")) \
        .replace("{{MD}}", json.dumps(md).replace("<", "\\u003c")).replace("{{MARKED}}", marked.replace("</script", "<\\/script"))
    return web.Response(text=body, content_type="text/html", charset="utf-8", headers={**NOSTORE, "Content-Security-Policy": CSP})


async def index(req):
    await need(req)
    return web.Response(text=PAGE_HTML, content_type="text/html", charset="utf-8", headers={**NOSTORE, "Content-Security-Policy": CSP})


async def to_slash(_req):
    raise web.HTTPFound("/ai-tools/")


def setup(app, viewer_of, local_key_ok, same_page) -> None:
    global _viewer_of, _local_key_ok, _same_page
    _viewer_of, _local_key_ok, _same_page = viewer_of, local_key_ok, same_page   # the server's check, not a copy of it
    app.router.add_get("/ai-tools", to_slash)
    app.router.add_get("/ai-tools/", index)
    app.router.add_get("/ai-tools/api/list", api_list)
    app.router.add_get("/ai-tools/list.md", list_md)
    app.router.add_post("/ai-tools/api/{id:[a-z0-9][a-z0-9.-]{0,63}}/{act:start|stop|restart}", api_act)
    app.router.add_get("/ai-tools/{id:[a-z0-9][a-z0-9.-]{0,63}}/howto", howto)
    app.router.add_get("/ai-tools/{id:[a-z0-9][a-z0-9.-]{0,63}}/howto.md", howto)


# ------------------------------------------------------------------ pages
STYLE = """
:root{color-scheme:light dark;--bg:#f6f7f9;--card:#fff;--fg:#1d2228;--mut:#6b7480;--line:#e2e6ea;--acc:#2f6fd6;--ok:#1f9d55;--bad:#c0392b;--warn:#c98a00}
@media (prefers-color-scheme:dark){:root{--bg:#15181c;--card:#1e2227;--fg:#e6e9ed;--mut:#8f98a3;--line:#2c3239;--acc:#6aa0ff;--ok:#3ccf7a;--bad:#ff6b5e;--warn:#f0b429}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1100px;margin:0 auto;padding:20px 16px 60px}
code,pre{font:13px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace}
"""

PAGE_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI tools</title><style>""" + STYLE + """
h1{font-size:22px;margin:0 0 4px}.sub{color:var(--mut);margin-bottom:16px}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px;align-items:center}
.bar input{flex:1;min-width:200px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);font-size:15px}
.chip{padding:6px 12px;border:1px solid var(--line);border-radius:16px;background:var(--card);color:var(--fg);cursor:pointer;font-size:14px}
.chip.on{background:var(--acc);border-color:var(--acc);color:#fff}
h2{font-size:17px;margin:22px 0 10px;color:var(--mut);font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px}
.t{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;display:flex;flex-direction:column;gap:6px}
.top{display:flex;gap:8px;align-items:center}.nm{font-weight:600;flex:1}
.kind{font-size:12px;color:var(--mut);border:1px solid var(--line);border-radius:6px;padding:1px 6px}
.sum{font-size:14px}.meta{font-size:12.5px;color:var(--mut);word-break:break-all}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:4px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--mut);display:inline-block}
.st{font-size:13px;display:flex;gap:6px;align-items:center}
.running .dot{background:var(--ok)}.failed .dot,.unreachable .dot{background:var(--bad)}.starting .dot{background:var(--warn)}
button.b{display:inline-flex;gap:5px;align-items:center;padding:5px 11px;border-radius:7px;border:1px solid var(--line);background:var(--bg);color:var(--fg);cursor:pointer;font-size:13px}
button.b:hover{border-color:var(--acc)}button.b:disabled{opacity:.5;cursor:default}
button.b svg{width:13px;height:13px;fill:currentColor}
.howto{margin-left:auto;font-size:13px}.err{color:var(--bad);font-size:12.5px;white-space:pre-wrap}
.empty{color:var(--mut);padding:30px 0}
</style></head><body><div class="wrap">
<h1>AI tools</h1><div class="sub">The AI tools of this install's machines. Agents: each tool's howto is <code>/ai-tools/&lt;id&gt;/howto</code> (markdown with curl; on this machine send the chat's local key, <code>-H "X-Lagomchat-Key: $(cat ~/.config/lagomchat/local/&lt;port&gt;)"</code>).</div>
<div class="bar"><input id="q" placeholder="Filter" autocomplete="off"><span id="chips"></span></div>
<div id="out" class="empty">Loading...</div></div>
<script>
const IC={start:'<svg viewBox="0 0 16 16"><path d="M4 2.5v11l9-5.5z"/></svg>',stop:'<svg viewBox="0 0 16 16"><rect x="3" y="3" width="10" height="10" rx="1"/></svg>',
restart:'<svg viewBox="0 0 16 16"><path d="M8 2a6 6 0 1 0 6 6h-2a4 4 0 1 1-1.2-2.85L9 7h5V2l-1.8 1.8A6 6 0 0 0 8 2z"/></svg>'};
let D=null,host='',busy={};
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function load(){const r=await fetch('api/list',{cache:'no-store'});if(!r.ok){document.getElementById('out').textContent='Not allowed ('+r.status+')';return}D=await r.json();draw()}
function draw(){
 const q=document.getElementById('q').value.trim().toLowerCase(),hs=Object.keys(D.hosts);
 document.getElementById('chips').innerHTML=['',...hs].map(h=>`<button class="chip${h===host?' on':''}" data-h="${h}">${h?esc(D.hosts[h]):'All'}</button>`).join(' ');
 let html='';
 for(const h of hs){ if(host&&h!==host)continue;
  const ts=D.tools.filter(t=>t.host===h&&(!q||[t.name,t.id,t.summary,t.kind,t.where,...(t.makes||[])].join(' ').toLowerCase().includes(q)));
  if(!ts.length)continue;
  html+=`<h2>${esc(D.hosts[h])} <span style="font-weight:400">(${ts.length})</span></h2><div class="grid">`+ts.map(card).join('')+'</div>'}
 document.getElementById('out').innerHTML=html||'<div class="empty">Nothing found</div>';
 document.getElementById('out').className=html?'':'empty'}
function card(t){
 const live=t.service?(t.live||'unknown'):(t.state||'');
 let ctl='';
 if(t.service&&D.owner){const b=busy[t.id];
  ctl=live==='running'?`<button class="b" data-a="stop" data-id="${t.id}"${b?' disabled':''}>${IC.stop}Stop</button><button class="b" data-a="restart" data-id="${t.id}"${b?' disabled':''}>${IC.restart}Restart</button>`
   :`<button class="b" data-a="start" data-id="${t.id}"${b?' disabled':''}>${IC.start}Start</button>`}
 return `<div class="t"><div class="top"><span class="nm">${esc(t.name)}</span><span class="kind">${esc(t.kind)}${t.makes&&t.makes.length?' &middot; '+esc(t.makes.join(', ')):''}</span></div>
 <div class="sum">${esc(t.summary)}</div>
 <div class="meta">${[t.where&&esc(t.where),t.url&&`<a href="${esc(t.url)}" target="_blank" rel="noopener">${esc(t.url)}</a>`,t.gpu&&'GPU '+esc(t.gpu),t.service&&esc(t.service.manager)+' '+esc(t.service.unit)].filter(Boolean).join(' &middot; ')}</div>
 <div class="row"><span class="st ${esc(live)}"><span class="dot"></span>${esc(live)}</span>${ctl}
 ${t.howto?`<a class="howto" href="${encodeURIComponent(t.id)}/howto">howto</a>`:''}</div>
 <div class="err" id="e-${t.id}"></div></div>`}
document.addEventListener('click',async e=>{
 const c=e.target.closest('.chip');if(c){host=c.dataset.h;draw();return}
 const b=e.target.closest('button.b');if(!b)return;
 const id=b.dataset.id,a=b.dataset.a,t=D.tools.find(x=>x.id===id);
 if(a!=='start'&&!confirm(a[0].toUpperCase()+a.slice(1)+' '+t.name+'?'))return;
 busy[id]=1;draw();
 try{const r=await fetch('api/'+encodeURIComponent(id)+'/'+a,{method:'POST'});const j=await r.json().catch(()=>({}));
  t.live=j.live||t.live;delete busy[id];draw();
  if(!r.ok||!j.ok)document.getElementById('e-'+id).textContent=(j.error||j.out||('error '+r.status))}
 catch(x){delete busy[id];draw()}});
document.getElementById('q').addEventListener('input',()=>D&&draw());
load();setInterval(()=>{if(!Object.keys(busy).length&&!document.hidden)load()},15000);
</script></body></html>"""

HOWTO_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{TITLE}}</title><style>""" + STYLE + """
.wrap{max-width:860px}.nav{font-size:14px;margin-bottom:14px;display:flex;gap:14px}
#md h1{font-size:24px}#md h2{font-size:19px;border-bottom:1px solid var(--line);padding-bottom:4px;margin-top:26px}
#md pre{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px;overflow:auto}
#md code{background:var(--card);border-radius:4px;padding:1px 4px}#md pre code{background:none;padding:0}
#md table{border-collapse:collapse}#md td,#md th{border:1px solid var(--line);padding:4px 8px}
</style></head><body><div class="wrap"><div class="nav"><a href="../">All AI tools</a><a href="howto?raw">Raw markdown</a></div><div id="md"></div></div>
<script>{{MARKED}}</script><script>
const MD={{MD}};const el=document.getElementById('md');
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
if(window.marked){marked.use({renderer:{html(t){return esc(typeof t==='string'?t:t.text)}}});el.innerHTML=marked.parse(MD)}
else{el.innerHTML='<pre>'+esc(MD)+'</pre>'}
</script></body></html>"""


def any_tools() -> bool:
    """the install has a list of AI tools: the chat's page shows its button"""
    return any(DATA.glob("*.json")) and bool(tools())
