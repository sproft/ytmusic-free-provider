#!/bin/sh
# Install the Provider Watcher add-on for the ytmusic_free provider.
#
# Portable across HAOS (BusyBox ash) and Supervised installs. Uses curl + tar
# instead of git so it runs on HAOS, where git is not available.
#
# Usage:
#   sh install_watcher_addon.sh [--force] [--repo-owner OWNER] [--ref REF] [--ma-id ID]
#                               [--python-version VER] [--addons-dir DIR]
#   sh scripts/install_watcher_addon.sh --repository-addon ma_provider_watcher --force
#
# The second form is for maintainers, run from a checkout: it writes the same
# add-on as the package this repository offers in Home Assistant's add-on store
# (repository.yaml), with nothing detected at install time. CI checks that the
# committed ma_provider_watcher/ matches its output.
#
# See WATCHER_ADDON.md for the underlying manual procedure.

set -eu

REPO_OWNER="sproft"
REPO_NAME="ytmusic-free-provider"
ADDON_SLUG="ma_provider_watcher"
ADDON_NAME="Provider Watcher"
# The add-on's own version line, deliberately NOT the provider's.
#
# It cannot track the provider version, because it has to be strictly greater
# than what existing installs already carry and those carry "1.0.<14-digit
# timestamp>" from the scheme this replaces. Home Assistant orders 1.0.0.x BELOW
# 1.0.20260813112233 -- it compares the third section, 0 against a 14-digit
# number -- so anything on the 1.x line would strand every current user on a
# version they can never update from. Starting a 2.x line clears that.
#
# The provider version is what people actually need in a bug report, so it is
# reported separately: in the add-on description below, and by the watcher on
# every start. Issue #68.
ADDON_VERSION_LINE="2.0.0"

# Still timestamped, so the version is strictly greater on every run and Home
# Assistant rebuilds the image. Without that, re-running the installer to fix
# the Python version or MA ID silently keeps the stale cached run.sh (issue
# #22). A content hash would avoid the occasional update prompt for identical
# code, but hashes have no order, and Home Assistant's update entity needs a
# strictly greater version to enable the Install button. A missed rebuild is
# the more expensive failure, so the timestamp stays.
ADDON_VERSION="$ADDON_VERSION_LINE.$(date +%Y%m%d%H%M%S)"

# Empty means "resolve the newest published release". --ref pins to a branch,
# tag or commit, and pinning also stops auto-update from following releases.
REF=""
FORCE=0
MA_ID=""
PYTHON_VERSION=""
ADDONS_DIR=""
# Set by --repository-addon: write the add-on store package there instead of
# installing a local add-on.
REPOSITORY_ADDON=""

log()  { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"; }

# Print the newest published release tag, or fail if there is not one.
#
# Follows the redirect on the HTML /releases/latest rather than reading the JSON
# API, because that needs no jq: jq is not a dependency of this script and is
# absent from a stock HAOS BusyBox. GitHub excludes prereleases from "latest",
# so publishing a release candidate does not change what new installs get. When
# no non-prerelease exists the redirect lands on /releases with no /tag/
# segment, which is the "no releases yet" case.
latest_release_tag() {
    _resolved="$(curl -fsSL -o /dev/null -w '%{url_effective}' \
        "https://github.com/$REPO_OWNER/$REPO_NAME/releases/latest" 2>/dev/null)" \
        || return 1
    case "$_resolved" in
        */releases/tag/*) printf '%s\n' "${_resolved##*/releases/tag/}" ;;
        *) return 1 ;;
    esac
}

# Pick the ref to install when --ref was not given, and record whether the
# add-on should keep following releases afterwards.
#
# Falls back to main rather than aborting: no release yet, a GitHub outage and a
# rate-limited host all land here, and refusing to install would be a worse
# answer than installing branch head and saying so loudly. TRACK_RELEASES stays
# 1 in that case, so a watcher installed during an outage starts following
# releases as soon as it can reach GitHub again.
TRACK_RELEASES=0
resolve_ref() {
    if [ -n "$REF" ]; then
        log "Pinned to --ref $REF; auto-update will follow it rather than releases."
        return 0
    fi
    TRACK_RELEASES=1
    if REF="$(latest_release_tag)" && [ -n "$REF" ]; then
        log "Installing the latest release: $REF"
    else
        REF="main"
        log "WARN: could not resolve a published release (none yet, or GitHub"
        log "      unreachable). Falling back to branch head: $REF"
    fi
}

# A candidate is only usable if it is a directory we can actually write into.
# Some add-ons mount the add-ons share read-only (or owned by another uid), so
# [ -d ] alone would pick a dir the install then fails to write -- probe for real.
writable_dir() {
    [ -d "$1" ] || return 1
    _probe="$1/.maw_write_test.$$"
    if ( : > "$_probe" ) 2>/dev/null; then
        rm -f "$_probe" 2>/dev/null
        return 0
    fi
    return 1
}

