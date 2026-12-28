#!/bin/bash
# Copy the MCP Server plugin to MA3 and restart it there.
#
#   ./deploy.sh           copy the files, reload the plugins, start "MCP Server" again
#   ./deploy.sh --copy    only copy the files
#
# ReloadAllPlugins reloads the plugins of everybody in the show, so ask before you do this while
# somebody is working.
#
# For plugin reload to work, the plugin must be configured with:
#   - Installed = Yes
#   - IsResource = No (import from gma3_library/datapools/plugins/)
#
# See: https://forum.malighting.com/forum/thread/68211-grandma3-vscode-workflow/
#
# Settings, from the environment or from a .env file next to this script:
#   MA3_PLUGIN_DIR   /path/to/MALightingTechnology/gma3_X.X.X/shared/resource/lib_plugins/mcp_server
#                    (default: the newest version in ~/MALightingTechnology)
#   MA3_LIBRARY_DIR  /path/to/MALightingTechnology/gma3_library/datapools/plugins/mcp_server
#                    (default: next to the version folder)
#   MA3_PLUGIN_NAME  name in the plugin pool (default: MCP Server)
#   MA3_OSC_HOST     station that runs the plugin (default: 127.0.0.1)
#   MA3_OSC_PORT     its OSC port (default: 8000)

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# The environment wins over .env, as it does for the MCP server.
if [[ -f "$SCRIPT_DIR/.env" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[[:space:]]*(MA3_[A-Z_]+)=(.*)$ ]] || continue
        key="${BASH_REMATCH[1]}"
        value="${BASH_REMATCH[2]%$'\r'}"
        if [[ "$value" == \"*\" || "$value" == \'*\' ]]; then value="${value:1:${#value}-2}"; fi
        [[ -n "${!key}" ]] || export "$key=$value"
    done < "$SCRIPT_DIR/.env"
fi

# Auto-detect the plugin directory if it is not set
if [[ -z "$MA3_PLUGIN_DIR" && -d "$HOME/MALightingTechnology" ]]; then
    # Only match directories like gma3_X.X.X (with version numbers)
    MA3_VERSION=$(ls -1 "$HOME/MALightingTechnology" | grep -E "^gma3_[0-9]+\.[0-9]+" | sort -V | tail -1 || true)
    if [[ -n "$MA3_VERSION" ]]; then
        MA3_PLUGIN_DIR="$HOME/MALightingTechnology/$MA3_VERSION/shared/resource/lib_plugins/mcp_server"
    fi
fi

if [[ -z "$MA3_PLUGIN_DIR" ]]; then
    echo "❌ Error: MA3_PLUGIN_DIR not set and could not auto-detect."
    echo ""
    echo "Set it in your environment or in a .env file in the project root:"
    echo "  MA3_PLUGIN_DIR=/path/to/MALightingTechnology/gma3_X.X.X/shared/resource/lib_plugins/mcp_server"
    exit 1
fi

MA3_PLUGIN_DIR="${MA3_PLUGIN_DIR/#\~/$HOME}"
MA3_PLUGIN_NAME="${MA3_PLUGIN_NAME:-MCP Server}"
MA3_OSC_HOST="${MA3_OSC_HOST:-127.0.0.1}"
MA3_OSC_PORT="${MA3_OSC_PORT:-8000}"
VERSION=$(sed -n 's/^local VERSION = "\(.*\)"$/\1/p' "$SCRIPT_DIR/plugin/mcp_server.lua")

# The library is where the console imports plugins from and where ReloadAllPlugins looks.
TARGETS=("$MA3_PLUGIN_DIR")
ROOT="${MA3_PLUGIN_DIR%%/gma3_[0-9]*}"
LIBRARY=""
if [[ -n "$MA3_LIBRARY_DIR" ]]; then
    LIBRARY="${MA3_LIBRARY_DIR/#\~/$HOME}"
elif [[ -d "$ROOT/gma3_library" ]]; then
    LIBRARY="$ROOT/gma3_library/datapools/plugins/mcp_server"
fi
if [[ -n "$LIBRARY" ]]; then
    TARGETS+=("$LIBRARY")
fi
# Earlier versions of this script copied to here. Keep it up to date where it exists.
OLD_LIBRARY="${MA3_PLUGIN_DIR/shared\/resource\/lib_plugins/gma3_library/datapools/plugins}"
if [[ "$OLD_LIBRARY" != "$MA3_PLUGIN_DIR" && -d "$OLD_LIBRARY" ]]; then
    TARGETS+=("$OLD_LIBRARY")
fi

echo "📦 Copying plugin $VERSION to MA3..."
for target in "${TARGETS[@]}"; do
    echo "   $target/"
    mkdir -p "$target"
    cp "$SCRIPT_DIR/plugin/mcp_server.lua" "$SCRIPT_DIR/plugin/MCP Server.xml" "$target/"
done
if [[ -n "$LIBRARY" ]]; then
    # For "Import": the description goes into the plugins folder itself. It names the folder of the Lua file.
    cp "$SCRIPT_DIR/plugin/MCP Server.xml" "$(dirname "$LIBRARY")/"
fi

if [[ "$1" == "--copy" ]]; then
    echo "✅ Copied. Reload it at the console:  ReloadAllPlugins"
    exit 0
fi

echo "🔄 Sending OSC reload commands to $MA3_OSC_HOST:$MA3_OSC_PORT..."
python3 - "$MA3_OSC_HOST" "$MA3_OSC_PORT" "$MA3_PLUGIN_NAME" <<'PYTHON'
import socket
import sys
import time

host, port, name = sys.argv[1], int(sys.argv[2]), sys.argv[3]


def padded(text):
    """OSC text: ends with a zero, length divisible by four."""
    data = text.encode()
    return data + b"\0" * (4 - len(data) % 4)


def command(text, seconds):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(padded("/cmd") + padded(",s") + padded(text), (host, port))
    time.sleep(seconds)


# By name, because the pool number is different in every show.
command(f'Plugin "{name}" "stop"', 2)  # an edit that is running can still clean up
command(f'Off Plugin "{name}"', 0.5)  # frees the Lua state
command("ReloadAllPlugins", 0.5)  # reads the files from disk
command(f'Plugin "{name}"', 0)
PYTHON

echo "✅ Sent. OSC does not tell whether it arrived: ma3_status has to show plugin version $VERSION now."
echo "   If it does not, delete the plugin in the pool and import it again."
