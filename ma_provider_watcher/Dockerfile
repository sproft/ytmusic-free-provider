ARG BUILD_FROM
FROM $BUILD_FROM

RUN apk add --no-cache docker-cli bash curl tar jq

# The provider release this add-on version installs: the add-on's version is
# the release's number, and Home Assistant rebuilds the image on every update.
# PROVIDER_URL is empty on Home Assistant; CI sets it to build from a tarball of
# the checkout under test.
ARG PROVIDER_VERSION="1.6.0"
ARG PROVIDER_REPO="sproft/ytmusic-free-provider"
ARG PROVIDER_URL=""
COPY fetch_provider.sh /fetch_provider.sh
RUN sed -i 's/\r//' /fetch_provider.sh \
    && sh /fetch_provider.sh "$PROVIDER_VERSION" "$PROVIDER_REPO" "$PROVIDER_URL" \
    && rm /fetch_provider.sh

COPY watcher_lib.sh /watcher_lib.sh
COPY run.sh /run.sh
RUN chmod +x /run.sh && sed -i 's/\r//' /run.sh /watcher_lib.sh

ENTRYPOINT ["/run.sh"]
