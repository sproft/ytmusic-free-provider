#!/bin/sh
# Tests for scripts/install_watcher_addon.sh
#
# Run from the repo root:   sh tests/test_install_watcher_addon.sh
# Or as a CI step.
#
# Network-dependent tests auto-skip if GitHub is unreachable. Set
# SKIP_NETWORK_TESTS=1 to skip them unconditionally.

set -u

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/install_watcher_addon.sh"

PASS=0
FAIL=0
SKIP=0

red()    { printf '\033[31m%s\033[0m' "$*"; }
green()  { printf '\033[32m%s\033[0m' "$*"; }
yellow() { printf '\033[33m%s\033[0m' "$*"; }

pass() { PASS=$((PASS+1)); printf '  %s %s\n' "$(green PASS)" "$1"; }
fail() { FAIL=$((FAIL+1)); printf '  %s %s\n' "$(red   FAIL)" "$1"; [ -n "${2:-}" ] && printf '       %s\n' "$2"; }
skip() { SKIP=$((SKIP+1)); printf '  %s %s\n' "$(yellow SKIP)" "$1"; }

assert_eq() {
    # assert_eq <name> <expected> <actual>
    if [ "$2" = "$3" ]; then
        pass "$1"
    else
        fail "$1" "expected: $2 / actual: $3"
    fi
}

assert_contains() {
    # assert_contains <name> <needle> <haystack>
    case "$3" in
        *"$2"*) pass "$1" ;;
        *)      fail "$1" "expected to contain: $2" ;;
    esac
}

assert_file_exists() {
    # assert_file_exists <name> <path>
    if [ -f "$2" ]; then
        pass "$1"
    else
        fail "$1" "missing file: $2"
    fi
}

# --- Section 1: script structure / preflight (no network) -------------------

printf '\n== Script structure ==\n'

assert_file_exists "installer script exists" "$SCRIPT"

shebang="$(head -n1 "$SCRIPT")"
assert_eq "shebang is POSIX sh" "#!/bin/sh" "$shebang"

if sh -n "$SCRIPT" 2>/dev/null; then
    pass "POSIX sh -n syntax check"
else
    fail "POSIX sh -n syntax check"
fi

# Bashisms guard (best-effort; not exhaustive). Skips comments and
# heredoc bodies are not parsed semantically here -- a hit is still
# worth flagging for human review.
bashisms="$(grep -nE '\[\[|^[[:space:]]*local |<<<|\$\{[A-Za-z_]+,,\}|\$\{[A-Za-z_]+\^\^\}' "$SCRIPT" \
            | grep -v '^[[:space:]]*#' || true)"
if [ -z "$bashisms" ]; then
    pass "no obvious bashisms in installer"
else
    fail "no obvious bashisms in installer" "$bashisms"
fi

# --- MA container auto-detect regex (issue #35) -----------------------------

printf '\n== MA container auto-detect regex ==\n'

# Beta/nightly/dev MA installs name their container e.g.
# "addon_d5369777_music_assistant_beta"; auto-detect must match those, not only
# the stable "..._music_assistant" name (issue #35). Extract the exact pattern
# the script uses so this test tracks the real code, then exercise it (this also
# proves the ERE is portable to the dash/BusyBox grep the CI runs under).
MA_PAT="$(sed -n "s/^MA_NAME_RE='\(.*\)'$/\1/p" "$SCRIPT" | head -n1)"

