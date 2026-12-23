#!/usr/bin/env bash
# Helpers for the Provider Watcher. Source this, then call read_options.

# read_options [options.json path] -> sets AUTO_UPDATE, UPDATE_INTERVAL_HOURS,
# UPDATE_INTERVAL, MA_CONTAINER and MA_PYTHON_VERSION.
# Boolean is parsed WITHOUT jq's `//` (which coerces an explicit false to the
# default); auto-update is opt-in, so anything but an explicit true is false.
read_options() {
    f="${1:-/data/options.json}"
    AUTO_UPDATE="false"; UPDATE_INTERVAL_HOURS=24
    MA_CONTAINER="auto"; MA_PYTHON_VERSION="auto"
    if [ -r "$f" ]; then
        AUTO_UPDATE="$(jq -r 'if .auto_update == true then "true" else "false" end' "$f" 2>/dev/null || echo false)"
        UPDATE_INTERVAL_HOURS="$(jq -r 'if (.update_interval_hours|type)=="number" then (.update_interval_hours|floor) else 24 end' "$f" 2>/dev/null || echo 24)"
        MA_CONTAINER="$(jq -r 'if (.ma_container|type)=="string" then .ma_container else "auto" end' "$f" 2>/dev/null || echo auto)"
        MA_PYTHON_VERSION="$(jq -r 'if (.python_version|type)=="string" then .python_version else "auto" end' "$f" 2>/dev/null || echo auto)"
    fi
    case "$UPDATE_INTERVAL_HOURS" in ''|*[!0-9-]*) UPDATE_INTERVAL_HOURS=24 ;; esac   # non-integer -> default
    [ "$UPDATE_INTERVAL_HOURS" -lt 1 ] 2>/dev/null && UPDATE_INTERVAL_HOURS=1          # 0/negative -> 1
    UPDATE_INTERVAL=$((UPDATE_INTERVAL_HOURS * 3600))
    # Both are typed into the Configuration tab and handed to docker, so
    # anything other than a plain container name or python3.N means detection.
    case "$MA_CONTAINER" in ''|*[!A-Za-z0-9_.-]*) MA_CONTAINER="auto" ;; esac
    case "$MA_PYTHON_VERSION" in python3.[0-9]|python3.[0-9][0-9]) ;; *) MA_PYTHON_VERSION="auto" ;; esac
}

# Inject source: the auto-updated cache in /data when auto-update is ENABLED and a
# cache exists, else the copy baked into the image at build time. Disabling
# auto-update reverts to the bundled copy (the cache is kept for re-enabling), so
# opting out actually stops running fetched branch-head code. /data survives
# add-on rebuilds.
provider_src() { if [ "${AUTO_UPDATE:-false}" = "true" ] && [ -d "$CACHE" ]; then printf '%s' "$CACHE"; else printf '%s' "$BUNDLED"; fi; }

# Re-resolve the newest release before each fetch, unless the install was
# pinned with --ref. Without this the watcher would sit on whatever tag was
# current when it was installed and never see a later release.
#
# Always returns 0. A failure here keeps the URL we already had, which is the
# documented contract: a fetch that cannot reach GitHub leaves the running
# provider alone rather than failing the watcher.
resolve_tarball_url() {
    [ "${TRACK_RELEASES:-0}" = "1" ] || return 0
    _u="$(curl -fsSL --connect-timeout 10 --max-time 30 -o /dev/null \
        -w '%{url_effective}' \
        "https://github.com/$REPO_OWNER/$REPO_NAME/releases/latest" 2>/dev/null)" || return 0
    case "$_u" in
        */releases/tag/*)
            REF="${_u##*/releases/tag/}"
            TARBALL_URL="https://codeload.github.com/$REPO_OWNER/$REPO_NAME/tar.gz/$REF"
            ;;
    esac
    return 0
}

# Fetch the latest provider from GitHub into $CACHE.
# Return: 0 = updated (changed), 2 = unchanged, 1 = fetch/parse failed.
# On 0, FETCHED_VERSION holds the version that was cached.
fetch_latest() {
    resolve_tarball_url
    tmp="$(mktemp -d 2>/dev/null || mktemp -d -t maw)" || return 1
    if ! curl -fsSL --connect-timeout 10 --max-time 120 "$TARBALL_URL" -o "$tmp/p.tgz" 2>/dev/null; then
        echo "auto-update: download failed"; rm -rf "$tmp"; return 1
    fi
    if ! tar -xzf "$tmp/p.tgz" -C "$tmp" 2>/dev/null; then
        echo "auto-update: extract failed"; rm -rf "$tmp"; return 1
    fi
    nd="$(find "$tmp" -maxdepth 3 -type d -name ytmusic_free 2>/dev/null | head -n1)"
    if [ -z "$nd" ]; then
        echo "auto-update: ytmusic_free not found in tarball"; rm -rf "$tmp"; return 1
    fi
    # hash file contents by RELATIVE path (cd into $nd) so a random tmp dir name
    # doesn't change the digest -> stable across fetches of identical code
    nh="$( (cd "$nd" && find . -type f -exec sha256sum {} \; 2>/dev/null | sort) | sha256sum | awk '{print $1}')"
    oh="$(cat "$HASHFILE" 2>/dev/null || echo none)"
    if [ "$nh" = "$oh" ] && [ -d "$CACHE" ]; then rm -rf "$tmp"; return 2; fi
    # stage-and-swap so a failed copy never wipes a good cache
    rm -rf "$CACHE.new"
    mkdir -p "$CACHE.new" && cp -a "$nd/." "$CACHE.new/" || { rm -rf "$tmp" "$CACHE.new"; return 1; }
    rm -rf "$CACHE" && mv "$CACHE.new" "$CACHE" || { rm -rf "$tmp"; return 1; }
    printf '%s\n' "$nh" > "$HASHFILE"
    # Read it from the cache rather than $nd, which is about to be deleted.
    FETCHED_VERSION="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' \
        "$CACHE/__init__.py" 2>/dev/null | head -n1)"
    [ -n "$FETCHED_VERSION" ] || FETCHED_VERSION="unknown"
    # ${REF:-} because run.sh defines REF but this library is also sourced on
    # its own by the test suite, which runs under set -u.
    echo "auto-update: cached provider $FETCHED_VERSION from ${REF:-the configured ref} ($nh)"
    rm -rf "$tmp"; return 0
}

# ma_container_id -> the running container named exactly $MA, or nothing.
# Compares names itself rather than using docker's name filter, which matches
# any part of a name: with both the stable and the beta server installed, the
# filter for "..._music_assistant" also returned "..._music_assistant_beta",
# and the two ids together never equalled the one the watcher had seen. An
# empty $MA asks docker nothing, since it would match every container.
ma_container_id() {
    [ -n "${MA:-}" ] || return 0
    docker ps --no-trunc --format '{{.ID}} {{.Names}}' 2>/dev/null \
        | awk -v n="$MA" '$2 == n { print $1; exit }'
}
