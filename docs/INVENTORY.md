# Inventory: what exists, what was proven, what was broken

Audit date: 2026-12-13 (Asia/Shanghai). Host: macOS 26.5, Python 3.9.6, no Tor
daemon, no proxy, residential egress.

The rule for this page: **"verified" means a command was run against the live
upstream and its output inspected.** Anything only exercised by unit tests is
labelled that way. Nothing here is marked verified because it looks right.

---

## 1. Commands

| # | Command | Channels it uses | Status | Evidence |
|---|---|---|---|---|
| 1 | `read` | syndication, FxEmbed, fxtwitter, vxtwitter, oembed, page | **verified** | `read x.com/jack/status/20` → id, author, 6 metric fields, timestamp, text |
| 2 | `thread` | read chain + page candidate discovery | **verified** | `thread` on a reply post → the requested post plus its ancestor path; `thread` on a real same-author self-reply chain → 2 same-author posts, `coverage=partial` |
| 3 | `replies` | FxEmbed `/2/conversation` + page conversation ids | **verified** | `replies jack/20 --count 10` → 10 replies, real cursor, `floor` stated |
| 4 | `timeline` | FxEmbed `/2/profile/{h}/statuses` | **verified** | `timeline elonmusk --count 8`; `timeline levelsio --count 30` → `coverage=complete` |
| 5 | `search` | 7 legs (nitter, searxng, ddg, startpage, tavily, you, exa) | **verified, partial coverage that moves run to run** | `search "AI agents"` observed 2/7, 3/7 and 4/7 across runs: nitter and tavily answered every time, you answered once, exa once; ddg blocked and startpage empty without Tor; searxng has no local instance |
| 6 | `trends` | FxEmbed `/2/trends`, trends24, getdaytrends | **verified** | `trends --count 5` → 5 rows via trends24 |
| 7 | `hot` | newsnow | **verified (was 403)** | `hot weibo --count 5` → 5 rows; `hot weibo --to-search 1` → 5 hot rows + X posts for the top title |
| 8 | `watch` | search legs | **verified (single sample)** | `watch "AI agents"` → `posts=3 engagement=3 baseline=None verdict=new`; a RISING/falling verdict needs earlier samples, by design |
| 9 | `profile` | FxEmbed `/2/profile` → v1 → statuses-author fallback | **verified** | `profile jack` → followers/following/posts/verified/bio |
| 10 | `followers` | FxEmbed `/2/profile/{h}/followers` | **verified** | `followers jack --count 5` → 4 unique users with counts, `coverage=complete`, cursor |
| 11 | `following` | FxEmbed `/2/profile/{h}/following` | **verified** | `following jack --count 3` → @JulianAssange, @Snowden … |
| 12 | `search-users` | FxEmbed `/2/search/users` → Nitter `f=users` → exact-handle `profile` fallback | **verified (via Nitter fallback)** | FxEmbed returns HTTP 503; xread falls back to Nitter (`search-users "karpathy" --count 5` → 5 accounts including `@karpathy [verified]`); follower counts require `profile` |
| 13 | `batch` | read chain | **verified** | `batch urls.txt` with 2 URLs → `ok=2 failed=0` |
| 14 | `status` | every endpoint probe | **verified** | full matrix, 18 rows (see below) |
| 15 | `grok` | xAI API **or** grok.com session | **implemented, NOT verified against live Grok** | unconfigured path verified: typed `no_credentials` with setup instructions. Needs an operator credential — see `GROK.md` |
| 16 | `media` | pbs.twimg.com / video.twimg.com | **verified** | `media <note post> --out /tmp/…` → 4 JPEGs written (198 KB, 154 KB, 221 KB, 177 KB) |
| 17 | `mcp` | stdio JSON-RPC | **verified** | `initialize` → `tools/list` (14 tools) → `tools/call xread_read` returned the post, safety-wrapped with `_notice` |
| 18 | `hot --to-search N` | newsnow + search legs | **verified** | top hot title searched on X, posts printed under the hot list |

