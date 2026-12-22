#!/usr/bin/env bash

# What the installer saw on the host. The container name is tried first and
# looked up again by name when it is gone; the Python version is only used when
# the container cannot be asked. Both are empty in the add-on store package.
# The ma_container and python_version options on the Configuration tab win.
MA_DEFAULT=""
PYTHON_DEFAULT=""
# The installer to point re-run hints at; empty in the add-on store package.
INSTALLER_URL=""
BUNDLED="/provider/ytmusic_free"
CACHE="/data/ytmusic_free"
HASHFILE="/data/ytmusic_free.sha256"
# Where auto-update pulls the provider from. Baked from the installer's
# --repo-owner/--ref so a fork self-updates from its own source.
REPO_OWNER="sproft"
REPO_NAME="ytmusic-free-provider"
REF="v1.6.0"
TARBALL_URL="https://codeload.github.com/sproft/ytmusic-free-provider/tar.gz/v1.6.0"
# 1 when the install resolved a release rather than being pinned with --ref. The
# watcher then re-resolves the newest release on every poll, so a new release is
# picked up instead of the tag being frozen at install time. A --ref install
# stays on exactly what was asked for.
TRACK_RELEASES=1
# The provider version baked into this image, reported on start so a bug report
# can name it without digging through Music Assistant's own log.
BUNDLED_VERSION="1.6.0"
# How long to wait for the configured MA container to appear before logging a
# loud ERROR. Catches the case where the installer's auto-detect fallback
# baked in a container name that does not exist on this host (issue #11).
MISSING_GRACE_SECONDS=60

# Add-on options (Configuration tab): opt-in auto-update from GitHub, and the
# container / Python version overrides. Parsing + validation live in a
# sourceable helper so they can be unit-tested.
. /watcher_lib.sh
read_options

# An empty name means "find it": resolve_ma looks the container up by name.
MA="$MA_DEFAULT"
[ "$MA_CONTAINER" = "auto" ] || MA="$MA_CONTAINER"

echo "[$(date)] Provider Watcher starting..."
echo "[$(date)] Add-on 1.6.0, bundling provider $BUNDLED_VERSION from v1.6.0"
echo "[$(date)] Watching for container name: ${MA:-(found by name at runtime)}"

if ! docker info > /dev/null 2>&1; then
    echo "[$(date)] ERROR: No Docker socket (is Protection Mode off?)"
    sleep 300
    exit 1
fi
echo "[$(date)] Docker OK"

log() { echo "[$(date)] $*"; }

# Two watchers each reinstall the provider and restart the server on every
# container start. That happens after switching between the add-on store
# package and a locally installed watcher without removing the other one.
WATCHERS="$(docker ps --format '{{.Names}}' 2>/dev/null \
             | grep -E '^(addon|app)_[0-9a-z]+_ma_provider_watcher$' || true)"
if [ "$(printf '%s\n' "$WATCHERS" | grep -c .)" -gt 1 ]; then
    log "WARNING: more than one Provider Watcher is running:"
    printf '%s\n' "$WATCHERS" | sed "s/^/[$(date)]   /"
    log "Stop and uninstall all but one of them, or each start of the server"
    log "installs the provider and restarts it twice."
fi

# Re-resolve the container name at runtime rather than trusting what the
# installer baked in. Supervisor renamed add-on containers from "addon_*" to
# "app_*" (issue #54), and every watcher installed before that kept the old name
# in this file and silently stopped updating anyone: there is no install-time
# error to notice, because the name was correct when it was written.
#
# Anything auto-updating a container it addresses by a fixed name has to be able
# to recover when the platform renames it, so this now re-detects whenever the
# configured name is absent, and only falls back to complaining when nothing at
# all matches.
MA_NAME_RE='^(addon|app)_[0-9a-f]+_music_assistant(_beta|_nightly|_dev)?$'

