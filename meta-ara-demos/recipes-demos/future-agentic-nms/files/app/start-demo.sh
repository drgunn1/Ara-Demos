#!/bin/sh
# Copyright 2026 NXP
# SPDX-License-Identifier: BSD-3-Clause
#
# Start the Agentic Network Management demo once the eIQ AAF Connector has its
# model loaded onto the Ara240:
#   1. wait until the connector answers, ask it to load the demo's model if it
#      has not (POST /v1/models; NXP's server_config.json can keep all models
#      disabled), and wait until the model is ready
#   2. start the MCP server and wait until it accepts connections
#   3. run the web backend in the foreground (Ctrl+C stops both)
#
# With --wait-connector it only does step 1 and exits (0 = ready).
#
# Environment overrides:
#   CONNECTOR_URL      connector base URL     (default http://127.0.0.1:8000)
#   CONNECTOR_TIMEOUT  seconds to wait for it (default 600)
#   LLM_MODEL          model to load          (default Qwen2.5-7B-Instruct)
#   LLM_DIR            where its files are    (default /usr/share/llm/$LLM_MODEL)
#   MCP_PORT           MCP server port        (default 8081)

set -u
cd "$(dirname "$0")" || exit 1

CONNECTOR_URL=${CONNECTOR_URL:-http://127.0.0.1:8000}
CONNECTOR_TIMEOUT=${CONNECTOR_TIMEOUT:-600}
LLM_MODEL=${LLM_MODEL:-Qwen2.5-7B-Instruct}
LLM_DIR=${LLM_DIR:-/usr/share/llm/$LLM_MODEL}
MCP_PORT=${MCP_PORT:-8081}
# How the connector should load the model (its server_config.json entry for it)
LLM_LOAD_REQUEST='{"name": "'"$LLM_MODEL"'", "description": "Qwen2.5 7B Instruct Unimodal model",
 "type": "text", "tool_calling": "native", "max_prompt_size": 2047, "enabled": true}'

# A manual run would fight the systemd services over ports 8080/8081.
if [ "${1:-}" != "--wait-connector" ] && [ -z "${INVOCATION_ID:-}" ]; then
    for svc in bacnet-backend bacnet-mcp; do
        state=$(systemctl is-active "$svc" 2>/dev/null)
        if [ "$state" = "active" ] || [ "$state" = "activating" ]; then
            echo "[!] The demo is already running as the $svc service."
            echo "    Watch its console output:  journalctl -fu bacnet-backend"
            echo "    Or stop it to run here:    systemctl stop bacnet-backend bacnet-mcp"
            exit 1
        fi
    done
fi

if [ ! -f "$LLM_DIR/model.dvm" ]; then
    echo "[!] The model $LLM_MODEL is not on this board ($LLM_DIR/model.dvm is missing)."
    echo "    Download it with:  bacnet-demo-setup"
    echo "    (or: ara2-fetch-models --repo-id nxp/$LLM_MODEL-Ara240)"
    exit 1
fi

# Where the model is in the connector: ready, loading, absent (not loaded),
# or down (the connector does not answer).
model_state() {
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$CONNECTOR_URL/v1/models/$LLM_MODEL")
    case $code in
        200) case $(curl -s --max-time 5 "$CONNECTOR_URL/v1/models/$LLM_MODEL") in
                 *'"ready":true'*) echo ready ;;
                 *) echo loading ;;
             esac ;;
        404) echo absent ;;
        *)   echo down ;;
    esac
}

echo "[*] Waiting for the eIQ AAF Connector at $CONNECTOR_URL to have $LLM_MODEL ready..."
start=$(date +%s)
while :; do
    state=$(model_state)
    [ "$state" = ready ] && break
    if [ "$state" = absent ]; then
        # The connector is up without the model: load it (the connector
        # answers 202 and loads in the background, 1 to 3 minutes)
        echo "[*] Asking the connector to load $LLM_MODEL onto the Ara240..."
        curl -s -o /dev/null --max-time 10 -X POST -H 'Content-Type: application/json' \
            -d "$LLM_LOAD_REQUEST" "$CONNECTOR_URL/v1/models"
    fi
    waited=$(( $(date +%s) - start ))
    if [ "$waited" -ge "$CONNECTOR_TIMEOUT" ]; then
        echo "[!] $LLM_MODEL not ready after ${waited}s (connector: $state)."
        echo "    Check it with: systemctl status eiq-aaf-connector; journalctl -u eiq-aaf-connector -b"
        exit 1
    fi
    case $state in
        down)    what="waiting for the connector ($(systemctl is-active eiq-aaf-connector 2>/dev/null || echo 'not a service'))" ;;
        *)       what="loading $LLM_MODEL" ;;
    esac
    if [ -t 1 ]; then
        printf '\r    %4ds elapsed: %s   ' "$waited" "$what"
    elif [ $((waited % 10)) -lt 2 ]; then
        echo "    ${waited}s elapsed: $what"
    fi
    sleep 2
done
printf '\r[✓] %s ready after %ss                                        \n' "$LLM_MODEL" "$(( $(date +%s) - start ))"

# --wait-connector: only wait (used by the bacnet-backend systemd service)
[ "${1:-}" = "--wait-connector" ] && exit 0

echo "[*] Starting MCP server on port $MCP_PORT..."
uv run mcp/mcp_server.py &
mcp_pid=$!
trap 'kill $mcp_pid 2>/dev/null; wait $mcp_pid 2>/dev/null' EXIT
trap 'exit 130' INT TERM

# curl exits with 7 while nothing is listening; any HTTP answer means it is up.
i=0
while curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$MCP_PORT/mcp"; [ $? -eq 7 ]; do
    if ! kill -0 "$mcp_pid" 2>/dev/null; then
        echo "[!] MCP server exited during start-up."
        exit 1
    fi
    i=$((i + 1))
    if [ "$i" -ge 60 ]; then
        echo "[!] MCP server not listening on port $MCP_PORT after 60s."
        exit 1
    fi
    sleep 1
done
echo "[✓] MCP server is up"

echo "[*] Starting web backend (dashboard on port 8080)..."
uv run web/backend.py