if [ -n "$MA_PAT" ]; then
    pass "extracted MA-detect regex from script"
    assert_contains "MA-detect regex allows a channel suffix" "music_assistant(" "$MA_PAT"
    for _name in addon_d5369777_music_assistant \
                 addon_d5369777_music_assistant_beta \
                 addon_ff_music_assistant_nightly \
                 addon_ff_music_assistant_dev \
                 app_d5369777_music_assistant \
                 app_d5369777_music_assistant_beta \
                 app_ff_music_assistant_nightly \
                 app_ff_music_assistant_dev; do
        if printf '%s\n' "$_name" | grep -qE "$MA_PAT"; then
            pass "MA-detect regex matches $_name"
        else
            fail "MA-detect regex matches $_name" "expected a match"
        fi
    done
    # The watcher's own container must never match, or it targets itself.
    for _name in addon_ff_ma_provider_watcher \
                 app_ff_ma_provider_watcher \
                 addon_ff_music_assistant_watcher \
                 app_ff_music_assistant_watcher \
                 addon_ff_some_music_assistant_x \
                 app_ff_some_music_assistant_x \
                 apps_ff_music_assistant \
                 myapp_ff_music_assistant \
                 music_assistant; do
        if printf '%s\n' "$_name" | grep -qE "$MA_PAT"; then
            fail "MA-detect regex rejects $_name" "unexpected match"
        else
            pass "MA-detect regex rejects $_name"
        fi
    done
else
    fail "extracted MA-detect regex from script" "could not find the grep -E '^addon_...' line"
fi

# Recovery hints (including the one baked into the generated run.sh) must use the
# pipe-safe "sh -s --" form: the documented install is "curl ... | sh", where a
# bare "--flag" is parsed by sh itself and fails with "sh: bad option" (issue
# #35). Guard the fix against regressing.
src="$(cat "$SCRIPT")"
assert_contains "re-run hints use the sh -s -- separator" "sh -s --" "$src"
case "$src" in
    *"then re-run with --ma-id ID"*) fail "no bare 're-run with --ma-id ID' hint remains" ;;
    *) pass "no bare 're-run with --ma-id ID' hint remains" ;;
esac
case "$src" in
    *"sh install_watcher_addon.sh --force --ma-id"*) fail "no bare 'sh install_watcher_addon.sh --force --ma-id' hint remains" ;;
    *) pass "no bare 'sh install_watcher_addon.sh --force --ma-id' hint remains" ;;
esac
case "$src" in
    *"re-run install_watcher_addon.sh with --ma-id"*) fail "no bare run.sh 're-run install_watcher_addon.sh with --ma-id' hint remains" ;;
    *) pass "no bare run.sh 're-run install_watcher_addon.sh with --ma-id' hint remains" ;;
esac

printf '\n== Usage / error paths ==\n'

help_out="$(sh "$SCRIPT" --help 2>&1)"; help_rc=$?
assert_eq "--help exits 0" "0" "$help_rc"
assert_contains "--help prints Usage:" "Usage:" "$help_out"
assert_contains "--help mentions --force" "--force" "$help_out"
assert_contains "--help mentions --ref" "--ref" "$help_out"
assert_contains "--help mentions --ma-id" "--ma-id" "$help_out"
assert_contains "--help mentions --python-version" "--python-version" "$help_out"
assert_contains "--help mentions --repository-addon" "--repository-addon" "$help_out"

bad_out="$(sh "$SCRIPT" --bogus-option 2>&1)"; bad_rc=$?
if [ "$bad_rc" -ne 0 ]; then
    pass "unknown option exits non-zero"
else
    fail "unknown option exits non-zero" "exit code was 0"
fi
assert_contains "unknown option mentions the option" "--bogus-option" "$bad_out"

missing_dir_out="$(sh "$SCRIPT" --addons-dir /nonexistent/path/does/not/exist 2>&1)"; missing_dir_rc=$?
if [ "$missing_dir_rc" -ne 0 ]; then
    pass "missing --addons-dir target exits non-zero"
else
    fail "missing --addons-dir target exits non-zero" "exit code was 0"
fi
assert_contains "missing dir error mentions the path" "/nonexistent/path/does/not/exist" "$missing_dir_out"

# Auto-detection failure message must list the modern apps/local candidates, not
# only the legacy addons/local path (issue #22: HAOS 18+ renamed addons -> apps).
# --ma-id / --python-version are passed so this never depends on docker.
autodetect_out="$(sh "$SCRIPT" --force --ma-id x --python-version python3.13 2>&1)"; autodetect_rc=$?
if [ "$autodetect_rc" -ne 0 ]; then
    pass "auto-detect with no known dirs exits non-zero"
    assert_contains "auto-detect error lists apps/local candidates" "apps/local" "$autodetect_out"
    assert_contains "auto-detect error mentions in-container /addons path" "/addons" "$autodetect_out"
    case "$autodetect_out" in
        *"/root/addons"*) fail "auto-detect error drops non-standard /root/addons" ;;
        *) pass "auto-detect error drops non-standard /root/addons" ;;
    esac
