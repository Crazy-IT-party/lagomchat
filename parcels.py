"""LagomChat: the parcels widget's tracker (the owner, #21947). A tracking number of UPS, USPS, FedEx or DHL is looked up on the
carrier's own tracking page in a headless Chrome of the chat's machine (no API keys: the owner, #21949) - the JSON the page itself
fetches is read where there is one (UPS, FedEx, DHL), the page's text elsewhere (USPS). Only aiohttp, which the chat's server
already needs: Chrome is driven over its DevTools protocol.

    python3 parcels.py <number> [carrier]      a lookup from the command line, the result as JSON
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

import aiohttp

CARRIERS = ("ups", "usps", "fedex", "dhl")
NAMES = {"ups": "UPS", "usps": "USPS", "fedex": "FedEx", "dhl": "DHL"}
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
NUM = re.compile(r"[A-Z0-9]{8,40}")
PROFILE = Path(os.environ.get("LAGOMCHAT_DATA", Path(__file__).resolve().parent / "data")) / "parcels-chrome"


def clean(num: str) -> str:
    """a tracking number as typed or pasted: spaces and dashes out, capitals; a carrier's tracking link gives its number"""
    s = str(num or "").strip()
    m = re.search(r"(?:trackNums|tracknum|tLabels|trknbr|tracking-id|tracknumbers|trackingNumber|qtc_tLabels1)=([A-Za-z0-9 ,%-]+)", s)
    if m:
        s = m.group(1).split(",")[0].split("%2C")[0]
    elif m := re.search(r"/(?:tracking|track)/([A-Za-z0-9]{8,40})(?:[/?#,]|$)", s):   # tools.usps.com/tracking/<number> (the owner, #21957)
        s = m.group(1)
    return re.sub(r"[\s-]+", "", s).upper()


LINK = re.compile(r"https?://(?:[\w-]+\.)*(ups|usps|fedex|dhl)\.com/[^\s<>\"'`]*", re.I)


def links(text: str) -> list[tuple[str, str]]:
    """the parcels a message's text names by their carriers' tracking links (the owner, #21962): [(carrier, number)], code left out"""
    out = []
    for m in LINK.finditer(re.sub(r"```[\s\S]*?```|`[^`\n]+`", " ", str(text or ""))):
        c, n = m.group(1).lower(), clean(m.group(0).rstrip(".,;:!?)]}'\""))
        if NUM.fullmatch(n) and (c, n) not in out:
            out.append((c, n))
    return out


def guess(num: str) -> str:
    """the carrier of a tracking number by its form; '' when it may be anybody's"""
    if re.fullmatch(r"1Z[0-9A-Z]{16}", num) or re.fullmatch(r"(T\d{10}|K\d{10}|H\d{10})", num):
        return "ups"
    if re.fullmatch(r"(94|93|92|95|82|42\d{3,9}9[2-5])\d{18,30}", num) or re.fullmatch(r"[A-Z]{2}\d{9}US", num) or re.fullmatch(r"9[1-5]\d{20}", num):
        return "usps"
    if re.fullmatch(r"(JJD|JVGL|JD)\d{8,20}|GM\d{16,20}|[A-Z]{3}\d{7}|\d{10}", num):
        return "dhl"
    if re.fullmatch(r"\d{12}|\d{15}|96\d{20}|\d{20}", num):
        return "fedex"
    return ""


def url(carrier: str, num: str) -> str:
    """the carrier's own tracking page of the number: what the widget's link opens and what the tracker reads"""
    return {"ups": f"https://www.ups.com/track?loc=en_US&tracknum={num}&requester=ST/trackdetails",
            "usps": f"https://tools.usps.com/go/TrackConfirmAction?tLabels={num}",
            "fedex": f"https://www.fedex.com/fedextrack/?trknbr={num}",
            "dhl": f"https://www.dhl.com/us-en/home/tracking/tracking-express.html?submit=1&tracking-id={num}"}[carrier]


# the JSON a page fetches that has the status in it
WANT = {"ups": "/track/api/track/getstatus", "fedex": "/track/v2/shipments", "dhl": "/utapi?", "usps": ""}
HOME = {"usps": "https://www.usps.com/"}         # a page opened first: its cookies let the tracking page in (USPS's bot guard)


