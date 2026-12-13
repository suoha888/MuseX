"""Run the public command set against the live upstream and write the log.

This is the evidence page generator: every block in docs/VERIFICATION.md is the
literal stdout/stderr of the command above it, captured on this machine.
"""
import datetime
import os
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = ":memory:"
PY = sys.executable
ENV = dict(os.environ, XREAD_STATE=STATE, PYTHONIOENCODING="utf-8")

# (title, argv, note, output cap)
CASES = [
    ("Version", [PY, "-m", "xread", "--version"], None, 200),
    ("Channel health matrix", [PY, "-m", "xread", "status"],
     "18 channels. `N/C` means not configured (Grok needs a credential).", 4000),
    ("Read one post", [PY, "-m", "xread", "read", "https://x.com/jack/status/20"],
     "Field-level union: `sources=fxembed,syndication`.", 1500),
    ("Read a long post (note_tweet) with the truncating sources disabled",
     [PY, "-m", "xread", "read", "https://x.com/levelsio/status/2131969460667863378",
      "--no-source", "fxembed", "--no-source", "fxtwitter", "--no-source", "vxtwitter",
      "--json"],
     "Only syndication is allowed to supply text, so the body arrives truncated; "
     "the page reconstruction has to recover it. Expect `note_body: page:scoped`.",
     1200),
    ("Read an X Article",
     [PY, "-m", "xread", "read", "https://x.com/karpathy/status/2002118205729562949", "--json"],
     "Expect `article_title`, `article_blocks` and a multi-thousand-character body.",
     900),
    ("Thread of a reply post",
     [PY, "-m", "xread", "thread", "https://x.com/elonmusk/status/2132003390985249212",
      "--max-posts", "5"],
     "The requested post is in the thread; the other author's post appears under "
     "`start path by other authors`.", 1600),
    ("Reply section",
     [PY, "-m", "xread", "replies", "https://x.com/jack/status/20", "--count", "6"],
     "Coverage is a floor: replies behind a login are unreachable.", 1600),
    ("Account timeline",
     [PY, "-m", "xread", "timeline", "levelsio", "--count", "5"],
     None, 1200),
    ("Fused keyword search",
     [PY, "-m", "xread", "search", "AI agents", "--count", "5"],
     "The leg table at the bottom is the honest coverage report.", 2200),
    ("Trends", [PY, "-m", "xread", "trends", "--count", "5"], None, 800),
    ("Chinese hot list", [PY, "-m", "xread", "hot", "weibo", "--count", "3"],
     "This endpoint answered 403 before the browser user agent fix.", 800),
    ("Hot list bridged into an X search",
     [PY, "-m", "xread", "hot", "weibo", "--count", "3", "--to-search", "1"],
     "Top hot title searched on X in the same command.", 1800),
    ("Profile", [PY, "-m", "xread", "profile", "jack"], None, 700),
    ("Followers", [PY, "-m", "xread", "followers", "jack", "--count", "3"], None, 700),
    ("User search (Nitter fallback)", [PY, "-m", "xread", "search-users", "karpathy", "--count", "5"],
     "FxEmbed `/2/search/users` answers HTTP 503; xread falls back to Nitter (`f=users`).", 900),
    ("Batch", [PY, "-m", "xread", "batch", "/tmp/xread-verify-urls.txt"], None, 900),
    ("Grok, unconfigured",
     [PY, "-m", "xread", "grok", "what is X saying about robotaxis?"],
     "The typed failure that tells the operator exactly what to export. No "
     "password, no key value, and the other channels are unaffected.", 1200),
]

MCP_CASES = [
    ("MCP handshake and tool list",
     ['{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}',
      '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'],
     "Fourteen tools over stdio JSON-RPC.", 1200),
    ("MCP tool call",
     ['{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
      '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":'
      '{"name":"xread_read","arguments":{"ref":"https://x.com/jack/status/20"}}}'],
     "Same engine, same safety layer: the post text comes back wrapped in the "
     "untrusted envelope.", 900),
]


