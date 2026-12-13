# Design decisions

This page records **why** the implementation looks the way it does: the choices
that are easy to get wrong, and the behaviour each one buys. It is written as a
maintenance document, not a history — if a decision changes, change it here.

---

## 1. Merge fields, do not take the first answer

A single-source reader has to pick between a clean body and complete metrics.
The source with the best body usually reports the fewest fields; the source with
the full metric set often truncates. Taking the first answer therefore throws
data away.

xread asks the complementary sources and unions per field, recording which
source supplied each one:

```json
"sources": {"text": "syndication", "note_body": "page:scoped", "views": "fxembed"}
```

Rules, in `xread/model.py`:

- long text: the longest wins, never overwritten by a shorter one;
- scalar metrics: gaps filled, existing values kept;
- media: union by URL;
- `id` is the merge key and is never inferred — two records with different ids
  never merge.

The provenance map is not decoration: when a number looks wrong, it says which
endpoint produced it.

## 2. Threads are the author's chain, anchored on the requested post

The walk is: go up the reply parents to the root, then come down by discovering
candidate ids from the newest post's page and verifying each candidate through
the read chain. A candidate that is the same author replying inside the chain
joins the body; one that is a different author joins the reply list; anything
else is counted as excluded by design.

Two details matter more than the walk itself:

- **Anchor on the requested post's author**, not the topmost ancestor. Anchoring
  on the root made `thread <a reply>` return the root author's conversation and
  drop the post that was actually asked for.