else
    skip "auto-detect found a real add-ons dir on this host -- failure path not exercised"
fi

# --- Add-on store package (no network) --------------------------------------
#
# ma_provider_watcher/ is what Home Assistant installs from this repository's
# add-on store entry (repository.yaml). It is generated by the installer, so
# it cannot drift from the local install's watcher, and it must match what the
# installer writes today: an edit to the installer that is not regenerated, or
# a version bump without it, would ship a different watcher than CI tests.

printf '\n== Add-on store package ==\n'

PKG_ROOT="$(mktemp -d)"
PKG="$PKG_ROOT/ma_provider_watcher"
REGEN="sh scripts/install_watcher_addon.sh --repository-addon ma_provider_watcher --force"
pkg_out="$(sh "$SCRIPT" --repository-addon "$PKG" 2>&1)"; pkg_rc=$?
assert_eq "store package generates with no network or docker" "0" "$pkg_rc"
assert_contains "store package names its provider version" "Wrote the add-on store package" "$pkg_out"

for _f in config.yaml build.yaml Dockerfile fetch_provider.sh run.sh watcher_lib.sh translations/en.yaml; do
    if diff "$REPO_ROOT/ma_provider_watcher/$_f" "$PKG/$_f" >/dev/null 2>&1; then
        pass "committed ma_provider_watcher/$_f matches the installer"
    else
        fail "committed ma_provider_watcher/$_f matches the installer" "regenerate it: $REGEN"
    fi
done

CHECKOUT_VERSION="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' \
    "$REPO_ROOT/ytmusic_free/__init__.py" | head -n1)"
pkg_config="$(cat "$PKG/config.yaml" 2>/dev/null)"
assert_contains "store add-on carries the provider version" \
    "version: \"$CHECKOUT_VERSION\"" "$pkg_config"
assert_contains "store add-on has the container override" "ma_container: auto" "$pkg_config"
assert_contains "store add-on has the Python override" "python_version: auto" "$pkg_config"
assert_contains "store add-on links its documentation" "url: \"https://github.com/" "$pkg_config"
pkg_dockerfile="$(cat "$PKG/Dockerfile" 2>/dev/null)"
assert_contains "store Dockerfile installs exactly that release" \
    "ARG PROVIDER_VERSION=\"$CHECKOUT_VERSION\"" "$pkg_dockerfile"
assert_contains "store Dockerfile downloads through fetch_provider.sh" \
    "sh /fetch_provider.sh" "$pkg_dockerfile"

# Only the architectures Music Assistant runs on, on a fixed base image: the
# 32-bit base images stopped at Alpine 3.22, and :latest moves under a build.
pkg_build="$(cat "$PKG/build.yaml" 2>/dev/null)"
case "$pkg_config$pkg_build" in
    *armhf*|*armv7*|*i386*) fail "store add-on offers no 32-bit architectures" "$pkg_build" ;;
    *) pass "store add-on offers no 32-bit architectures" ;;
esac
case "$pkg_build" in
    *:latest*) fail "store build.yaml pins its base images" "$pkg_build" ;;
    *) pass "store build.yaml pins its base images" ;;
esac
assert_contains "store build.yaml builds amd64" "amd64: ghcr.io/home-assistant/amd64-base:3." "$pkg_build"
assert_contains "store build.yaml builds aarch64" "aarch64: ghcr.io/home-assistant/aarch64-base:3." "$pkg_build"

