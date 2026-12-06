#!/bin/bash
# Mutual host watch — the external dead-man's switch for a fleet of monitor hosts.
#
# Every other notification this project sends is written by the host it reports on, so
# none of them can say "this host is dead" — and nobody notices an absent message. This
# script runs on a *peer*: it pings the hosts named in WATCH_TARGETS (plus an optional
# HTTP health check each) and alerts over Telegram when one stops answering. Point two
# hosts at each other and the loop is closed. Which host watches which deliberately
# lives in each host's env file, never in this repository.
#
# Driven by /etc/tapo-monitor/host-watch.env (also the systemd unit's EnvironmentFile):
#   WATCH_TARGETS   space-separated  name=ping_addr[,health=http://host:port/health[,fresh=SECONDS]]
#   WATCH_FAILS     consecutive misses before the first alert     (default 3)
#   WATCH_COOLDOWN  seconds between repeat alerts while still down (default 1800)
#   TAPO_ENV_FILE   env file carrying TELEGRAM_TOKEN / TELEGRAM_CHAT_ID
#                   (default /etc/tapo-monitor/secrets.env, same as pi_notify.sh)
#   WATCH_ORIGIN    name of this observer in outage alerts and log lines
#                   (default: the short hostname)
#   WATCH_CONTROL   space-separated name=addr of targets that must answer for this
#                   observer to be trusted (e.g. a public resolver). When none of them
#                   answers the watcher is the blind one: it says so in the log and
#                   alerts about nobody, instead of reporting every target as dead.
#
# A target may carry ,requires=<other target's name>: while that earlier-listed target
# misses its ping in this pass, the dependent one is skipped (its counters and episode
# stay untouched). Use it for devices behind a gateway: no gateway, no verdict.
#
# A health target may add ,fresh=<seconds> (digits) to catch a FROZEN daemon, not only a
# dead port: point health= at the daemon's /status endpoint (observability.status_port) and
# the target is healthy only if the page parses and the last tick is at most <seconds> old,
# measured as payload `now` minus `tick.at` (both the target's own clock, so a skewed clock
# on either side cannot fake or hide staleness). A null tick counts as stale only once
# `now - started_at` exceeds <seconds>. An unparseable body fails closed. A stale tick is
# its own finding ("answers but its loop is not advancing", reason=stale_tick) on the same
# health state and thresholds as a plain HTTP failure. Without health=, fresh= is ignored
# and reported as a configuration error (exit status 1), the ping check still runs.
#
# Pings that become alert-worthy in the same pass go out as ONE message ("3 targets
# unreachable at once"), and so do their recoveries: a shared cause (a site's mobile
# link, the watcher's own uplink) is one event, not one message per host.
#
# Ping and health are separate findings with separate state: a failing health URL on a
# host that still answers ping means "service dead, host alive" and alerts on its own.
# While ping is down the health check is skipped entirely — a dead host fails HTTP
# trivially, and one dead host should cost one alert, not two. The skipped episode is
# neither grown nor reset, so a service that stayed dead through a host outage still
# needs WATCH_FAILS fresh misses once the host is back.
#
# State (consecutive-miss counters, episode start, cooldown stamps) lives under
# /var/tmp/host-watch/, which survives a reboot of the watcher — a reboot must not
# forget that a peer is down, or the recovery message would lie about the duration.
set -uo pipefail

