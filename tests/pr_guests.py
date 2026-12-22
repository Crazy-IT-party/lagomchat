#!/usr/bin/env python3
"""The PR viewer for the chat's guests (the owner, #5822; threat model TM-4): what is named to them in the chat opens, with the
comments both ways and superman's guide, and nothing else of what this machine's gh sign-in can read does.

    <python with aiohttp and websockets> tests/pr_guests.py [--repo <working copy under test>] [--serve]

A throwaway chat with its sign-in on (attack_tm.TestChat) and a gh of its own that answers as GitHub does: nothing goes to the
real one. --serve: leaves it running for a browser, prints the port and the two cookies, stops at Enter."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from websockets.sync.client import connect

from attack_tm import SUPER, VICTIM, TestChat

HEAD, BASE = "a" * 40, "b" * 40
FAKE_GH = f'''#!{sys.executable}
import json, sys
a = sys.argv[1:]
open(__file__ + ".log", "a").write(" ".join(a) + "\\n")
DIFF = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,4 @@ top
 one
-two
+TWO
+three
 four
diff --git a/docs/x.md b/docs/x.md
--- a/docs/x.md
+++ b/docs/x.md
@@ -1,1 +1,2 @@
 hello
+world
"""
if a[:2] == ["pr", "view"]:
    print(json.dumps(dict(number=int(a[2]), title="A pull request", url=f"https://github.com/{{a[4]}}/pull/{{a[2]}}", state="OPEN", isDraft=False,
        author=dict(login="ann"), headRefName="feat", baseRefName="main", headRefOid="{HEAD}", baseRefOid="{BASE}", additions=3, deletions=1,
        changedFiles=2, reviewDecision="", statusCheckRollup=[])))
elif a[:2] == ["pr", "diff"]:
    print(DIFF, end="")
elif a[0] == "api" and "--jq" in a:
    print("public" if a[1].startswith("repos/open/") else "private")
elif a[0] == "api" and any("/contents/" in x for x in a):
    print("one\\nTWO\\nthree\\nfour\\nfive")
else:
    sys.exit(1)