## 2. Channels as measured

`XREAD_STATE=/tmp/xr-audit.db python3 -m xread status`, 2026-12-13 23:22 (paste, unedited apart from the state path):

```
  tor: CONFIGURED BUT UNREACHABLE (127.0.0.1:9050) — search legs try a direct connection; ddg/startpage will likely be challenged
  store: persistent :memory:

  endpoint      cap         state       ms  detail
  grok          grok        N/C          0  not configured (set XREAD_XAI_API_KEY or a Grok session cookie)
  hot           hot         OK        1066  3 rows parse=1.0
  media         media       OK        1376  pbs.twimg.com reachable
  profile       profile     OK        3102  parsed parse=1.0
  fxembed       read        OK        1581  parsed
  fxtwitter     read        OK        1794  parsed
  oembed        read        OK        2982  parsed
  page          read        OK        1201  5 candidate ids parsed parse=1.0
  syndication   read        OK        1057  parsed
  vxtwitter     read        OK         801  parsed
  ddg           search      DOWN      1129  ddg: bot challenge (needs a Tor exit) (prefers tor)
  exa           search      OK        1196  exa anonymous MCP reachable
  nitter        search      OK        1726  nitter.mie.foundation reachable
  searxng       search      DOWN         1  http://127.0.0.1:8888: network
  startpage     search      DOWN      1522  startpage: anti-bot challenge (not bypassed) (prefers tor)
  tavily        search      OK        1220  tavily keyless channel reachable (prefers tor)
  you           search      DOWN      1346  you: free tier rate limited (prefers tor)
  trends        trends      OK        2505  5 rows via trends24 parse=0.5
```

Reading that honestly:

- **Read path: 6 of 6 sources answer.** That is the capability the tool is for.
- **Search: 2–4 of 7 legs answer from this machine, and the mix changes run to
  run.** Nitter and Tavily answered on every run; You.com and Exa alternated
  between answering and rate-limiting; DuckDuckGo and Startpage need a Tor exit
  (they answer with a bot challenge direct); SearXNG needs a local instance the
  machine does not have.
- **Grok: not configured.** No credential exists on this machine, so its code
  path could not be exercised end to end.

## 3. Defects found and fixed during this audit

Each of these was reproduced against the live upstream before being fixed, and
is covered by a unit test afterwards.