def _chrome() -> str:
    for p in (os.environ.get("LAGOMCHAT_CHROME", ""), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              *(shutil.which(n) or "" for n in ("google-chrome", "chromium", "chromium-browser"))):
        if p and os.access(p, os.X_OK):
            return p
    return ""


class _Cdp:
    """one page of a headless Chrome over its DevTools protocol: commands, and the events kept for the one who waits"""

    def __init__(self, ws):
        self.ws, self.n, self.wait, self.events = ws, 0, {}, []
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                break
            m = json.loads(msg.data)
            if "id" in m and m["id"] in self.wait:
                self.wait.pop(m["id"]).set_result(m)
            elif "method" in m:
                self.events.append(m)
        for f in self.wait.values():
            if not f.done():
                f.set_exception(ConnectionError("chrome is gone"))

    async def call(self, method: str, sid: str = "", **params) -> dict:
        self.n += 1
        f = asyncio.get_running_loop().create_future()
        self.wait[self.n] = f
        await self.ws.send_str(json.dumps({"id": self.n, "method": method, "params": params, **({"sessionId": sid} if sid else {})}))
        m = await asyncio.wait_for(f, 30)
        if "error" in m:
            raise RuntimeError(f"{method}: {m['error'].get('message')}")
        return m.get("result", {})


