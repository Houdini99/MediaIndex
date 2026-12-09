# Cloudflare WARP as an HTTP proxy, for the bots' Real-Debrid traffic and
# nothing else (see warp/entrypoint.sh). Built from the repository root:
#   docker build -f warp/Dockerfile -t index-warp:latest .
#
# Two pinned tools, built from source (Go verifies every module against
# sum.golang.org):
#   wgcf      registers a WARP device with Cloudflare and writes its
#             WireGuard profile — https://github.com/ViRb3/wgcf
#   wireproxy a WireGuard client that runs entirely in user space and
#             serves an HTTP proxy whose only way out is the tunnel —
#             https://github.com/windtf/wireproxy
#
# User space is the point. Cloudflare's own WARP client and kernel
# WireGuard both create a network interface and install routes, which is
# exactly what must not happen on this server: the host's traffic would
# start leaving through Cloudflare. wireproxy needs no TUN device, no
# capability and no route; the tunnel exists only inside this process.
FROM golang:1.27-alpine AS build
ARG WGCF_VERSION=v2.3.1
ARG WIREPROXY_VERSION=v1.1.3
ENV CGO_ENABLED=0
RUN go install -trimpath -ldflags='-s -w' \
        github.com/ViRb3/wgcf/v2@${WGCF_VERSION} \
    && go install -trimpath -ldflags='-s -w' \
        github.com/windtf/wireproxy/cmd/wireproxy@${WIREPROXY_VERSION}

FROM alpine:3.24
COPY --from=build /go/bin/wgcf /go/bin/wireproxy /usr/local/bin/
COPY warp/entrypoint.sh /usr/local/bin/warp-entrypoint
# /data holds the WARP device (its WireGuard key); a named volume mounted
# there inherits this ownership the first time.
RUN chmod 0755 /usr/local/bin/warp-entrypoint \
    && mkdir /data && chown 65534:65534 /data && chmod 0700 /data
USER 65534:65534
WORKDIR /data
EXPOSE 8080
# 200 while the tunnel answers pings through Cloudflare, 503 once it
# doesn't (wireproxy's CheckAlive, set in the entrypoint).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:9080/readyz || exit 1
ENTRYPOINT ["/usr/local/bin/warp-entrypoint"]