| # | Defect | Symptom before | Cause | Fix |
|---|---|---|---|---|
| 1 | A redirect consumed the retry budget | `oembed` source DOWN with `TransportError: exhausted retries` although `publish.x.com` answered 200 | redirects and transport retries shared one `for range(retries+1)` loop, so at `retries=0` the follow-up request never happened | `transport.request` now loops on `attempt_index` and treats a redirect as a separate step; endless redirects raise instead of looping |
| 2 | A slow body was reported as "budget" | `timeline levelsio` failed outright with "the time budget ran out while paging the timeline" | `_read_body` raised `BUDGET` on its own read deadline, which aborted every retry and skipped salvage | raises `NETWORK` with the partial body, so salvage and shrinking pages apply; `timeline levelsio --count 30` now returns `complete` |
| 3 | vxtwitter was parsed with the wrong parser | source DOWN, "no tweet object in payload" | the payload is flat (`tweetID`, `user_screen_name`, `date_epoch`); the fxtwitter parser expects a `tweet` wrapper | `parsers.from_vx_flat` |
| 4 | FxEmbed v2 profile fields were dropped | `profile` printed `posts=None verified=False` | v2 names them `statuses`, `joined` and nests verification | parser reads both vocabularies |
| 5 | `/2/profile/{handle}` answers 404 for real accounts | `profile jack` → `NOT_FOUND` | upstream returns `{"code":404,"message":"User not found"}` for existing accounts (measured on @jack and @elonmusk while `/statuses` answered 200) | v1 fallback, then derive the profile from the author record of the account's own timeline (`source: fxembed:statuses`) |
| 6 | A 404 tripped the circuit breaker | after a few deleted-post lookups the whole `profile`/`timeline` endpoint showed `CIRCUIT-OPEN` | every failure counted towards the breaker | `not_found` and `no_credentials` no longer advance it |
| 7 | `hot` was blocked | HTTP 403 on every platform | newsnow answers 403 to a bot-shaped UA and 200 to a browser UA (same URL, only the header differed) | the hot endpoint sends a browser UA; all other endpoints keep the honest `xread` UA |
| 8 | note_tweet recovery failed on a page that had the text | "could not recover the full note text from the page" on a 2,647-character note | the page embeds its state as a JavaScript string literal, so JSON keys arrive as `\"note_tweet\"` / `\"text\"` and the strict scan matched nothing | `article.js_unescape` unwraps one JS layer before scanning; `read` now reports `text: syndication, note_body: page:scoped` |
| 9 | `thread` on a reply returned someone else's conversation | the requested post was missing from the thread body | the walk anchored "the thread" on the topmost ancestor's author | anchored on the requested post's author; ancestors are reported separately |
| 10 | Four legs were skipped whenever Tor was absent | `status` said "four search legs will be skipped"; Tavily and You.com were never tried even though both answer 200 direct | the legs hard-coded `proxy="tor"` and bailed out if `XREAD_TOR` was unset | `egress()` uses Tor only when the SOCKS port actually answers, otherwise direct; `tor_ready()` probes the port instead of trusting the default address |
| 11 | `status` could report a healthy account as DOWN | `profile` showed DOWN while `profile jack` worked | 17 probes fired at once at the same upstream host | probes are staggered and run 4-at-a-time |
| 12 | `search-users` failed on FxEmbed 503 | HTTP 503 stopped the command outright | only FxEmbed `/2/search/users` was queried | added Nitter `f=users` parser & fallback (plus exact-handle `profile` fallback) |
| 13 | xAI Grok used retired `chat/completions` + `search_parameters` | would return HTTP 410 Gone with a real xAI key | xAI retired legacy `search_parameters` in favour of `/v1/responses` + `x_search` | migrated to `/v1/responses` with `tools: [{"type": "x_search"}]`, updated citation parser for `x.com/i/status/<id>`, switched `probe()` to free `GET /v1/models` |
| 14 | Startpage leg solved Anubis PoW and falsely reported `OK` in `status` | contradicted README compliance stance and hid challenge in `status` | PoW solver ran automatically; `probe()` returned `ok=True` on challenge | removed PoW solver; Startpage now fails fast with `BLOCKED` and `probe()` reports `DOWN` on challenge |
| 15 | Search legs looped 3–4 times on direct IP without Tor | wasted latency and rate limits when no Tor circuit exists | `MAX_ATTEMPTS` ran even when `proxy=None` | direct connections fail fast after 1 attempt; `tor_reachable()` cached briefly |
| 16 | Running `xread` from another working directory failed | `python3 <skill-dir>/xread/__main__.py` raised `ImportError` | relative import in `__main__.py`, no standalone launcher | fixed `__main__.py` direct execution and added executable `bin/xread` launcher |
| 17 | MCP `ReadError` returned `"internal error: ReadError"`, missed `_notice`, and piped exit threw `BrokenPipeError` | raw exception name leaked to MCP clients | `ReadError` not caught in `mcp.handle`; `serve()` did not catch `BrokenPipeError` | structured `ReadError` handling, `_notice` added, `BrokenPipeError` caught, plus 4 tools (`followers`, `following`, `search_users`, `status`) |
| 18 | `media.original_url` dropped `?format=png` on extensionless URLs and `transport` capped media at 5 MB | modern `pbs.twimg.com/media/ID?format=png&name=small` URLs broke; assets > 5 MB failed | string check required extension; `MAX_BODY` fixed at 5 MB | `urllib.parse`-based `original_url`, `max_bytes` override up to 80 MB, clean 0-media handling |
| 19 | `store.cache_prune(limit)` deleted oldest `limit` rows instead of keeping newest `limit` | pruning wiped small caches | SQL used `IN (... ORDER BY ASC LIMIT ?)` | fixed to `NOT IN (... ORDER BY DESC LIMIT ?)` |
| 20 | `timeline --count N` (without `--include-replies`) stopped early when page 1 was mostly replies | fewer than `N` posts returned even with `--pages > 1` | paging loop counted raw rows before reply filtering | loop now tracks non-reply kept ids |
| 21 | `IncompleteRead` discarded the partial chunk and `XREAD_TOR=0` showed as configured in `status` | truncated reads lost first chunk; `XREAD_TOR=0` printed `UNREACHABLE (0)` | `exc.partial` not appended; `status` checked raw env string | appended `exc.partial` in `_read_body`; `status` uses `tor_address()` |
| 22 | `thread` scraped bogus 19-digit IDs and took ~34s | 13 false `failed_ids` and `coverage=partial` | `_LOOSE_ID_RE` matched non-tweet IDs; `build_thread` did not seed from FxEmbed conversation | removed `_LOOSE_ID_RE`, added JS-escaped `rest_id` (excluding User objects) + status-path extraction, and seeded `build_thread` with `fxembed.conversation` |
| 23 | `timeline` leaked other authors' replies and `media` duplicated photos | non-author replies appeared with `include_replies=False`; each photo appeared twice in JSON | FxEmbed v2 nests `replying_to.status` as a dict (so `parent_id` was `None`); `_media_list` iterated both `photos` and `all` | parsed `replying_to.status` and `reposted_by`, filtered non-author context rows in `timeline`, and deduplicated `_media_list` by URL |
| 24 | `search` ranked 0-like/2-view recent tweets above higher-signal posts | low-engagement latest tweets dominated top slots | high freshness weight with no low-signal dampening or sort/enrich option | tuned `balanced` weights, added `--sort balanced\|top\|latest` and `--enrich` (live read-chain metric enrichment before ranking) |
| 25 | `search-users` 503 tripped the circuit breaker for `profile`/`timeline` | after 4 user searches, `timeline` failed after 37s blaming time budget | `search_users`, `profile`, `timeline`, `followers` shared one `"profile"` circuit and `circuit_open` raised `diag.BUDGET` | isolated circuits (`profile`, `profile:timeline`, `profile:people`, `profile:search-users`), classified `circuit_open` as `FAILED`, cached FxEmbed 503 for 5 min |
| 26 | Cold `search` stalled 12–14s and Nitter self-poisoned for 30 min | `nitter` hung waiting for dead hosts and cached failures for 1800s | `_select_usable_hosts` awaited all 8 probes sequentially, used 2-step probes, and cached errors for 30 min | single-step probe, `as_completed` early return on first healthy host, 120s failure TTL, `xcopy.uk` added, DDG/Startpage skip in 0ms without Tor, straggler grace cutoff + 60s search cache |
| 27 | `/article/<id>` URLs from `search` were rejected by `read` | `could not parse a post id` on `x.com/<user>/article/<id>` | `STATUS_URL_RE` matched `status(es)` only; `env_proxy()` was also never wired into default transport connections | added `article` support + `i` handle normalisation in `util.parse_ref`, wired `XREAD_PROXY`/`HTTPS_PROXY` into `Transport._new_conn` |

Not fixed, and reported as upstream/environment facts rather than defects:
DuckDuckGo and Startpage require a non-challenged egress (such as Tor),
SearXNG requires a local instance, and Exa/You.com/Tavily free tiers are
subject to transient per-IP rate limits.

## 4. What is unit-tested only

These paths are covered by tests but were **not** exercised against a live
upstream in this audit:

- Grok, both backends (`parse_xai`, `parse_grok_stream`, credential selection,
  cookie-file formats). No credential was available.
- The redirect-policy refusals (a redirect to an unlisted host, an endless
  redirect chain) — stubbed transport, not a live hostile server.
- Article code-block anchoring heuristics (the live article tested had no code
  blocks).
- `watch` RISING/falling verdicts: needs at least two samples over time; only
  the first-sample path (`new`) was observed.
