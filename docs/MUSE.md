# Using MuseX from Muse / MiniMax Code

MuseX is a normal **skill directory**: a folder with `SKILL.md` at its root plus
the code it drives. Install it into the skill root of the app you use and it
becomes callable in the chat — no build step, no dependency install (Python 3.8+
standard library only).

## Where skills are loaded from

MiniMax Code / Muse loads skills from the following user and workspace roots:

| Scope | Path | Notes |
|---|---|---|
| User (shared by every agent) | `~/.minimax/skills/<name>/SKILL.md` | the default data dir is `~/.minimax`; `MINIMAX_DATA_DIR` overrides it |
| Agent-private | `~/.minimax/agents/<agent>/skills/<name>/` | only that agent sees it |
| Workspace | `<project>/.minimax/skills/<name>/` | per-project, takes precedence for that project |
| Workspace (Claude-compatible) | `<project>/.claude/skills/<name>/` | same layout |
| Workspace (agents-compatible) | `<project>/.agents/skills/<name>/` | same layout |

If your Muse build uses the older `~/workspace/custom-skills/` convention, the
same folder works there unchanged: copy or symlink the repository to
`~/workspace/custom-skills/MuseX`. The requirement is only "a directory holding
`SKILL.md` plus its files".

## Install

```bash
# from the repository root
./install.sh                 # symlink into ~/.minimax/skills/MuseX
./install.sh --copy          # copy instead of symlinking
./install.sh --dir ~/projects/my-repo/.minimax/skills   # into a workspace
./install.sh --uninstall     # remove the link (never touches your files)
```

The script only creates or removes `<dir>/MuseX`; it does not edit any app
configuration, and it refuses to overwrite a directory it did not create.

Manual equivalent:

```bash
ln -s "/path/to/MuseX" ~/.minimax/skills/MuseX
```

Symlinking is the better default: `git pull` in the repository updates the
installed skill.

## Call it

Once installed, a new conversation can use it. Either ask in plain language
(the skill's description is what makes the model pick it):

> 帮我看一下 x.com/elonmusk/status/2132003390985249212 这条，顺便把它上面那条串起来
> X 上大家最近在说 Tesla robotaxi 什么？
> 微博现在什么热搜，顺便去 X 上搜一下第一条

…or call it explicitly and deterministically from **any working directory** (recommended: use `bin/musex` or `bin/xread`, which automatically manages a lightweight local keep-alive/cache worker at `~/.xread/daemon.sock` — zero setup, exits after 10 min idle, falls back to in-process if unavailable):

```bash
~/.minimax/skills/MuseX/bin/musex read https://x.com/jack/status/20
# or without the auto-daemon:
XREAD_NO_DAEMON=1 ~/.minimax/skills/MuseX/bin/musex read https://x.com/jack/status/20
# or direct module invocation:
python3 ~/.minimax/skills/MuseX/xread/__main__.py read https://x.com/jack/status/20
```

(From inside the repository directory itself, `python3 -m xread …` also works.)
Inside a conversation the model runs that same command; the SKILL.md routing
table tells it which subcommand answers which question.

**Check that it loaded:** run `/skills` in the MiniMax Code TUI (or look at the
`<available_skills>` block in a fresh conversation) and confirm `MuseX` is
listed. A skill that is merely present on disk is not the same as a skill that
is loaded into the turn.

## The second entry point: MCP

If you would rather expose MuseX as tools than as a skill, run it as an MCP
server. Same code, same safety layer:

```json
{
  "mcpServers": {
    "MuseX": {
      "command": "python3",
      "args": ["-m", "xread.mcp"],
      "cwd": "/absolute/path/to/MuseX"
    }
  }
}
```

`mcp.example.json` in the repository root is that snippet, ready to copy. The
server speaks newline-delimited JSON-RPC on stdio and exposes 16 tools:
`xread_read`, `xread_thread`, `xread_replies`, `xread_timeline`, `xread_search`,
`xread_trends`, `xread_hot`, `xread_profile`, `xread_followers`,
`xread_following`, `xread_search_users`, `xread_grok`, `xread_media`, `xread_watch`, `xread_batch`,
`xread_status`.

Handshake check without any host:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
              '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | python3 -m xread.mcp
```

## Which one should you use

| You want | Use |
|---|---|
| The agent to decide when to read X, in normal conversation | the skill (`install.sh`) |
| Deterministic tool calls from a host that already speaks MCP | the MCP server |
| Scripts, cron jobs, pipelines | the CLI (`python3 -m xread …`) |

All three run the same modules, so a fix or a new channel lands in all of them.
