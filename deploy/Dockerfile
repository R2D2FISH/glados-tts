# The Wyoming server in a container, from the prebuilt release binary: a static executable with the voice built in, on
# an empty base image. The image is about 11 MB, and nothing is compiled. amd64 and arm64.
#   docker build -t glados-tts deploy
#   docker run -d --name glados-tts -p 10200:10200 --restart unless-stopped glados-tts
# The build stage (Alpine, ~8 MB) only downloads and checks the binary; `docker image prune` removes it afterwards.
# To compile from source instead (--cpu native, PGO, your own kernels): deploy/Dockerfile.source.
#
# A new release: set VERSION and the two checksums from the release's SHA256SUMS.
FROM alpine:3 AS fetch
ARG VERSION=v2.0.0-preview.1
ARG SHA_X86_64=290b3b7cc215fc5b53d13c0beea15bbb488de068d9edfc5e64b548b8065dcb51
ARG SHA_AARCH64=7b8097aaa55c9550b88b5fab45395a0a00e3ffda1f301cb5913ee0327ade4214
RUN set -e; arch=$(uname -m); \
    case "$arch" in x86_64) sum=$SHA_X86_64 ;; aarch64) sum=$SHA_AARCH64 ;; *) echo "no prebuilt binary for $arch: use deploy/Dockerfile.source" >&2; exit 1 ;; esac; \
    wget -q -O /glados-wyoming "https://github.com/R2D2FISH/glados-tts/releases/download/$VERSION/glados-wyoming-$arch-linux"; \
    echo "$sum  /glados-wyoming" | sha256sum -c -; \
    chmod 755 /glados-wyoming

FROM scratch
COPY --from=fetch /glados-wyoming /glados-wyoming
USER 65534:65534
EXPOSE 10200
ENTRYPOINT ["/glados-wyoming", "--uri", "tcp://0.0.0.0:10200"]
