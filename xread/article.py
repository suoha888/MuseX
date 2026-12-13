"""X Article and note_tweet reconstruction from the public status page.

The syndication payload gives the article title and a short preview only, and
truncates a note_tweet.  The full body lives in the page's embedded state.
This module rebuilds it.

Design decisions in this module, all deliberate:

  * media (atomic) blocks keep their placeholder and URL instead of vanishing
  * several code blocks are anchored to distinct media blocks instead of all
    being dumped at the end
  * a preview mismatch downgrades to a warning instead of discarding the body
  * every content_state instance is collected and disambiguated, so a quoted
    article cannot be mistaken for the article being read
  * paywalled articles are reported as paywalled, not as a parse failure
  * every rendered block carries its source index, so a consumer can re-place
    anything this module guessed at
"""
from __future__ import annotations

import html as html_mod
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from . import safety

_CONTENT_STATE_RE = re.compile(r'"content_state"\s*:\s*\{')
_BLOCKS_KEY_RE = re.compile(r'"blocks"\s*:\s*\[')
_X_ESC_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_TAG_RE = re.compile(r"<[^>]+>")
_PRE_RE = re.compile(r"<pre[^>]*>(.*?)</pre>", re.S | re.I)
_ARTICLE_CODE_RE = re.compile(r"x-article-code")
_PAYWALL_RE = re.compile(
    r'"(?:is_paywalled|subscriber_only|locked|paywall|is_locked)"\s*:\s*(true|1|"[^"]*")', re.I
)
_TEXT_KEY_RE = re.compile(r'"text"\s*:\s*"')
_NOTE_KEY_RE = re.compile(r'"note_tweet"\s*:\s*\{')

WINDOW = 250_000


# ------------------------------------------------------------------ primitives


