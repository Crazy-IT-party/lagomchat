"""LagomChat: the flights widget's tracker (the owner, #4842), the parcels' twin. A flight number (UA1, SU 100, a FlightAware or
Flightradar24 link) and its day are looked up on the flight's page of FlightAware: the page carries its data as JSON
(trackpollBootstrap) - the airports, the gates and terminals, the times scheduled / expected / actual, the aircraft - and plain
HTTP gets it, no API key and no Chrome. The page lists the flights of that number from about ten days back to two ahead.

    python3 flights.py <flight> [YYYY-MM-DD]      a lookup from the command line, the result as JSON
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiohttp

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
IDENT = re.compile(r"([A-Z][A-Z0-9]|[0-9][A-Z])([A-Z]?)(\d{1,4})([A-Z]?)")    # IATA (2) or ICAO (3) airline code, the number
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def clean(s: str) -> str:
    """a flight number as typed or pasted - 'ua 001', 'UAL1', a FlightAware or Flightradar24 link - as FlightAware takes it: 'UA1';
    '' when it is not one"""
    s = str(s or "").strip()
    if m := re.search(r"flightaware\.com/live/flight/([A-Za-z0-9]{3,8})", s, re.I) or re.search(r"flightradar24\.com/data/flights/([A-Za-z0-9-]{3,10})", s, re.I):
        s = m.group(1)
    s = re.sub(r"[\s-]+", "", s).upper()
    m = IDENT.fullmatch(s)
    return f"{m.group(1)}{m.group(2)}{int(m.group(3))}{m.group(4)}" if m else ""


LINK = re.compile(r"https?://(?:[\w-]+\.)*(?:flightaware\.com/live/flight|flightradar24\.com/data/flights)/[A-Za-z0-9-]{3,10}[^\s<>\"'`]*", re.I)


def links(text: str) -> list[tuple[str, str]]:
    """the flights a message's text names by their FlightAware / Flightradar24 links: [(number, day or '')], code left out. A
    FlightAware link of one flight (.../history/20261205/...) gives its day (the origin's)"""
    out = []
    for m in LINK.finditer(re.sub(r"```[\s\S]*?```|`[^`\n]+`", " ", str(text or ""))):
        u = m.group(0).rstrip(".,;:!?)]}'\"")
        n, d = clean(u), re.search(r"/history/(\d{4})(\d{2})(\d{2})/", u)
        if n and (n, d and f"{d[1]}-{d[2]}-{d[3]}" or "") not in out:
            out.append((n, d and f"{d[1]}-{d[2]}-{d[3]}" or ""))
    return out


def url(num: str) -> str:
    """the flight's page: what the widget's link opens and what the tracker reads"""
    return f"https://www.flightaware.com/live/flight/{num}"


def _tz(ap: dict) -> ZoneInfo:
    try:
        return ZoneInfo(str(ap.get("TZ") or "UTC").lstrip(":"))
    except Exception:
        return ZoneInfo("UTC")


def _day(f: dict) -> str:
    """the flight's day: its scheduled departure from the gate, in the origin's time"""
    t = (f.get("gateDepartureTimes") or {}).get("scheduled") or (f.get("takeoffTimes") or {}).get("scheduled")
    return datetime.fromtimestamp(t, _tz(f.get("origin") or {})).strftime("%Y-%m-%d") if t else ""


def _ap(a: dict) -> dict:
    a = a or {}
    return {"code": a.get("iata") or a.get("altIdent") or a.get("icao") or "", "name": a.get("friendlyName") or "", "city": a.get("friendlyLocation") or "",
            "tz": str(a.get("TZ") or "UTC").lstrip(":"), "gate": a.get("gate") or "", "term": a.get("terminal") or ""}


def _t(x: dict | None) -> dict:
    return {k: (x or {}).get(k) for k in ("scheduled", "estimated", "actual")}


def _best(t: dict) -> int | None:
    return t.get("actual") or t.get("estimated") or t.get("scheduled")


def status(st: dict) -> str:
    """the flight's state in a few English words: the chat's line when it changes (the page says it in its own language)"""
    ph, late = st.get("phase"), st.get("late") or 0
    return {"cancelled": "Cancelled", "diverted": "Diverted", "arrived": "Arrived", "landed": "Landed", "air": "In the air",
            "taxi": "Left the gate"}.get(ph) or (f"Delayed {late} min" if late >= 15 else "On time" if ph == "sched" else "Not in the schedule yet")


def _out(f: dict, main: dict | None) -> dict:
    """what the widget shows of one flight"""
    m = main or {}
    dep, off, on, arr = _t(f.get("gateDepartureTimes")), _t(f.get("takeoffTimes")), _t(f.get("landingTimes")), _t(f.get("gateArrivalTimes"))
    ph = ("cancelled" if f.get("cancelled") else "diverted" if f.get("diverted") else "arrived" if arr["actual"] or (f.get("flightStatus") == "arrived" and not on["actual"])
          else "landed" if on["actual"] else "air" if off["actual"] or f.get("flightStatus") == "airborne" else "taxi" if dep["actual"] else "sched")
    late = round(((dep["actual"] or dep["estimated"] or 0) - (dep["scheduled"] or 0)) / 60) if dep["scheduled"] and (dep["actual"] or dep["estimated"]) else 0
    al, dist = m.get("airline") or {}, m.get("distance") or {}
    st = {"ident": f.get("displayIdent") or "", "iata": m.get("iataIdent") or "", "airline": al.get("shortName") or al.get("fullName") or "",
          "from": _ap(f.get("origin")), "to": _ap(f.get("destination")), "dep": dep, "off": off, "on": on, "arr": arr,
          "plane": (m.get("aircraft") or {}).get("friendlyType") or f.get("aircraftTypeFriendly") or f.get("aircraftType") or "",
          "phase": ph, "late": max(0, late), "done": ph in ("arrived", "cancelled", "diverted"), "day": _day(f),
          "link": _link((f.get("links") or {}).get("permanent") or f.get("permaLink") or "")}
    if ph == "air" and dist.get("elapsed") is not None and dist.get("remaining") is not None and dist["elapsed"] + dist["remaining"] > 0:
        st["pct"] = round(100 * dist["elapsed"] / (dist["elapsed"] + dist["remaining"]))
    st["status"] = status(st)
    return st


def _link(path: str) -> str:
    """the flight's page on FlightAware from the path its JSON gives; a path that is not one of the site (//host, @host) is none"""
    return "https://www.flightaware.com" + path if re.fullmatch(r"/[A-Za-z0-9/_.%-]+", path or "") and not path.startswith("//") else ""


def pick(d: dict, day: str) -> dict:
    """the flight of the day asked for (the origin's date) out of the page's data; no day: the one the page shows first - the one
    flying or the next one. {} when there is none"""
    fl = next(iter((d.get("flights") or {}).values()), None)
    if not fl:
        return {}
    log = [x for x in (fl.get("activityLog") or {}).get("flights") or [] if isinstance(x, dict)]
    if not day:
        return _out(fl, fl)
    f = next((x for x in log if _day(x) == day), None)
    if not f:
        return {}
    return _out(f, fl if f.get("flightId") == fl.get("flightId") else {**fl, "aircraft": None, "distance": None})


SEARCH = "https://www.flightaware.com/ajax/ignoreall/omnisearch/flight.rvt"


async def _ident(http: aiohttp.ClientSession, num: str) -> str:
    """FlightAware's own name of the flight: the airline's ICAO code, 'UA1' -> 'UAL1' (its page takes no IATA code: 'LH400' there is
    a private plane). Its search knows them; a number with three letters is one already. '' when nobody flies it"""
    m = IDENT.fullmatch(num)
    if m and m.group(2):
        return num
    async with http.get(SEARCH, params={"v": "50", "locale": "en_US", "searchterm": num, "q": num}) as r:
        try:
            d = json.loads(await r.text()) if r.status == 200 else {}
        except ValueError:
            d = {}
    tail = f"{int(m.group(3))}{m.group(4)}" if m else ""
    for x in d.get("data") or [] if isinstance(d, dict) else []:
        i = str(x.get("ident") or "")
        if tail and not x.get("might_be_a_tail") and re.fullmatch(r"[A-Z]{3}" + tail, i):
            return i
    return ""


async def track(num: str, day: str = "", fa: str = "") -> dict:
    """the state of a flight now: {status, phase, late, from, to, dep, off, on, arr, fa: FlightAware's name of it, ...} or {err};
    {err, later: True} when the day is still beyond the schedule the page lists (two days ahead). fa: the name found before"""
    num = clean(num)
    if not num:
        return {"err": "Not a flight number"}
    if day and not DAY.fullmatch(day):
        return {"err": "bad day"}
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=aiohttp.ClientTimeout(total=30)) as http:
            fa = fa if clean(fa) == fa and fa else await _ident(http, num)
            if not fa:
                return {"err": "Not found"}
            async with http.get(url(fa)) as r:
                if r.status != 200:
                    return {"err": f"FlightAware: HTTP {r.status}"}
                html = await r.text()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as x:
        return {"err": f"{type(x).__name__}: {x}"[:200]}
    i = html.find("trackpollBootstrap = ")
    if i < 0:
        return {"err": "Not found"}
    try:
        d, _ = json.JSONDecoder().raw_decode(html[i + len("trackpollBootstrap = "):])
    except ValueError:
        return {"err": "The page said nothing about it"}
    out = pick(d, day)
    if not out or not out.get("ident"):
        if day and day >= datetime.now(timezone.utc).strftime("%Y-%m-%d"):
            return {"err": "Not in the schedule yet", "later": True, "fa": fa}
        return {"err": "Not found"}
    return {**out, "fa": fa, "link": out.get("link") or url(fa)}

if __name__ == "__main__":
    n = clean(sys.argv[1])
    print(json.dumps({"num": n, "url": url(n) if n else "", **(asyncio.run(track(n, sys.argv[2] if len(sys.argv) > 2 else "")) if n else {"err": "not a flight number"})},
                     ensure_ascii=False, indent=1))
