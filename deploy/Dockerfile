# The Wyoming server in a container. From the repository root:
#   docker build -f deploy/Dockerfile -t glados-tts .                      (portable: runs on any CPU of the arch)
#   docker build -f deploy/Dockerfile --build-arg CPU=native -t glados-tts .  (this machine's CPU only)
#   docker run -d --name glados-tts -p 10200:10200 --restart unless-stopped glados-tts
# Builds for the platform Docker builds on (amd64 or arm64).
FROM rust:1-bookworm AS build
RUN apt-get update && apt-get install -y --no-install-recommends clang && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY build.sh ./
COPY engine engine
COPY third_party third_party
COPY voice voice
ARG CPU=portable
ARG PGO=0
RUN rustup component add llvm-tools && \
    ./build.sh --cpu "$CPU" $([ "$PGO" = 1 ] && echo --pgo) --out /dist

FROM debian:bookworm-slim
COPY --from=build /dist/glados-wyoming /dist/glados-bench /usr/local/bin/
USER nobody
EXPOSE 10200
ENTRYPOINT ["glados-wyoming", "--uri", "tcp://0.0.0.0:10200"]
