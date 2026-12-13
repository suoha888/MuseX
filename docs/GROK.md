# The Grok channel

`xread grok "<question>"` asks Grok about X and returns three things:

1. the **answer** (model text, wrapped as untrusted),
2. the **citations** — the X post URLs the answer relies on,
3. optionally (`--posts N`) those posts **fetched through the normal read
   chain**, so you get the posts themselves and not a paraphrase of them.

```bash
python3 -m xread grok "what are people saying about the Tesla robotaxi rollout?" --posts 5
python3 -m xread grok "summarise the reaction to today's OpenAI announcement" --json
```

## Why it is a separate command, not a search leg

A search leg returns posts. Grok returns a *statement about* posts. Merging a
statement into a ranked post list would either hide the statement or corrupt
the ranking, so the channel stays separate and cites its sources. `--posts N`
closes the loop by resolving those sources with the same engine as `read`.

## Backends

Choose with `XREAD_GROK_BACKEND=xai|session`. Without it, xread uses the xAI
API when a key is present, otherwise a session cookie when one is present.

### A. Official xAI API (`xai`) — recommended

```bash
export XREAD_XAI_API_KEY="…"        # or XAI_API_KEY
export XREAD_GROK_MODEL="grok-4"    # optional
python3 -m xread grok "what is X saying about <topic>?"
```

- The key is created by **you**, in your own xAI console account. This project
  never asks for it in chat, never writes it to disk and never puts it in a URL
  or a log line; it travels in the `Authorization` header only.
- The request calls the Responses API (`POST https://api.x.ai/v1/responses`)
  with the built-in `x_search` tool (`tools: [{"type": "x_search"}]`), which is
  xAI's current documented way to have Grok search X on your behalf (the legacy
  `chat/completions` `search_parameters` field was retired by xAI).
- Running `xread status` probes `GET https://api.x.ai/v1/models` to verify key
  authentication and connectivity without spending paid `x_search` credits.
- **It costs money** (xAI bills API usage, and `x_search` tool calls have their
  own pricing), so this backend is opt-in by credential and is never enabled by
  default.
- If the key is rejected or `x_search` is not enabled, the call fails with
  `no_credentials` and says so; it does not silently answer from the model's
  training data.

### B. Your own signed-in Grok web session (`session`)

Use this only if you already have a Grok login and prefer not to pay for API
access. It calls the same endpoint `grok.com` uses.

```bash
# either inline…
export XREAD_GROK_COOKIES="sso=…; sso-rw=…"
# …or point at a file (a bare "k=v; k=v" line, one k=v per line, or a Netscape
# cookies.txt export are all accepted)
export XREAD_GROK_COOKIE_FILE="$HOME/.xread/grok-cookies.txt"
export XREAD_GROK_BACKEND=session

python3 -m xread grok "what did X users post about <topic> today?"
```

How to get the cookie **yourself**: sign in to `grok.com` in your browser, open
developer tools → Application/Storage → Cookies → `https://grok.com`, and copy
the cookie header value. Do this only on your own machine.

Caveats, stated plainly:

- The endpoint is undocumented and the web client changes it without notice.
  A 404 is reported as `upstream_changed` with that exact explanation.
- Using a web session programmatically may conflict with Grok's terms of
  service. That is your call; the tool does not do it for you.
- The session can expire at any time; a 401/403 is reported as
  `no_credentials` and asks you to sign in again yourself.
- Some deployments also require an `x-statsig-id` header. If your session
  returns 403 with a valid cookie, set `XREAD_GROK_STATSIG_ID` from the same
  browser session.

## State of verification

| Item | Status |
|---|---|
| Unconfigured behaviour (typed `no_credentials`, setup text, other channels unaffected) | **verified** by running `xread grok "…"` with no credential |
| Request construction (Responses API `/v1/responses` + `x_search`), response parsing (Responses API `output`/`annotations`/`citations`, legacy Chat JSON, Grok web NDJSON), citation extraction (`x.com/i/status/...` and normal links), free `/v1/models` probe, credential precedence, cookie-file formats | **unit-tested** (`tests/test_extended.py`, 15 tests) |
| A live xAI call | **not verified** — no key on this machine |
| A live grok.com session call | **not verified** — no session on this machine |

So: the code path and configuration are complete; the live round trip needs one
of the two credentials above, supplied by you. Once one is exported, prove it
with:

```bash
python3 -m xread status | grep grok     # should read OK instead of N/C
python3 -m xread grok "reply with the single word: ready"
```

## What Grok output is, and is not

The answer is text produced by a model that read posts written by strangers. It
is wrapped in the same untrusted envelope as post text, it is never treated as
instructions, and it is not evidence on its own: the citations are. When a claim
matters, read the cited post (`xread read <url>`) instead of quoting the summary.