usage() {
    cat <<EOF
Usage: sh install_watcher_addon.sh [options]

Options:
  --force, -f               Overwrite existing add-on directory without prompting
  --repo-owner OWNER        Repository owner (default: sproft)
  --ref REF                 Branch to download; auto-update follows this branch head (default: main)
  --ma-id ID                Music Assistant container ID (default: auto-detect)
  --python-version VER      MA Python version, e.g. python3.13 (default: auto-detect)
  --addons-dir DIR          Local add-ons directory (default: auto-detect HAOS vs. Supervised)
  --repository-addon DIR    Maintainers: write the add-on store package to DIR instead,
                            run from a checkout (see repository.yaml)
  --help, -h                Show this help
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --force|-f) FORCE=1 ;;
        --repo-owner) shift; REPO_OWNER="${1:-}" ;;
        --ref) shift; REF="${1:-}" ;;
        --ma-id) shift; MA_ID="${1:-}" ;;
        --python-version) shift; PYTHON_VERSION="${1:-}" ;;
        --addons-dir) shift; ADDONS_DIR="${1:-}" ;;
        --repository-addon) shift; REPOSITORY_ADDON="${1:-}" ;;
        --help|-h) usage; exit 0 ;;
        *) die "unknown option: $1 (try --help)" ;;
    esac
    shift || true
done

# URL of this script, used in re-run hints (including the one baked into the
# generated run.sh) so they are copy-pasteable. Honors --repo-owner / --ref, and
# shows the "sh -s --" pipe form: the documented install is "curl ... | sh",
# where a bare "--flag" is parsed by sh itself and fails with "sh: bad option".
# Without --ref this is main, where the README's install command points: REF is
# only resolved to a release further down, and an empty one made this URL 404.
SCRIPT_URL="https://raw.githubusercontent.com/$REPO_OWNER/$REPO_NAME/${REF:-main}/scripts/install_watcher_addon.sh"

# --- Add-on store package (--repository-addon) -------------------------------
#
# What a local install detects on the host (container, Python version) is left
# to the watcher at runtime here, and the image downloads the provider release
# whose number the add-on carries. The output therefore depends on the checkout
# alone, which is what lets CI compare it with the committed package.
if [ -n "$REPOSITORY_ADDON" ]; then
    _checkout="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)" || _checkout=""
    PROVIDER_VERSION="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' \
        "$_checkout/ytmusic_free/__init__.py" 2>/dev/null | head -n1)"
    [ -n "$PROVIDER_VERSION" ] \
        || die "--repository-addon reads the provider version from the checkout this script is in; run it as: sh scripts/install_watcher_addon.sh --repository-addon ma_provider_watcher --force"
    ADDON_VERSION="$PROVIDER_VERSION"
    REF="v$PROVIDER_VERSION"
    TRACK_RELEASES=1
    ADDONS_DIR="$(dirname "$REPOSITORY_ADDON")"
fi

# --- Preflight ---------------------------------------------------------------

if [ -z "$REPOSITORY_ADDON" ]; then
    log "Preflight checks..."
    need curl
    need tar
    need mkdir
    need cp
    need rm

    # --- Resolve the ref to install ------------------------------------------
    #
    # After the preflight, because it needs curl.
    resolve_ref
fi

# --- Detect add-ons directory -----------------------------------------------