# When run by hand there is no EnvironmentFile=, so source the same file the unit uses.
# WATCH_STATE_DIR and HOST_WATCH_ENV_FILE exist so a dry run can redirect everything;
# production hosts have no reason to set either.
ENV_FILE="${HOST_WATCH_ENV_FILE:-/etc/tapo-monitor/host-watch.env}"
# Read as systemd reads it (no expansion, nothing executed), never sourced as shell.
# Safe EnvironmentFile reader, inlined: this script is installed standalone. Keep in
# sync with tools/lib/envfile.sh (no expansion, nothing executed, KEY=[A-Za-z_][A-Za-z0-9_]*).
# Echo "KEY<TAB>VALUE" pairs, one per valid line.
_envfile_parse() {
    local file="$1" line key val
    [[ -r "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line%"${line##*[![:space:]]}"}"
        [[ -z "$line" || "$line" == \#* || "$line" == \;* ]] && continue
        [[ "$line" == *=* ]] || continue
        key="${line%%=*}"
        val="${line#*=}"
        key="${key%"${key##*[![:space:]]}"}"
        [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        val="${val#"${val%%[![:space:]]*}"}"
        if [[ ${#val} -ge 2 && ( "${val:0:1}" == '"' || "${val:0:1}" == "'" ) \
              && "${val: -1}" == "${val:0:1}" ]]; then
            val="${val:1:${#val}-2}"
        fi
        printf '%s\t%s\n' "$key" "$val"
    done <"$file"
}

envfile_load() {
    local key val
    while IFS=$'\t' read -r key val; do
        export "$key=$val"
    done < <(_envfile_parse "$1")
}

# shellcheck disable=SC2317,SC2329  # unused here, kept identical to tools/lib/envfile.sh
envfile_get() {
    local want="$2" key val out=""
    while IFS=$'\t' read -r key val; do
        [[ "$key" == "$want" ]] && out="$val"
    done < <(_envfile_parse "$1")
    printf '%s' "$out"
}

envfile_load "$ENV_FILE"

SECRETS_FILE="${TAPO_ENV_FILE:-/etc/tapo-monitor/secrets.env}"
envfile_load "$SECRETS_FILE"

TARGETS="${WATCH_TARGETS:?WATCH_TARGETS missing (name=ping_addr[,health=url] ...)}"
FAILS="${WATCH_FAILS:-3}"
COOLDOWN="${WATCH_COOLDOWN:-1800}"
# The bot credential stays in its env var and is used inline below — assigning it to a
# local name trips the push-time credential scanner for no gain.
: "${TELEGRAM_TOKEN:?TELEGRAM_TOKEN missing}"
CHAT="${TELEGRAM_CHAT_ID:-${TELEGRAM_CHAT:?TELEGRAM_CHAT_ID missing}}"
STATE_DIR="${WATCH_STATE_DIR:-/var/tmp/host-watch}"
ORIGIN="${WATCH_ORIGIN:-$(hostname -s 2>/dev/null || echo unknown)}"

mkdir -p "$STATE_DIR"
NOW=$(date +%s)
failures=0
declare -A DOWN_NOW=()   # target name -> 1 when its ping missed in this pass
PENDING_DOWN=()          # "slug<TAB>text<TAB>name<TAB>minutes" ping alerts due this pass
PENDING_UP=()            # same, for ping recoveries

# Return 0 only when Telegram confirms "ok":true — the same contract as pi_notify.sh.
# Callers must treat anything else as "not sent": an unconfirmed alert must not arm a
# cooldown, and an unconfirmed recovery must not close an episode.
send_telegram() {
  local response code reason
  # The URL carries the bot credential, so it goes in through a curl config on a pipe and
  # never appears in argv (visible to every local user in /proc and ps). No --fail flag:
  # Telegram's refusal then arrives as a body with "ok":false, which tells a rejected
  # request from a transport failure without needing curl 7.76's --fail-with-body.
  response=$(curl -sS --connect-timeout 5 --max-time 10 -X POST \
    --config <(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TELEGRAM_TOKEN") \
    --data-urlencode "chat_id=${CHAT}" \
    --data-urlencode "text=$1" 2>&1)
  code=$?
  if [ "$code" -eq 0 ] && [[ "$response" == *'"ok":true'* ]]; then
    return 0
  fi
  # Never log curl's raw output: an error may echo the credential-bearing URL.
  case "$code" in
    0) reason=invalid_response ;;
    6) reason=dns_failure ;;
    7) reason=connect_failure ;;
    28) reason=transport_timeout ;;
    *) reason=transport_error ;;
  esac
  [[ "$response" == *'"ok":false'* ]] && reason=api_rejected
  echo "host-watch: Telegram send failed (not confirmed): $reason target=${2:-unknown} observer=$ORIGIN" >&2
  return 1
}

# Two echoes at a sub-second interval so a healthy pass costs about a second. Some ping
# builds allow sub-second intervals only to root; a refused flag is not a down host, so
# on a tool complaint (not a timeout) retry plainly with the echoes a second apart.
ping_ok() {
  local err
  PING_REASON=ok
  if err=$(ping -n -q -c 2 -i 0.3 -W 2 "$1" 2>&1); then
    return 0
  fi
  case "$err" in
    *nterval*|*permitted*|*privilege*|*nvalid*|*sage:*)
      if err=$(ping -n -q -c 2 -W 2 "$1" 2>&1); then
        return 0
      fi ;;
  esac
  # A cause name only, never ping's text: it echoes the target address.
  case "$err" in
    *"Network is unreachable"*|*"network is unreachable"*) PING_REASON=network_unreachable ;;
    *"Name or service not known"*|*"Temporary failure in name resolution"*) PING_REASON=dns_failure ;;
    *"Destination Host Unreachable"*|*"Destination Net Unreachable"*) PING_REASON=icmp_unreachable ;;
    *"100% packet loss"*) PING_REASON=no_reply ;;
    *) PING_REASON=ping_error ;;
  esac
  return 1
}

