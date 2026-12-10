#!/usr/bin/env python3
"""Live translation by voice for LagomChat (the owner, #5107): a translated phrase in, its sound out, in our own model.

    vtts_server.py PORT

POST /say {"text", "lang": en|de|ru|uk, "g": m|f}  (Authorization: Bearer <~/.config/vtts/token>) -> audio/wav
GET  /health -> {"ok", "ready"}
Speaks with the VoxCPM2 worker of voiceclone (127.0.0.1:8123) in a fixed voice per gender (vt/<lang>-<g>.wav, else vt/<g>.wav),
the reference giving only the timbre. Only text comes in; the worker's paths never leave this machine.
"""
import hmac
import json
import os
import sys
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8124
VOX = "http://127.0.0.1:8123"
HERE = Path(__file__).resolve().parent
REFS = HERE / "vt"
TMP = Path("/tmp/vtts")
TOKEN = (Path.home() / ".config" / "vtts" / "token").read_text().strip()
LANGS = {"en", "de", "ru", "uk"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def ref(lang, g):
    for f in (REFS / f"{lang}-{g}.wav", REFS / f"{g}.wav"):
        if f.is_file():
            return f
    return None


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path != "/health":
            return self._json(404, {"ok": False})
        try:
            with urllib.request.urlopen(VOX + "/health", timeout=2) as r:
                ready = bool(json.load(r).get("ready"))
        except OSError:
            ready = False
        self._json(200, {"ok": True, "ready": ready})

    def do_POST(self):
        if self.path != "/say":
            return self._json(404, {"ok": False})
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {TOKEN}".encode()):
            return self._json(401, {"ok": False, "error": "token"})
        try:
            n = int(self.headers.get("content-length") or 0)
            q = json.loads(self.rfile.read(min(n, 65536)) or b"{}")
            text, lang, g = str(q.get("text") or "").strip()[:600], q.get("lang"), "f" if q.get("g") == "f" else "m"
        except (ValueError, TypeError):
            return self._json(400, {"ok": False, "error": "bad request"})
        r = ref(lang, g) if lang in LANGS else None    # a language of the list before it makes a path
        if not text or not r:
            return self._json(400, {"ok": False, "error": "text, lang or voice"})
        TMP.mkdir(exist_ok=True)
        out = TMP / f"{uuid.uuid4().hex}.wav"
        t0 = time.time()
        try:
            body = json.dumps({"ref_wav": str(r), "ref_text": "", "text": text, "seed": 42, "variant": "ref", "out": str(out)}).encode()
            with urllib.request.urlopen(urllib.request.Request(VOX + "/tts", body, {"Content-Type": "application/json"}), timeout=60) as x:
                d = json.load(x)
            wav = out.read_bytes() if d.get("ok") else b""
        except (OSError, ValueError) as e:
            log(f"vox: {type(e).__name__}: {e}")
            wav = b""
        finally:
            out.unlink(missing_ok=True)
        if not wav:
            return self._json(502, {"ok": False, "error": "the voice model did not answer"})
        log(f"{lang}-{g} {len(text)} chars in {time.time() - t0:.1f}s")
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(wav)))
        self.end_headers()
        self.wfile.write(wav)


if __name__ == "__main__":
    log(f"listening 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