resolve_ma() {
    if [ -n "$MA" ] && docker inspect "$MA" >/dev/null 2>&1; then
        return 0
    fi
    _found="$(docker ps --format '{{.Names}}' 2>/dev/null \
               | grep -E "$MA_NAME_RE" | head -n1 || true)"
    if [ -n "$_found" ] && [ "$_found" != "$MA" ]; then
        if [ -n "$MA" ]; then
            log "Configured container '$MA' is not present; using '$_found' instead."
            log "HINT: this usually means the add-on container was renamed. The"
            log "      watcher has adapted; to make it permanent, set ma_container"
            log "      on this add-on's Configuration tab."
        else
            log "Found the Music Assistant container: $_found"
        fi
        MA="$_found"
        return 0
    fi
    return 1
}

# The running container's id, or nothing. Never asks docker about an empty
# name, because an empty name filter matches every container on the host.
ma_container_id() {
    [ -n "$MA" ] || return 0
    docker ps -q --no-trunc --filter name="$MA" 2>/dev/null
}

# The Python version the server runs, read from inside the container each time
# the provider is installed: the server image moves to newer Pythons (3.13 to
# 3.14 so far), and a version fixed at install time then copies the provider
# where nothing loads it. The Configuration tab's python_version wins, and the
# installer's detection is the fallback.
ma_python() {
    if [ "$MA_PYTHON_VERSION" != "auto" ]; then
        printf '%s' "$MA_PYTHON_VERSION"
        return 0
    fi
    _py="$(docker exec "$MA" sh -c 'ls /app/venv/lib/ 2>/dev/null' \
            | grep -E '^python3\.[0-9]+$' | head -n1 || true)"
    [ -n "$_py" ] || _py="$PYTHON_DEFAULT"
    [ -n "$_py" ] || return 1
    printf '%s' "$_py"
}

# provider_src() and fetch_latest() come from /watcher_lib.sh (sourced above).

install_provider() {
    src="$(provider_src)"
    echo "[$(date)] Installing ytmusic_free provider from $src ..."
    sleep 3
    if ! py="$(ma_python)"; then
        echo "[$(date)] ERROR: could not tell which Python '$MA' runs. Set python_version on this add-on's Configuration tab (for example python3.13), then restart the add-on."
        return 1
    fi
    DST="/app/venv/lib/$py/site-packages/music_assistant/providers"
    # Clear any stale in-place copy so docker cp is a clean replace, not a merge:
    # files deleted upstream would otherwise linger across periodic auto-updates
    # (docker restart keeps the container filesystem). Mirrors install_provider.sh.
    docker exec "$MA" rm -rf "$DST/ytmusic_free" 2>/dev/null || true
    docker cp "$src" "$MA:$DST/" && echo "[$(date)] Copied OK ($py)" || { echo "[$(date)] ERROR: cp failed"; return 1; }
    docker restart "$MA" && echo "[$(date)] MA restarted" || echo "[$(date)] ERROR: restart failed"
}

warn_if_ma_misconfigured() {
    # If the configured container name doesn't match anything, give the
    # user enough information to fix it. Always check at least one known
    # candidate so the diagnostic surfaces even when nothing matches $MA.
    found="$(docker ps --format '{{.Names}}' 2>/dev/null | grep -E 'music' || true)"
    echo "[$(date)] ERROR: no container matched name '${MA:-music_assistant}' after ${MISSING_GRACE_SECONDS}s."
    if [ -n "$found" ]; then
        echo "[$(date)] HINT: containers with 'music' in the name on this host:"
        printf '%s\n' "$found" | sed "s/^/[$(date)]   /"
        echo "[$(date)] HINT: set ma_container on this add-on's Configuration tab to the right name, then restart the add-on."
        if [ -n "$INSTALLER_URL" ]; then
            echo "[$(date)] HINT: or re-run the installer with the right --ma-id:"
            echo "[$(date)]   curl -fsSL $INSTALLER_URL | sh -s -- --ma-id <name> --force"
        fi
    else
        echo "[$(date)] HINT: docker ps shows no container with 'music' in the name. Is the Music Assistant add-on installed and running?"
    fi
}

