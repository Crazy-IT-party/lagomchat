"""agentchat: a Telegram chat kept in sync with a chat, both ways (the owner, #4417, #4756).

The manual import (tgimport.py) takes the folder Telegram Desktop exported. This fetches the same thing by itself: the chat's
server, every few minutes, asks Telegram as the owner's own account (MTProto, Telethon: a bot cannot read a personal chat) for
the messages newer than the last one brought in, writes them as an export would have them (result.json's messages, the media
beside them) and hands them to tgimport's build - the same people, replies, reactions and files, and no message twice, also
with a folder imported by hand before or after.

    the account    one for the whole install: .lagomchat/telegram/api.json ({"api_id", "api_hash"} of my.telegram.org) and
                   session.txt (the login), made once in a terminal by `.lagomchat/venv/bin/python tgsync.py login`; both 0600
    the chat       its config folder's tg_sync.json: {"peer": <the Telegram id of the chat>, "every": <seconds, 300 if left out>,
                   "out": "owner" (his messages of the chat go to Telegram) or "all" (everybody's, under their name),
                   "off": true - set up but paused, from the chat's menu on the rail (the owner #4931), "title": the Telegram
                   chat's name, for the menu}
                   (the chat's menu on the rail sets it up too: a Telegram chat picked from a list, the owner #4939)
                   (`tgsync.py on <chat> <peer> [every]` writes it, `off <chat>` takes it away, `pause` / `resume <chat>` keep
                   it and stop or start the sync, `dialogs` lists the ids)
    changed there  the last RECHECK messages are looked at again every time: an edit or a reaction made in Telegram since
                   is made here too; messages deleted there stay here
    the other way  a message written in the chat goes into the Telegram chat from the owner's account (`send`); what came so
                   joins the map of what is there, so it never comes back as a message of its own
    at once        the open connection brings Telegram's updates: one about the synced chat starts a look at once (`watch`);
                   the look every `every` s stays, for what an update missed
    read           what came into the chat is marked read in Telegram (`mark_read`); the owner's messages there that the other
                   side has read (`read_out`) get one view in the chat each (the owner #4906)

The server's side is tgsync_loop in server.py.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVERY = 300                  # s between two looks, when tg_sync.json does not say
FIRST = 200                  # a chat never imported before: this many of its last messages
BATCH = 3000                 # at most this many messages in one look; the rest come at the next
RECHECK = 50                 # the last this many messages looked at again every time: edits and reactions made since (#4756)
CONNECT_MAX = 90             # s for a connection to Telegram to be made, its own tries included
TEXT_MAX = 4096              # Telegram's longest message; a longer one goes in parts
CAPTION = 1024               # ... and the longest text under a file
FILE_MAX = 200 * 2 ** 20     # a file over this is left in Telegram ("not in the export"), as Telegram Desktop does by default
KIND = {"MessageEntityBold": "bold", "MessageEntityItalic": "italic", "MessageEntityUnderline": "underline",
        "MessageEntityStrike": "strikethrough", "MessageEntityCode": "code", "MessageEntityPre": "pre",
        "MessageEntityTextUrl": "text_link"}
WHY = {"PhoneCallDiscardReasonMissed": "missed", "PhoneCallDiscardReasonBusy": "busy",
       "PhoneCallDiscardReasonHangup": "hangup", "PhoneCallDiscardReasonDisconnect": "disconnect"}


def acct_dir() -> Path:
    try:
        import lagomcfg
        return lagomcfg.CFG_DIR / "telegram"
    except Exception:
        return HERE / ".lagomchat" / "telegram"


def creds() -> tuple[dict, str] | None:
    """({api_id, api_hash}, the session string), or None: no login yet"""
    d = acct_dir()
    try:
        api, ses = json.loads((d / "api.json").read_text()), (d / "session.txt").read_text().strip()
        return ({"api_id": int(api["api_id"]), "api_hash": str(api["api_hash"])}, ses) if ses else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def conf(conf_dir: Path) -> dict | None:
    """the chat's tg_sync.json: {"peer": int, "every": s, "out": "owner" | "all" - whose messages of the chat go to Telegram}, or
    None: the chat is not synced (none, or paused: "off")"""
    try:
        c = json.loads((conf_dir / "tg_sync.json").read_text())
        if c.get("off"):
            return None
        return {"peer": int(c["peer"]), "every": max(60, int(c.get("every") or EVERY)), "out": "all" if c.get("out") == "all" else "owner"}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def client(api: dict, ses: str):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    class Client(TelegramClient):
        """a request never outlives its connection (the owner #5498): one made while Telethon was reconnecting was left without
        an answer when it gave up, and the sync waited for it till the chat's restart"""

        async def connect(self):
            try:
                await asyncio.wait_for(super().connect(), CONNECT_MAX)
            except asyncio.TimeoutError:
                raise ConnectionError(f"no answer from Telegram in {CONNECT_MAX} s") from None

        async def _call(self, sender, *a, **k):
            job = asyncio.ensure_future(super()._call(sender, *a, **k))
            try:
                await asyncio.wait({job, sender._disconnected}, return_when=asyncio.FIRST_COMPLETED)
                if not job.done():                            # what was on its way gets its own error a moment later
                    await asyncio.wait({job}, timeout=1)
                if job.done() and not job.cancelled():
                    return job.result()
                raise ConnectionError("the connection to Telegram is gone")
            finally:
                job.cancel()

    # updates on: with receive_updates=False Telegram sends none at all and watch() never fires - every look waited for `every`
    return Client(StringSession(ses), api["api_id"], api["api_hash"], device_model="LagomChat sync")


def _name(ent) -> str:
    if ent is None:
        return ""
    if getattr(ent, "title", None):
        return ent.title
    return " ".join(x for x in (getattr(ent, "first_name", None), getattr(ent, "last_name", None)) if x) or getattr(ent, "username", None) or ""


def _entities(text: str, ents) -> list[dict]:
    """the text cut as an export cuts it: plain pieces and the marked ones (offsets of Telegram count UTF-16 units)"""
    from telethon.helpers import add_surrogate, del_surrogate
    s, out, at = add_surrogate(text or ""), [], 0
    for e in sorted(ents or [], key=lambda e: e.offset):
        k = KIND.get(type(e).__name__)
        if not k or e.offset < at:                            # a kind the chat has no mark for, or one inside another
            continue
        if e.offset > at:
            out.append({"type": "plain", "text": del_surrogate(s[at:e.offset])})
        x = {"type": k, "text": del_surrogate(s[e.offset:e.offset + e.length])}
        if k == "text_link":
            x["href"] = e.url
        out.append(x)
        at = e.offset + e.length
    if at < len(s):
        out.append({"type": "plain", "text": del_surrogate(s[at:])})
    return out


async def _file(cl, m, root: Path) -> dict:
    """the message's photo or file downloaded under root, as the export names it: {"photo": rel} or {"file": rel, ...}"""
    from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto
    if isinstance(m.media, MessageMediaPhoto) and m.photo:
        rel = f"photos/{m.id}.jpg"
        out = root / rel
        if not out.is_file():
            out.parent.mkdir(parents=True, exist_ok=True)
            await cl.download_media(m, file=str(out))
        return {"photo": rel}
    if not isinstance(m.media, MessageMediaDocument) or not m.document:
        return {}
    f = m.file
    kind = "voice_message" if m.voice else "video_message" if m.video_note else "sticker" if m.sticker else \
        "animation" if m.gif else "video_file" if m.video else "audio_file" if m.audio else ""
    name = f.name or ""
    ext = (f.ext or Path(name).suffix or "").lower()
    if ext in (".jpe", ".jpeg"):
        ext = ".jpg"
    x = {"file": f"files/{m.id}{ext}", "file_name": name or f"{m.id}{ext}"}
    if kind:
        x["media_type"] = kind
    out = root / x["file"]
    if (f.size or 0) > FILE_MAX:
        return x                                              # not there: "[...: not in the export]", as a big file of an export
    out.parent.mkdir(parents=True, exist_ok=True)
    if not out.is_file():
        await cl.download_media(m, file=str(out))
    if ext == ".tgs" and m.document.thumbs:                   # an animated sticker: its still picture, as the export gives it
        th = root / f"files/{m.id}_thumb.webp"
        if not th.is_file():
            await cl.download_media(m, file=str(th), thumb=-1)
        if th.is_file():
            x["thumbnail"] = str(th.relative_to(root))
    return x


async def _one(cl, m, root: Path, me: int = 0) -> dict | None:
    """a Telethon message as a message of Telegram Desktop's result.json (the fields tgimport reads)"""
    from telethon.tl.types import MessageActionPhoneCall, MessageService
    d = {"id": m.id, "date_unixtime": str(int(m.date.timestamp())), "from_id": f"user{m.sender_id}" if m.sender_id else ""}
    try:
        d["from"] = _name(await m.get_sender())
    except Exception:
        d["from"] = ""
    if isinstance(m, MessageService):
        if not isinstance(m.action, MessageActionPhoneCall):
            return None
        d.update(type="service", action="phone_call", actor_id=d.pop("from_id"))
        if m.action.duration:
            d["duration_seconds"] = m.action.duration
        if m.action.reason:
            d["discard_reason"] = WHY.get(type(m.action.reason).__name__, "")
        return d
    d["type"] = "message"
    if m.edit_date and not m.edit_hide:
        d["edited_unixtime"] = str(int(m.edit_date.timestamp()))
    d["text_entities"] = _entities(m.message or "", m.entities)
    d["text"] = m.message or ""
    if m.reply_to and getattr(m.reply_to, "reply_to_msg_id", None):
        d["reply_to_message_id"] = m.reply_to.reply_to_msg_id
    if m.fwd_from:
        who = m.fwd_from.from_name or ""
        if not who:
            try:
                who = _name(m.forward.sender or m.forward.chat)
            except Exception:
                who = ""
        d["forwarded_from"] = who or "?"
    if m.media:
        d.update(await _file(cl, m, root))
    if rs := _reacts(m, me):
        d["reactions"] = rs
    return d


def _reacts(m, me: int = 0) -> list[dict]:
    """the message's reactions as the export has them: [{"type": "emoji", "emoji", "recent": [{"from_id"}]}]. A chat of two
    may not list who reacted: there the account's own pick is its own (chosen), the rest of the count the other one's"""
    from telethon.tl.types import PeerUser
    rs, who = [], []
    for r in (m.reactions.recent_reactions or []) if m.reactions else []:
        who.append((getattr(r.reaction, "emoticon", None), getattr(r.peer_id, "user_id", None)))
    if not who and m.reactions and me and isinstance(m.peer_id, PeerUser):
        for r in m.reactions.results or []:
            emo = getattr(r.reaction, "emoticon", None)
            mine = r.chosen_order is not None
            who += [(emo, me)] * mine + [(emo, m.peer_id.user_id)] * (r.count > mine)
    for emo, uid in who:
        if emo and uid:
            x = next((y for y in rs if y["emoji"] == emo), None)
            if not x:
                x = {"type": "emoji", "emoji": emo, "recent": []}
                rs.append(x)
            x["recent"].append({"from_id": f"user{uid}"})
    return rs


async def _ent(cl, peer: int):
    try:
        return await cl.get_entity(peer)
    except ValueError:                                        # a new session knows nobody yet: the dialogs teach it
        await cl.get_dialogs()
        return await cl.get_entity(peer)


async def fetch(cl, peer: int, after: int, root: Path) -> dict:
    """the messages of `peer` after the id `after` (0: the last FIRST of them) as an export's result.json: {"id", "name", "type",
    "messages"} with their media under root, and "me" - the Telegram id of the account that fetched them"""
    ent = await _ent(cl, peer)
    me = await cl.get_me()
    if after:
        msgs = [m async for m in cl.iter_messages(ent, min_id=after, reverse=True, limit=BATCH)]
    else:
        msgs = list(reversed([m async for m in cl.iter_messages(ent, limit=FIRST)]))
    out = []
    for m in msgs:
        d = await _one(cl, m, root, me.id)
        if d:
            out.append(d)
    from telethon.tl.types import User
    return {"id": peer, "name": _name(ent), "type": "personal_chat" if isinstance(ent, User) else "chat", "messages": out,
            "me": me.id, "last": max((m.id for m in msgs), default=after)}


async def recheck(cl, peer: int, upto: int, root: Path, edited) -> list[dict]:
    """the last RECHECK messages of `peer` up to the id `upto` looked at again, for what changed in Telegram after they came:
    [{"id", "from_id", "edited_unixtime"?, "reactions"?}]; a message `edited(id, unix time)` says is edited since it came is
    the whole of it, as fetch gives it (its text, its file under root)"""
    from telethon.tl.types import MessageService
    ent, out, me = await _ent(cl, peer), [], (await cl.get_me()).id
    async for m in cl.iter_messages(ent, limit=RECHECK, offset_id=upto + 1):
        if isinstance(m, MessageService):                     # a call, a pin: nothing to edit or react to
            continue
        t = int(m.edit_date.timestamp()) if m.edit_date and not m.edit_hide else 0
        if t and edited(m.id, t):
            d = await _one(cl, m, root, me)
            if d:
                out.append(d)
            continue
        d = {"id": m.id, "type": "message", "from_id": f"user{m.sender_id}" if m.sender_id else "", "reactions": _reacts(m, me)}
        if t:
            d["edited_unixtime"] = str(t)
        out.append(d)
    return out


async def send(cl, peer: int, text: str, files: list[str], reply: int = 0, spoiler: bool = False) -> list[int]:
    """a message of the chat into `peer` (the chat -> Telegram, the owner #4756): the text as it is (no marks read in it), the
    pictures and videos it names as files under it; a spoiler of the chat (#4798) is one there too, its text and its files.
    Returns the Telegram ids of its parts"""
    from telethon.tl.types import MessageEntitySpoiler
    ent, ids = await _ent(cl, peer), []
    reply = reply or None
    sp = lambda t: [MessageEntitySpoiler(0, len(t.encode("utf-16-le")) // 2)] if spoiler and t else None
    if files:
        cap = text if len(text) <= CAPTION else ""
        for i in range(0, len(text) if not cap else 0, TEXT_MAX):   # too long for a caption: the text first, in parts, all of it
            ids.append((await cl.send_message(ent, text[i:i + TEXT_MAX], reply_to=reply if not i else None, parse_mode=None,
                                              link_preview=False, formatting_entities=sp(text[i:i + TEXT_MAX]))).id)
        r = await cl.send_file(ent, files if len(files) > 1 else files[0], caption=cap or None, reply_to=reply, parse_mode=None,
                               formatting_entities=sp(cap), **({"spoiler": True} if spoiler and "spoiler" in inspect.signature(cl.send_file).parameters else {}))
        ids += [x.id for x in (r if isinstance(r, list) else [r])]
    else:
        for i in range(0, len(text), TEXT_MAX):
            ids.append((await cl.send_message(ent, text[i:i + TEXT_MAX], reply_to=reply if not i else None, parse_mode=None,
                                              link_preview=False, formatting_entities=sp(text[i:i + TEXT_MAX]))).id)
    return ids


def _peer_of(u) -> int | None:
    """the chat a Telegram update is about, by its marked id (a group -id, a channel -100id); None: none or not known"""
    from telethon import utils
    from telethon.tl import types as t
    if isinstance(u, t.UpdateShortMessage):
        return u.user_id
    if isinstance(u, t.UpdateShortChatMessage):
        return -u.chat_id
    p = getattr(u, "peer", None) or getattr(getattr(u, "message", None), "peer_id", None)
    if p is None and isinstance(getattr(u, "channel_id", None), int):
        p = t.PeerChannel(u.channel_id)
    try:
        return utils.get_peer_id(p) if p is not None else None
    except (TypeError, ValueError):
        return None


def watch(cl, peer, poke) -> None:
    """Telegram's own updates, as they come on the open connection (the owner #4913): one about the chat `peer()` names - a new
    message, an edit, a reaction, a read, a deletion - calls poke(), so the chat looks at once instead of at its next minute"""
    from telethon import events, utils
    from telethon.tl import types as t

    def bare(x):                                              # the id without its mark: `dialogs` gives a group's or a channel's
        try:                                                  # bare id, an update its marked one - they never matched, so a group
            return utils.resolve_id(int(x))[0]                # or a channel waited for its next minute (the release audit)
        except (TypeError, ValueError):
            return None

    async def got(u):
        if isinstance(u, (t.UpdateDeleteMessages, t.UpdateDeleteChannelMessages)) and not isinstance(getattr(u, "channel_id", None), int):
            return                                            # a deletion names no chat; deletions there are not followed anyway
        p, want = _peer_of(u), peer()
        if p is not None and want is not None and bare(p) == bare(want):
            poke()
    cl.add_event_handler(got, events.Raw)


async def mark_read(cl, peer: int, upto: int) -> None:
    """the messages of `peer` up to the id `upto` marked read in Telegram: they came into the chat (the owner #4906)"""
    await cl.send_read_acknowledge(await _ent(cl, peer), max_id=upto)


async def read_out(cl, peer: int) -> int:
    """how far the other side of `peer` has read this account's messages there: the id of the last one read (0: none)"""
    from telethon.tl.functions.messages import GetPeerDialogsRequest
    from telethon.tl.types import InputDialogPeer
    r = await cl(GetPeerDialogsRequest(peers=[InputDialogPeer(await cl.get_input_entity(await _ent(cl, peer)))]))
    return int(r.dialogs[0].read_outbox_max_id or 0) if r.dialogs else 0


# ---------------------------------------------------------------- the terminal: the login, which chat is synced


def _save(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(s)


async def _login() -> None:
    from telethon.sessions import StringSession
    d = acct_dir()
    old = creds()
    if old:
        api = old[0]
    else:
        print("api_id and api_hash: https://my.telegram.org > API development tools (any app name)")
        api = {"api_id": int(input("api_id: ").strip()), "api_hash": input("api_hash: ").strip()}
    cl = client(api, "")
    await cl.start()                                          # asks for the phone, the code and the 2FA password itself
    me = await cl.get_me()
    _save(d / "api.json", json.dumps(api))
    _save(d / "session.txt", StringSession.save(cl.session))
    print(f"logged in as {_name(me)} (id {me.id}); saved in {d}")
    await cl.disconnect()


async def dialogs(limit: int = 50) -> list[dict]:
    """the owner's Telegram chats, the latest first: [{"id", "name", "kind": "user" | "group" | "channel"}] - the id is the peer of
    tg_sync.json (the chat's menu picks one, the owner #4939); RuntimeError: no login yet"""
    c = creds()
    if not c:
        raise RuntimeError("no Telegram login: .lagomchat/venv/bin/python tgsync.py login")
    async with client(*c) as cl:
        return [{"id": dg.entity.id, "name": dg.name or str(dg.entity.id), "kind": "user" if dg.is_user else "group" if dg.is_group else "channel"}
                async for dg in cl.iter_dialogs(limit=limit)]


async def _dialogs() -> None:
    try:
        for d in await dialogs():
            print(f"{d['id']:>14}  {d['name']}")
    except RuntimeError as e:
        sys.exit(str(e))


def setup(conf_dir: Path, peer: int, every: int = EVERY, out: str = "owner", title: str = "") -> Path:
    """the chat synced with the Telegram chat <peer> from now on (tg_sync.json written; the chat's server takes it within a minute);
    the title is only for the chat's menu to show"""
    f = conf_dir / "tg_sync.json"
    f.write_text(json.dumps({"peer": int(peer), "every": int(every), "out": "all" if out == "all" else "owner",
                             **({"title": title[:120]} if title else {})}, ensure_ascii=False) + "\n")
    return f


def paused(conf_dir: Path, off: bool | None = None) -> bool | None:
    """the chat's sync paused (True) or going (False); None: not set up. off given: paused or resumed first (the owner #4931) -
    the chat's server sees it within a minute, the peer and the rest stay"""
    f = conf_dir / "tg_sync.json"
    try:
        c = json.loads(f.read_text())
        int(c["peer"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if off is not None and bool(c.get("off")) != off:
        c.pop("off", None)
        f.write_text(json.dumps({**c, "off": True} if off else c) + "\n")
        return off
    return bool(c.get("off"))


def _chat_conf(slug: str) -> Path:
    import lagomcfg
    ch = lagomcfg.load()["chats"].get(slug)
    if not ch or not ch.get("conf"):
        sys.exit(f"no chat {slug!r}: python3 chats.py list")
    return Path(ch["conf"])


def main(a: list[str]) -> None:
    if a[:1] == ["login"]:
        asyncio.run(_login())
    elif a[:1] == ["dialogs"]:
        asyncio.run(_dialogs())
    elif a[:1] == ["on"] and len(a) >= 3:
        f = setup(_chat_conf(a[1]), int(a[2]), int(a[3]) if len(a) > 3 else EVERY, "all" if a[4:5] == ["all"] else "owner")
        print(f"{f}: synced from Telegram {a[2]}; the chat's server picks it up within a minute")
    elif a[:1] == ["off"] and len(a) >= 2:
        (_chat_conf(a[1]) / "tg_sync.json").unlink(missing_ok=True)
        print(f"{a[1]}: not synced any more")
    elif a[:1] in (["pause"], ["resume"]) and len(a) >= 2:
        r = paused(_chat_conf(a[1]), a[0] == "pause")
        print(f"{a[1]}: not set up: tgsync.py on" if r is None else f"{a[1]}: {'paused' if r else 'synced'}; the chat's server picks it up within a minute")
    else:
        print(__doc__.split("\n\n")[0] + "\n\nusage: tgsync.py login | dialogs | on <chat> <peer id> [every s] [owner|all] | off <chat> | pause <chat> | resume <chat>")


if __name__ == "__main__":
    main(sys.argv[1:])
