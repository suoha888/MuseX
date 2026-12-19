<p align="center">
  <img src="./assets/banner-en.jpg" alt="MuseX — Read-Only X Skill for Muse" width="100%" />
</p>

<h1 align="center">MuseX</h1>

<p align="center">
  <strong>Read-Only X (Twitter) Skill for Muse — Zero Login, Zero API Key</strong>
</p>

<p align="center">
  <strong>English</strong> &nbsp;·&nbsp; <a href="./README_CN.md">简体中文</a>
  &nbsp;&nbsp;|&nbsp;&nbsp;
  <a href="https://x.com/SUOHA_AI"><img src="https://github.com/suoha888.png?size=40" width="18" height="18" align="absmiddle" alt="SUOHA_AI" /> <strong>@SUOHA_AI</strong></a>
</p>

---

Read-only X (Twitter) toolkit built for **Muse (MiniMax Code)**: full posts,
long-form X Articles, threads, reply sections, timelines, 7-source fused keyword
search, trends, Chinese hot lists, media — and, when you supply a credential,
**Grok answering questions about X with its cited posts resolved**.

No login, no API key and no paid quota are required for the read path. Every
capability is built on several independent public sources with field-level
merging, so one source going dark costs quality, not the command.

```bash
python3 -m xread status                        # channel health matrix first
python3 -m xread read https://x.com/jack/status/20
python3 -m xread search "AI agents" --count 20
python3 -m xread grok "what is X saying about the robotaxi rollout?" --posts 5
```

Python 3.8+, standard library only. No install step, no manual daemon setup, no build.
Running via `bin/xread` automatically uses a lightweight local Unix-socket worker (`~/.xread/daemon.sock`) that keeps the L1 RAM cache and TLS keep-alive connections warm across CLI calls and exits cleanly after 10 minutes idle (`XREAD_NO_DAEMON=1` disables it).

**Historical v1.1.0 live verification on 2026-12-13** (macOS 26.5, Python 3.9.6,
no Tor, residential egress). What was proven, what was broken and fixed, and
what is still unverified is in [`docs/INVENTORY.md`](docs/INVENTORY.md) and
[`docs/VERIFICATION.md`](docs/VERIFICATION.md). Short version: all read
commands and the read channels are verified; search runs with 2–4 of 7 legs
from a machine without Tor (the mix moves with transient rate limits); Grok is
implemented but needs your credential.

---

## What's new in v1.2.0

Anonymous search remains the default: no X account, browser cookies, API key,
or paid fallback. Optional credentialed Grok is separate and never used by
`search`.

```bash
python3 -m xread search "AI agents" --mode fast --count 10
python3 -m xread search "MiniMax Muse" --mode deep --since 24h --min-likes 10 --sort latest --json
python3 -m xread search "人工智能" --lang zh --min-views 1000 --fresh --json
python3 -m xread search "AI" --from OpenAI --exclude-replies --has-media --json
python3 -m xread watch "AI agents" --window 1h --count 20 --json
```

- **Fast / Balanced / Deep** control how long to wait for sources; Deep and filtered
  Balanced searches collect more candidates and attempt bounded enrichment.
- Date, author, source-reported language, minimum likes/views/reposts/bookmarks,
  reply status, media and literal phrase filters run locally before final ranking.
  Unknown fields fail strict filters; the rejection reason is reported.
- Results distinguish `matches`, `no_matches`, and `upstream_failure`; index
  coverage is never called complete. Each hit lists discovery channels and
  whether a direct read enriched it.
- Media downloads are HTTPS-host-pinned, size-bounded, and never overwrite files.
  A rotating untrusted remote instance directory is no longer auto-contacted.
- See [release acceptance and repeatable benchmark](docs/ACCEPTANCE_1_2.md).

## Install

### In Muse / MiniMax Code (as a skill)

```bash
./install.sh                                   # symlink into ~/.minimax/skills/MuseX
./install.sh --dir <project>/.minimax/skills   # or per-project
```

Then start a new conversation: the skill is picked up from its `SKILL.md` as **`MuseX`**.
`/skills` in the TUI (or `<available_skills>` in a chat) confirms `MuseX` loaded.
From any working directory, invoke `~/.minimax/skills/MuseX/bin/musex <command>`
(or `~/.minimax/skills/MuseX/bin/xread <command>`, or `python3 ~/.minimax/skills/MuseX/xread/__main__.py <command>`).
Details, including the older `~/workspace/custom-skills/` layout:
[`docs/MUSE.md`](docs/MUSE.md).