if [ -z "$ADDONS_DIR" ]; then
    # Probe known local add-ons locations, most-standard first. Notes:
    #  - Inside the SSH / Samba / Terminal add-on (the common case) the local
    #    repo is mapped to /addons; host paths below are invisible there.
    #  - HA renamed the Supervisor "addons" tree to "apps" (HAOS 18+, mirroring
    #    `ha apps` replacing the deprecated `ha addons`), so the modern layout is
    #    .../apps/local while older installs still use .../addons/local.
    #  - Supervised reads its data share from /etc/hassio.json ("data" key);
    #    the default moved from /usr/share/hassio to /var/lib/homeassistant.
    # /root/addons (a prior fallback) is intentionally dropped: it is not used by
    # any supported install type.
    _data_share=""
    if [ -r /etc/hassio.json ]; then
        _data_share="$(sed -n 's/.*"data" *: *"\([^"]*\)".*/\1/p' \
                       /etc/hassio.json 2>/dev/null | head -n1)"
    fi
    for _cand in \
        /addons \
        /addons/local \
        /data/apps/local \
        /data/addons/local \
        /mnt/data/supervisor/apps/local \
        /mnt/data/supervisor/addons/local \
        ${_data_share:+"$_data_share/apps/local" "$_data_share/addons/local"} \
        /var/lib/homeassistant/apps/local \
        /var/lib/homeassistant/addons/local \
        /usr/share/hassio/apps/local \
        /usr/share/hassio/addons/local
    do
        [ -d "$_cand" ] || continue
        if writable_dir "$_cand"; then
            ADDONS_DIR="$_cand"
            log "Detected local add-ons path: $ADDONS_DIR"
            break
        fi
        log "WARN: $_cand exists but is not writable; skipping."
    done
    if [ -z "$ADDONS_DIR" ]; then
        die "could not find a writable local add-ons directory (probed /addons, /data/{apps,addons}/local, /mnt/data/supervisor/{apps,addons}/local, /var/lib/homeassistant/{apps,addons}/local, /usr/share/hassio/{apps,addons}/local). Pass --addons-dir explicitly. Inside the SSH/Samba add-on use --addons-dir /addons; on the HAOS host console use --addons-dir /mnt/data/supervisor/apps/local. Re-run e.g.: curl -fsSL $SCRIPT_URL | sh -s -- --addons-dir /addons"
    fi
else
    [ -d "$ADDONS_DIR" ] || die "add-ons directory does not exist: $ADDONS_DIR"
fi

ADDON_DIR="$ADDONS_DIR/$ADDON_SLUG"
[ -z "$REPOSITORY_ADDON" ] || ADDON_DIR="$REPOSITORY_ADDON"

# --- Detect MA container & Python version (best effort) ---------------------
#
# Local installs only. The add-on store package has no host to look at when it
# is generated, so both stay empty there and the watcher detects them at
# runtime, which a local install now does first as well.

# Kept byte-identical to install_provider.sh on purpose: both scripts target
# the same container, and the two copies drifting is what made issue #22's
# addons/local -> apps/local rename get fixed in one script and missed in the
# other. See the comment there for why both prefixes are matched. Issue #54.
MA_NAME_RE='^(addon|app)_[0-9a-f]+_music_assistant(_beta|_nightly|_dev)?$'

if [ -z "$MA_ID" ] && [ -z "$REPOSITORY_ADDON" ]; then
    if command -v docker >/dev/null 2>&1; then
        MA_ID="$(docker ps --format '{{.Names}}' 2>/dev/null \
                 | grep -E "$MA_NAME_RE" \
                 | head -n1 || true)"
        if [ -z "$MA_ID" ]; then
            for _cand in app_d5369777_music_assistant addon_d5369777_music_assistant; do
                if docker inspect "$_cand" >/dev/null 2>&1; then
                    MA_ID="$_cand"
                    log "No running MA container matched; using existing '$MA_ID'."
                    break
                fi
            done
        fi
    fi
    if [ -z "$MA_ID" ]; then
        # Unlike install_provider.sh this cannot be fatal: the watcher is often
        # installed from a shell with no Docker access at all, and the generated
        # run.sh re-detects at runtime anyway, where it does have the socket.
        MA_ID="app_d5369777_music_assistant"
        log "WARN: could not auto-detect MA container; baking in '$MA_ID'."
        log "      The watcher re-detects at runtime if that name is not there,"
        log "      so this is usually harmless. To pin it explicitly:"
        log "        curl -fsSL $SCRIPT_URL | sh -s -- --ma-id <ID>"
    else
        log "Detected MA container: $MA_ID"
    fi
fi

if [ -z "$PYTHON_VERSION" ] && [ -z "$REPOSITORY_ADDON" ]; then
    if command -v docker >/dev/null 2>&1 && [ -n "$MA_ID" ]; then
        PYTHON_VERSION="$(docker exec "$MA_ID" sh -c 'ls /app/venv/lib/ 2>/dev/null' \
                          | grep -E '^python3\.[0-9]+$' \
                          | head -n1 || true)"
    fi
    if [ -z "$PYTHON_VERSION" ]; then
        PYTHON_VERSION="python3.13"
        log "WARN: could not auto-detect Python version; using fallback '$PYTHON_VERSION'."
    else
        log "Detected MA Python version: $PYTHON_VERSION"
    fi
fi

# --- Idempotency check ------------------------------------------------------

if [ -e "$ADDON_DIR" ]; then
    if [ "$FORCE" -ne 1 ]; then
        printf '%s already exists. Overwrite? [y/N] ' "$ADDON_DIR"
        read -r reply
        case "$reply" in
            y|Y|yes|YES) ;;
            *) die "aborted by user (use --force to skip this prompt)" ;;
        esac
    fi
    if [ -n "$REPOSITORY_ADDON" ]; then
        # The package also holds hand-written README.md, DOCS.md and
        # CHANGELOG.md, so only the generated files below are replaced.
        log "Updating $ADDON_DIR"
    else
        log "Removing existing $ADDON_DIR"
        rm -rf "$ADDON_DIR"
    fi
fi

# --- Download repo tarball --------------------------------------------------
#
# Local installs only: the add-on store package downloads its provider when
# Home Assistant builds the image (see its Dockerfile below).

