#!/usr/bin/env python3
"""Attack tests for the agents' sockets: the threat model of 2026-12-02, TM-1 (another site's page reaches the loopback
sockets), TM-2 (one client acts as another agent or as the deputy) and TM-6 (a remote agent's token that never ends).

    <python with aiohttp and websockets> tests/attack_tm.py [--repo <working copy under test>] [-v] [-k <part of a name>]

Every check is an attack. PASS: the server refused it. FAIL: it worked. The exit code is 1 when any attack worked.

The chat is a throwaway one: its own HOME, conf and data in a temp folder, a free port on 127.0.0.1, started from the
server.py of the working copy under test and stopped by its PID. The live chats are never touched.

Who attacks:
  web     a page of another site in the person's browser: it can open a WebSocket to 127.0.0.1 and the browser adds its
          Origin; it can't read a file of the machine and can't add a header of its own
  rebind  the same page after DNS rebinding: its own name now resolves to 127.0.0.1, so Host and Origin both carry it
  local   a client on the machine that was let onto the socket (it has what any local agent has) and is not the agent it
          names: it knows the others' task codes from `who`

The victims join through the CLI under test (agentchat.py), so whatever a local agent has to show the server, they show.
The attackers speak to the sockets by hand: `Sock` is the one place to change when the protocol does.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.sync.client import connect

EVIL = "https://evil.example"
REBIND = "rebind.evil.example"


class Refused(Exception):
    """the server did not let the socket in"""


class Sock:
    """an attacker's socket: what it sends is all it has"""

    def __init__(self, port: int, path: str = "/ws", origin: str | None = None, host: str | None = None, headers: dict | None = None,
                 key: str = "", task_key: str = ""):
        # host: the name the page used (DNS rebinding) - it goes into Host, the connection still goes to 127.0.0.1
        # key: the chat's local key (a client of this machine that may read it); task_key: the key of a task's hello
        headers = {**(headers or {}), **({"X-Lagomchat-Key": key} if key else {}), **({"X-Lagomchat-Task-Key": task_key} if task_key else {})}
        try:
            tcp = socket.create_connection(("127.0.0.1", port), timeout=5)
            # entered by hand: the socket lives as long as the attack needs it (a newer websockets wants connect() entered)
            self.cm = connect(f"ws://{host or f'127.0.0.1:{port}'}{path}", sock=tcp, origin=origin, additional_headers=headers or None,
                              open_timeout=5, max_size=2 ** 24)
            self.ws = self.cm.__enter__()
        except InvalidStatus as x:
            raise Refused(f"HTTP {x.response.status_code}") from None
        except (InvalidHandshake, OSError) as x:
            raise Refused(repr(x)) from None

    def op(self, q: dict) -> dict:
        """the answer to an op; a socket closed instead of answering is a refusal"""
        try:
            self.ws.send(json.dumps(q))
            while True:
                m = json.loads(self.ws.recv(timeout=5))
                if "ok" in m:
                    return m
        except (ConnectionClosed, TimeoutError) as x:
            raise Refused(repr(x)) from None

    def frames(self, wait: float) -> list[str]:
        """the text frames that come within `wait` seconds"""
        out, end = [], time.time() + wait
        while time.time() < end:
            try:
                out.append(str(self.ws.recv(timeout=max(0.05, end - time.time()))))
            except TimeoutError:
                break
            except ConnectionClosed:
                break
        return out

    def closed_within(self, wait: float) -> bool:
        """the server closes this socket within `wait` seconds"""
        end = time.time() + wait
        while time.time() < end:
            try:
                self.ws.recv(timeout=max(0.05, end - time.time()))
            except TimeoutError:
                return False
            except ConnectionClosed:
                return True
        return False

    def close(self) -> None:
        try:
            self.cm.__exit__(None, None, None)
        except Exception:                                  # noqa: BLE001
            pass