# fetch_provider.sh, with curl stubbed. The window it covers: a version bump is
# merged before its tag exists, and Home Assistant offers the update at once.
FP="$PKG/fetch_provider.sh"
FPT="$(mktemp -d)"
export FPT  # read by the curl stub
mkdir -p "$FPT/bin" "$FPT/srv"
make_tarball() {
    # make_tarball <name> <version|none>: a codeload-style tarball in $FPT/srv
    rm -rf "$FPT/build/$1"
    _d="$FPT/build/$1/ytmusic-free-provider-x"
    mkdir -p "$_d"
    if [ "$2" != none ]; then
        mkdir -p "$_d/ytmusic_free"
        printf '__version__ = "%s"\n' "$2" > "$_d/ytmusic_free/__init__.py"
        printf '{}\n' > "$_d/ytmusic_free/manifest.json"
    fi
    tar -czf "$FPT/srv/$1.tgz" -C "$FPT/build/$1" ytmusic-free-provider-x
}
# The stub acts like curl without -f under -w '%{http_code}': for the URL's
# last path segment NAME it serves $FPT/srv/NAME.tgz with 200, answers the
# status in $FPT/srv/NAME.status if there is one, and 404 otherwise. It records
# every URL it was asked for.
cat > "$FPT/bin/curl" <<'STUBEOF'
#!/bin/sh
out=""; url=""
while [ $# -gt 0 ]; do
    case "$1" in
        -o) shift; out="$1" ;;
        http*) url="$1" ;;
    esac
    shift
done
printf '%s\n' "$url" >> "$FPT/urls"
name="${url##*/}"
if [ -f "$FPT/srv/$name.status" ]; then
    echo "error page" > "$out"; cat "$FPT/srv/$name.status"
elif [ -f "$FPT/srv/$name.tgz" ]; then
    cp "$FPT/srv/$name.tgz" "$out"; printf 200
else
    echo "404: Not Found" > "$out"; printf 404
fi
STUBEOF
chmod +x "$FPT/bin/curl"
run_fetch() {
    # run_fetch <args...>: sets fp_out, fp_rc; installs into $FPT/dest
    rm -rf "$FPT/dest" "$FPT/urls"
    fp_out="$(DEST="$FPT/dest" PATH="$FPT/bin:$PATH" sh "$FP" "$@" 2>&1)"; fp_rc=$?
}

rm -f "$FPT/srv/"*
make_tarball v1.6.0 1.6.0
make_tarball main 1.7.0
run_fetch 1.6.0 sproft/ytmusic-free-provider
assert_eq "fetch_provider installs the release tag" "0" "$fp_rc"
assert_eq "fetch_provider copies the provider" "__version__ = \"1.6.0\"" "$(cat "$FPT/dest/__init__.py" 2>/dev/null)"
assert_eq "fetch_provider asks for the tag only, when it exists" \
    "https://codeload.github.com/sproft/ytmusic-free-provider/tar.gz/v1.6.0" "$(cat "$FPT/urls" 2>/dev/null)"

rm -f "$FPT/srv/"*
make_tarball main 1.6.0
run_fetch 1.6.0 sproft/ytmusic-free-provider
assert_eq "fetch_provider falls back to main while the tag is missing" "0" "$fp_rc"
assert_contains "the fallback says why" "trying main" "$fp_out"
assert_eq "the fallback installs main's provider" "__version__ = \"1.6.0\"" "$(cat "$FPT/dest/__init__.py" 2>/dev/null)"

rm -f "$FPT/srv/"*
make_tarball main 1.7.0
run_fetch 1.6.0 sproft/ytmusic-free-provider
if [ "$fp_rc" -ne 0 ]; then pass "fetch_provider refuses a main that moved past the version"
else fail "fetch_provider refuses a main that moved past the version" "exit code was 0"; fi
assert_contains "the refusal names both versions" "provider 1.7.0, not 1.6.0" "$fp_out"
if [ -e "$FPT/dest" ]; then fail "a refused download installs nothing"
else pass "a refused download installs nothing"; fi

rm -f "$FPT/srv/"*
make_tarball v1.6.0 1.5.0
run_fetch 1.6.0 sproft/ytmusic-free-provider
if [ "$fp_rc" -ne 0 ]; then pass "fetch_provider refuses a tag carrying another version"
else fail "fetch_provider refuses a tag carrying another version" "exit code was 0"; fi