async def _look(carrier: str, num: str, timeout: float = 60) -> tuple[list[tuple[str, str]], str]:
    """open the carrier's tracking page of the number: (the JSON bodies the page fetched that hold the status, the page's text)"""
    exe = _chrome()
    if not exe:
        raise RuntimeError("no Chrome on this machine")
    PROFILE.mkdir(parents=True, exist_ok=True)
    port_file = PROFILE / "DevToolsActivePort"
    port_file.unlink(missing_ok=True)
    pr = await asyncio.create_subprocess_exec(
        exe, "--headless=new", f"--user-data-dir={PROFILE}", "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check",
        "--disable-extensions", "--disable-gpu", "--mute-audio", "--window-size=1280,900", "--disable-blink-features=AutomationControlled",
        f"--user-agent={UA}", "--lang=en-US", "about:blank", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        for _ in range(100):
            if port_file.exists() and len(lines := port_file.read_text().split("\n")) >= 2 and lines[1]:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("chrome did not start")
        async with aiohttp.ClientSession() as http, http.ws_connect(f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}", max_msg_size=64 << 20) as ws:
            cdp = _Cdp(ws)
            tid = (await cdp.call("Target.createTarget", url="about:blank"))["targetId"]
            sid = (await cdp.call("Target.attachToTarget", targetId=tid, flatten=True))["sessionId"]
            await cdp.call("Network.enable", sid)
            await cdp.call("Page.enable", sid)
            await cdp.call("Page.addScriptToEvaluateOnNewDocument", sid,
                           source="Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")
            want, bodies, seen = WANT[carrier], [], set()
            for i, u in enumerate([*([HOME[carrier]] if carrier in HOME else []), url(carrier, num)]):
                await cdp.call("Page.navigate", sid, url=u)
                t0, last = time.time(), ""
                while time.time() - t0 < timeout:
                    await asyncio.sleep(1)
                    for ev in [e for e in cdp.events if e.get("method") == "Network.loadingFinished" and e["params"]["requestId"] not in seen]:
                        seen.add(ev["params"]["requestId"])
                    for ev in [e for e in cdp.events if e.get("method") == "Network.responseReceived"]:
                        r, rid = ev["params"]["response"], ev["params"]["requestId"]
                        if want and want in r["url"].lower() and r.get("status") == 200 and rid in seen and rid not in {b[0] for b in bodies}:
                            try:
                                b = await cdp.call("Network.getResponseBody", sid, requestId=rid)
                                bodies.append((rid, b.get("body", "")))
                            except RuntimeError:
                                pass
                    if i == 0 and carrier in HOME and time.time() - t0 > 6:
                        break                                    # the home page has given its cookies
                    if bodies and want:
                        break
                    txt = (await cdp.call("Runtime.evaluate", sid, expression="document.body ? document.body.innerText : ''", returnByValue=True)
                           ).get("result", {}).get("value", "")
                    if not want and txt and txt == last and time.time() - t0 > 8:
                        break                                    # a page without JSON: its text has stopped changing
                    last = txt
            txt = (await cdp.call("Runtime.evaluate", sid, expression=_USPS_JS if carrier == "usps" else "document.body ? document.body.innerText : ''",
                                  returnByValue=True)).get("result", {}).get("value", "")
            cdp.reader.cancel()
            return [b for _, b in bodies], txt if isinstance(txt, str) else json.dumps(txt)
    finally:
        if pr.returncode is None:
            try:
                pr.kill()
            except ProcessLookupError:
                pass
            await pr.wait()


# USPS's page has no JSON of its own: its status and steps are read from the page's parts, the text as it is when they are missing
_USPS_JS = r"""(() => {
  const q = (el, s) => { const x = el.querySelector(s); return x ? x.innerText.replace(/\s+/g, ' ').trim() : ''; };
  const steps = [...document.querySelectorAll('.tb-step')].filter(s => !s.classList.contains('toggle-history-container')).map(s => ({
    what: q(s, '.tb-status-detail') || q(s, '.tb-status'), where: q(s, '.tb-location'), when: q(s, '.tb-date') }));
  return JSON.stringify({ status: q(document, '.tb-status') || q(document, '.current-step .tb-status-detail'),
    detail: q(document, '.tb-status-detail'), eta: q(document, '.expected_delivery') || q(document, '.eta_snip') || q(document, '.day'),
    banner: q(document, '.red-banner') || q(document, '.banner-content'), steps, text: (document.body ? document.body.innerText : '').slice(0, 4000) });
})()"""


def _s(x) -> str:
    return re.sub(r"\s+", " ", str(x or "")).strip()


def _where(*parts) -> str:
    return ", ".join(p for p in (_s(x) for x in parts) if p and p.lower() not in ("none", "null"))


def _ups(bodies: list[str], num: str) -> dict:
    for b in bodies:
        try:
            d = json.loads(b)
        except ValueError:
            continue
        for t in d.get("trackDetails") or []:
            if t.get("errorCode") or not t.get("packageStatus"):
                if t.get("errorText"):
                    return {"err": _s(t["errorText"])}
                continue
            ev = [{"what": _s(a.get("activityScan")), "where": _s(a.get("location")), "when": _s(f'{a.get("date", "")} {a.get("time", "")}')}
                  for a in t.get("shipmentProgressActivities") or [] if a.get("activityScan")]
            if not ev:
                ev = [{"what": _s(m.get("name")), "where": _s(m.get("location")), "when": _s(f'{m.get("date", "")} {m.get("time", "")}')}
                      for m in reversed(t.get("milestones") or []) if m.get("isCompleted")]
            sd, day = t.get("scheduledDeliveryDateDetail") or {}, (t.get("scheduledDeliveryDayCMSKey") or "").split(".")[-1].title()
            eta = _s(f'{day} {(sd.get("monthCMSKey") or "").split(".")[-1].title()} {sd.get("dayNum", "")}') if sd else _s(t.get("scheduledDeliveryDate"))
            if eta and t.get("packageStatusTime"):
                eta += f', {_s(t["packageStatusTime"])}'
            dd = t.get("deliveredDateDetail") or {}
            done = t.get("isDelivered") is True or (t.get("packageStatusType") or "").upper() == "D"
            return {"status": _s(t["packageStatus"]), "events": ev[:30], "eta": "" if done else eta, "done": done,
                    "dlv": _s(f'{(t.get("deliveredDayCMSKey") or "").split(".")[-1].title()} {(dd.get("monthCMSKey") or "").split(".")[-1].title()} {dd.get("dayNum", "")}, {t.get("packageStatusTime") or ""}').strip(", ") if done else ""}
    return {}


def _fedex(bodies: list[str], num: str) -> dict:
    for b in bodies:
        try:
            d = json.loads(b)
        except ValueError:
            continue
        for p in (d.get("output") or {}).get("packages") or []:
            if p.get("errorList") and any(e.get("code") not in (None, "", "0") for e in p["errorList"]) and not p.get("keyStatus"):
                return {"err": _s(next((e.get("message") for e in p["errorList"] if e.get("message")), "not found"))}
            st = _s(p.get("keyStatus") or p.get("mainStatus") or (p.get("statusWithDetails") or ""))
            if not st:
                continue
            ev = [{"what": _s(e.get("status") or e.get("statusExceptionDesc")), "where": _s(e.get("scanLocation")), "when": _s(f'{e.get("date", "")} {e.get("time", "")}')}
                  for e in p.get("scanEventList") or [] if e.get("status")]
            done = p.get("isDelivered") is True or (p.get("keyStatusCD") or "").upper() == "DL"
            eta = _s(p.get("displayEstDeliveryDateTime") or p.get("displayEstDeliveryDt") or p.get("estDeliveryDt") or p.get("displayStdTransitDate"))
            return {"status": st, "events": ev[:30], "eta": "" if done else eta, "done": done,
                    "dlv": _s(p.get("displayActDeliveryDateTime") or p.get("displayActDeliveryDt")) if done else ""}
    return {}


def _dhl(bodies: list[str], num: str) -> dict:
    for b in bodies:
        try:
            d = json.loads(b)
        except ValueError:
            continue
        sh = d.get("shipments") or []
        # a number may be the id of one shipment and a reference of others (#21947: a test number gave three)
        s = next((x for x in sh if _s(x.get("id")).upper() == num), None) or (sh[0] if len(sh) == 1 else None)
        if not s:
            if d.get("title") or d.get("detail"):
                return {"err": _s(d.get("detail") or d.get("title"))}
            continue
        st = s.get("status") or {}
        loc = lambda x: _where(((x.get("location") or {}).get("address") or {}).get("addressLocality"), ((x.get("location") or {}).get("address") or {}).get("countryCode"))
        ev = [{"what": _s(e.get("description") or e.get("status")), "where": loc(e), "when": _s(e.get("timestamp")).replace("T", " ")[:16]} for e in s.get("events") or []]
        done = (st.get("statusCode") or "") == "delivered"
        return {"status": _s(st.get("description") or st.get("status") or st.get("statusCode")), "events": ev[:30],
                "eta": "" if done else _s(s.get("estimatedTimeOfDelivery")).replace("T00:00:00", "").replace("T", " ")[:16], "done": done,
                "dlv": _s(st.get("timestamp")).replace("T", " ")[:16] if done else ""}
    return {}


def _usps(txt: str, num: str) -> dict:
    try:
        d = json.loads(txt)
    except ValueError:
        return {}
    text = d.get("text") or ""
    if "Tracking Not Available" in text or "Status Not Available" in text:
        return {"err": "Tracking not available"}
    ev = [s for s in d.get("steps") or [] if s.get("what")]
    st = _s(d.get("status")) or (ev[0]["what"] if ev else "")
    if not st:
        return {}
    done = st.lower().startswith("delivered")
    return {"status": st, "events": ev[:30], "eta": "" if done else _s(d.get("eta")), "done": done, "dlv": ev[0]["when"] if done and ev else ""}


async def track(carrier: str, num: str) -> dict:
    """the status of a parcel now: {status, events: [{what, where, when}], eta, done, dlv} or {err}"""
    num = clean(num)
    if carrier not in CARRIERS or not NUM.fullmatch(num):
        return {"err": "bad number"}
    try:
        bodies, txt = await _look(carrier, num)
    except (OSError, RuntimeError, asyncio.TimeoutError, aiohttp.ClientError) as x:
        return {"err": f"{type(x).__name__}: {x}"[:200]}
    out = {"ups": _ups, "fedex": _fedex, "dhl": _dhl}[carrier](bodies, num) if carrier != "usps" else _usps(txt, num)
    if not out:
        low = txt.lower()
        if any(w in low for w in ("can’t find", "can't find", "could not locate", "not found", "unable to find", "no results")):
            return {"err": "Not found"}
        return {"err": "The page said nothing about it"}
    if out.get("events"):
        out["where"], out["when"] = out["events"][0].get("where", ""), out["events"][0].get("when", "")
    return out


if __name__ == "__main__":
    n = clean(sys.argv[1])
    c = sys.argv[2] if len(sys.argv) > 2 else guess(n)
    print(json.dumps({"carrier": c, "num": n, "url": url(c, n) if c else "", **(asyncio.run(track(c, n)) if c else {"err": "carrier unknown"})},
                     ensure_ascii=False, indent=1))