- **A failed fetch is a fact, not a silent skip.** `failed_ids[]` (could not
  read) and `excluded_by_design` (someone else's reply) are separate, and a
  non-empty `failed_ids` downgrades coverage to `partial`.

## 3. Long-form text lives in the page, and the page is escaped twice

Neither a status payload nor a mirror API carries an `X Article` body or the
full text of a `note_tweet`. Both live in the public status page, which embeds
its state as a **JavaScript string literal holding JSON**. Every JSON quote is
therefore `\"` and every JSON newline is `\\n`.

That has a consequence worth writing down, because it cost a real bug: a strict
JSON scan of the page finds no `"note_tweet"` key and no `"text"` key at all,
and reports "could not recover the full note text" on a page that contains the
whole body. `article.js_unescape` unwraps one JavaScript layer first, then the
strict scan works.

Article reconstruction (`xread/article.py`):

- every `content_state` on the page is collected and scored against the title
  and post id, instead of taking the first one (a quoted article adds another);
- block types render to Markdown (`header-*` → headings, `list-*` → bullets,
  `blockquote` → quote);
- `atomic` blocks keep a placeholder **and** their media URL rather than
  disappearing;
- code blocks come from `x-article-code` regions and are anchored to media
  blocks, with anything unplaceable appended and reported;
- a preview mismatch is a warning, not a discard — a nearly complete body is
  better than none, as long as the mismatch is stated;
- paywalls are identified, so "paywalled" is not reported as "parse failed";
- every block keeps its source index, so a consumer can re-place what the
  renderer guessed at.

## 4. Search ranks by relevance, not by origin

Merging legs into fixed priority buckets ranks a result by *where it came from*.
A weak hit from the top bucket then outranks a strong hit from any other one, and
a non-English query has no ordering signal at all.

xread fuses instead (`xread/search.py`):

```
score = 1.00·RRF + 0.90·text match + 0.40·exp(-Δt/48h) + 0.50·log10(1+engagement)
```

- **RRF** rewards agreement between legs, whatever their order;
- **freshness** is a continuous decay, not a two-tier window: a window has no
  decay inside the top tier, so a 71-hour-old post with many likes outranks a
  one-hour-old post with few;
- **engagement** is `log10`, so one viral post cannot flatten the ranking;
- `--explain` prints the per-post breakdown, which is how the weights get tuned.

Each leg has its own deadline, so one slow leg returns what it has instead of
holding the command open.

## 5. Timelines arrive truncated; salvage before retrying

Large accounts produce bodies the upstream cuts mid-stream. Detection is two-way:
the JSON does not parse, **or** the body is shorter than its declared
`Content-Length`. Then the `results` array is located, objects are decoded one at
a time until the cut point, the cursor is recovered from the raw text, and the
page is retried smaller. Rows are de-duplicated across pages and the result is
marked `partial` rather than silently shortened.

One classification detail is load-bearing: a **slow body is a network condition,
not the caller's wall-clock budget**. Reporting it as `budget` skipped salvage and
aborted the command, which is exactly what happened to a 30-post timeline before
this was fixed.

## 6. Every external byte passes a safety layer

Fetched text is attacker-controlled and goes straight into a model's context.
`xread/safety.py`:

- the wrapper tag carries a **random per-process nonce**; the content cannot
  close it, and any occurrence of the nonce inside the content is stripped;
- the Markdown fence grows past the longest backtick run in the content, so the
  content cannot close the fence either;
- lines that mimic the program's own `[xread]` marker are quoted, so fetched text
  cannot impersonate tool output;
- `--raw` exists for debugging, and is documented as unsafe for agent input.

The layer is applied at every exit: CLI text, `--json`, and every MCP reply. A
tool surface that returns raw post text is a hole in exactly the place where it
matters most.

## 7. Failure is data; coverage is stated

Every command returns the same diagnostic envelope and never a traceback:

```json
{"kind": "upstream_changed", "endpoint": "syndication",
 "attempts": [{"endpoint": "syndication", "kind": "upstream_changed", "latency_ms": 182}],
 "likely_causes": ["the upstream endpoint changed shape, path or field names"],
 "next_actions": ["run `xread status` to see which endpoints still parse"]}
```

A model can read that and act; it cannot act on a stack trace.

`coverage` is `complete | partial | floor` and is not decoration. A reply section
is almost always `floor` — replies behind a login are unreachable — and a floor
must never be reported as a total.

## 8. Transport: one policy stack, optional egress

`xread/transport.py` keeps one connection per (scheme, host, port, egress,
circuit), applies a redirect policy (same host by default, explicit extra hosts
where an endpoint has moved), caps body size, honours `Retry-After`, backs off
with jitter, and parks an endpoint after repeated failures.

Two decisions worth keeping:

- **A redirect is not a failed attempt.** Redirects and transport retries used to
  share one counter, so at `retries=0` a redirect ended the request with
  "exhausted retries" and an entire read source disappeared.
- **Tor is an option, not a requirement.** Legs take Tor when the SOCKS port
  actually answers and try a direct connection otherwise; `tor_ready()` probes the
  port instead of trusting the default address, which looks configured even when
  nothing is listening.

## 9. Three delivery surfaces, one engine

- **CLI** (`python3 -m xread`) for scripts and for an agent's shell.
- **Skill** (`SKILL.md`) so a conversation can pick it up; routing rules live in
  the skill body, not in the code.
- **MCP server** (`python3 -m xread.mcp`) for hosts that speak the protocol.

All three call the same modules, so a fix or a new channel lands in all of them.
The MCP server is stdlib-only newline-delimited JSON-RPC, and it applies the same
safety layer as the CLI.

## 10. The Grok channel is separate on purpose

`grok` answers with a *statement about* posts; a search leg answers with posts.
Merging a statement into a ranked post list would either hide it or corrupt the
ranking. So Grok is its own command:

- answer wrapped as untrusted, like any fetched text;
- citations extracted as X status links (`id`, `author`, `url`);
- `--posts N` resolves those citations through the normal read chain, so the
  caller gets the posts and not a paraphrase.

Two backends, both opt-in by credential and never required:
the official xAI Responses API (`POST /v1/responses` with `tools: [{"type": "x_search"}]`,
key supplied by the operator in their own environment) and a user-supplied
`grok.com` session. Nothing here logs in, prompts for a password, or stores a
credential.

## 11. Parsers are pure functions; health is measured

`xread/parsers*.py` and `xread/endpoints/*` take bytes in and return structs out,
with no globals and no I/O, so upstream fixture tests are cheap. 112 unit tests
run without network.

`status` additionally records a **parse rate** per endpoint. HTTP 200 with zero
parsed rows is the signature of an upstream redesign, and it is invisible unless
it is counted — a leg that silently returns nothing looks the same as a leg with
no results.

---

## Choices and their reasons, in one table

| Choice | Alternative rejected | Reason |
|---|---|---|
| Field-level union with provenance | first source wins | keeps the best body *and* the best metrics |
| RRF + explicit score | fixed priority buckets | a result should rank by relevance, not by origin |
| Author-anchored thread | root-anchored chain | `thread <reply>` must contain the requested post |
| Continuous freshness decay | two-tier time window | a window has no decay inside the top tier |
| Salvage truncated bodies | fail and refetch | the rows that arrived are usable |
| Slow body = `network` | slow body = `budget` | a body timeout is not the command's wall clock |
| Random nonce wrapper | fixed tag | a fixed tag can be closed by the content it wraps |
| `excluded_by_design` + `failed_ids[]` | one `excluded` counter | "not mine" and "failed" are different facts |
| `coverage: floor` stated | one row count | a lower bound must not read as a total |
| Tor optional, probed | Tor required | legs that work direct should not be skipped |
| Grok as its own command | Grok as a search leg | a statement is not a post |
