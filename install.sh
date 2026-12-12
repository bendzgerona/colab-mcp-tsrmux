#!/usr/bin/env bash
# Register the Colab MCP proxy with OpenCode.
#
# Usage: ./install.sh [path-to-opencode.json]
# Default config: ~/.config/opencode/opencode.json
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
config="${1:-$HOME/.config/opencode/opencode.json}"
python="${PYTHON:-$(command -v python3)}"

if [ ! -f "$config" ]; then
  echo "error: $config not found" >&2
  exit 1
fi
if [ -z "$python" ]; then
  echo "error: python3 not found" >&2
  exit 1
fi

cp "$config" "$config.bak.$(date +%Y%m%d%H%M%S)"

"$python" - "$config" "$here/colab_token_proxy.py" "$python" <<'PY'
import json, sys

config, proxy, python = sys.argv[1:4]
with open(config) as fh:
    data = json.load(fh)

servers = data.setdefault("mcp", {}).setdefault("servers", {})
servers["colab"] = {
    "type": "local",
    "command": [python, proxy],
    "enabled": True,
}

with open(config, "w") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
print(f"registered local MCP server 'colab' -> {proxy}")
PY

echo "done. check with: opencode mcp list"