rm -f "$FPT/srv/"*
make_tarball main 1.6.0
printf 503 > "$FPT/srv/v1.6.0.status"
run_fetch 1.6.0 sproft/ytmusic-free-provider
if [ "$fp_rc" -ne 0 ]; then pass "fetch_provider fails when the tag download errors (503)"
else fail "fetch_provider fails when the tag download errors (503)" "exit code was 0"; fi
assert_eq "an outage on the tag never falls back to main" \
    "https://codeload.github.com/sproft/ytmusic-free-provider/tar.gz/v1.6.0" "$(cat "$FPT/urls" 2>/dev/null)"
assert_contains "that failure names the status" "HTTP 503" "$fp_out"

rm -f "$FPT/srv/"*
run_fetch 1.6.0 sproft/ytmusic-free-provider
if [ "$fp_rc" -ne 0 ]; then pass "fetch_provider fails when neither tag nor main downloads"
else fail "fetch_provider fails when neither tag nor main downloads" "exit code was 0"; fi

rm -f "$FPT/srv/"*
make_tarball v1.6.0 none
run_fetch 1.6.0 sproft/ytmusic-free-provider
if [ "$fp_rc" -ne 0 ]; then pass "fetch_provider fails on a tarball without the provider"
else fail "fetch_provider fails on a tarball without the provider" "exit code was 0"; fi
assert_contains "that failure says what is missing" "no ytmusic_free/__init__.py" "$fp_out"

rm -f "$FPT/srv/"*
make_tarball checkout 1.6.0
run_fetch 1.6.0 sproft/ytmusic-free-provider "http://127.0.0.1:8000/checkout"
assert_eq "fetch_provider takes an explicit URL (CI)" "0" "$fp_rc"
assert_eq "an explicit URL is the only download" "http://127.0.0.1:8000/checkout" "$(cat "$FPT/urls" 2>/dev/null)"
rm -rf "$FPT"

pkg_runsh="$(cat "$PKG/run.sh" 2>/dev/null)"
assert_contains "store run.sh bakes in no container" 'MA_DEFAULT=""' "$pkg_runsh"
assert_contains "store run.sh bakes in no Python version" 'PYTHON_DEFAULT=""' "$pkg_runsh"
assert_contains "store run.sh has no installer re-run hint" 'INSTALLER_URL=""' "$pkg_runsh"
assert_contains "store watcher looks the container up by exact name" "ma_container_id() {" "$(cat "$PKG/watcher_lib.sh" 2>/dev/null)"
assert_contains "store run.sh reads the Python version at runtime" "ma_python()" "$pkg_runsh"
assert_contains "store run.sh warns about a second watcher" "more than one Provider Watcher" "$pkg_runsh"
if [ -d "$PKG/ytmusic_free" ]; then
    fail "store package bundles no provider copy" "the image downloads the release instead"
else
    pass "store package bundles no provider copy"
fi
if bash -n "$PKG/run.sh" 2>/dev/null; then
    pass "store run.sh passes bash -n"
elif command -v bash >/dev/null 2>&1; then
    fail "store run.sh passes bash -n"
else
    skip "bash not available to syntax-check the store run.sh"
fi

repo_yaml="$(cat "$REPO_ROOT/repository.yaml" 2>/dev/null)"
assert_contains "repository.yaml points at this repository" \
    "url: https://github.com/sproft/ytmusic-free-provider" "$repo_yaml"

# Regenerating over the committed package must keep its hand-written docs.
cp -R "$REPO_ROOT/ma_provider_watcher/." "$PKG/"
sh "$SCRIPT" --repository-addon "$PKG" --force >/dev/null 2>&1
for _f in README.md DOCS.md CHANGELOG.md; do
    assert_file_exists "regenerating keeps $_f" "$PKG/$_f"
done

# Run from anywhere but a checkout, there is no provider version to read.
LONE="$(mktemp -d)"
cp "$SCRIPT" "$LONE/install_watcher_addon.sh"
lone_out="$(sh "$LONE/install_watcher_addon.sh" --repository-addon "$LONE/pkg" 2>&1)"; lone_rc=$?
if [ "$lone_rc" -ne 0 ]; then
    pass "--repository-addon outside a checkout exits non-zero"