# $1 url  $2 optional freshness bound in seconds. Sets HEALTH_REASON on failure:
# http_failure (HTTP/transport), bad_status (body unusable) or stale_tick.
health_ok() {
  local body verdict
  HEALTH_REASON=ok
  if [ -z "${2:-}" ]; then
    curl -fsS --max-time 10 -o /dev/null "$1" 2>/dev/null || { HEALTH_REASON=http_failure; return 1; }
    return 0
  fi
  body=$(curl -fsS --max-time 10 "$1" 2>/dev/null) || { HEALTH_REASON=http_failure; return 1; }
  verdict=$(fresh_verdict "$body" "$2")
  case "$verdict" in
    ok) return 0 ;;
    stale) HEALTH_REASON=stale_tick ;;
    *) HEALTH_REASON=bad_status ;;
  esac
  return 1
}

# Print ok|stale|bad for a /status body. Fail closed: anything unexpected is "bad".
fresh_verdict() {
  local body="$1" fresh="$2" out=""
  if command -v jq >/dev/null 2>&1; then
    out=$(printf '%s' "$body" | jq -r --argjson f "$fresh" '
      if (.now | type) != "number" then "bad"
      elif (.tick | type) == "object" and (.tick.at | type) == "number" then
        (if (.now - .tick.at) <= $f then "ok" else "stale" end)
      elif .tick == null and (.started_at | type) == "number" then
        (if (.now - .started_at) > $f then "stale" else "ok" end)
      else "bad" end' 2>/dev/null)
  elif command -v python3 >/dev/null 2>&1; then
    out=$(printf '%s' "$body" | python3 -c '
import json, sys
f = float(sys.argv[1])
num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
try:
    d = json.load(sys.stdin)
    now, tick = d["now"], d.get("tick")
    if not num(now):
        print("bad")
    elif isinstance(tick, dict) and num(tick.get("at")):
        print("ok" if now - tick["at"] <= f else "stale")
    elif tick is None and num(d.get("started_at")):
        print("stale" if now - d["started_at"] > f else "ok")
    else:
        print("bad")
except Exception:
    print("bad")
' "$fresh" 2>/dev/null)
  fi
  case "$out" in ok|stale) printf '%s' "$out" ;; *) printf bad ;; esac
}

minutes_since() {
  local since
  since=$(cat "$1" 2>/dev/null || echo "$NOW")
  echo $(( (NOW - since) / 60 ))
}