'''


class PrChat(TestChat):
    def start(self) -> None:
        conf = self.home / "conf"
        gh = self.home / "gh"
        if not gh.exists():
            gh.write_text(FAKE_GH)
            gh.chmod(0o755)
            (conf / "auth_on").write_text("")
            (conf / "signin.json").write_text('{"mode": "oauth"}')
            (conf / "owner_email").write_text("owner@example.com\n")
            (conf / "allow.json").write_text('{"google_domains": [], "google_emails": ["ann@example.com", "bob@example.com"]}')
            self.env |= {"LAGOMCHAT_GH": str(gh), "LAGOMCHAT_AUTH": "1"}
        super().start()

    def cookie(self, em: str) -> str:
        code = "import auth,sys; print(auth.COOKIE + '=' + auth.make_token({'sid': auth.email_sid(sys.argv[1]), 'name': sys.argv[1].split('@')[0], 'em': sys.argv[1]}))"
        return subprocess.run([self.py, "-c", code, em], env=self.env, cwd=self.repo, capture_output=True, text=True, check=True).stdout.strip()

    def api(self, who: str, what: str, pr: str, body: dict | None = None, **q) -> dict:
        r, n = pr.split("#")
        u = f"http://127.0.0.1:{self.port}/api/pr{what}?" + urllib.parse.urlencode({"r": r, "n": n, **q})
        rq = urllib.request.Request(u, None if body is None else json.dumps(body).encode(), {"Cookie": who, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(rq, timeout=20) as x:
                return json.loads(x.read())
        except urllib.error.HTTPError as x:
            return {"ok": False, "error": f"HTTP {x.code}"}

    def page(self, who: str):
        self.cms = [*getattr(self, "cms", []), connect(f"ws://127.0.0.1:{self.port}/watch", additional_headers={"Cookie": who}, max_size=2 ** 24)]
        w = self.cms[-1].__enter__()                        # lives as long as the test (as in attack_tm.Sock)
        w.recv(timeout=5)
        return w

    def say(self, page, text: str) -> int:
        page.send(json.dumps({"say": text}))
        end = time.time() + 5
        while time.time() < end:
            e = self.said(text)
            if e:
                return e["id"]
            time.sleep(0.05)
        raise SystemExit(f"not said: {text}")


def frames(w, typ: str, wait: float = 1.5) -> list[dict]:
    out, end = [], time.time() + wait
    while time.time() < end:
        try:
            m = json.loads(w.recv(timeout=max(0.05, end - time.time())))
        except TimeoutError:
            break
        if m.get("type") == typ:
            out.append(m)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--serve", action="store_true")
    a = ap.parse_args()
    c, bad = PrChat(a.repo.resolve(), sys.executable, False), []

    def check(name: str, ok: bool, got="") -> None:
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   {str(got)[:300]}"), flush=True)
        if not ok:
            bad.append(name)
    try:
        own, ann, bob = c.cookie("owner@example.com"), c.cookie("ann@example.com"), c.cookie("bob@example.com")
        op = c.page(own)
        c.say(op, "before the guests: acme/secret#1")
        gp, bp = c.page(ann), c.page(bob)                       # let in here: what was said before is not theirs
        c.join("builder", VICTIM)
        c.cli(VICTIM, "say", "the change is ready: https://github.com/acme/secret/pull/7")
        opened = lambda who, pr: [bool(c.api(who, w, pr).get("ok")) for w in ("", "/diff", "/comments", "/review")]
        check("a guest sees the pull request an agent named: card, changes, comments, review", all(opened(ann, "acme/secret#7")), opened(ann, "acme/secret#7"))
        check("in another case of the letters too", c.api(ann, "", "Acme/Secret#7").get("ok"))
        c.say(op, "and look at acme/secret#8")
        check("a guest sees the one the owner named", all(opened(ann, "acme/secret#8")))
        check("the owner sees any", c.api(own, "", "acme/other#3").get("ok"))

        l = c.api(ann, "/comments", "acme/secret#7", {"path": "src/app.py", "line": 2, "side": "new", "text": "why upper case?", "code": "TWO"})
        cid = (l.get("comments") or [{}])[-1].get("id", "")
        check("a guest comments a line", bool(cid), l)
        check("... the owner's page and another guest's get it live", bool(frames(op, "prc")) and bool(frames(bp, "prc")))
        check("... and it is there for the owner later", [x["text"] for x in c.api(own, "/comments", "acme/secret#7").get("comments", [])] == ["why upper case?"])
        r = c.api(ann, "/comments", "acme/secret#7", {"gh": cid, "sha": HEAD})
        check("a guest's comment does not go to GitHub by a guest", not r.get("ok"), r)
        c.api(own, "/comments", "acme/secret#7", {"path": "src/app.py", "line": 3, "side": "new", "text": "the owner's answer", "code": "three"})
        check("the guest gets the owner's comment live and later", bool(frames(gp, "prc")) and
              "the owner's answer" in [x["text"] for x in c.api(ann, "/comments", "acme/secret#7").get("comments", [])])
        r = c.api(bob, "/comments", "acme/secret#7", {"del": cid})
        check("another guest does not delete it", not r.get("ok"), r)

        c.join("superman", SUPER)
        g = c.home / "guide.json"
        g.write_text(json.dumps({"summary": "What it changes", "files": [{"path": "src/app.py", "about": "the app"}, {"path": "docs/x.md", "about": "the text"}],
                                 "groups": [{"title": "First the docs", "files": ["docs/x.md"]}, {"title": "Then the code", "files": ["src/app.py"]}],
                                 "crucial": [{"path": "src/app.py", "line": 2, "why": "a new value"}], "head": HEAD}))
        c.cli(SUPER, "pr-guide", "acme/secret#7", str(g))
        check("superman's guide comes to the guest's page", any((m.get("guide") or {}).get("summary") for m in frames(gp, "prg")))
        gd = c.api(ann, "/review", "acme/secret#7").get("guide") or {}
        check("... with the overview and the order", gd.get("summary") == "What it changes" and [x["files"] for x in gd.get("groups", [])] == [["docs/x.md"], ["src/app.py"]], gd)

        f = lambda who, path: c.api(who, "/file", "acme/secret#7", sha=HEAD, path=path).get("ok")
        check("a guest opens a changed file whole", bool(f(ann, "src/app.py")))
        # ---- what must stay shut
        check("no other file of the private repository for a guest", not f(ann, "config/secrets.yml"))
        check("... the owner opens it", bool(f(own, "config/secrets.yml")))
        check("not one never named here", not any(opened(ann, "acme/secret#99")))
        check("not one named before the guest came", not any(opened(ann, "acme/secret#1")))
        c.say(gp, "show me acme/vault#5")
        check("a guest's own link opens no private one", not any(opened(ann, "acme/vault#5")))
        c.cli(VICTIM, "say", "I can not show you acme/vault#5")
        check("... nor an agent's answer that repeats it", not any(opened(ann, "acme/vault#5")))
        i = c.say(gp, "and acme/vault#6 ?")
        c.cli(VICTIM, "say", "no: acme/vault#6 is closed")
        gp.send(json.dumps({"edit": i, "text": "never mind"}))
        time.sleep(0.5)
        check("... nor when the guest takes the words back", not any(opened(ann, "acme/vault#6")))
        c.api(own, "/comments", "acme/vault#5", {"path": "src/app.py", "line": 2, "side": "new", "text": "between us", "code": ""})
        check("the comments on one a guest may not see do not go to their page", not frames(gp, "prc"))
        c.say(op, "fine, here: acme/vault#5")
        check("the owner names it: open", all(opened(ann, "acme/vault#5")))
        c.cli(VICTIM, "say", "```\nacme/secret#55\n```")
        check("one in a block of code has no card and opens nothing", not any(opened(ann, "acme/secret#55")))
        c.say(gp, "a public one: https://github.com/open/lib/pull/4")
        check("a guest's link to a public one opens", all(opened(ann, "open/lib#4")))
        i = c.say(op, "by mistake: acme/secret#30")
        was = c.api(ann, "", "acme/secret#30").get("ok")
        op.send(json.dumps({"del": i}))
        time.sleep(0.5)
        check("the owner deletes the message: shut again", was and not any(opened(ann, "acme/secret#30")))
        c.restart()
        check("the same after a restart", all(opened(ann, "acme/secret#7")) and not any(opened(ann, "acme/vault#6")) and not any(opened(ann, "acme/secret#1"))
              and not any(opened(ann, "acme/secret#30")))
        check("nobody signed in: nothing", not c.api("", "", "acme/secret#7").get("ok"))
        sent = [x for x in (c.home / "gh.log").read_text().splitlines() if "body=" in x]
        check("nothing was sent to GitHub", not sent, sent)
        if a.serve:
            print(json.dumps({"port": c.port, "owner": own, "guest": ann}), flush=True)
            sys.stdin.readline()
    finally:
        c.stop()
    print(f"{len(bad)} failed" if bad else "all passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