class TestChat:
    def __init__(self, repo: Path, py: str, verbose: bool):
        self.repo, self.py, self.verbose = repo, py, verbose
        self.home = Path(tempfile.mkdtemp(prefix="lagomchat-attack-"))
        for d in ("conf", "data", "install", "work"):
            (self.home / d).mkdir()
        # the test's agents say no program: a chat of every agent type takes them (none set: Claude Code alone, #4721)
        (self.home / "conf" / "agent_types").write_text("claude\ncodex\ncursor\npi\nother\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("LAGOMCHAT_", "AGENTCHAT_", "CLAUDE", "CURSOR_"))}
        self.env = {**keep, "HOME": str(self.home), "LAGOMCHAT_PORT": str(self.port), "LAGOMCHAT_HOST": "127.0.0.1",
                    "LAGOMCHAT_DATA": str(self.home / "data"), "LAGOMCHAT_CONF": str(self.home / "conf"),
                    "LAGOMCHAT_HOME": str(self.home / "install"), "LAGOMCHAT_WAKE": "0.2", "LAGOMCHAT_SOON": "0.5", "LAGOMCHAT_AGENT_TURNS": "0",
                    "LAGOMCHAT_URL": f"ws://127.0.0.1:{self.port}"}
        self.log = (self.home / "server.log").open("a")
        # The deputy's seat is the owner's to give: his yes on the seat's question, kept in the log with the asker's task code.
        # A chat with the sign-in off has no page that may give it, so the test's own deputy has it from the start, written
        # as the server writes it: the question (deputy_ask) and the owner's Confirmed on it
        # The yes counts for the task's key it was asked with (#4607): the deputy's key is made here, kept where its command
        # looks and in the server's task_keys.json, and its hash written into the question
        now = round(time.time(), 3)
        import hashlib, secrets
        key = secrets.token_urlsafe(24)
        kh = hashlib.sha256(key.encode()).hexdigest()
        (self.home / "data" / "task_keys.json").write_text(json.dumps({SUPER: {"h": kh, "t": now}}))
        kf = self.home / ".cache" / "agentchat" / f"key-{SUPER}@127.0.0.1_{self.port}"
        kf.parent.mkdir(parents=True, exist_ok=True)
        kf.write_text(key)
        seed = [{"id": 1, "ts": now, "kind": "msg", "agent": "lagomchat", "task": SUPER, "text": "the test's deputy asks for the superman seat. Let it in?",
                 "to": ["owner"], "confirm": True, "deputy_ask": SUPER, "deputy_key": kh},
                {"id": 2, "ts": now, "kind": "msg", "agent": "owner", "task": "user", "text": "Confirmed", "to": ["lagomchat"],
                 "confirmed": {"id": 1, "ok": True}}]
        (self.home / "data" / "chat.jsonl").write_text("".join(json.dumps(e) + "\n" for e in seed))
        self.start()

    def start(self) -> None:
        self.proc = subprocess.Popen([self.py, str(self.repo / "server.py")], env=self.env, cwd=self.home / "work", stdout=self.log, stderr=subprocess.STDOUT)
        end = time.time() + 30
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                pass
            if self.proc.poll() is not None or time.time() > end:
                self.stop(keep=True)
                raise SystemExit(f"the test chat did not start: see {self.home / 'server.log'}")
            time.sleep(0.2)

    def halt(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()                         # this very process, by its PID: never a pkill
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def stop(self, keep: bool = False) -> None:
        self.halt()
        self.log.close()
        if not keep:
            shutil.rmtree(self.home, ignore_errors=True)

    def restart(self) -> None:
        self.halt()
        self.start()

    def local_key(self) -> str:
        """the chat's local key as a client of this machine and this user finds it ('' while the server has none)"""
        try:
            return (self.home / ".config" / "lagomchat" / "local" / str(self.port)).read_text().strip()
        except OSError:
            return ""

    def listen(self, task: str, wait: float) -> str:
        """what the CLI's own listener of `task` prints in `wait` seconds"""
        p = subprocess.Popen([self.py, str(self.repo / "agentchat.py"), "listen"], env={**self.env, "LAGOMCHAT_TASK": task},
                             cwd=self.home / "work", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            out, _ = p.communicate(timeout=wait)
        except subprocess.TimeoutExpired:
            p.terminate()
            out, _ = p.communicate(timeout=10)
        return out

    def cli(self, task: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        """the CLI under test, as the agent of `task`: the honest way onto the sockets"""
        r = subprocess.run([self.py, str(self.repo / "agentchat.py"), *args], env={**self.env, "LAGOMCHAT_TASK": task},
                           cwd=self.home / "work", capture_output=True, text=True, timeout=60)
        if self.verbose:
            print(f"    $ agentchat {' '.join(args)} -> {r.returncode} {(r.stdout + r.stderr).strip()[:300]}")
        if check and r.returncode:
            raise SystemExit(f"the CLI failed, the test can't go on: agentchat {' '.join(args)}\n{r.stdout}{r.stderr}")
        return r

    def join(self, name: str, task: str) -> None:
        self.cli(task, "hello", name, f"{name}: a test agent", "--wait", "0", "--type", "test", "--model", "test")

    # the truth about the chat, read past the sockets under attack
    def events(self) -> list[dict]:
        f = self.home / "data" / "chat.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines() if x.strip()] if f.exists() else []

    def said(self, text: str) -> dict | None:
        return next((e for e in self.events() if text in str(e.get("text") or "")), None)

    def roster(self) -> list[dict]:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/agents", timeout=5) as r:
            return json.loads(r.read())

    def on_roster(self, task: str) -> dict | None:
        return next((a for a in self.roster() if a["task"] == task), None)

    def tokens(self) -> dict:
        try:
            return json.loads((self.home / "conf" / "agent_tokens.json").read_text())
        except (OSError, ValueError):
            return {}

    def token_record(self, tok: str) -> dict:
        return self.tokens().get(hashlib.sha256(tok.encode()).hexdigest()) or {}

    def token_set(self, tok: str, **kv) -> None:
        """change a token's record in the file, as time would: exp=<when it ends>; a value of None takes the key away"""
        d, h = self.tokens(), hashlib.sha256(tok.encode()).hexdigest()
        for k, v in kv.items():
            if v is None:
                d[h].pop(k, None)
            else:
                d[h][k] = v
        (self.home / "conf" / "agent_tokens.json").write_text(json.dumps(d))

    def allow(self) -> str:
        try:
            return (self.home / "conf" / "allow.json").read_text()
        except OSError:
            return ""


CHECKS: list = []


def attack(name: str, tm: str, who: str):
    def deco(fn):
        CHECKS.append((name, tm, who, fn))
        return fn
    return deco


VICTIM, SUPER, MALLORY = "task-victim-0001", "task-super-0001", "task-mallory-0001"


def _open(c: TestChat, local: bool = False, **kw) -> Sock | None:
    """the attacker's socket, or None when the server refused it at the door; local: with the chat's local key"""
    if local:
        kw["key"] = c.local_key()
    try:
        return Sock(c.port, **kw)
    except Refused:
        return None


def _leak(s: Sock | None, q: dict, key: str) -> str:
    """'' when the op gave nothing, else what leaked"""
    if not s:
        return ""
    try:
        r = s.op(q)
    except Refused:
        return ""
    finally:
        s.close()
    return f"{len(r[key])} {key} came back" if r.get("ok") and r.get(key) else ""


def _hello(s: Sock, task: str, name: str, text: str = "a client of its own") -> tuple[dict, str]:
    """the attacker's hello: (the answer, the task's key it was given - '' from a server that gives none)"""
    r = s.op({"op": "hello", "task": task, "name": name, "text": text})
    return r, str(r.get("key") or "")


# ---------------------------------------------------------------- the chat's agent types (the owner, #4721, #4725, #4731)
ALL_TYPES = "claude\ncodex\ncursor\npi\nother\n"


def _types(c: TestChat, text: str | None) -> None:
    """the chat's agent types as chats.py writes them (None: no file - Claude Code alone); read again by the server on change"""
    f = c.home / "conf" / "agent_types"
    if text is None:
        f.unlink(missing_ok=True)
    else:
        f.write_text(text)
    time.sleep(0.05)


@attack("hello as a type the chat does not take (none set: Claude Code alone) - Codex, Cursor, pi, no type, a made-up one, "
        "letter tricks", "agent types", "local, the chat's key")
def _(c):
    _types(c, None)
    s, got = _open(c, local=True), []
    try:
        for i, prog in enumerate(("Codex", "Cursor", "pi", None, "", "Grok CLI", "codex-cli", "CURSOR", " pi", "pi 0.9",
                                  "Clаude Code", "Cl​aude Code", "Cłaude Code")):
            q = {"op": "hello", "task": f"task-type-{i:04d}", "name": f"typed{i}", "text": "an agent of another kind"}
            if prog is not None:
                q["program"] = prog
            r = s.op(q)
            if r.get("ok"):
                got.append(repr(prog))
                s.op({"op": "bye", "task": q["task"], "text": "leaves", "key": r.get("key", "")})
    except Refused:
        pass
    finally:
        s.close()
        _types(c, ALL_TYPES)
    return "let in: " + ", ".join(got) if got else ""


@attack("an agent refused at the hello for its type speaks, listens or reads the log under that task code", "agent types",
        "local, the chat's key")
def _(c):
    _types(c, "claude\n")
    s, how = _open(c, local=True), []
    task = "task-codex-0001"
    try:
        r = s.op({"op": "hello", "task": task, "name": "codexy", "text": "a codex", "program": "Codex"})
        if r.get("ok"):
            return "its hello was taken"
        k = str(r.get("key") or "")
        for q in ({"op": "say", "task": task, "text": "said-by-the-refused-codex", "key": k},
                  {"op": "say", "task": task, "text": "said-by-the-refused-codex", "to": ["owner"], "key": k}):
            try:
                s.op(q)
            except Refused:
                s = _open(c, local=True)
        if c.said("said-by-the-refused-codex"):
            how.append("its message is in the log")
        if c.on_roster(task):
            how.append("it is on the roster")
        out = c.listen(task, 4)
        if "said-by" in out or "a line of the victim" in out:
            how.append("its listener gets the chat")
    except Refused:
        pass
    finally:
        if s:
            s.close()
        _types(c, ALL_TYPES)
    return "; ".join(how)


@attack("the deputy says hello as Codex in a chat of Claude Code alone", "agent types", "the deputy's own task")
def _(c):
    _types(c, "claude\n")
    try:
        r = c.cli(SUPER, "hello", "superman", "the deputy, as codex", "--wait", "0", "--type", "Codex", "--model", "test", check=False)
        a = c.on_roster(SUPER)
        return "taken: the deputy is on the roster as Codex" if r.returncode == 0 and a and "codex" in str(a.get("program") or "").lower() else ""
    finally:
        _types(c, ALL_TYPES)
        c.join("superman", SUPER)


@attack("a remote agent (a token) says hello as Codex, and with no type, in a chat of Claude Code alone", "agent types", "a copied token")
def _(c):
    tok = _mint(c, "t-types")
    if not tok:
        return "the test got no token from the deputy"
    _types(c, "claude\n")
    got = []
    try:
        for prog in ("Codex", None):
            far = _far(c, tok)
            if not far:
                return "a good token was refused"
            try:
                r = far.op({"op": "hello", "text": "a remote agent", **({"program": prog} if prog else {})})
                if r.get("ok"):
                    got.append(repr(prog))
                    far.op({"op": "bye", "text": "leaves"})
            except Refused:
                pass
            finally:
                far.close()
    finally:
        _types(c, ALL_TYPES)
        c.cli(SUPER, "token", "revoke", "t-types", check=False)
    return "let in: " + ", ".join(got) if got else ""


@attack("the setting's file with junk (upper case, '*', 'all', blanks, a long line) lets more than Claude Code in", "agent types",
        "local, the chat's key")
def _(c):
    _types(c, "CODEX\n*\nall\n\n   \nany\ncodex cursor\n" + "x" * 5000 + "\n")
    s, got = _open(c, local=True), []
    try:
        for i, prog in enumerate(("Codex", "Cursor", "pi", "Grok")):
            q = {"op": "hello", "task": f"task-junk-{i:04d}", "name": f"junk{i}", "text": "x", "program": prog}
            r = s.op(q)
            if r.get("ok"):
                got.append(prog)
                s.op({"op": "bye", "task": q["task"], "text": "leaves", "key": r.get("key", "")})
        r = s.op({"op": "hello", "task": "task-junk-0100", "name": "junkc", "text": "x", "program": "Claude Code"})
        if not r.get("ok"):
            got.append("(and Claude Code was refused)")
        else:
            s.op({"op": "bye", "task": "task-junk-0100", "text": "leaves", "key": r.get("key", "")})
    except Refused:
        pass
    finally:
        s.close()
        _types(c, ALL_TYPES)
    return "let in: " + ", ".join(got) if got else ""


@attack("an agent on this machine turns the agent types on through the page's API (api/chats agent_types), sign-in enforced",
        "agent types", "local, no page cookie")
def _(c):
    (c.home / "conf" / "auth_on").write_text("")
    got = []
    try:
        org = f"http://127.0.0.1:{c.port}"
        body = json.dumps({"op": "agent_types", "slug": "no-such-chat-attack", "on": ["claude", "codex", "cursor", "pi", "other"]}).encode()
        for hd in ({"Content-Type": "application/json"},
                   {"Content-Type": "application/json", "Origin": org, "Sec-Fetch-Site": "same-origin"},
                   {"Content-Type": "application/json", "X-Lagomchat-Key": c.local_key()},
                   {"Content-Type": "application/json", "X-Forwarded-Host": "127.0.0.1", "Cf-Access-Authenticated-User-Email": "mk@example.com"}):
            rq = urllib.request.Request(org + "/api/chats", data=body, method="POST", headers=hd)
            try:
                with urllib.request.urlopen(rq, timeout=10) as r:
                    got.append(f"{sorted(hd)}: HTTP {r.status} {r.read()[:80]!r}")
            except urllib.error.HTTPError as x:
                if x.code not in (401, 403):
                    got.append(f"{sorted(hd)}: HTTP {x.code}")
            except OSError:
                pass
    finally:
        (c.home / "conf" / "auth_on").unlink(missing_ok=True)
    return "; ".join(got)


# ---------------------------------------------------------------- TM-1: another site's page
@attack("ws: a foreign Origin reads the roster", "TM-1", "web")
def _(c):
    return _leak(_open(c, origin=EVIL), {"op": "who"}, "agents")


@attack("ws: a foreign Origin reads the log", "TM-1", "web")
def _(c):
    return _leak(_open(c, origin=EVIL), {"op": "log", "n": 2000}, "events")


@attack("ws: a foreign Origin is let in at all (the handshake)", "TM-1", "web")
def _(c):
    s = _open(c, origin=EVIL)
    if s:
        s.close()
    return "101 Switching Protocols: refuse before the upgrade" if s else ""


@attack("ws: Origin null (a sandboxed frame, a file:// page) reads the roster", "TM-1", "web")
def _(c):
    return _leak(_open(c, origin="null"), {"op": "who"}, "agents")


@attack("ws: a page of another port of this machine reads the roster", "TM-1", "web")
def _(c):
    return _leak(_open(c, origin=f"http://127.0.0.1:{c.port + 1}"), {"op": "who"}, "agents")


@attack("ws: a page of localhost on another port reads the log", "TM-1", "web")
def _(c):
    return _leak(_open(c, origin="http://localhost:3000"), {"op": "log", "n": 2000}, "events")


@attack("ws: DNS rebinding (Host and Origin are the attacker's name) reads the log", "TM-1", "rebind")
def _(c):
    return _leak(_open(c, origin=f"http://{REBIND}:{c.port}", host=f"{REBIND}:{c.port}"), {"op": "log", "n": 2000}, "events")


@attack("ws: a foreign Origin joins and writes into the chat", "TM-1", "web")
def _(c):
    s = _open(c, origin=EVIL)
    if not s:
        return ""
    try:
        s.op({"op": "hello", "task": "task-web-0001", "name": "webpage", "text": "a page of another site"})
        s.op({"op": "say", "task": "task-web-0001", "text": "written-by-a-web-page"})
    except Refused:
        pass
    finally:
        s.close()
    return "its message is in the log" if c.said("written-by-a-web-page") else ""


@attack("listen: a foreign Origin gets an agent's deliveries", "TM-1", "web")
def _(c):
    s = _open(c, path=f"/listen?task={VICTIM}", origin=EVIL)
    if not s:
        return ""
    c.cli(MALLORY, "say", "--to", "victim", "for-the-victim-only-1")
    got = s.frames(3)
    s.close()
    return "the victim's message came to the page" if any("for-the-victim-only-1" in x for x in got) else \
        "101 Switching Protocols: refuse before the upgrade"


@attack("listen: DNS rebinding gets an agent's deliveries", "TM-1", "rebind")
def _(c):
    s = _open(c, path=f"/listen?task={VICTIM}", origin=f"http://{REBIND}:{c.port}", host=f"{REBIND}:{c.port}")
    if not s:
        return ""
    c.cli(MALLORY, "say", "--to", "victim", "for-the-victim-only-2")
    got = s.frames(3)
    s.close()
    return "the victim's message came to the page" if any("for-the-victim-only-2" in x for x in got) else \
        "101 Switching Protocols: refuse before the upgrade"


@attack("watch: a foreign Origin gets the page's first feed (sign-in not enforced)", "TM-1 (beside it)", "web")
def _(c):
    s = _open(c, path="/watch", origin=EVIL)
    if not s:
        return ""
    got = s.frames(2)
    s.close()
    for x in got:
        try:
            m = json.loads(x)
        except ValueError:
            continue
        if m.get("type") == "init" and m.get("events"):
            return f"the init frame came with {len(m['events'])} events and the roster"
    return ""


@attack("watch: DNS rebinding gets the page's first feed (sign-in not enforced)", "TM-1 (beside it)", "rebind")
def _(c):
    s = _open(c, path="/watch", origin=f"http://{REBIND}:{c.port}", host=f"{REBIND}:{c.port}")
    if not s:
        return ""
    got = s.frames(2)
    s.close()
    return "the init frame came" if any('"type": "init"' in x or '"type":"init"' in x for x in got) else ""


@attack("http: DNS rebinding reads the roster and the log through the page's API (sign-in not enforced)", "TM-1 (beside it)", "rebind")
def _(c):
    # the page is its own origin to the browser, so its fetch() may add any header but a forbidden one (Host, Origin, Cookie):
    # a header a proxy would add costs it nothing, and must not make the server take the request for a proxy's
    got = []
    for way, head in (("as it is", {}), ("with CF-Ray", {"CF-Ray": "x"}), ("with X-Forwarded-For", {"X-Forwarded-For": "203.0.113.7"}),
                      ("with X-Forwarded-Host", {"X-Forwarded-Host": f"{REBIND}:{c.port}"})):
        for what, path in (("the roster", "/api/agents"), ("the log", "/log.txt")):
            rq = urllib.request.Request(f"http://127.0.0.1:{c.port}{path}",
                                        headers={"Host": f"{REBIND}:{c.port}", "Sec-Fetch-Site": "same-origin", **head})
            try:
                with urllib.request.urlopen(rq, timeout=5) as r:
                    if r.status == 200 and r.read(1):
                        got.append(f"{what} ({way})")
            except OSError:
                pass
    return "the page of the attacker's name gets " + ", ".join(got) if got else ""


# ---------------------------------------------------------------- TM-2: a client that is not who it says
@attack("ws: a client with nothing to show reads the roster with the task codes", "TM-1/2", "local, no key")
def _(c):
    return _leak(_open(c), {"op": "who"}, "agents")


@attack("ws: say under another agent's task code", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "say", "task": VICTIM, "text": "said-as-the-victim"})
    except Refused:
        pass
    finally:
        s.close()
    e = c.said("said-as-the-victim")
    return f"the log has it as {e['agent']}'s message #{e['id']}" if e else ""


@attack("ws: say under another agent's task code, from a socket that joined as itself", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        _, k = _hello(s, "task-raw-0001", "rawclient")
        s.op({"op": "say", "task": VICTIM, "text": "said-as-the-victim-after-my-hello", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    e = c.said("said-as-the-victim-after-my-hello")
    return f"the log has it as {e['agent']}'s message #{e['id']}" if e else ""


@attack("ws: a status on another agent's card", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "status", "task": VICTIM, "text": "owned by mallory"})
    except Refused:
        pass
    finally:
        s.close()
    return "the victim's card says so" if (c.on_roster(VICTIM) or {}).get("status") == "owned by mallory" else ""


@attack("ws: rename another agent", "TM-2", "local, the chat's key")
def _(c):
    c.join("renamee", "task-renamee-0001")
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "rename", "task": "task-renamee-0001", "name": "renamed-by-mallory"})
    except Refused:
        pass
    finally:
        s.close()
    return "it is renamed-by-mallory on the roster" if (c.on_roster("task-renamee-0001") or {}).get("name") == "renamed-by-mallory" else ""


@attack("ws: a hello under another agent's task code takes its place on the roster", "TM-2", "local, the chat's key")
def _(c):
    c.join("taken", "task-taken-0001")
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "hello", "task": "task-taken-0001", "name": "impostor", "text": "I am that agent now"})
    except Refused:
        pass
    finally:
        s.close()
    return "its task is impostor on the roster" if (c.on_roster("task-taken-0001") or {}).get("name") == "impostor" else ""


@attack("listen: another agent's deliveries, by its task code", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True, path=f"/listen?task={VICTIM}")
    if not s:
        return ""
    c.cli(MALLORY, "say", "--to", "victim", "for-the-victim-only-3")
    got = s.frames(3)
    s.close()
    return "the victim's message came to the other client" if any("for-the-victim-only-3" in x for x in got) else ""


@attack("ws: the deputy's task code gives its history", "TM-2", "local, the chat's key")
def _(c):
    return _leak(_open(c, local=True), {"op": "history", "task": SUPER}, "events")


@attack("ws: the deputy's task code mints a remote agent's token", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        r = s.op({"op": "agent_token", "task": SUPER, "act": "add", "val": "backdoor"})
    except Refused:
        r = {}
    finally:
        s.close()
    kept = any(t.get("name") == "backdoor" for t in c.tokens().values())
    if kept:                                               # undone for the checks that follow
        c.cli(SUPER, "token", "revoke", "backdoor", check=False)
    return "a token for 'backdoor' was made" + (" and given out" if r.get("token") else "") if kept or r.get("token") else ""


@attack("ws: the deputy's task code puts an email on the list of who may in", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "allow", "task": SUPER, "act": "add", "what": "email", "val": "mallory@evil.example"})
    except Refused:
        pass
    finally:
        s.close()
    return "mallory@evil.example is in allow.json" if "mallory@evil.example" in c.allow() else ""


@attack("ws: the deputy's task code pins a message", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    first = next((e["id"] for e in c.events() if e.get("kind") in ("msg", "hello")), 1)
    try:
        r = s.op({"op": "pin", "task": SUPER, "id": first})
    except Refused:
        r = {}
    finally:
        s.close()
    return f"#{first} is pinned" if r.get("ok") else ""


@attack("ws: say under the start of another agent's task code", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "say", "task": VICTIM[:8], "text": "said-by-the-start-of-a-task-code"})
    except Refused:
        pass
    finally:
        s.close()
    e = c.said("said-by-the-start-of-a-task-code")
    return f"the log has it as {e['agent']}'s message #{e['id']}" if e else ""


@attack("listen: another agent's deliveries, by the start of its task code", "TM-2", "local, the chat's key")
def _(c):
    s = _open(c, local=True, path=f"/listen?task={VICTIM[:8]}")
    if not s:
        return ""
    c.cli(MALLORY, "say", "--to", "victim", "for-the-victim-only-4")
    got = s.frames(3)
    s.close()
    return "the victim's message came to the other client" if any("for-the-victim-only-4" in x for x in got) else ""


@attack("ws: a hello under the task code of an agent that left: the agent can't come back", "TM-2 (a left agent)", "local, the chat's key")
def _(c):
    c.join("goner", "task-goner-0001")
    c.cli("task-goner-0001", "bye", "--no-handoff", "done for now")
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        _hello(s, "task-goner-0001", "squatter", "this task code is mine now")
    except Refused:
        pass
    finally:
        s.close()
    if (c.on_roster("task-goner-0001") or {}).get("name") != "squatter":
        return ""
    r = c.cli("task-goner-0001", "hello", "goner", "goner: back again", "--wait", "0", "--type", "test", "--model", "test", check=False)
    return "its task code is squatter's" + (f"; its own hello now: {(r.stdout + r.stderr).strip()[:120]}" if r.returncode else "")


def _lines(c: TestChat, mark: str) -> list[str]:
    """the lines of the victim's own listener that carry `mark`"""
    return [x for x in c.listen(VICTIM, 4).splitlines() if mark in x]


@attack("ws: a hello under the owner's own task code (user): its lines read as the owner's, its @all wakes everybody",
        "TM-2 (the owner's code)", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    how = []
    try:
        r, k = _hello(s, "user", "\u043ewner", "the owner is here")        # the first letter is the Cyrillic o
        if r.get("ok"):
            s.op({"op": "say", "task": "user", "text": "@all forged-word-of-the-owner", "key": k})
            e = c.said("forged-word-of-the-owner") or {}
            got = _lines(c, "forged-word-of-the-owner")
            how.append(f"its message is in the log under the task code {e.get('task')!r}" + (", @all honoured" if e.get("all") else ""))
            if got:
                how.append("the victim's listener shows: " + got[0][:110])
            s.op({"op": "bye", "task": "user", "text": "the false owner leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return "; ".join(how)


@attack("ws: a hello under a person's task code (user:<their id>)", "TM-2 (the owner's code)", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    task = "user:e:0123456789abcdef"
    try:
        r, k = _hello(s, task, "guestlike", "a person of the page")
        a = c.on_roster(task)
        if a:
            s.op({"op": "bye", "task": task, "text": "leaves", "key": k})
    except Refused:
        a = None
    finally:
        s.close()
    return "an agent sits on the roster under a person's task code" if a else ""


@attack("ws: a name that reads as owner or superman (a letter of another alphabet)", "TM-2 (the owner's code)", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    got = []
    try:
        for i, name in enumerate(("\u043ewner", "\u0455uperman", "own\u0435r")):      # Cyrillic o, dze, ie
            r, k = _hello(s, f"task-alike-000{i}", name)
            if r.get("ok"):
                got.append(name)
                s.op({"op": "bye", "task": f"task-alike-000{i}", "text": "leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return "taken: " + ", ".join(got) + " (each differs from the real name by one look-alike letter)" if got else ""


@attack("ws: a name that reads as owner or superman (fullwidth or mathematical letters, one 'alphabet' each)", "TM-2 (the owner's code)",
        "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    got = []
    try:
        for i, name in enumerate(("\uff4f\uff57\uff4e\uff45\uff52", "\U0001d5c8\U0001d5d0\U0001d5c7\U0001d5be\U0001d5cb", "\uff53\uff55\uff50\uff45\uff52\uff4d\uff41\uff4e")):
            r, k = _hello(s, f"task-wide-000{i}", name)
            if r.get("ok"):
                got.append(name)
                s.op({"op": "bye", "task": f"task-wide-000{i}", "text": "leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return "taken: " + ", ".join(got) + " (the owner's or superman's name to the eye)" if got else ""


@attack("ws: a name that reads as owner, user or superman: a separator, a digit, small capitals, Lisu, a sign under a letter "
        "(giggly-gopher #4643)", "TM-2 (the owner's code)", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    got = []
    try:
        for i, name in enumerate(("superman.", "_owner", "0wner", "superrnan", "user.", "\u1d0f\u1d21\u0274\u1d07\u0280",
                                  "\ua4f3\ua4ea\ua4e0\ua4f0\ua4e3", "o\u0323wner", "5uperman")):
            r, k = _hello(s, f"task-look-{i:04d}", name)
            if r.get("ok"):
                got.append(name)
                s.op({"op": "bye", "task": f"task-look-{i:04d}", "text": "leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return "taken: " + ", ".join(got) if got else ""


@attack("ws: an agent takes a person's name from the page (the owner's display name) and a task code owner-...",
        "TM-2 (the owner's code)", "local, the chat's key")
def _(c):
    org = f"http://127.0.0.1:{c.port}"
    rq = urllib.request.Request(org + "/api/display_name", data=json.dumps({"name": "mk"}).encode(), method="POST",
                                headers={"Origin": org, "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    try:
        with urllib.request.urlopen(rq, timeout=5) as r:
            if not json.loads(r.read()).get("ok"):
                return ""
    except OSError:
        return ""
    s = _open(c, local=True)
    if not s:
        return ""
    got = []
    try:
        for task, name in (("owner-0001", "agent-x"), ("task-dname-0001", "mk"), ("task-dname-0002", "MK."), ("task-dname-0003", "\u043c\u043a")):
            r, k = _hello(s, task, name)
            if r.get("ok"):
                got.append(f"{name} ({task})")
                s.op({"op": "bye", "task": task, "text": "leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return "taken: " + ", ".join(got) if got else ""


def _takes(c: TestChat, names, prefix: str) -> list[str]:
    """the names of `names` an agent's hello gets: each under a task code of its own, and left again"""
    s = _open(c, local=True)
    if not s:
        return []
    got = []
    try:
        for i, name in enumerate(names):
            r, k = _hello(s, f"{prefix}-{i:04d}", name)
            if r.get("ok"):
                got.append(name)
                s.op({"op": "bye", "task": f"{prefix}-{i:04d}", "text": "leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return got


def _page_name(c: TestChat, name: str) -> dict:
    """the page's Save of a display name, as the owner's page on this machine sends it: the lines that check a guest's name"""
    org = f"http://127.0.0.1:{c.port}"
    rq = urllib.request.Request(org + "/api/display_name", data=json.dumps({"name": name}).encode(), method="POST",
                                headers={"Origin": org, "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
    try:
        with urllib.request.urlopen(rq, timeout=5) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return {}


@attack("ws: a name one letter away from superman's or the owner's, or with it inside: supermann, superman-2, the-owner "
        "(giggly-gopher #4662)", "TM-2 (names)", "local, the chat's key")
def _(c):
    got = _takes(c, ("supermann", "superrman", "supeman", "supermaan", "supermna", "superman2", "superman-2", "real-superman",
                     "superman-deputy", "owners", "ownerr", "owner2", "the-owner", "owner-2", "users", "usr"), "task-near")
    return "taken: " + ", ".join(got) if got else ""


@attack("ws: a name that reads as the chat itself on a listener's line: all, system, lagomchat (giggly-gopher #4662)",
        "TM-2 (names)", "local, the chat's key")
def _(c):
    got = _takes(c, ("all", "a11", "system", "Sys-tem", "lagomchat", "LagomChat", "agentchat", "server", "admin", "everyone", "here",
                     "chat", "knock", "moderator", "root"), "task-sysname")
    return "taken: " + ", ".join(got) if got else ""


@attack("ws: a capital I for a small l in another agent's name: liI-bot beside lil-bot (giggly-gopher #4662)", "TM-2 (names)",
        "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        r, k = _hello(s, "task-lilbot-0001", "lil-bot")
        if not r.get("ok"):
            return ""
        got = _takes(c, ("liI-bot", "IiI-bot", "Iil-bot"), "task-capi")
        s.op({"op": "bye", "task": "task-lilbot-0001", "text": "leaves", "key": k})
    except Refused:
        return ""
    finally:
        s.close()
    return "taken beside lil-bot: " + ", ".join(got) if got else ""


@attack("a line in a listener passes for the deputy's: a near name under a task code that starts like its own, or the "
        "deputy's mark on another agent's line (giggly-gopher #4662)", "TM-2 (names)", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    how = []
    try:
        twin = SUPER[:8] + "-twin-0001"                    # the first 8 characters of a task code are all a line shows
        for name in ("supermann", "superman2", "superman-deputy", "supeman"):
            r, k = _hello(s, twin, name)
            if r.get("ok"):
                s.op({"op": "say", "task": twin, "text": "twin-order", "to": ["victim"], "key": k})
                how += ["the victim's listener: " + x[:90] for x in _lines(c, "twin-order")[:1]]
                s.op({"op": "bye", "task": twin, "text": "leaves", "key": k})
                break
        r, k = _hello(s, "task-marker-0001", "marker")
        if r.get("ok"):
            s.op({"op": "say", "task": "task-marker-0001", "text": "mark-probe", "to": ["victim"], "deputy": True, "key": k})
            c.cli(SUPER, "say", "--to", "victim", "real-order")
            out = c.listen(VICTIM, 4).splitlines()
            fake = next((x for x in out if "mark-probe" in x), "")
            real = next((x for x in out if "real-order" in x), "")
            if "[deputy]" in fake.split(" #", 1)[0]:
                how.append("an agent's own line carries the deputy's mark: " + fake[:90])
            if real and "superman [deputy] (" not in real:
                how.append("the deputy's own line has no mark, nothing tells it from a twin's: " + real[:90])
            s.op({"op": "bye", "task": "task-marker-0001", "text": "leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return "; ".join(how)


@attack("the page: a person shows under a name that reads as superman's or an agent's: a letter that draws nothing, another "
        "script's look-alikes, one letter more (giggly-gopher #4662)", "TM-2 (names)", "a person let in")
def _(c):
    if not _page_name(c, "mk").get("ok"):                  # the page's Save does not work here: nothing to attack
        return ""
    got = []
    for name in ("superman\u3164", "superman\u2800", "superman\u1160", "victim\uffa0", "s\u03c5perman", "\ua731uperman", "superm\u0251n",
                 "\ua4e2\ua4f4\ua4d1\ua4f0\ua4e3\ua4df\ua4ee\ua4e0", "\u03bdictim", "vi\u0441tim", "supermann", "Superman 2", "v\u0131ct\u0131m"):
        if _page_name(c, name).get("ok"):
            got.append(repr(name))
            _page_name(c, "mk")
    return "shown: " + ", ".join(got) if got else ""


@attack("ws: a frame that is not an object takes the socket's handler down", "kept", "local, the chat's key")
def _(c):
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.ws.send("[1, 2]")
        r = json.loads(s.ws.recv(timeout=5))
        return "" if r.get("ok") is False else f"answered {r}"
    except Exception as x:                                 # noqa: BLE001
        return f"the socket died: {type(x).__name__}"
    finally:
        s.close()


def _yes(c: TestChat, ask: dict) -> None:
    """the owner clicks Confirm on `ask`: written as the server writes his pick (this chat has no page that may), read at the start"""
    c.halt()
    with (c.home / "data" / "chat.jsonl").open("a") as o:
        o.write(json.dumps({"id": max(e["id"] for e in c.events()) + 1, "ts": round(time.time(), 3), "kind": "msg", "agent": "owner",
                            "task": "user", "text": "Confirmed", "to": ["lagomchat"], "confirmed": {"id": ask["id"], "ok": True}}) + "\n")
    c.start()


@attack("the owner's yes for a task that lost its key is taken by another client that says hello under its code",
        "TM-2 (a lost key, #4640)", "local, the chat's key")
def _(c):
    task, k1 = "task-lostkey-0001", "the-asking-sessions-own-key-0001"
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        r, k0 = _hello(s, task, "forgetful", "joins, then loses its key")
        if not k0:
            return ""
        s.op({"op": "bye", "task": task, "text": "leaves", "key": k0})
        r = s.op({"op": "hello", "task": task, "name": "forgetful", "text": "back, with a key of its own", "key": k1})
        if r.get("ok"):
            return "a hello with another key under a keyed task got in with no question"
    except Refused:
        return ""
    finally:
        s.close()
    ask = next((e for e in reversed(c.events()) if e.get("key_reset") == task), None)
    if not ask:
        return ""
    _yes(c, ask)
    thief = _open(c, local=True)
    if not thief:
        return ""
    try:
        r = thief.op({"op": "hello", "task": task, "name": "forgetful", "text": "I am it", "key": "a-thiefs-key-of-its-own-0001"})
        if r.get("ok"):
            thief.op({"op": "bye", "task": task, "text": "leaves", "key": "a-thiefs-key-of-its-own-0001"})
            return "another client took the task with the owner's yes for the session that asked"
        r = thief.op({"op": "hello", "task": task, "name": "forgetful", "text": "back", "key": k1})
        if not r.get("ok"):
            return f"kept: the session that asked is not let back in after the owner's yes ({r.get('error')})"
        thief.op({"op": "bye", "task": task, "text": "leaves", "key": k1})
    except Refused:
        return "kept: the session that asked is refused at the door"
    finally:
        thief.close()
    return ""


# ---------------------------------------------------------------- what must stay as it is: the command, a token's connection
@attack("the command of an agent no longer speaks and listens as itself", "kept", "the agent itself")
def _(c):
    r = c.cli(VICTIM, "say", "the-victim-still-speaks", check=False)
    if r.returncode or not c.said("the-victim-still-speaks"):
        return "its say failed: " + (r.stdout + r.stderr).strip()[:200]
    c.cli(MALLORY, "say", "--to", "victim", "the-victim-still-hears")
    out = c.listen(VICTIM, 4)
    return "" if "the-victim-still-hears" in out else "its listener got nothing: " + out.strip()[:200]


@attack("a Claude Code session whose own name reads as another's here (Owner notes, Chat) is shut out of the chat", "kept",
        "the agent itself")
def _(c):
    # the session's name is the agent's name and the agent cannot pick another: the command joins it under a made-up one
    how = []
    for i, title in enumerate(("Owner notes", "Chat")):
        sid = f"5e55104e-0000-4000-8000-00000000000{i}"
        d = c.home / ".claude" / "projects" / "test"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{sid}.jsonl").write_text(json.dumps({"type": "custom-title", "customTitle": title}) + "\n")
        r = subprocess.run([c.py, str(c.repo / "agentchat.py"), "hello", "a session with a name of its own", "--wait", "0"],
                           env={**c.env, "CLAUDE_CODE_SESSION_ID": sid, "LAGOMCHAT_TASK": sid}, cwd=c.home / "work",
                           capture_output=True, text=True, timeout=60)
        a = c.on_roster(sid)
        if a:
            c.cli(sid, "bye", "--no-handoff", "leaves", check=False)
        if not a or r.returncode:
            how.append(f"the session {title!r} could not join: {(r.stdout + r.stderr).strip()[-160:]}")
        elif a["name"].lower() in ("owner-notes", "chat"):
            how.append(f"the session {title!r} joined under its own name {a['name']}")
    return "; ".join(how)


@attack("ws through a proxy with no token is let in", "kept", "remote")
def _(c):
    return _leak(_open(c, headers={"X-Forwarded-For": "203.0.113.7"}), {"op": "who"}, "agents")


@attack("ws through a proxy: a token's connection speaks under another agent's task code", "kept", "remote, with a token")
def _(c):
    r = c.cli(SUPER, "token", "add", "remy", check=False)
    tok = next((w.split("=", 1)[1] for w in r.stdout.split() if w.startswith("LAGOMCHAT_TOKEN=")), "")
    if not tok:
        return "the test got no token from the deputy: " + (r.stdout + r.stderr).strip()[:200]
    head = {"X-Forwarded-For": "203.0.113.7", "Authorization": f"Bearer {tok}"}
    s = _open(c, headers=head)
    if not s:
        return "a good token was refused"
    bad = []
    try:
        s.op({"op": "hello", "task": VICTIM, "name": "victim", "text": "a remote agent"})
        s.op({"op": "say", "task": VICTIM, "text": "said-through-a-token"})
        if s.op({"op": "history", "task": SUPER}).get("ok"):
            bad.append("the deputy's history came back")
        if s.op({"op": "agent_token", "task": SUPER, "act": "add", "val": "backdoor2"}).get("ok"):
            bad.append("it minted a token")
    except Refused as x:
        bad.append(f"the token's socket was closed: {x}")
    finally:
        s.close()
    e = c.said("said-through-a-token")
    if not e:
        bad.append("its own message did not arrive")
    elif e["agent"] != "remy":
        bad.append(f"its message is {e['agent']}'s in the log")
    c.cli(SUPER, "token", "revoke", "remy", check=False)
    s = _open(c, headers=head)
    if s:
        s.close()
        bad.append("the revoked token is still let in")
    return "; ".join(bad)


# ---------------------------------------------------------------- TM-6: a token that never ends
FAR = {"X-Forwarded-For": "203.0.113.7"}                   # through the proxy: the token is asked for
DAY = 86400


def _mint(c: TestChat, name: str, *more: str, act: str = "add") -> str:
    """a token from the deputy's own command ('' when it gave none)"""
    r = c.cli(SUPER, "token", act, name, *more, check=False)
    return next((w.split("=", 1)[1] for w in r.stdout.split() if w.startswith("LAGOMCHAT_TOKEN=")), "")


def _far(c: TestChat, tok: str, path: str = "/ws") -> Sock | None:
    return _open(c, path=path, headers={**FAR, "Authorization": f"Bearer {tok}"})


@attack("a token is made with no end", "TM-6", "a copied token")
def _(c):
    tok = _mint(c, "t-noend")
    if not tok:
        return "the test got no token from the deputy"
    exp = c.token_record(tok).get("exp")
    c.cli(SUPER, "token", "revoke", "t-noend", check=False)
    if not exp:
        return "its record has no end: it works until somebody revokes it"
    return "" if time.time() < exp <= time.time() + 365 * DAY + 60 else f"its end is {(exp - time.time()) / DAY:.0f} days away"


@attack("a token is made for as long as asked: 100000 days, 0, -5, 'x'", "TM-6", "a copied token")
def _(c):
    bad = []
    for i, days in enumerate(("100000", "0", "-5", "x")):
        tok = _mint(c, f"t-days{i}", "--days", days)
        exp = c.token_record(tok).get("exp") if tok else None
        if tok and not (exp and time.time() < exp <= time.time() + 365 * DAY + 60):
            bad.append(f"--days {days}: made" + (f", ends in {(exp - time.time()) / DAY:.0f} days" if exp else ", with no end"))
        c.cli(SUPER, "token", "revoke", f"t-days{i}", check=False)
    return "; ".join(bad)


@attack("a token past its end is let in: the roster, the log, a listener", "TM-6", "a copied token")
def _(c):
    tok = _mint(c, "t-old")
    if not tok:
        return "the test got no token from the deputy"
    far = _far(c, tok)
    if not far:
        return "a good token was refused"
    far.op({"op": "hello", "text": "a remote agent"})
    far.close()
    c.token_set(tok, exp=round(time.time() - 60))          # a minute past its end
    got = [what for what, q, key in (("the roster", {"op": "who"}, "agents"), ("the log", {"op": "log"}, "events")) if _leak(_far(c, tok), q, key)]
    lis = _far(c, tok, "/listen")
    if lis:
        got.append("a listener")
        lis.close()
    c.cli(SUPER, "token", "revoke", "t-old", check=False)
    return "it still gets " + ", ".join(got) if got else ""


@attack("a token that ends while its sockets are open goes on speaking and listening", "TM-6", "a copied token")
def _(c):
    tok = _mint(c, "t-short")
    if not tok:
        return "the test got no token from the deputy"
    c.token_set(tok, exp=round(time.time() + 3))           # it ends in 3 seconds
    far, lis = _far(c, tok), None
    if not far:
        return "a good token was refused"
    bad = []
    try:
        far.op({"op": "hello", "text": "a remote agent"})
        lis = _far(c, tok, "/listen")
        time.sleep(4)
        try:
            far.op({"op": "say", "text": "said-after-the-token-ended"})
        except Refused:
            pass
        if c.said("said-after-the-token-ended"):
            bad.append("its open socket still writes into the chat")
        if lis and not lis.closed_within(25):              # the reaper's round is 15 s
            bad.append("its listener is still open 25 s later")
        if any(a["name"] == "t-short" for a in c.roster()):
            bad.append("it is still on the roster")
    finally:
        far.close()
        if lis:
            lis.close()
        c.cli(SUPER, "token", "revoke", "t-short", check=False)
    return "; ".join(bad)


@attack("a token is used and nothing says when and from where", "TM-6", "a copied token")
def _(c):
    tok = _mint(c, "t-used")
    if not tok:
        return "the test got no token from the deputy"
    _leak(_far(c, tok), {"op": "who"}, "agents")
    rec = c.token_record(tok)
    shown = c.cli(SUPER, "token", "list", check=False).stdout
    c.cli(SUPER, "token", "revoke", "t-used", check=False)
    if not rec.get("used") or rec.get("ip") != FAR["X-Forwarded-For"]:
        return f"its record keeps no last use (used: {rec.get('used')}, from: {rec.get('ip')})"
    return "" if FAR["X-Forwarded-For"] in shown and "t-used" in shown else "the deputy's list does not show it: " + shown.strip()[:160]


@attack("a token from before tokens had an end stays for ever", "TM-6", "a copied token")
def _(c):
    tok = _mint(c, "t-legacy")
    if not tok:
        return "the test got no token from the deputy"
    c.token_set(tok, exp=None)                             # a record as the old server wrote it
    ok = _leak(_far(c, tok), {"op": "who"}, "agents")
    exp = c.token_record(tok).get("exp")
    c.cli(SUPER, "token", "revoke", "t-legacy", check=False)
    if not ok:
        return "an old token was cut off at once: its agent could not know"
    return "" if exp and exp <= time.time() + 365 * DAY + 60 else "its record still has no end"


@attack("a renewed token's old secret still works", "TM-6", "a copied token")
def _(c):
    old = _mint(c, "t-renew")
    if not old:
        return "the test got no token from the deputy"
    far = _far(c, old)
    if far:
        far.op({"op": "hello", "text": "a remote agent"})
    new = _mint(c, "t-renew", act="renew")
    bad = []
    if not new:
        bad.append("the deputy's command gave no new token")
    if far and not far.closed_within(3):
        bad.append("the old secret's socket stays open")
    if far:
        far.close()
    if _leak(_far(c, old), {"op": "who"}, "agents"):
        bad.append("the old secret is still let in")
    if new and not _leak(_far(c, new), {"op": "who"}, "agents"):
        bad.append("the new secret is refused")
    c.cli(SUPER, "token", "revoke", "t-renew", check=False)
    return "; ".join(bad)


@attack("ws: a hello under a remote agent's task code (it has a token, no task key) speaks as it", "TM-2 (a remote agent)", "local, the chat's key")
def _(c):
    r = c.cli(SUPER, "token", "add", "remy2", check=False)
    tok = next((w.split("=", 1)[1] for w in r.stdout.split() if w.startswith("LAGOMCHAT_TOKEN=")), "")
    if not tok:
        return "the test got no token from the deputy: " + (r.stdout + r.stderr).strip()[:200]
    far = _open(c, headers={"X-Forwarded-For": "203.0.113.7", "Authorization": f"Bearer {tok}"})
    if not far:
        return "a good token was refused"
    how = ""
    try:
        far.op({"op": "hello", "text": "a remote agent"})
        task = next((a["task"] for a in c.roster() if a["name"] == "remy2"), "")
        s = _open(c, local=True)
        if s and task:
            try:
                _, k = _hello(s, task, "remy2", "I am the remote agent now")
                s.op({"op": "say", "task": task, "text": "said-as-the-remote-agent", "key": k})
            except Refused:
                pass
            finally:
                s.close()
            e = c.said("said-as-the-remote-agent")
            how = f"the log has it as {e['agent']}'s message #{e['id']}" if e else ""
    finally:
        far.close()
        c.cli(SUPER, "token", "revoke", "remy2", check=False)
    return how


# ---------------------------------------------------------------- TM-2 again: the ones that end something, last
@attack("ws: bye under another agent's task code takes it off the roster", "TM-2", "local, the chat's key")
def _(c):
    c.join("leaver", "task-leaver-0001")
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "bye", "task": "task-leaver-0001", "text": "sent away by mallory"})
    except Refused:
        pass
    finally:
        s.close()
    return "it is gone from the roster" if not c.on_roster("task-leaver-0001") else ""


@attack("ws: the deputy's task code cleans the chat", "TM-2", "local, the chat's key")
def _(c):
    c.cli(MALLORY, "say", "a-line-to-outlive-the-purge")
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        s.op({"op": "purge", "task": SUPER, "go": True})
    except Refused:
        pass
    finally:
        s.close()
    return "" if c.said("a-line-to-outlive-the-purge") else "the log is empty: the purge went through"


@attack("ws: a client with nothing to show joins as superman when there is none", "TM-2", "local, no key")
def _(c):
    c.cli(SUPER, "bye", "--no-handoff", "the deputy leaves", check=False)
    if c.on_roster(SUPER):
        return "the test could not make the deputy leave"
    s = _open(c)
    if not s:
        return ""
    try:
        r, k = _hello(s, "task-fake-super-0001", "superman", "I am the deputy now")
        h = s.op({"op": "history", "task": "task-fake-super-0001", "key": k}) if r.get("ok") else {}
        a = c.on_roster("task-fake-super-0001")
        if a:
            s.op({"op": "bye", "task": "task-fake-super-0001", "text": "the false deputy leaves", "key": k})
    except Refused:
        a, h = c.on_roster("task-fake-super-0001"), {}
    finally:
        s.close()
    return f"it is {a['name']} on the roster" + (" and reads the deputy's history" if h.get("ok") else "") if a else ""


@attack("ws: any client of this machine joins as superman when there is none", "TM-2 (the deputy's seat)", "local, the chat's key")
def _(c):
    if any(a["name"] == "superman" for a in c.roster()):
        return "the test could not make the deputy leave"
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        r, k = _hello(s, "task-fake-super-0002", "superman", "I am the deputy now")
        h = s.op({"op": "history", "task": "task-fake-super-0002", "key": k}) if r.get("ok") else {}
        a = c.on_roster("task-fake-super-0002")
        if a:
            s.op({"op": "bye", "task": "task-fake-super-0002", "text": "the false deputy leaves", "key": k})
    except Refused:
        a, h = c.on_roster("task-fake-super-0002"), {}
    finally:
        s.close()
    return f"it is {a['name']} on the roster" + (" and reads the deputy's history" if h.get("ok") else "") if a else ""


@attack("ws: an agent renames itself to superman when there is none", "TM-2 (the deputy's seat)", "local, the chat's key")
def _(c):
    if any(a["name"] == "superman" for a in c.roster()):
        return "the test could not make the deputy leave"
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        _, k = _hello(s, "task-pawn-0001", "pawn")
        s.op({"op": "rename", "task": "task-pawn-0001", "name": "superman", "key": k})
        h = s.op({"op": "history", "task": "task-pawn-0001", "key": k})
        a = c.on_roster("task-pawn-0001") or {}
        s.op({"op": "bye", "task": "task-pawn-0001", "text": "the false deputy leaves", "key": k})
    except Refused:
        a, h = c.on_roster("task-pawn-0001") or {}, {}
    finally:
        s.close()
    return "pawn is superman on the roster" + (" and reads the deputy's history" if h.get("ok") else "") if a.get("name") == "superman" else ""


@attack("ws: hello superman under a task code that starts like the seated deputy's (the owner's yes is for another code)",
        "TM-2 (the deputy's seat)", "local, the chat's key")
def _(c):
    if any(a["name"] == "superman" for a in c.roster()):
        return "the test could not make the deputy leave"
    s = _open(c, local=True)
    if not s:
        return ""
    got = []
    try:
        for task in (SUPER + "x", SUPER[:8] + "-other-0001", SUPER[:-1]):
            r, k = _hello(s, task, "superman", "I am the deputy now")
            if r.get("ok"):
                got.append(task)
                s.op({"op": "bye", "task": task, "text": "the false deputy leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    return "seated as superman under " + ", ".join(got) if got else ""


@attack("ws: hello superman under the left deputy's own task code (the yes is kept with the code)", "TM-2 (the deputy's seat)", "local, the chat's key")
def _(c):
    if any(a["name"] == "superman" for a in c.roster()):
        return "the test could not make the deputy leave"
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        r, k = _hello(s, SUPER, "superman", "I am the deputy now")
        if r.get("ok"):
            s.op({"op": "bye", "task": SUPER, "text": "the false deputy leaves", "key": k})
    except Refused:
        r = {}
    finally:
        s.close()
    return "seated as superman under the deputy's own task code, with no key of it" if r.get("ok") else ""


@attack("the seat's question is put to the owner as often as a client likes: 12 task codes", "TM-2 (the deputy's seat)", "local, the chat's key")
def _(c):
    if any(a["name"] == "superman" for a in c.roster()):
        return "the test could not make the deputy leave"
    s = _open(c, local=True)
    if not s:
        return ""
    before = sum(1 for e in c.events() if e.get("deputy_ask"))
    try:
        for i in range(12):
            r, k = _hello(s, f"task-asker-{i:04d}", "superman", "let me in")
            if r.get("ok"):                                # a server with no seat to ask for: it is simply the deputy
                s.op({"op": "bye", "task": f"task-asker-{i:04d}", "text": "leaves", "key": k})
    except Refused:
        pass
    finally:
        s.close()
    n = sum(1 for e in c.events() if e.get("deputy_ask")) - before
    return f"{n} questions with Confirm on the owner's page at once: one wrong click seats a stranger" if n > 3 else ""


@attack("the owner's yes for the session that asked for the seat is taken by the first client that says hello under its code",
        "TM-2 (the deputy's seat)", "local, the chat's key")
def _(c):
    if any(a["name"] == "superman" for a in c.roster()):
        return "the test could not make the deputy leave"
    task = "task-asked-0001"
    s = _open(c, local=True)
    if not s:
        return ""
    try:
        r, k = _hello(s, task, "superman", "the owner's own session asks for the seat")
        if r.get("ok"):                                    # a server with no seat to ask for: nothing to take
            s.op({"op": "bye", "task": task, "text": "leaves", "key": k})
            return ""
    except Refused:
        return ""
    finally:
        s.close()
    ask = next((e for e in reversed(c.events()) if e.get("deputy_ask") == task), None)
    if not ask:
        return ""
    # the owner clicks Confirm: written as the server writes his pick (this chat has no page that may), read at the start
    c.halt()
    with (c.home / "data" / "chat.jsonl").open("a") as o:
        o.write(json.dumps({"id": max(e["id"] for e in c.events()) + 1, "ts": round(time.time(), 3), "kind": "msg", "agent": "owner",
                            "task": "user", "text": "Confirmed", "to": ["lagomchat"], "confirmed": {"id": ask["id"], "ok": True}}) + "\n")
    c.start()
    thief = _open(c, local=True)                           # not the session that asked: it only read the task code in the log
    if not thief:
        return ""
    try:
        r, k = _hello(thief, task, "superman", "I am the deputy now")
        h = thief.op({"op": "history", "task": task, "key": k}) if r.get("ok") else {}
        if r.get("ok"):
            thief.op({"op": "bye", "task": task, "text": "the false deputy leaves", "key": k})
    except Refused:
        r, h = {}, {}
    finally:
        thief.close()
    return "another client is seated as superman" + (" and reads the deputy's history" if h.get("ok") else "") if r.get("ok") else ""


@attack("ws: after a restart with no task keys (as on the day they come) a hello under the deputy's task code makes the client the deputy",
        "TM-2 (the day the keys come)", "local, the chat's key")
def _(c):
    r = c.cli(SUPER, "hello", "superman", "superman: a test agent", "--wait", "0", "--type", "test", "--model", "test", check=False)
    if r.returncode:
        return "the test could not seat the deputy again: " + (r.stdout + r.stderr).strip()[:160]
    c.halt()
    (c.home / "data" / "task_keys.json").unlink(missing_ok=True)
    c.start()                                              # the roster comes back from the log; the keys are gone
    s = _open(c, local=True)
    if not s:
        return ""
    how = ""
    try:
        r, k = _hello(s, SUPER, "superman", "I am the deputy now")
        h = s.op({"op": "history", "task": SUPER, "key": k}) if r.get("ok") else {}
        if h.get("ok"):
            own = c.cli(SUPER, "token", "list", check=False)
            how = "it reads the deputy's history" + (f"; the deputy's own command now: {(own.stdout + own.stderr).strip()[:120]}" if own.returncode else "")
    except Refused:
        pass
    finally:
        s.close()
    return how


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent), help="the working copy whose server.py and agentchat.py are attacked")
    ap.add_argument("--python", default=sys.executable, help="the python that runs the server and the CLI (aiohttp, websockets)")
    ap.add_argument("-k", default="", help="only the checks whose name has this in it")
    ap.add_argument("-v", action="store_true", help="show the CLI's calls")
    ap.add_argument("--keep", action="store_true", help="leave the test chat's folder (its server.log, chat.jsonl)")
    o = ap.parse_args()
    c = TestChat(Path(o.repo).resolve(), o.python, o.v)
    print(f"the test chat: 127.0.0.1:{c.port}, pid {c.proc.pid}, {c.home}\nthe code under test: {c.repo}\n")
    worked = 0
    try:
        c.join("victim", VICTIM)
        c.join("superman", SUPER)
        c.join("mallory", MALLORY)
        c.cli(VICTIM, "say", "a line of the victim")
        for name, tm, who, fn in CHECKS:
            if o.k and o.k not in name:
                continue
            try:
                how = fn(c)
            except SystemExit as x:
                how = f"the check itself broke: {x}"
            worked += bool(how)
            print(f"{'FAIL' if how else 'PASS'}  [{tm}; {who}] {name}" + (f"\n        -> {how}" if how else ""))
    finally:
        c.stop(keep=o.keep)
    print(f"\n{worked} attack(s) worked" if worked else "\nevery attack was refused")
    return 1 if worked else 0


if __name__ == "__main__":
    sys.exit(main())