### As an MCP server

```json
{"mcpServers": {"MuseX": {"command": "python3", "args": ["-m", "xread.mcp"],
                          "cwd": "/absolute/path/to/MuseX"}}}
```

Sixteen tools, same code, same safety layer. `mcp.example.json` is that snippet.
(For backwards compatibility, the internal Python module `xread`, env vars `XREAD_*`, and MCP tool prefixes `xread_*` keep their original names.)

### As a CLI

```bash
git clone https://github.com/suoha888/MuseX.git && cd MuseX
python3 -m xread status
```

## Commands

| Capability | Command | Notes |
|---|---|---|
| One post | `read <url\|id> [--fast]` | merges 6 sources (or `--fast` for first-responder); completes `note_tweet` and X Article bodies from the public page |
| Thread | `thread <url\|id>` | walk up to the root, then down the author's self-reply chain; ancestors reported separately |
| Reply section | `replies <url\|id> --count 50` | real cursor paging + page conversation ids; count is a **floor** |
| Account timeline | `timeline <handle> --count 20` | truncation detection, salvage, shrinking pages, cross-page de-dup |
| Keyword search | `search "<query>" --count 20` | 7 legs → RRF + explicit score (`--sort balanced\|top\|latest`, `--enrich`, `--explain`) |
| Trends | `trends [--region japan]` | multi-leg, snapshot diff (▲▼ NEW / dropped) |
| Chinese hot lists | `hot [weibo\|zhihu\|bilibili-hot-search\|douyin\|toutiao\|baidu]` | plus `--to-search N`: search X for the top N titles |
| Keyword velocity | `watch <word...>` | rolling baseline bucketed **per channel signature** |
| Profile / people | `profile`, `followers`, `following`, `search-users` | `search-users` falls back to Nitter (`f=users`) and exact-handle lookup when FxEmbed returns 503 |
| Many posts | `batch urls.txt [--fast]` | concurrent fetch with keep-alive pooling |
| Media | `media <url\|id> --out DIR` | originals where available (up to 80 MB); poster frames labeled when no video stream URL is returned |
| **Grok** | `grok "<question>" --posts N` | pluggable: xAI Responses API (`x_search`) **or** your own Grok session — [`docs/GROK.md`](docs/GROK.md) |
| MCP server | `mcp` (or `python3 -m xread.mcp`) | stdio JSON-RPC, 16 tools |
| Health | `status` | probes every channel, reports parse rate and circuit state |

Global switches: `--json`, `--budget SECONDS`, `--no-leg NAME`, `--no-source NAME`,
`--concurrency N`, `--raw` (skips the untrusted envelope — do not use it for
agent input).

## Design decisions worth knowing

**Field-level union, not first-answer-wins.** The source with the cleanest body
usually has the worst metrics and vice versa. Complementary sources are asked in
parallel and merged per field, with provenance:

```json
"sources": {"text": "syndication", "note_body": "page:scoped", "views": "fxembed"}
```

**Rank by relevance, not by which leg answered.** Seven search legs are fused
with reciprocal rank, then scored:

```
score = 1.00·RRF + 0.90·text match + 0.40·exp(-Δt/48h) + 0.50·log10(1+engagement)
```

**Numbers have one parser.** `1,234`, `1.2K`, `3.4M` go through one function used
by both display and ranking, so nothing is displayed as 1234 and sorted as 0.

**All external text passes a safety layer.** Wrapper tags carry a
random-per-process nonce (a fixed tag can be forged), fence length grows past the
longest backtick run in the content, and lines that mimic our own `[xread]`
marker are quoted. Applies to CLI text, `--json`, MCP replies and Grok answers.

**Failure is data.** One diagnostic envelope, never a traceback:

```json
{"kind": "upstream_changed", "endpoint": "syndication",
 "attempts": [{"endpoint": "syndication", "kind": "upstream_changed", "latency_ms": 182}],
 "likely_causes": ["the upstream endpoint changed shape, path or field names"],
 "next_actions": ["run `xread status` to see which endpoints still parse"]}
```