# One check = one state trio under $STATE_DIR: consecutive misses, the episode's first
# miss, and an "alerted" flag recording that a recovery message is owed on return.
#   $1 state slug   $2 "up"|"down"   $3 alert text   $4 recovery text
#   $5 why the check failed (a cause name), for the log and the ping alert
process() {
  local slug="$1" state="$2" down_msg="$3" up_msg="$4" reason="${5:-unknown}"
  local miss_f="$STATE_DIR/$slug.miss"
  local since_f="$STATE_DIR/$slug.down_since"
  local alerted_f="$STATE_DIR/$slug.alerted"
  local stamp_f="$STATE_DIR/$slug.last_alert"
  local misses last mins

  if [ "$state" = up ]; then
    rm -f "$miss_f"
    if [ -f "$alerted_f" ]; then
      mins=$(minutes_since "$since_f")
      if [[ "$slug" == *.ping ]]; then
        PENDING_UP+=("$slug"$'\t'"$up_msg (down ${mins} min)"$'\t'"${slug%.ping}"$'\t'"$mins")
        return
      fi
      # Recovery is delivery-gated like the alert itself: a failed send keeps the
      # episode open so the next pass retries, instead of closing it in silence.
      if send_telegram "$up_msg (down ${mins} min)" "$slug"; then
        echo "host-watch: $slug recovery delivered observer=$ORIGIN"
        rm -f "$alerted_f" "$stamp_f" "$since_f"
      else
        failures=$((failures + 1))
      fi
    else
      rm -f "$since_f" "$stamp_f"
    fi
    return
  fi

  misses=$(( $(cat "$miss_f" 2>/dev/null || echo 0) + 1 ))
  echo "$misses" > "$miss_f"
  [ -f "$since_f" ] || echo "$NOW" > "$since_f"
  if [ "$misses" -lt "$FAILS" ]; then
    # Never alert on a lone miss: a lost echo pair is routine on a wireless hop, and
    # the daemon already reports its own camera problems. Log it so a later "why did
    # the alert take six minutes" has an answer in the journal.
    echo "host-watch: $slug miss $misses/$FAILS reason=$reason observer=$ORIGIN"
    return
  fi
  last=$(cat "$stamp_f" 2>/dev/null || echo 0)
  if [ $((NOW - last)) -lt "$COOLDOWN" ]; then
    echo "host-watch: $slug still down, cooldown active reason=$reason observer=$ORIGIN"
    return
  fi
  mins=$(minutes_since "$since_f")
  # The cooldown stamp is written only after Telegram confirms, mirroring pi_notify.sh:
  # an unconfirmed alert retries on the next pass instead of consuming its cooldown.
  # A ping outage says who observed it and why the echo failed: "network_unreachable"
  # points at the watcher's own link, not at the target.
  if [[ "$slug" == *.ping ]]; then
    down_msg="$down_msg (${mins} min; ${reason}; seen from ${ORIGIN})"
    PENDING_DOWN+=("$slug"$'\t'"$down_msg"$'\t'"${slug%.ping}"$'\t'"$mins")
    return
  else
    down_msg="$down_msg (${mins} min)"
  fi
  if send_telegram "$down_msg" "$slug"; then
    echo "host-watch: $slug outage delivered reason=$reason observer=$ORIGIN"
    echo "$NOW" > "$stamp_f"
    : > "$alerted_f"
  else
    failures=$((failures + 1))
  fi
}

# A watcher that cannot reach any control target has lost its own uplink: whatever it
# would conclude about the others is worthless, so stay silent (and say why in the log).
if [ -n "${WATCH_CONTROL:-}" ]; then
  control_ok=0
  # shellcheck disable=SC2086
  for control in $WATCH_CONTROL; do
    if [ -z "${control%%=*}" ] || [ "${control%%=*}" = "$control" ]; then
      echo "host-watch: cannot parse control '$control' (want name=addr)" >&2
      exit 1
    fi
    if ping_ok "${control#*=}"; then control_ok=1; break; fi
  done
  if [ "$control_ok" -eq 0 ]; then
    echo "host-watch: observer blind, no control target answers; no verdicts this pass observer=$ORIGIN"
    exit 0
  fi
fi