def run(argv, cap, stdin=None):
    try:
        proc = subprocess.run(argv, cwd=REPO, env=ENV, input=stdin,
                              capture_output=True, text=True, timeout=300)
        out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr.strip() else "")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        out, code = "[timed out after 300s]", -1
    text = out.strip()
    if len(text) > cap:
        text = text[:cap].rstrip() + f"\n… [truncated at {cap} characters]"
    return code, text


def block(title, cmd, note, code, output):
    parts = [f"### {title}", "", "```console", f"$ {' '.join(cmd)}", output, "```", ""]
    if note:
        parts += [note, ""]
    parts += [f"exit code: `{code}`", ""]
    return "\n".join(parts)


def main():
    with open("/tmp/xread-verify-urls.txt", "w") as fh:
        fh.write("https://x.com/jack/status/20\n")
        fh.write("https://x.com/elonmusk/status/2132003390985249212\n")

    stamp = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    uname = subprocess.run(["uname", "-sr"], capture_output=True, text=True).stdout.strip()
    pyver = sys.version.split()[0]

    out = [
        "# Verification log",
        "",
        f"Captured {stamp} on {uname}, Python {pyver}, no Tor daemon, no proxy.",
        "",
        "Every block below is the literal output of the command shown above it on",
        "this machine. Outputs are truncated only where marked, and only for length.",
        "These public endpoints change; a later run may differ, which is why the",
        "status matrix is part of every block's context.",
        "",
        "Reproduce any single line with the command shown. The state database was",
        f"`{STATE}` (not the default `~/.xread/state.db`).",
        "",
        "---",
        "",
    ]

    for title, argv, note, cap in CASES:
        print("running", title, file=sys.stderr)
        code, text = run(argv, cap)
        out.append(block(title, argv[1:], note, code, text))

    for title, lines, note, cap in MCP_CASES:
        print("running", title, file=sys.stderr)
        stdin = "\n".join(lines) + "\n"
        code, text = run([PY, "-m", "xread.mcp"], cap, stdin=stdin)
        out.append(block(title, ["printf … | python3 -m xread.mcp"], note, code, text))

    # media, into a throwaway directory
    print("running media", file=sys.stderr)
    tmp = tempfile.mkdtemp(prefix="xread-verify-media-")
    code, text = run([PY, "-m", "xread", "media",
                      "https://x.com/levelsio/status/2131969460667863378",
                      "--out", tmp], 1200)
    listing = subprocess.run(["ls", "-l", tmp], capture_output=True, text=True).stdout.strip()
    out.append(block("Media download",
                     [PY, "-m", "xread", "media", "<note post>", "--out", tmp],
                     "Files really land on disk; the manifest reports bytes and kind.",
                     code, text + "\n\n$ ls -l " + tmp + "\n" + listing))
    out.append("")

    # unit tests
    print("running tests", file=sys.stderr)
    code, text = run([PY, "-m", "unittest", "discover", "-s", "tests", "-v"], 4000)
    out.append("### Unit tests\n\n```console\n$ python3 -m unittest discover -s tests -v\n"
               + text + "\n```\n\nNo network. 112 tests.\n\nexit code: `" + str(code) + "`\n")

    out += [
        "---",
        "",
        "## Not covered by this log",
        "",
        "- A live Grok call: no credential exists on this machine. The unconfigured",
        "  path is above; the Responses API (`/v1/responses` + `x_search`) and web",
        "  session parsers are unit-tested. See `GROK.md`.",
        "- DuckDuckGo and Startpage succeeding: both present anti-bot / proof-of-work",
        "  challenges on direct egress (and xread does not bypass them). Their",
        "  failure modes are in the search block.",
        "- `watch` verdicts other than `new`: those need samples over time.",
        "",
    ]

    path = os.path.join(REPO, "docs", "VERIFICATION.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))
    print("wrote", path, file=sys.stderr)


if __name__ == "__main__":
    main()