def _extract_json_array(text: str, start: int) -> Optional[str]:
    """Return the balanced JSON array that begins at `start`."""
    if start < 0 or start >= len(text) or text[start] != "[":
        return None
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def _extract_json_string(text: str, start: int) -> Optional[str]:
    """Return the JSON string literal that begins at `start` (the opening quote)."""
    if start < 0 or start >= len(text) or text[start] != '"':
        return None
    out = []
    i = start + 1
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            nxt = text[i + 1] if i + 1 < len(text) else ""
            mapping = {'"': '"', "\\": "\\", "/": "/", "b": "\b",
                       "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            if nxt == "u" and i + 6 <= len(text):
                try:
                    out.append(chr(int(text[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            return "".join(out)
        out.append(ch)
        i += 1
    return None


def _tolerant_unescape(s: str) -> str:
    """Undo the \\xNN escapes that are legal in JavaScript but not in JSON."""
    def repl(m):
        try:
            return chr(int(m.group(1), 16))
        except ValueError:
            return m.group(0)

    return _X_ESC_RE.sub(repl, s)


_JS_SIMPLE = {'"': '"', "\\": "\\", "/": "/"}


def js_unescape(text: str) -> str:
    """Undo one level of JavaScript string escaping.

    The status page embeds its state as a *JavaScript string literal* that
    itself holds JSON, so every quote of that JSON appears as ``\\"`` and every
    JSON ``\\n`` as ``\\\\n``.  Reading it as JSON therefore finds no
    ``"note_tweet"`` key and no ``"text"`` key at all — measured on a real
    long post, where the full note body was present in the page but the
    extractor reported "could not recover the full note text".
    """
    if not text or "\\\"" not in text:
        return text
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in _JS_SIMPLE:
            out.append(_JS_SIMPLE[nxt])
            i += 2
            continue
        if nxt == "u" and i + 6 <= n:
            try:
                out.append(chr(int(text[i + 2:i + 6], 16)))
                i += 6
                continue
            except ValueError:
                pass
        out.append(ch)
        i += 1
    return "".join(out)


def page_variants(page: str) -> List[str]:
    """The page as served, plus its unescaped form when that differs."""
    if not page:
        return []
    plain = js_unescape(page)
    return [page] if plain == page else [page, plain]


def _parse_json_list(raw: str) -> List[Any]:
    for candidate in (raw, _tolerant_unescape(raw)):
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, list):
            return data
    return []


# --------------------------------------------------------------- extraction


def find_content_states(page: str) -> List[Tuple[str, int]]:
    """Every content_state blocks array in the page, with its offset.

    Taking the first one is a trap: a page that renders a quoted article
    contains more than one, and the first can be the wrong article.
    """
    found: List[Tuple[str, int]] = []
    for variant in page_variants(page):
        for m in _CONTENT_STATE_RE.finditer(variant):
            window = variant[m.end(): m.end() + WINDOW]
            bm = _BLOCKS_KEY_RE.search(window)
            if not bm:
                continue
            bracket = window.find("[", bm.start())
            if bracket < 0:
                continue
            raw = _extract_json_array(window, bracket)
            if raw:
                found.append((raw, m.start()))
        if found:
            break
    return found


def extract_code_blocks(page: str) -> List[Tuple[str, int]]:
    """Code blocks from the x-article-code regions, de-duplicated, in order."""
    out: List[Tuple[str, int]] = []
    if not page:
        return out
    seen = set()
    for marker in _ARTICLE_CODE_RE.finditer(page):
        window = page[marker.start(): marker.start() + 20_000]
        for pm in _PRE_RE.finditer(window):
            text = html_mod.unescape(_TAG_RE.sub("", pm.group(1))).strip()
            if text and text not in seen:
                seen.add(text)
                out.append((text, marker.start() + pm.start()))
    return out


def is_paywalled(page: str) -> bool:
    if not page:
        return False
    m = _PAYWALL_RE.search(page)
    if not m:
        return False
    return m.group(1).lower() in ("true", "1") or m.group(1) not in ('""',)


# ----------------------------------------------------------------- rendering


def normalise_block(raw: Any, index: int) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    btype = str(raw.get("type") or raw.get("block_type") or "unstyled").lower()
    text = raw.get("text") or raw.get("content") or ""
    if not isinstance(text, str):
        text = ""
    media = None
    for key in ("media", "media_url", "url", "image", "entity"):
        v = raw.get(key)
        if isinstance(v, str) and v.startswith("http"):
            media = safety.safe_url(v)
            break
        if isinstance(v, dict):
            for sub in ("url", "media_url", "src"):
                if isinstance(v.get(sub), str) and v[sub].startswith("http"):
                    media = safety.safe_url(v[sub])
                    break
            if media:
                break
    return {
        "index": index,
        "type": btype,
        "text": safety.strip_control(text),
        "media": media,
    }


def anchor_code_blocks(blocks: List[Dict[str, Any]],
                       code_blocks: List[Tuple[str, int]]) -> Tuple[Dict[int, List[str]], List[str], List[str]]:
    """Decide where each code block belongs.

    There is no reliable positional mapping between the code-block markup and
    the content_state blocks, so this is a heuristic and says so.  A single
    code block goes to the last media block, which is where a trailing prompt
    usually sits; several are spread across media blocks in order.  Anything
    that cannot be placed is appended and reported.
    """
    placement: Dict[int, List[str]] = {}
    leftover: List[str] = []
    notes: List[str] = []

    atomics = [b["index"] for b in blocks if b["type"] == "atomic"]
    if not code_blocks:
        return placement, leftover, notes

    if not atomics:
        leftover = [c for c, _ in code_blocks]
        notes.append("article has no media block; code blocks appended at the end")
        return placement, leftover, notes

    if len(code_blocks) == 1:
        target = atomics[-1]
        placement.setdefault(target, []).append(code_blocks[0][0])
        notes.append(f"code block anchored to the last media block (#{target}); heuristic")
        return placement, leftover, notes

    for k, (code, _pos) in enumerate(code_blocks):
        if k < len(atomics):
            placement.setdefault(atomics[k], []).append(code)
        else:
            leftover.append(code)
    if leftover:
        notes.append(f"{len(leftover)} code block(s) had no media anchor and were appended at the end")
    return placement, leftover, notes


def render_blocks(blocks: List[Dict[str, Any]],
                  code_blocks: List[Tuple[str, int]]) -> Dict[str, Any]:
    placement, leftover, notes = anchor_code_blocks(blocks, code_blocks)
    lines: List[str] = []
    used_media = 0

    for b in blocks:
        btype, text = b["type"], b["text"]
        if btype == "atomic":
            marker = f"[media #{b['index']}]"
            if b["media"]:
                marker += f" {b['media']}"
                used_media += 1
            lines.append(marker)
            for code in placement.get(b["index"], []):
                lines.append(_fence(code))
            continue
        if not text.strip():
            continue
        if btype.startswith("header"):
            level = min(6, 2 + btype.count("-"))
            lines.append("#" * level + " " + text.strip())
        elif btype in ("code", "code-block"):
            lines.append(_fence(text))
        elif btype.startswith("list"):
            lines.append("- " + text.strip())
        elif btype in ("blockquote", "quote"):
            lines.append("> " + text.strip())
        else:
            lines.append(text.rstrip())
        lines.append("")

    if leftover:
        lines.append("--- code blocks without a media anchor ---")
        for code in leftover:
            lines.append(_fence(code))
            lines.append("")

    return {"text": "\n".join(lines).strip(), "notes": notes, "media_kept": used_media}


def _fence(code: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", code)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{safety.strip_control(code).rstrip()}\n{ticks}"


# ------------------------------------------------------------------ article


def _score_candidate(page: str, offset: int, title: Optional[str], post_id: Optional[str]) -> int:
    """Prefer the content_state whose surrounding window mentions our article."""
    score = 0
    window = page[max(0, offset - 4000): offset + 4000]
    if title and title[:40] and title[:40] in window:
        score += 3
    if post_id and post_id in window:
        score += 2
    return score


def rebuild_article(page: str, title: Optional[str] = None,
                    preview: Optional[str] = None,
                    post_id: Optional[str] = None) -> Dict[str, Any]:
    """Rebuild an article body.  Never returns None; `ok` says whether it worked."""
    result: Dict[str, Any] = {
        "ok": False,
        "title": title,
        "text": "",
        "blocks": [],
        "code_blocks": [],
        "warnings": [],
        "paywalled": is_paywalled(page),
        "candidates": 0,
    }
    if not page:
        result["warnings"].append("no page content available")
        return result

    states = find_content_states(page)
    result["candidates"] = len(states)
    if not states:
        result["warnings"].append("no content_state found; the page markup may have changed")
        return result

    parsed: List[Tuple[List[Dict[str, Any]], int]] = []
    for raw, offset in states:
        rows = _parse_json_list(raw)
        blocks = [b for b in (normalise_block(r, i) for i, r in enumerate(rows)) if b]
        if blocks:
            parsed.append((blocks, offset))
    if not parsed:
        result["warnings"].append("content_state had no readable blocks")
        return result

    if len(parsed) > 1:
        parsed.sort(key=lambda item: _score_candidate(page, item[1], title, post_id), reverse=True)
        result["warnings"].append(
            f"{len(parsed)} content_state instances present; picked the best match "
            "(a quoted article may be on the same page)"
        )

    blocks = parsed[0][0]
    code_blocks = extract_code_blocks(page)
    rendered = render_blocks(blocks, code_blocks)

    result["blocks"] = blocks
    result["code_blocks"] = [{"text": c, "page_offset": p} for c, p in code_blocks]
    result["text"] = rendered["text"]
    result["warnings"].extend(rendered["notes"])
    result["media_kept"] = rendered["media_kept"]

    if preview:
        head = preview.strip()[:40]
        body_head = safety.strip_control(result["text"]).lstrip()[:40]
        if head and head not in body_head and body_head not in head:
            result["warnings"].append(
                "rebuilt body does not start with the upstream preview; the body is "
                "returned anyway and may be misaligned"
            )

    result["ok"] = bool(result["text"].strip())
    return result


# --------------------------------------------------------------- note_tweet


def _note_candidates(page: str) -> List[str]:
    out: List[str] = []
    for m in _TEXT_KEY_RE.finditer(page):
        value = _extract_json_string(page, m.end() - 1)
        if value:
            out.append(value)
    return out


def _normalise_for_match(text: str) -> str:
    return re.sub(r"\s+", " ", safety.strip_control(text)).strip()


def extract_note_text(page: str, post_id: Optional[str] = None,
                      truncated: Optional[str] = None) -> Dict[str, Any]:
    """Recover the full note_tweet text.

    Two strategies, precise first:

      1. locate the post id in the page and read the note_tweet text next to it
      2. fall back to the longest decoded text that begins with the truncated
         prefix we already have

    The second is a plain string heuristic; it is kept as a fallback and
    reported as such, because a page can contain a longer unrelated string with
    the same prefix.
    """
    out: Dict[str, Any] = {"ok": False, "text": None, "method": None, "warnings": []}
    if not page:
        out["warnings"].append("no page content available")
        return out

    for variant in page_variants(page):
        hit = _extract_note_from(variant, post_id, truncated)
        if hit:
            out.update(hit)
            return out

    if truncated:
        for variant in page_variants(page):
            best = _note_by_prefix(variant, truncated)
            if best:
                out.update({"ok": True, "text": best, "method": "prefix-heuristic"})
                out["warnings"].append(
                    "full note text was recovered by prefix matching; it could in "
                    "principle be a different string sharing the same opening"
                )
                return out

    out["warnings"].append("could not recover the full note text from the page")
    return out


def _extract_note_from(page: str, post_id: Optional[str],
                       truncated: Optional[str]) -> Optional[Dict[str, Any]]:
    """Scoped lookup: find the note_tweet that belongs to `post_id`."""
    for occurrence in re.finditer(re.escape(str(post_id)), page):
        window = page[max(0, occurrence.start() - 2000): occurrence.start() + 60_000]
        nm = _NOTE_KEY_RE.search(window)
        if not nm:
            continue
        tm = _TEXT_KEY_RE.search(window[nm.end(): nm.end() + 200_000])
        if not tm:
            continue
        value = _extract_json_string(window[nm.end():], tm.end() - 1)
        if value and (not truncated or len(value) >= len(truncated)):
            return {"ok": True, "text": value, "method": "scoped"}
    return None


def _note_by_prefix(page: str, truncated: str) -> Optional[str]:
    """Fallback: longest decoded text that starts with what we already have."""
    key = _normalise_for_match(truncated)[:120]
    if not key:
        return None
    best = None
    ceiling = max(len(truncated) * 50, 100_000)
    for candidate in _note_candidates(page):
        norm = _normalise_for_match(candidate)
        if not norm.startswith(key):
            continue
        # strictly longer than what we already have, and not a whole
        # page blob that happens to share the opening
        if len(norm) > len(truncated) and len(norm) <= ceiling:
            if best is None or len(norm) > len(best):
                best = norm
    return best