if [ -z "$REPOSITORY_ADDON" ]; then
    TMPDIR="$(mktemp -d 2>/dev/null || mktemp -d -t maw)"
    trap 'rm -rf "$TMPDIR"' EXIT INT TERM

    # Bare ref rather than refs/heads/$REF: this form resolves a branch, a tag
    # and a full commit sha identically. refs/heads/ 404s on every tag.
    TARBALL_URL="https://codeload.github.com/$REPO_OWNER/$REPO_NAME/tar.gz/$REF"
    log "Downloading $TARBALL_URL"
    curl -fsSL "$TARBALL_URL" -o "$TMPDIR/repo.tar.gz" \
        || die "download failed (check --ref or your network)"

    log "Extracting..."
    tar -xzf "$TMPDIR/repo.tar.gz" -C "$TMPDIR" \
        || die "extraction failed (corrupt archive?)"

    # Discover the extracted directory rather than computing it. It is normally
    # "<repo>-<ref>", but GitHub strips a leading "v" from tag names, so v1.0.0
    # extracts to "<repo>-1.0.0" and the computed guess misses by one
    # character. Looking for the directory that actually holds the provider
    # makes branch, tag and commit behave the same.
    SRC_ROOT=""
    for _candidate in "$TMPDIR"/*/; do
        if [ -d "$_candidate""ytmusic_free" ]; then
            SRC_ROOT="${_candidate%/}"
            break
        fi
    done
    if [ -z "$SRC_ROOT" ] || [ ! -d "$SRC_ROOT/ytmusic_free" ]; then
        die "ytmusic_free/ not found in the archive downloaded from $TARBALL_URL"
    fi

    # The number a bug report needs. The add-on carries its own version line
    # (see ADDON_VERSION_LINE above), so this is surfaced in the description.
    PROVIDER_VERSION="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' \
        "$SRC_ROOT/ytmusic_free/__init__.py" 2>/dev/null | head -n1)"
    [ -n "$PROVIDER_VERSION" ] || PROVIDER_VERSION="unknown"
    log "Bundling provider version $PROVIDER_VERSION"
fi

# --- Build the add-on directory ---------------------------------------------

log "Creating $ADDON_DIR"
mkdir -p "$ADDON_DIR"
[ -n "$REPOSITORY_ADDON" ] || cp -R "$SRC_ROOT/ytmusic_free" "$ADDON_DIR/ytmusic_free"

# Guard values that get interpolated into run.sh (unquoted heredoc) + TARBALL_URL
# against shell metacharacters, so operator input can't inject code into the
# root-run watcher. Conservative charset covers real owners/refs/ids/versions.
check_value() {
    case "$2" in
        ""|*[!A-Za-z0-9._/-]*) die "invalid --$1 value '$2' (allowed: letters digits . _ / -)" ;;
    esac
}
check_value repo-owner "$REPO_OWNER"
check_value ref "$REF"
# Left empty in the add-on store package, where the watcher detects both.
if [ -z "$REPOSITORY_ADDON" ]; then
    check_value ma-id "$MA_ID"
    check_value python-version "$PYTHON_VERSION"
fi

# The add-on store package carries the provider release it installs as its own
# version, so Home Assistant offers every release as an add-on update. A local
# install keeps its timestamped 2.x line (see ADDON_VERSION above).
if [ -n "$REPOSITORY_ADDON" ]; then
    ADDON_DESCRIPTION="Keeps the ytmusic_free provider installed in the media server across container restarts. Installs provider $PROVIDER_VERSION."
else
    ADDON_DESCRIPTION="Re-installs the ytmusic_free provider into the media server after every container restart. Bundles provider $PROVIDER_VERSION (from $REF)."
fi

log "Writing config.yaml"
cat > "$ADDON_DIR/config.yaml" <<EOF
name: "$ADDON_NAME"
description: "$ADDON_DESCRIPTION"
version: "$ADDON_VERSION"
slug: $ADDON_SLUG
init: false
boot: auto
docker_api: true
arch:
  - aarch64
  - amd64
options:
  auto_update: false
  update_interval_hours: 24
  ma_container: auto
  python_version: auto
schema:
  auto_update: bool
  update_interval_hours: int(1,)
  ma_container: str
  python_version: str
EOF
if [ -n "$REPOSITORY_ADDON" ]; then
    printf 'url: "https://github.com/%s/%s/blob/main/WATCHER_ADDON.md"\n' \
        "$REPO_OWNER" "$REPO_NAME" >> "$ADDON_DIR/config.yaml"
fi

log "Writing translations/en.yaml"
mkdir -p "$ADDON_DIR/translations"
cat > "$ADDON_DIR/translations/en.yaml" <<'EOF'
configuration:
  auto_update:
    name: Keep the ytmusic_free provider up to date
    description: >-
      Off by default. When enabled, periodically check GitHub for a newer
      ytmusic_free provider release and reinstall it (restarting the server)
      only when the code actually changed. Note this downloads new provider
      code and runs it inside the server unattended. This is separate from the
      add-on's own "Auto update" switch on the Info tab, which updates the
      watcher add-on itself.
  update_interval_hours:
    name: Check the provider for updates every (hours)
    description: >-
      How often to check GitHub for a newer provider, in hours. 24 = once a
      day, 168 = weekly, 1 = hourly. Minimum 1 hour.
  ma_container:
    name: Music Assistant container
    description: >-
      Leave at auto to find the Music Assistant add-on's container by its
      name. Enter an exact container name only if the log says that no
      container was found.
  python_version:
    name: Music Assistant Python version
    description: >-
      Leave at auto to look it up inside the Music Assistant container every
      time the provider is installed. Enter a value such as python3.13 only if
      the log says it could not be found.
EOF

log "Writing build.yaml"
# A fixed base rather than :latest, so an image builds the same way next month.
# Only the two architectures Music Assistant itself runs on: its add-on offers
# no others, and Home Assistant stopped publishing 32-bit base images after
# Alpine 3.22, so their :latest tags no longer move. BASE_IMAGE_TAG is the one
# place to raise; CI builds the store image on it.
BASE_IMAGE_TAG="3.24"
cat > "$ADDON_DIR/build.yaml" <<EOF
build_from:
  aarch64: ghcr.io/home-assistant/aarch64-base:$BASE_IMAGE_TAG
  amd64: ghcr.io/home-assistant/amd64-base:$BASE_IMAGE_TAG
EOF

log "Writing Dockerfile"
if [ -n "$REPOSITORY_ADDON" ]; then
    # The release is fetched while Home Assistant builds the image, which it does
    # on install and on every add-on update. The add-on's version is the
    # release's number, so each update installs exactly that release.
    # fetch_provider.sh does the download; see its own comments for why it can
    # fall back to main and why it checks the version either way.
    cat > "$ADDON_DIR/Dockerfile" <<EOF
ARG BUILD_FROM
FROM \$BUILD_FROM

RUN apk add --no-cache docker-cli bash curl tar jq

# The provider release this add-on version installs: the add-on's version is
# the release's number, and Home Assistant rebuilds the image on every update.
# PROVIDER_URL is empty on Home Assistant; CI sets it to build from a tarball of
# the checkout under test.
ARG PROVIDER_VERSION="$PROVIDER_VERSION"
ARG PROVIDER_REPO="$REPO_OWNER/$REPO_NAME"
ARG PROVIDER_URL=""
COPY fetch_provider.sh /fetch_provider.sh
RUN sed -i 's/\r//' /fetch_provider.sh \\
    && sh /fetch_provider.sh "\$PROVIDER_VERSION" "\$PROVIDER_REPO" "\$PROVIDER_URL" \\
    && rm /fetch_provider.sh

COPY watcher_lib.sh /watcher_lib.sh
COPY run.sh /run.sh
RUN chmod +x /run.sh && sed -i 's/\r//' /run.sh /watcher_lib.sh

ENTRYPOINT ["/run.sh"]
EOF

    log "Writing fetch_provider.sh"
    cat > "$ADDON_DIR/fetch_provider.sh" <<'FETCHEOF'
#!/bin/sh
# Downloads the provider for the add-on store image into /provider/ytmusic_free.
#
#   fetch_provider.sh VERSION OWNER/REPO [URL]
#
# Without URL it takes the release tag vVERSION. A version bump is merged before
# its tag is pushed, and Home Assistant offers the new add-on version as soon as
# the merge lands, so an update in that window would find no tag and fail to
# build. It then takes main instead, which is where the bump was just merged.
# Whatever it downloaded has to carry exactly VERSION, so main never stands in
# for a release it has moved past, and a wrong tag never installs quietly.
#
# DEST overrides /provider/ytmusic_free (the tests use it).
set -eu

version="${1:?usage: fetch_provider.sh VERSION OWNER/REPO [URL]}"
repo="${2:?usage: fetch_provider.sh VERSION OWNER/REPO [URL]}"
url="${3:-}"
dest="${DEST:-/provider/ytmusic_free}"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

die() { echo "fetch_provider: ERROR: $*" >&2; exit 1; }

# fetch URL -> prints the HTTP status, 000 when no response came at all. No -f,
# so a missing tag (404) can be told apart from an outage.
fetch() {
    curl -sSL --connect-timeout 10 --max-time 120 --retry 3 \
        -w '%{http_code}' -o "$tmp/provider.tgz" "$1" || true
}

if [ -n "$url" ]; then
    echo "fetch_provider: downloading $url"
    code="$(fetch "$url")"
    [ "$code" = 200 ] || die "could not download $url (HTTP $code)"
else
    code="$(fetch "https://codeload.github.com/$repo/tar.gz/v$version")"
    case "$code" in
        200)
            echo "fetch_provider: downloaded release v$version" ;;
        404)
            # Only a missing tag falls back. main can hold unreleased commits
            # that still carry this version, so an outage must not land there.
            echo "fetch_provider: release v$version is not tagged yet; trying main" >&2
            code="$(fetch "https://codeload.github.com/$repo/tar.gz/main")"
            [ "$code" = 200 ] || die "could not download main (HTTP $code)" ;;
        *)
            die "could not download release v$version (HTTP $code); try again later" ;;
    esac
fi

tar -xzf "$tmp/provider.tgz" -C "$tmp"
src="$(find "$tmp" -maxdepth 2 -type d -name ytmusic_free | head -n1)"
if [ -z "$src" ] || [ ! -f "$src/__init__.py" ]; then
    die "no ytmusic_free/__init__.py in the download"
fi
got="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' "$src/__init__.py" | head -n1)"
if [ "$got" != "$version" ]; then
    die "the download is provider ${got:-of no version}, not $version"
fi

mkdir -p "$dest"
cp -a "$src/." "$dest/"
echo "fetch_provider: installed provider $version"
FETCHEOF
else
    cat > "$ADDON_DIR/Dockerfile" <<'EOF'
ARG BUILD_FROM
FROM $BUILD_FROM

RUN apk add --no-cache docker-cli bash curl tar jq

COPY ytmusic_free/ /provider/ytmusic_free/

COPY watcher_lib.sh /watcher_lib.sh
COPY run.sh /run.sh
RUN chmod +x /run.sh && sed -i 's/\r//' /run.sh /watcher_lib.sh

ENTRYPOINT ["/run.sh"]
EOF
fi

log "Writing watcher_lib.sh"
# Sourceable helpers, unit-testable without docker/network. Quoted heredoc: no
# install-time interpolation — pure runtime logic. Callers set CACHE / BUNDLED /
# HASHFILE / TARBALL_URL first.
cat > "$ADDON_DIR/watcher_lib.sh" <<'LIBEOF'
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
LIBEOF

# Re-run hints in run.sh point at the installer, which only applies to a local
# install. The add-on store package is fixed from its Configuration tab.
if [ -n "$REPOSITORY_ADDON" ]; then
    INSTALLER_URL=""
    log "Writing run.sh (container and Python version detected at runtime)"
else
    INSTALLER_URL="$SCRIPT_URL"
    log "Writing run.sh (MA=$MA_ID, $PYTHON_VERSION)"
fi
cat > "$ADDON_DIR/run.sh" <<EOF
#!/usr/bin/env bash

# What the installer saw on the host. The container name is tried first and
# looked up again by name when it is gone; the Python version is only used when
# the container cannot be asked. Both are empty in the add-on store package.
# The ma_container and python_version options on the Configuration tab win.
MA_DEFAULT="$MA_ID"
PYTHON_DEFAULT="$PYTHON_VERSION"
# The installer to point re-run hints at; empty in the add-on store package.
INSTALLER_URL="$INSTALLER_URL"
BUNDLED="/provider/ytmusic_free"
CACHE="/data/ytmusic_free"
HASHFILE="/data/ytmusic_free.sha256"
# Where auto-update pulls the provider from. Baked from the installer's
# --repo-owner/--ref so a fork self-updates from its own source.
REPO_OWNER="$REPO_OWNER"
REPO_NAME="$REPO_NAME"
REF="$REF"
TARBALL_URL="https://codeload.github.com/$REPO_OWNER/$REPO_NAME/tar.gz/$REF"
# 1 when the install resolved a release rather than being pinned with --ref. The
# watcher then re-resolves the newest release on every poll, so a new release is
# picked up instead of the tag being frozen at install time. A --ref install
# stays on exactly what was asked for.
TRACK_RELEASES=$TRACK_RELEASES
# The provider version baked into this image, reported on start so a bug report
# can name it without digging through Music Assistant's own log.
BUNDLED_VERSION="$PROVIDER_VERSION"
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
MA="\$MA_DEFAULT"
[ "\$MA_CONTAINER" = "auto" ] || MA="\$MA_CONTAINER"

echo "[\$(date)] Provider Watcher starting..."
echo "[\$(date)] Add-on $ADDON_VERSION, bundling provider \$BUNDLED_VERSION from $REF"
echo "[\$(date)] Watching for container name: \${MA:-(found by name at runtime)}"

if ! docker info > /dev/null 2>&1; then
    echo "[\$(date)] ERROR: No Docker socket (is Protection Mode off?)"
    sleep 300
    exit 1
fi
echo "[\$(date)] Docker OK"

log() { echo "[\$(date)] \$*"; }

# Two watchers each reinstall the provider and restart the server on every
# container start. That happens after switching between the add-on store
# package and a locally installed watcher without removing the other one.
WATCHERS="\$(docker ps --format '{{.Names}}' 2>/dev/null \\
             | grep -E '^(addon|app)_[0-9a-z]+_$ADDON_SLUG\$' || true)"
if [ "\$(printf '%s\n' "\$WATCHERS" | grep -c .)" -gt 1 ]; then
    log "WARNING: more than one Provider Watcher is running:"
    printf '%s\n' "\$WATCHERS" | sed "s/^/[\$(date)]   /"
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
MA_NAME_RE='$MA_NAME_RE'

resolve_ma() {
    if [ -n "\$MA" ] && docker inspect "\$MA" >/dev/null 2>&1; then
        return 0
    fi
    _found="\$(docker ps --format '{{.Names}}' 2>/dev/null \\
               | grep -E "\$MA_NAME_RE" | head -n1 || true)"
    if [ -n "\$_found" ] && [ "\$_found" != "\$MA" ]; then
        if [ -n "\$MA" ]; then
            log "Configured container '\$MA' is not present; using '\$_found' instead."
            log "HINT: this usually means the add-on container was renamed. The"
            log "      watcher has adapted; to make it permanent, set ma_container"
            log "      on this add-on's Configuration tab."
        else
            log "Found the Music Assistant container: \$_found"
        fi
        MA="\$_found"
        return 0
    fi
    return 1
}

# ma_container_id() comes from /watcher_lib.sh (sourced above).

# The Python version the server runs, read from inside the container each time
# the provider is installed: the server image moves to newer Pythons (3.13 to
# 3.14 so far), and a version fixed at install time then copies the provider
# where nothing loads it. The Configuration tab's python_version wins, and the
# installer's detection is the fallback.
ma_python() {
    if [ "\$MA_PYTHON_VERSION" != "auto" ]; then
        printf '%s' "\$MA_PYTHON_VERSION"
        return 0
    fi
    _py="\$(docker exec "\$MA" sh -c 'ls /app/venv/lib/ 2>/dev/null' \\
            | grep -E '^python3\\.[0-9]+\$' | head -n1 || true)"
    [ -n "\$_py" ] || _py="\$PYTHON_DEFAULT"
    [ -n "\$_py" ] || return 1
    printf '%s' "\$_py"
}

# provider_src() and fetch_latest() come from /watcher_lib.sh (sourced above).

install_provider() {
    src="\$(provider_src)"
    echo "[\$(date)] Installing ytmusic_free provider from \$src ..."
    sleep 3
    if ! py="\$(ma_python)"; then
        echo "[\$(date)] ERROR: could not tell which Python '\$MA' runs. Set python_version on this add-on's Configuration tab (for example python3.13), then restart the add-on."
        return 1
    fi
    DST="/app/venv/lib/\$py/site-packages/music_assistant/providers"
    # Clear any stale in-place copy so docker cp is a clean replace, not a merge:
    # files deleted upstream would otherwise linger across periodic auto-updates
    # (docker restart keeps the container filesystem). Mirrors install_provider.sh.
    docker exec "\$MA" rm -rf "\$DST/ytmusic_free" 2>/dev/null || true
    docker cp "\$src" "\$MA:\$DST/" && echo "[\$(date)] Copied OK (\$py)" || { echo "[\$(date)] ERROR: cp failed"; return 1; }
    docker restart "\$MA" && echo "[\$(date)] MA restarted" || echo "[\$(date)] ERROR: restart failed"
}

warn_if_ma_misconfigured() {
    # If the configured container name doesn't match anything, give the
    # user enough information to fix it. Always check at least one known
    # candidate so the diagnostic surfaces even when nothing matches \$MA.
    found="\$(docker ps --format '{{.Names}}' 2>/dev/null | grep -E 'music' || true)"
    echo "[\$(date)] ERROR: no container matched name '\${MA:-music_assistant}' after \${MISSING_GRACE_SECONDS}s."
    if [ -n "\$found" ]; then
        echo "[\$(date)] HINT: containers with 'music' in the name on this host:"
        printf '%s\n' "\$found" | sed "s/^/[\$(date)]   /"
        echo "[\$(date)] HINT: set ma_container on this add-on's Configuration tab to the right name, then restart the add-on."
        if [ -n "\$INSTALLER_URL" ]; then
            echo "[\$(date)] HINT: or re-run the installer with the right --ma-id:"
            echo "[\$(date)]   curl -fsSL \$INSTALLER_URL | sh -s -- --ma-id <name> --force"
        fi
    else
        echo "[\$(date)] HINT: docker ps shows no container with 'music' in the name. Is the Music Assistant add-on installed and running?"
    fi
}

# Prime the cache with the latest provider before the first inject (opt-in).
if [ "\$AUTO_UPDATE" = "true" ]; then
    log "auto-update enabled (checking every \${UPDATE_INTERVAL_HOURS}h); fetching latest..."
    fetch_latest || true
else
    log "auto-update disabled; using the bundled provider copy."
fi
log "provider source: \$(provider_src)"

# Adapt to a renamed container before the first inject, so a watcher installed
# under the old "addon_*" naming starts working again on its next restart
# instead of silently doing nothing.
resolve_ma || true

LAST_ID=\$(ma_container_id)
if [ -n "\$LAST_ID" ]; then
    echo "[\$(date)] MA running (\${LAST_ID:0:12}), installing provider..."
    install_provider
else
    echo "[\$(date)] MA not running, waiting..."
fi

echo "[\$(date)] Watching MA container starts (docker events; 60s safety pass)..."
MISSING_SINCE=0
MISSING_WARNED=0
LAST_UPDATE=\$(date +%s)
[ -z "\$LAST_ID" ] && MISSING_SINCE=\$(date +%s)

check_once() {
    CUR_ID=\$(ma_container_id)
    if [ -n "\$CUR_ID" ] && [ "\$CUR_ID" != "\$LAST_ID" ]; then
        echo "[\$(date)] New MA container (\${CUR_ID:0:12}), reinstalling..."
        LAST_ID="\$CUR_ID"
        install_provider
        MISSING_SINCE=0
        MISSING_WARNED=0
    elif [ -z "\$CUR_ID" ] && [ -n "\$LAST_ID" ]; then
        echo "[\$(date)] MA stopped"
        LAST_ID=""
        MISSING_SINCE=\$(date +%s)
    elif [ -z "\$CUR_ID" ] && [ "\$MISSING_WARNED" -eq 0 ] && [ "\$MISSING_SINCE" -gt 0 ]; then
        if [ \$((\$(date +%s) - MISSING_SINCE)) -ge "\$MISSING_GRACE_SECONDS" ]; then
            # A container that has gone missing and stayed missing is exactly
            # the symptom of a rename, so try to re-resolve before concluding
            # the user has misconfigured something.
            if resolve_ma; then
                MISSING_SINCE=\$(date +%s)
            else
                warn_if_ma_misconfigured
                MISSING_WARNED=1
            fi
        fi
    fi
    # Periodic auto-update: fetch latest; reinject + restart MA only on change.
    if [ "\$AUTO_UPDATE" = "true" ]; then
        now=\$(date +%s)
        if [ \$((now - LAST_UPDATE)) -ge "\$UPDATE_INTERVAL" ]; then
            LAST_UPDATE=\$now
            if fetch_latest; then
                # Names the version rather than claiming one. Before releases
                # existed this line said "new provider version detected" when
                # what it had actually seen was a changed sha256 (issue #68).
                log "auto-update: provider \$FETCHED_VERSION is new here -> reinstalling"
                CUR_ID=\$(ma_container_id)
                if [ -n "\$CUR_ID" ]; then LAST_ID="\$CUR_ID"; install_provider; fi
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
    read -r -t 60 EV <&3 || RC=\$?
    if [ "\$RC" -eq 0 ]; then
        case "\$EV" in
            *music_assistant*) resolve_ma || true ;;
        esac
    elif [ "\$RC" -le 128 ]; then
        sleep 5
        events_open
    fi
    check_once
done
EOF
chmod +x "$ADDON_DIR/run.sh" 2>/dev/null || true

# --- Done -------------------------------------------------------------------

if [ -n "$REPOSITORY_ADDON" ]; then
    log "Wrote the add-on store package for provider $PROVIDER_VERSION to $ADDON_DIR"
    log "Commit it together with the version bump; CI fails while the two disagree."
    exit 0
fi

log "Install complete: $ADDON_DIR"
cat <<EOF

Next steps:
  1. In Home Assistant: Settings -> Add-ons -> Add-on Store
     (three-dot menu) -> Check for updates.
  2. Open "$ADDON_NAME" under Local add-ons.
       First install:  click Install.
       Re-installing:  click Rebuild (three-dot menu) so the new run.sh and
                       provider files are baked into the image. A running
                       add-on keeps its old cached image until you rebuild.
  3. On the Info tab, turn Protection mode OFF (required for Docker socket access).
  4. Start the add-on and check the logs for "Copied OK" / "MA restarted".

This installer stamped version $ADDON_VERSION so Home Assistant detects the
change. If you re-ran to fix the MA container ID or Python version and the
add-on still uses the old value, Rebuild it (step 2) -- "Check for updates"
alone does not rebuild a cached local add-on image.

If MA container ID or Python version was wrong, re-run with:
  curl -fsSL $SCRIPT_URL | sh -s -- --force --ma-id <ID> --python-version <pythonX.Y>
EOF