else
    fail "--repository-addon outside a checkout exits non-zero" "exit code was 0"
fi
assert_contains "the error says how to run it" "run it as: sh scripts/install_watcher_addon.sh" "$lone_out"
rm -rf "$PKG_ROOT" "$LONE"

# --- Section 2: end-to-end install (network) --------------------------------

printf '\n== End-to-end install ==\n'

network_ok=0
if [ "${SKIP_NETWORK_TESTS:-0}" = "1" ]; then
    skip "network tests disabled via SKIP_NETWORK_TESTS=1"
elif ! command -v curl >/dev/null 2>&1; then
    skip "curl not available -- skipping network tests"
elif ! curl -fsS --max-time 10 -o /dev/null https://codeload.github.com 2>/dev/null; then
    skip "GitHub unreachable -- skipping network tests"
else
    network_ok=1
fi

if [ "$network_ok" = "1" ]; then
    TMP_ADDONS="$(mktemp -d)"
    trap 'rm -rf "$TMP_ADDONS"' EXIT INT TERM

    install_out="$(sh "$SCRIPT" \
        --force \
        --addons-dir "$TMP_ADDONS" \
        --ma-id addon_TESTID_music_assistant \
        --python-version python3.99 2>&1)"
    install_rc=$?

    assert_eq "install exits 0" "0" "$install_rc"
    assert_contains "install output reports completion" "Install complete" "$install_out"
    assert_contains "install output reports next steps" "Next steps:" "$install_out"

    ADDON="$TMP_ADDONS/ma_provider_watcher"
    assert_file_exists "config.yaml created"  "$ADDON/config.yaml"
    assert_file_exists "build.yaml created"   "$ADDON/build.yaml"
    assert_file_exists "Dockerfile created"   "$ADDON/Dockerfile"
    assert_file_exists "run.sh created"       "$ADDON/run.sh"
    assert_file_exists "ytmusic_free/__init__.py copied"   "$ADDON/ytmusic_free/__init__.py"
    assert_file_exists "ytmusic_free/manifest.json copied" "$ADDON/ytmusic_free/manifest.json"

    if [ -x "$ADDON/run.sh" ]; then
        pass "run.sh is executable"
    else
        # chmod is best-effort (silently ignored on filesystems without exec bit)
        skip "run.sh executable bit (filesystem may not support it)"
    fi

    config="$(cat "$ADDON/config.yaml")"
    assert_contains "config.yaml has slug"      "slug: ma_provider_watcher" "$config"
    assert_contains "config.yaml has docker_api" "docker_api: true"          "$config"
    assert_contains "config.yaml has boot auto"  "boot: auto"                "$config"
    # Version must be build-stamped (2.0.0.<timestamp>), not static, so HA
    # detects a change and rebuilds the cached image on re-run (issue #22).
    assert_contains "config.yaml version is build-stamped" 'version: "2.0.0.2' "$config"
    case "$config" in
        *'version: "2.0.0"'*) fail "config.yaml version is not the static 2.0.0" ;;
        *) pass "config.yaml version is not the static 2.0.0" ;;
    esac
    # The add-on must be on a 2.x line. Existing installs carry
    # "1.0.<14-digit timestamp>", and Home Assistant orders every 1.0.0.x below
    # that (it compares the third section, 0 against a 14-digit number), so a
    # 1.x version would leave every current user unable to update. Issue #68.
    case "$config" in
        *'version: "1.'*) fail "config.yaml version clears the legacy 1.0.<timestamp> line" ;;
        *) pass "config.yaml version clears the legacy 1.0.<timestamp> line" ;;
    esac
    # The provider version belongs in the description, because the add-on's own
    # version line cannot carry it (see above). "unknown" would mean the
    # installer failed to read __version__ out of the tarball.
    assert_contains "description names the bundled provider version" \
        "Bundles provider " "$config"
    case "$config" in
        *'Bundles provider unknown'*) fail "bundled provider version was read from the tarball" ;;
        *) pass "bundled provider version was read from the tarball" ;;
    esac

    runsh="$(cat "$ADDON/run.sh")"
    assert_contains "run.sh has substituted MA ID" 'MA_DEFAULT="addon_TESTID_music_assistant"' "$runsh"
    assert_contains "run.sh has substituted Python version" 'PYTHON_DEFAULT="python3.99"' "$runsh"
    # The installed Python is read from the container at runtime first, so a
    # server image moving to a newer Python does not strand the provider.
    assert_contains "run.sh reads the Python version at runtime" "ma_python()" "$runsh"
    assert_contains "config.yaml offers the container override" "ma_container: auto" "$(cat "$ADDON/config.yaml")"
    assert_contains "config.yaml offers the Python override" "python_version: auto" "$(cat "$ADDON/config.yaml")"
    # Without --ref the hint must point at main: REF is still empty when the
    # URL is built, and the empty ref used to produce a URL that 404s.
    assert_contains "run.sh re-run hint points at the main installer" \
        'INSTALLER_URL="https://raw.githubusercontent.com/sproft/ytmusic-free-provider/main/scripts/install_watcher_addon.sh"' "$runsh"
    assert_contains "run.sh shebang is bash" "#!/usr/bin/env bash" "$runsh"
    assert_contains "run.sh logs the watched container name on start" "Watching for container name" "$runsh"
    assert_contains "run.sh has misconfig diagnostic function" "warn_if_ma_misconfigured" "$runsh"

    # Issue #54: the watcher addresses MA by a name baked in at install time,
    # and Supervisor renamed those containers underneath every existing
    # install. Nothing errored, because the name was correct when written, so
    # affected watchers silently stopped updating anyone. run.sh must be able
    # to recover on its own, or the next rename does the same thing again.
    assert_contains "run.sh re-resolves the container at runtime" "resolve_ma()" "$runsh"
    assert_contains "run.sh carries the detect regex for re-resolution" \
        "MA_NAME_RE='^(addon|app)_" "$runsh"
    assert_contains "run.sh re-resolves before the first inject" "resolve_ma || true" "$runsh"
    # The generated regex must be single-quoted in run.sh, or the trailing "$"
    # anchor would be eaten as a shell variable when run.sh is sourced.
    case "$runsh" in
        *"_dev)?\$'"*) pass "run.sh regex keeps its end anchor quoted" ;;
        *) fail "run.sh regex keeps its end anchor quoted" "anchor missing or unquoted" ;;
    esac
    assert_contains "run.sh references MISSING_GRACE_SECONDS" "MISSING_GRACE_SECONDS" "$runsh"
    assert_contains "run.sh diagnostic mentions --ma-id remedy" "--ma-id" "$runsh"

    # Issue #68: releases.
    #
    # The bare tar.gz form resolves a branch, a tag and a commit identically.
    # refs/heads/ 404s on every tag, which is what made --ref <tag> unusable.
    assert_contains "run.sh fetches with the ref-agnostic tarball form" \
        "/tar.gz/" "$runsh"
    case "$runsh" in
        *"tar.gz/refs/heads/"*) fail "run.sh does not hardcode refs/heads" ;;
        *) pass "run.sh does not hardcode refs/heads" ;;
    esac
    assert_contains "run.sh carries the release-tracking flag" "TRACK_RELEASES=" "$runsh"
    assert_contains "run.sh reports the bundled provider version on start" \
        "BUNDLED_VERSION" "$runsh"
    # The log line used to claim it had seen a new "version" when all it had
    # compared was a sha256. With releases it can name one.
    # shellcheck disable=SC2016  # matching the literal text "$FETCHED_VERSION"
    assert_contains "run.sh auto-update log names the version" \
        'provider $FETCHED_VERSION' "$runsh"

    lib="$(cat "$ADDON/watcher_lib.sh")"
    assert_contains "watcher_lib re-resolves the release before each fetch" \
        "resolve_tarball_url" "$lib"
    assert_contains "watcher_lib records the fetched version" "FETCHED_VERSION" "$lib"

    if bash -n "$ADDON/run.sh" 2>/dev/null; then
        pass "generated run.sh passes bash -n"
    elif command -v bash >/dev/null 2>&1; then
        fail "generated run.sh passes bash -n"
    else
        skip "bash not available to syntax-check generated run.sh"
    fi

    dockerfile="$(cat "$ADDON/Dockerfile")"
    assert_contains "Dockerfile copies provider" "COPY ytmusic_free/ /provider/ytmusic_free/" "$dockerfile"
    assert_contains "Dockerfile installs docker-cli" "docker-cli" "$dockerfile"

    # --- Idempotency ---
    printf '\n== Idempotency ==\n'

    # Plant a sentinel file to detect overwrite behavior.
    printf 'SENTINEL_FROM_PREVIOUS_INSTALL\n' > "$ADDON/SENTINEL"

    # Without --force, "n" answer should abort and leave the install untouched.
    abort_out="$(printf 'n\n' | sh "$SCRIPT" --addons-dir "$TMP_ADDONS" --ma-id x --python-version python3.13 2>&1)"
    abort_rc=$?
    if [ "$abort_rc" -ne 0 ]; then
        pass "re-install without --force and 'n' answer aborts"
    else
        fail "re-install without --force and 'n' answer aborts" "exit code was 0"
    fi
    assert_contains "abort output mentions --force" "--force" "$abort_out"
    assert_file_exists "aborted re-install leaves sentinel intact" "$ADDON/SENTINEL"

    # With --force, sentinel must be gone afterwards.
    sh "$SCRIPT" --force --addons-dir "$TMP_ADDONS" \
        --ma-id addon_FORCED_music_assistant --python-version python3.42 \
        >/dev/null 2>&1
    if [ ! -f "$ADDON/SENTINEL" ]; then
        pass "--force overwrites prior install (sentinel removed)"
    else
        fail "--force overwrites prior install (sentinel removed)"
    fi
    runsh2="$(cat "$ADDON/run.sh" 2>/dev/null || echo '')"
    assert_contains "--force re-substitutes MA ID" 'MA_DEFAULT="addon_FORCED_music_assistant"' "$runsh2"
    assert_contains "--force re-substitutes Python version" 'PYTHON_DEFAULT="python3.42"' "$runsh2"

    # --- Auto-detection fallback ---
    # When no docker is present (or no MA-named container is running), the
    # script must warn and fall back to the documented defaults rather than
    # exit. This is the path BusyBox/HAOS-style sandboxed runs hit.
    printf '\n== Auto-detection fallback ==\n'

    rm -rf "$ADDON"
    fallback_out="$(sh "$SCRIPT" --force --addons-dir "$TMP_ADDONS" 2>&1)"
    fallback_rc=$?
    assert_eq "fallback install exits 0" "0" "$fallback_rc"

    if printf '%s' "$fallback_out" | grep -q 'could not auto-detect MA container'; then
        pass "warns when MA container is not detected"
        runsh3="$(cat "$ADDON/run.sh" 2>/dev/null || echo '')"
        # "app_" not "addon_": Supervisor renamed add-on containers, and the
        # fallback has to guess the spelling current installs actually use
        # (issue #54). Guessing wrong is now survivable either way, because
        # run.sh re-detects at runtime, but the guess should still be right.
        assert_contains "fallback MA ID baked into run.sh" \
            'MA_DEFAULT="app_d5369777_music_assistant"' "$runsh3"
    else
        skip "test environment auto-detected an MA container -- warning path not exercised"
    fi

    if printf '%s' "$fallback_out" | grep -q 'could not auto-detect Python version'; then
        pass "warns when Python version is not detected"
        runsh3="$(cat "$ADDON/run.sh" 2>/dev/null || echo '')"
        assert_contains "fallback Python version baked into run.sh" \
            'PYTHON_DEFAULT="python3.13"' "$runsh3"
    else
        skip "test environment auto-detected a Python version -- fallback path not exercised"
    fi
fi

# --- Summary ----------------------------------------------------------------

printf '\n== Summary ==\n'
printf '  passed:  %s\n' "$PASS"
printf '  failed:  %s\n' "$FAIL"
printf '  skipped: %s\n' "$SKIP"

if [ "$FAIL" -gt 0 ]; then
    exit 1
fi
exit 0