# Word splitting is the parse: WATCH_TARGETS is a space-separated list by contract.
# shellcheck disable=SC2086
for target in $TARGETS; do
  name="${target%%=*}"
  rest="${target#*=}"
  if [ -z "$name" ] || [ "$name" = "$target" ] || [ -z "$rest" ]; then
    echo "host-watch: cannot parse target '$target' (want name=ping_addr[,health=url])" >&2
    failures=$((failures + 1))
    continue
  fi
  requires=""
  if [[ "$rest" =~ ,requires=([^,]*) ]]; then
    requires="${BASH_REMATCH[1]}"
    rest="${rest/,requires=${requires}/}"
  fi
  fresh=""
  if [[ "$rest" =~ ,fresh=([0-9]+)(,|$) ]]; then
    fresh="${BASH_REMATCH[1]}"
    rest="${rest/,fresh=${fresh}/}"
  fi
  addr="${rest%%,*}"
  health=""
  case "$rest" in
    *,health=*) health="${rest#*,health=}" ;;
  esac
  slug="${name//[^a-zA-Z0-9_-]/_}"
  if [ -n "$fresh" ] && [ -z "$health" ]; then
    echo "host-watch: $name has fresh= without health=; ignoring fresh" >&2
    failures=$((failures + 1))
    fresh=""
  fi

  if [ -n "$requires" ] && [ -n "${DOWN_NOW[$requires]:-}" ]; then
    echo "host-watch: $name skipped, requires $requires which is not answering observer=$ORIGIN"
    continue
  fi

  if ping_ok "$addr"; then
    process "$slug.ping" up \
      "🔴 host-watch: $name unreachable" \
      "🟢 host-watch: $name reachable again" ok
    if [ -n "$health" ]; then
      if health_ok "$health" "$fresh"; then
        process "$slug.health" up \
          "🟠 host-watch: $name health check failing" \
          "🟢 host-watch: $name health check ok again"
      elif [ "$HEALTH_REASON" = stale_tick ]; then
        process "$slug.health" down \
          "🟠 host-watch: $name answers but its loop is not advancing (stale tick, over ${fresh} s)" \
          "🟢 host-watch: $name health check ok again" stale_tick
      else
        process "$slug.health" down \
          "🟠 host-watch: $name health check failing" \
          "🟢 host-watch: $name health check ok again" "$HEALTH_REASON"
      fi
    fi
  else
    DOWN_NOW[$name]=1
    process "$slug.ping" down \
      "🔴 host-watch: $name unreachable" \
      "🟢 host-watch: $name reachable again" "$PING_REASON"
  fi
done

# One message per pass for what became alert-worthy together. A single target keeps its
# own wording; several share a cause often enough (a site's mobile link) to say so.
flush_group() {
  local kind="$1"; shift
  local entries=("$@") n=$# names="" longest=0 text entry slug name mins
  [ "$n" -eq 0 ] && return
  if [ "$n" -eq 1 ]; then
    IFS=$'\t' read -r slug text name mins <<<"${entries[0]}"
  else
    for entry in "${entries[@]}"; do
      IFS=$'\t' read -r slug _ name mins <<<"$entry"
      names="$names$name, "
      [ "$mins" -gt "$longest" ] && longest="$mins"
    done
    names="${names%, }"
    if [ "$kind" = down ]; then
      text="🔴 host-watch: $n targets unreachable at once: $names (longest ${longest} min; seen from ${ORIGIN})"
    else
      text="🟢 host-watch: $n targets reachable again: $names (longest down ${longest} min)"
    fi
  fi
  if send_telegram "$text" "group-$kind"; then
    echo "host-watch: $kind group of $n delivered observer=$ORIGIN"
    for entry in "${entries[@]}"; do
      IFS=$'\t' read -r slug _ name mins <<<"$entry"
      if [ "$kind" = down ]; then
        echo "$NOW" > "$STATE_DIR/$slug.last_alert"
        : > "$STATE_DIR/$slug.alerted"
      else
        rm -f "$STATE_DIR/$slug.alerted" "$STATE_DIR/$slug.last_alert" "$STATE_DIR/$slug.down_since"
      fi
    done
  else
    failures=$((failures + 1))
  fi
}
flush_group down "${PENDING_DOWN[@]}"
flush_group up "${PENDING_UP[@]}"

# Down targets are findings, not failures of this script; the exit code reports only
# what broke in the watcher itself (unparseable target, unconfirmed Telegram send), so
# the unit's OnFailure hook fires for a blind watchman and stays quiet for a dead peer.
[ "$failures" -eq 0 ] || exit 1
exit 0