# Prime the cache with the latest provider before the first inject (opt-in).
if [ "$AUTO_UPDATE" = "true" ]; then
    log "auto-update enabled (checking every ${UPDATE_INTERVAL_HOURS}h); fetching latest..."
    fetch_latest || true
else
    log "auto-update disabled; using the bundled provider copy."
fi
log "provider source: $(provider_src)"

# Adapt to a renamed container before the first inject, so a watcher installed
# under the old "addon_*" naming starts working again on its next restart
# instead of silently doing nothing.
resolve_ma || true

LAST_ID=$(ma_container_id)
if [ -n "$LAST_ID" ]; then
    echo "[$(date)] MA running (${LAST_ID:0:12}), installing provider..."
    install_provider
else
    echo "[$(date)] MA not running, waiting..."
fi

echo "[$(date)] Watching MA container starts (docker events; 60s safety pass)..."
MISSING_SINCE=0
MISSING_WARNED=0
LAST_UPDATE=$(date +%s)
[ -z "$LAST_ID" ] && MISSING_SINCE=$(date +%s)

check_once() {
    CUR_ID=$(ma_container_id)
    if [ -n "$CUR_ID" ] && [ "$CUR_ID" != "$LAST_ID" ]; then
        echo "[$(date)] New MA container (${CUR_ID:0:12}), reinstalling..."
        LAST_ID="$CUR_ID"
        install_provider
        MISSING_SINCE=0
        MISSING_WARNED=0
    elif [ -z "$CUR_ID" ] && [ -n "$LAST_ID" ]; then
        echo "[$(date)] MA stopped"
        LAST_ID=""
        MISSING_SINCE=$(date +%s)
    elif [ -z "$CUR_ID" ] && [ "$MISSING_WARNED" -eq 0 ] && [ "$MISSING_SINCE" -gt 0 ]; then
        if [ $(($(date +%s) - MISSING_SINCE)) -ge "$MISSING_GRACE_SECONDS" ]; then
            # A container that has gone missing and stayed missing is exactly
            # the symptom of a rename, so try to re-resolve before concluding
            # the user has misconfigured something.
            if resolve_ma; then
                MISSING_SINCE=$(date +%s)
            else
                warn_if_ma_misconfigured
                MISSING_WARNED=1
            fi
        fi
    fi
    # Periodic auto-update: fetch latest; reinject + restart MA only on change.
    if [ "$AUTO_UPDATE" = "true" ]; then
        now=$(date +%s)
        if [ $((now - LAST_UPDATE)) -ge "$UPDATE_INTERVAL" ]; then
            LAST_UPDATE=$now
            if fetch_latest; then
                # Names the version rather than claiming one. Before releases
                # existed this line said "new provider version detected" when
                # what it had actually seen was a changed sha256 (issue #68).
                log "auto-update: provider $FETCHED_VERSION is new here -> reinstalling"
                CUR_ID=$(ma_container_id)
                if [ -n "$CUR_ID" ]; then LAST_ID="$CUR_ID"; install_provider; fi
            fi
        fi
    fi
}

# docker events blocks while nothing happens: no 10 s wakeups, and a new MA
# container is seen at once instead of up to 10 s later. A read that times out
# (60 s) is the safety pass (auto-update timer, a missed event); a read that
# ends means the event stream died and is reopened.
events_open() {
    exec 3< <(docker events --filter type=container --filter event=start --format '{{.Actor.Attributes.name}}' 2>/dev/null)
}

events_open
while true; do
    EV=""
    RC=0
    read -r -t 60 EV <&3 || RC=$?
    if [ "$RC" -eq 0 ]; then
        case "$EV" in
            *music_assistant*) resolve_ma || true ;;
        esac
    elif [ "$RC" -le 128 ]; then
        sleep 5
        events_open
    fi
    check_once
done
