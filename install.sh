#!/bin/bash
# Install the claude-unsloth scripts.
#
#   As a normal user : ~/.local/bin
#   As root          : /usr/local/bin
#
# Override the destination with:  CLAUDE_UNSLOTH_BIN=/some/dir ./install.sh
set -eu

SRC="$(cd "$(dirname "$0")" && pwd)"

if [ "$(id -u)" -eq 0 ]; then
    DEFAULT_DEST=/usr/local/bin
else
    DEFAULT_DEST="$HOME/.local/bin"
fi
DEST="${CLAUDE_UNSLOTH_BIN:-$DEFAULT_DEST}"

mkdir -p "$DEST"
for f in claude-unsloth claude-unsloth-picker.py claude-unsloth-set-default.py claude-unsloth-update-models.py; do
    install -m 755 "$SRC/$f" "$DEST/$f"
    echo "installed $DEST/$f"
done

cat <<WARN

------------------------------------------------------------------------
claude-unsloth is installed, but it needs your server's API key before
it will run. Set it in your shell profile (~/.bashrc, ~/.zshrc, ...):

  export UNSLOTH_API_KEY="sk-your-server-api-key"

Get the key from your Unsloth Studio server's settings. Do NOT commit it
to any repository.

If your server is not on localhost, also set its URL (the default is
unsloth's own: http://localhost:8888):

  export UNSLOTH_STUDIO_URL="https://your-server.example.com:8909"
------------------------------------------------------------------------
WARN

case ":$PATH:" in
    *":$DEST:"*) ;;
    *) echo "note: $DEST is not on your PATH -- add it, or run via full path." ;;
esac
