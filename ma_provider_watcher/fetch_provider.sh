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

fetch() {
    curl -fsSL --connect-timeout 10 --max-time 120 --retry 3 "$1" -o "$tmp/provider.tgz"
}

if [ -n "$url" ]; then
    echo "fetch_provider: downloading $url"
    fetch "$url"
elif fetch "https://codeload.github.com/$repo/tar.gz/v$version"; then
    echo "fetch_provider: downloaded release v$version"
else
    echo "fetch_provider: release v$version is not downloadable (tag not pushed yet?); trying main" >&2
    fetch "https://codeload.github.com/$repo/tar.gz/main"
fi

tar -xzf "$tmp/provider.tgz" -C "$tmp"
src="$(find "$tmp" -maxdepth 2 -type d -name ytmusic_free | head -n1)"
if [ -z "$src" ] || [ ! -f "$src/__init__.py" ]; then
    echo "fetch_provider: ERROR: no ytmusic_free/__init__.py in the download" >&2
    exit 1
fi
got="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' "$src/__init__.py" | head -n1)"
if [ "$got" != "$version" ]; then
    echo "fetch_provider: ERROR: the download is provider ${got:-of no version}, not $version" >&2
    exit 1
fi

mkdir -p "$dest"
cp -a "$src/." "$dest/"
echo "fetch_provider: installed provider $version"
