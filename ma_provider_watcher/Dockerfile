ARG BUILD_FROM
FROM $BUILD_FROM

RUN apk add --no-cache docker-cli bash curl tar jq

# The provider release this add-on version installs: the add-on's version is
# the release's number, and Home Assistant rebuilds the image on every update.
RUN set -eu; \
    tmp="$(mktemp -d)"; \
    curl -fsSL --connect-timeout 10 --max-time 120 \
        "https://codeload.github.com/sproft/ytmusic-free-provider/tar.gz/v1.6.0" \
        -o "$tmp/provider.tgz"; \
    tar -xzf "$tmp/provider.tgz" -C "$tmp"; \
    src="$(find "$tmp" -maxdepth 2 -type d -name ytmusic_free | head -n1)"; \
    test -f "$src/__init__.py"; \
    mkdir -p /provider/ytmusic_free; \
    cp -a "$src/." /provider/ytmusic_free/; \
    rm -rf "$tmp"

COPY watcher_lib.sh /watcher_lib.sh
COPY run.sh /run.sh
RUN chmod +x /run.sh && sed -i 's/\r//' /run.sh /watcher_lib.sh

ENTRYPOINT ["/run.sh"]
