#!/bin/sh
# Install MuseX as a skill directory for MiniMax Code / Muse.
#
# The skill root is <dataDir>/skills, and the default dataDir is ~/.minimax.
# Only <root>/MuseX is ever created or removed; nothing else is touched.
set -eu

NAME="MuseX"
SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATA_DIR=${MINIMAX_DATA_DIR:-$HOME/.minimax}
DEST_ROOT="$DATA_DIR/skills"
MODE="link"

usage() {
    cat <<EOF
usage: ./install.sh [--copy] [--dir <skills-root>] [--uninstall]

  --copy        copy the repository instead of symlinking it
  --dir DIR     install into DIR/MuseX (default: $DEST_ROOT)
  --uninstall   remove the installed link/copy
  -h, --help    this text
EOF
}

UNINSTALL=0
while [ $# -gt 0 ]; do
    case "$1" in
        --copy) MODE="copy" ;;
        --dir) shift; [ $# -gt 0 ] || { usage; exit 2; }; DEST_ROOT="$1" ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage; exit 2 ;;
    esac
    shift
done

DEST="$DEST_ROOT/$NAME"

if [ "$UNINSTALL" = "1" ]; then
    if [ -L "$DEST" ]; then
        # `unlink` removes the link itself. A delete that follows the link
        # would walk into the checkout, which is not what "uninstall" means.
        unlink -- "$DEST" 2>/dev/null || rm -f -- "$DEST"
        echo "removed symlink $DEST"
    elif [ -d "$DEST" ]; then
        echo "$DEST is a real directory; refusing to delete it. Remove it yourself if that is what you want." >&2
        exit 1
    else
        echo "nothing installed at $DEST"
    fi
    exit 0
fi

if [ -e "$DEST" ] || [ -L "$DEST" ]; then
    echo "already installed at $DEST"
    if [ -L "$DEST" ]; then
        echo "  -> $(readlink "$DEST")"
    fi
    echo "re-run with --uninstall first if you want to replace it."
    exit 0
fi

mkdir -p "$DEST_ROOT"

if [ "$MODE" = "copy" ]; then
    mkdir -p "$DEST"
    # `cp -R src/. dest` copies contents, including dotfiles, without nesting.
    cp -R "$SRC/." "$DEST/"
    rm -rf "$DEST/.git" "$DEST/xread-media"
    find "$DEST" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
    echo "copied to $DEST"
else
    ln -s "$SRC" "$DEST"
    echo "linked $DEST -> $SRC"
fi

echo
echo "Verify it loads (works from any working directory):"
echo "  \"$DEST/bin/musex\" --version"
echo "  python3 \"$DEST/xread/__main__.py\" status"
echo "Then start a NEW conversation and check /skills (TUI) or <available_skills> (chat) lists MuseX."
if [ -e "$DEST_ROOT/xread" ] || [ -L "$DEST_ROOT/xread" ]; then
    echo
    echo "Note: legacy skill path $DEST_ROOT/xread still exists. Remove it to avoid duplicate entries."
fi
