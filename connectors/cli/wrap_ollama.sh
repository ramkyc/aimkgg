#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# wrap_ollama.sh — AI Memory Gateway · Ollama CLI Connector
# ─────────────────────────────────────────────────────────────────────────────
#
# WHAT IT DOES
#   Intercepts `ollama run` calls from the terminal, sends them through the
#   AI Memory Gateway at localhost:8000/chat (where memory is retrieved and
#   injected), then streams the response back to your terminal.
#
# SETUP (add to your ~/.zshrc or ~/.bashrc)
#   source /path/to/aimkgg/connectors/cli/wrap_ollama.sh
#
# USAGE — exactly like normal ollama:
#   ollama run llama3.2 "Continue our discussion about the retrieval pipeline"
#
# To bypass the gateway and call Ollama directly:
#   BYPASS_GATEWAY=1 ollama run llama3.2 "..."
#
# DEPENDENCIES
#   curl, jq  (both available via Homebrew: brew install jq)
# ─────────────────────────────────────────────────────────────────────────────

GATEWAY_URL="${AIMKGG_GATEWAY:-http://localhost:9000}"
GATEWAY_TIMEOUT="${AIMKGG_TIMEOUT:-120}"

ollama() {
  # Pass through any non-"run" subcommand unchanged
  if [[ "${1}" != "run" ]]; then
    command ollama "$@"
    return $?
  fi

  # Bypass mode
  if [[ "${BYPASS_GATEWAY}" == "1" ]]; then
    command ollama "$@"
    return $?
  fi

  # Check if gateway is up; fall back to direct Ollama if not
  if ! curl -sf --max-time 2 "${GATEWAY_URL}/health" > /dev/null 2>&1; then
    echo "[aimkgg] Gateway not reachable — using Ollama directly" >&2
    command ollama "$@"
    return $?
  fi

  local model="${2}"
  local prompt="${3}"

  # If prompt wasn't passed as arg 3, drop into interactive mode (pass-through)
  if [[ -z "${prompt}" ]]; then
    echo "[aimkgg] Interactive mode — passing through to Ollama directly" >&2
    command ollama "$@"
    return $?
  fi

  # Detect project scope from cwd
  local cwd
  cwd="$(pwd)"
  local scope="global:work"
  local git_root
  git_root="$(git -C "${cwd}" rev-parse --show-toplevel 2>/dev/null)"
  if [[ -n "${git_root}" ]]; then
    local project_name
    project_name="$(basename "${git_root}")"
    scope="project:${project_name}"
  fi

  echo "[aimkgg] Routing through memory gateway (scope: ${scope})…" >&2

  # Build JSON payload
  local session_id
  session_id="${AIMKGG_SESSION_ID:-$(uuidgen 2>/dev/null || cat /proc/sys/kernel/random/uuid 2>/dev/null || date +%s)}"

  local payload
  payload=$(jq -n \
    --arg prompt "${prompt}" \
    --arg model "${model}" \
    --arg scope "${scope}" \
    --arg cwd "${cwd}" \
    --arg session_id "${session_id}" \
    '{
      prompt: $prompt,
      agent_id: "ollama-cli",
      app_id: "ollama-cli",
      scope: $scope,
      cwd: $cwd,
      session_id: $session_id,
      target_model: $model,
      tags: ["terminal"]
    }')

  local response
  response=$(curl -sf \
    --max-time "${GATEWAY_TIMEOUT}" \
    -X POST "${GATEWAY_URL}/chat" \
    -H "Content-Type: application/json" \
    -d "${payload}" 2>&1)

  local exit_code=$?
  if [[ $exit_code -ne 0 ]]; then
    echo "[aimkgg] Gateway request failed (exit ${exit_code}) — falling back to direct Ollama" >&2
    echo "[aimkgg] Gateway error: ${response}" >&2
    command ollama "$@"
    return $?
  fi

  # Print the model response
  echo "${response}" | jq -r '.response // empty' 2>/dev/null || echo "${response}"

  # Show memory stats if available
  local facts nodes episodes
  facts=$(echo "${response}" | jq -r '.memory_context_used.facts // 0' 2>/dev/null)
  nodes=$(echo "${response}" | jq -r '.memory_context_used.nodes // 0' 2>/dev/null)
  episodes=$(echo "${response}" | jq -r '.memory_context_used.episodes // 0' 2>/dev/null)
  if [[ -n "${facts}" ]]; then
    echo "" >&2
    echo "[aimkgg] Memory used — facts:${facts} nodes:${nodes} episodes:${episodes}" >&2
  fi
}

export -f ollama
