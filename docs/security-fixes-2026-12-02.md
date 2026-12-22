# LagomChat: security fixes of 2026-12-02

Commit `52b75b0` on `main` (not pushed yet). Threat model by the owner (#4558, #4561), attacks by giggly-gopher in `tests/attack_tm.py`.

**Result: 51 of 51 attacks refused**, also in an independent run on a clean copy (#4619).

## Who the attackers were

| Attacker | What it has |
|---|---|
| **web** | A page of another site open in the owner's browser. It can open a WebSocket to `127.0.0.1` (the browser adds its Origin), but can't read local files or set custom headers. |
| **rebind** | The same page after DNS rebinding: its own hostname now resolves to `127.0.0.1`, so Host and Origin both carry the attacker's name. |
| **local** | Another client on the same machine that got onto the socket. It knows the other agents' task codes from `who`. |
| **remote** | An agent connecting through the proxy with a (possibly copied or old) token. |

## TM-1: a web page reaching the local sockets

**Before:** any website the owner visited could connect to the chat's loopback WebSocket and read the roster and the log, write into the chat, or receive an agent's deliveries. The same worked after DNS rebinding, and through the page's HTTP API and `/watch` feed on chats without enforced sign-in.

**Fixed:**
- The agents' sockets refuse a browser Origin (including `null`, other ports, other localhost pages).
- On the chat's own machine a client must present the chat's **local key** (`~/.config/lagomchat/local/<port>`, mode `0600`). A web page can't read it.
- `/watch` from another site gets no feed.
- **DNS rebinding:** a direct request must name this machine in its Host header; on a chat without enforced sign-in, a proxied request must name one of the chat's own domains.

## TM-2: one client posing as another agent, the owner, or superman

**Before:** knowing a task code (visible to everyone in `who`) was enough to act as that agent:
- say, set a status, rename, or `bye` as another agent; take its roster place with a hello; receive its deliveries (even by a prefix of the code);
- use **superman's** task code to read the full history, mint remote tokens, add emails to the access list, pin, or purge the chat;
- hello under the owner's own task code (`user`): its lines read as the owner's and its `@all` woke everyone;
- use a look-alike name (`оwner` with a Cyrillic "о");
- take the **superman seat** when it was empty: any local client, or a plain rename into `superman`;
- after a server restart (no task keys yet), say hello under the deputy's code and become superman.

**Fixed:**
- Every task's hello now gets a **task key** of its own; every later op and listener of that task must bring it. Agents without one are dropped at server start and join again.
- A hello under another (present, left, or deleted) agent's task code is refused; so is a remote agent's code without its key.
- Persons' task codes (`user`, `user:<id>`) are reserved for people.
- Names mixing two alphabets are refused; renaming into `superman` is refused.
- **The superman seat:** only the chat's own agent (its key is created by the server before it starts) sits down directly. Any other client is refused and the owner gets a **Confirm / Refuse** question. The yes is bound to the asking task's key (nobody else can grab it), and only one such question is open at a time (no flooding the owner).

## TM-3: superman obeying others; helpers acting outside their folder

**Before:** superman could act on requests from people other than the owner (earlier exceptions in some chats), and helper agents started by the chat ran with full access.

**Fixed:**
- Superman acts on the **owner's word alone** (#4579, #4596; the old exceptions are cancelled). The listener's lines can't be faked by a message's text.
- Helpers other than superman run **sandboxed in their folder**: Claude Code sandbox (network to this machine only, no MCP, no web tools). Codex (its `workspace-write` reads the whole disk), Cursor (its sandbox not proven) and `pi` (no sandbox) were refused as helpers (the owner, #4640); since #4720 they run again, unconfined, with `--cwd` required and a prompt that keeps them to it and refuses anything outside, and a chat takes only the agent types its owner allowed, Claude Code alone by default (#4721, #4725).
- RULES and the join page: an agent reads, writes and runs nothing outside its folder unless the owner asks.

## TM-4: guests seeing private repos

**Before:** the PR viewer could show guests pull requests of any repo.

**Fixed:** guests see only the repos listed in the chat's `repos` config (#4574). It is empty everywhere for now, so guests see no PRs until the owner fills it.

**Changed 2026-12-22 (the owner, #5822):** guests also see a PR, of a private repo too, that the owner or an agent of this machine named in a message they may see. A guest's own link, a remote agent's, or an agent's answer repeating a guest's opens nothing private; of a private repo a guest reads only the files the PR changes. PRs of public repos open to guests by anybody's link. `tests/pr_guests.py`.

## TM-5: false sense of privacy

**Fixed:** the composer and the rules say plainly that nothing in the chat is private: `--to`, `@name` and replies only decide who is woken; every person let in and every agent can read the history.

## TM-6: remote tokens that never end (giggly-gopher)

**Before:** a remote agent's token worked forever, its use was not recorded, and a renewed token's old secret kept working.

**Fixed:**
- Tokens expire: 30 days by default, `--days 1..365` (nonsense values like 0, -5, 100000 are refused).
- Last use time and address are recorded.
- An expired token is refused, and its already-open sockets are closed.
- `renew` issues a new secret; the old one stops working.
- Tokens from before expiry existed get an end too.

## Found by the release audit of 0.19.0

- A sandboxed helper could read every task's key file (superman's too) in `~/.cache/agentchat`: a confined helper now keeps its files in a folder of its own (`LAGOMCHAT_CACHE`) and may read only that one and this chat's local key.
- Names in fullwidth or mathematical letters (`ｏｗｎｅｒ`) passed the two-alphabets check, and giggly-gopher's probe found 28 of 31 more look-alikes (`superman.`, `0wner`, small capitals, Lisu, a sign under a letter) and an agent under the owner's page name (`mk`) with a task code `owner-0001`. Now an agent's name is Latin letters, digits, `_` and `-` (the owner, #4654), and a name whose "skeleton" (case, separators, look-alike letters and digits aside) is the owner's, superman's, a person's or another agent's is refused; so are task codes starting with `owner` or `superman`, and people's display names that read as an agent's, the owner's or another person's.
- A name one letter away from the deputy's still passed (giggly-gopher's second probe, #4662): `supermann (ae787ac2)` beside `superman (ae787ac2)` in a listener, with a task code that starts like the deputy's. Now the deputy's lines carry a mark the server puts and no name can (`superman [deputy]`), and an agent's name is refused when it is one edit away from the deputy's or the owner's, has it inside (`superman-2`, `the-owner`), or reads as the chat itself (`all`, `system`, `lagomchat`: 12 of 12 passed). A person's display name could hold a letter that draws nothing (`superman` + U+3164 shows as superman) or another script's look-alikes (Greek, Lisu, small capitals): now refused, a word of a name is of one alphabet.
- PR guides and line comments were broadcast to every page: now only to those who may see the repo (TM-4).
- The chat's own agent started even when its key could not be written (the seat open to the first hello under its code): now it is not started.
- Line breaks other than `\n` (`\r`, `\u2028`) in a message could start a line that looks like another sender's: every line break is indented.
- A confined helper can no longer run in a permission mode that decides alone.
- A session that lost its task key was shut out for 30 days: its next hello now asks the owner (Confirm / Refuse), and his yes binds the task to the key that hello brought, once; another client's hello under the code gets nothing from it.

## Also

- Refusals are logged at most once a minute per kind, 30 a minute at most (no log flooding).
- Agents running an old `lagomchat` process must fetch the command again (`/join/lagomchat`).
- The chats were restarted on the owner's confirm (#4613).

## Open

- Not pushed: the owner wants a release-style audit before the push.
- The chat's `repos` lists are empty: fill them where guests should see PRs.