`excluded_by_design` (someone else's reply) and `failed_ids[]` (fetch failed) are
separate counters.

**Coverage is stated.** Every command carries `coverage: complete | partial |
floor`. A reply section is usually `floor`: replies behind a login are
unreachable, and the number must not be presented as a total.

**Offline regression tests.** Run the existing and new tests without upstream access:

```bash
python3 -m unittest discover -s tests -v
```

## Optional channels and configuration

| Variable | Effect |
|---|---|
| `XREAD_XAI_API_KEY` / `XAI_API_KEY` | enables the Grok channel through the xAI API (paid) |
| `XREAD_GROK_COOKIES` / `XREAD_GROK_COOKIE_FILE` | enables the Grok channel through your own signed-in grok.com session |
| `XREAD_GROK_BACKEND` | `xai` or `session`; default is whichever is configured |
| `XREAD_GROK_MODEL` | override the Grok model name |
| `XREAD_TOR` | SOCKS5 address (default `127.0.0.1:9050`). **Optional**: legs use it when the port answers, otherwise they try a direct connection |
| `XREAD_PROXY` / `HTTPS_PROXY` | ordinary egress proxy (CONNECT tunnel) |
| `XREAD_STATE` | state database (default `~/.xread/state.db`): cache + channel health |
| `XREAD_NITTER_HOSTS` | pin the Nitter instance list |
| `XREAD_SEARXNG_URL` | a local SearXNG (default probe `127.0.0.1:8888`) |
| `XREAD_EXA` | `=0` disables the Exa leg |
| `XREAD_NO_DAEMON` | `=1` disables the automatic local keep-alive/cache worker in `bin/xread` |
| `XREAD_DAEMON_IDLE` | idle timeout in seconds before `xread.daemon` exits automatically (default `600`) |

`python3 -m xread status` shows which legs are actually alive right now.

## Known limits (measured, not guessed)

- **Search coverage depends on your egress.** Without a Tor exit, DuckDuckGo and
  Startpage answer with an anti-bot or proof-of-work challenge (which xread does
  not bypass). Tavily, You.com, Nitter and Exa answer direct (subject to
  per-IP rate limits). SearXNG needs a local instance. Search legs are
  search-engine indexes, not a live firehose: very recent posts may be missing.
- **`search-users` relies on fallback when FxEmbed returns 503.** FxEmbed's
  `/2/search/users` currently answers HTTP 503; xread automatically falls back
  to Nitter user search (`f=users`), which returns matching accounts without
  follower counts (and falls back to exact-handle `profile` lookup if Nitter is
  temporarily rate-limited).
- **The reply section is a floor**, always.
- **Timelines of very large accounts can arrive truncated**; they are salvaged
  and marked `partial` rather than silently shortened.
- **Grok needs your credential** and its live round trip is unverified here (see
  `docs/GROK.md` for exactly what to export and how to prove it in two commands).

## Boundaries and compliance

- Never logs in to X, never imports cookies, never posts, likes or follows.
  Read-only on public content.
- Does not defeat login walls, does not solve CAPTCHAs or proof-of-work
  challenges, does not fetch non-public content, does not crawl in bulk or poll.
- Sequential, rate-limited requests with bounded retries and a circuit breaker.
- When every channel is down it says so and stops. **It never invents post
  content.**

Honest note about the free channels: several are third-party services with
public or key-less endpoints (mirrors, meta-search, a semantic index). Using them
does not spend your quota, but it is not zero-risk — each has its own terms and
its own stability. Tor circuit rotation is **off unless you run and configure a
local Tor SOCKS5 proxy**, and whether to use it or the Grok web-session backend
is your judgement.

## License

MIT — see [`LICENSE`](LICENSE). All code in this repository is original, written from scratch with zero third-party source vendored.

Docs: [design decisions](docs/DESIGN.md) ·
[inventory & audit](docs/INVENTORY.md) ·
[verification log](docs/VERIFICATION.md) ·
[Grok channel](docs/GROK.md) ·
[Muse install](docs/MUSE.md)

<p align="center">
  <a href="https://x.com/SUOHA_AI"><img src="https://github.com/suoha888.png?size=40" width="18" height="18" align="absmiddle" alt="SUOHA_AI" /> <strong>@SUOHA_AI</strong></a>
</p>
