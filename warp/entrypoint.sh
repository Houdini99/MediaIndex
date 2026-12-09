#!/bin/sh
# Cloudflare WARP as an HTTP proxy on :8080, for the bots' Real-Debrid
# traffic (bots_common/realdebrid.py).
#
# Why the proxy can't leak the server's own address: wireproxy runs the
# WireGuard tunnel inside its own process and dials every proxied
# connection through it — the tunnel's AllowedIPs are 0.0.0.0/0 and ::/0,
# and its DNS is Cloudflare's, asked through the tunnel too. There is no
# direct path to fall back to: when the tunnel is down, a connection
# through the proxy fails instead of leaving from this server. The one
# setting that would add a direct path, TunnelDomains, is never written
# here, and the check below refuses to start if it appears.
#
# Nothing on the host changes: no interface, no route, no firewall rule.
# The only traffic this container makes itself is WireGuard (UDP) to
# Cloudflare's WARP endpoint, and the one-time device registration.
set -eu

cd /data

# One WARP device for the life of the volume. Registering is free and
# anonymous, and Cloudflare rate-limits it, so it is done once.
if [ ! -s wgcf-account.toml ]; then
    echo "warp: registering a WARP device with Cloudflare"
    wgcf register --accept-tos >/dev/null
fi
if [ ! -s wgcf-profile.conf ]; then
    wgcf generate >/dev/null
fi

# The WARP profile plus wireproxy's own settings: a ping through the tunnel
# every few seconds (its /readyz health check) and the HTTP proxy.
{
    sed '/^\[Interface\]/a CheckAlive = 1.1.1.1' wgcf-profile.conf
    printf '\n[http]\nBindAddress = 0.0.0.0:8080\n'
} > wireproxy.conf

if grep -qi '^[[:space:]]*TunnelDomains' wireproxy.conf; then
    echo "warp: refusing to start — TunnelDomains would send other" \
         "traffic around the tunnel" >&2
    exit 1
fi
if ! grep -Eq '^AllowedIPs = 0\.0\.0\.0/0' wireproxy.conf; then
    echo "warp: refusing to start — the profile doesn't send all traffic" \
         "through the tunnel" >&2
    exit 1
fi

echo "warp: HTTP proxy on :8080, through Cloudflare WARP only"
exec wireproxy -c /data/wireproxy.conf -i 127.0.0.1:9080
