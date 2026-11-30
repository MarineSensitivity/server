#!/usr/bin/env bash
# Prove the preview vhost's DNS-01 certificate path END TO END -- RUN ON THE
# SERVER (release notebook DEPLOY_CADDY does, after `caddy validate` and BEFORE
# the restart; or by hand: caddy/test/dns01_probe.sh).
#
# Why: Cloudflare Access fronts preview.marinesensitivity.org and answers
# HTTP-01's /.well-known/acme-challenge/ with its login page, so that vhost gets
# its certificate by DNS-01 (caddy/Caddyfile `tls { dns cloudflare ... }`). A
# renewal only happens ~30 days before expiry, so a broken token or plugin would
# otherwise stay invisible until the cert lapses and every reviewer gets a 526
# (2026-11-13). `caddy validate` only checks the token's SHAPE.
#
# How: a throwaway caddy from the SAME image (default `server-caddy`) obtains a
# real certificate for a probe name from Let's Encrypt STAGING (untrusted certs,
# generous limits, nothing served: no ports published, storage discarded with the
# container), using the `tls` block copied verbatim from the preview vhost -- so
# the probe tests the live config, not a copy that can drift. It passes only on
# Caddy's own "certificate obtained successfully" for the probe name; an issuer
# error, an early exit or the timeout fails it. The probe name needs no A record:
# DNS-01 only writes (and removes) _acme-challenge TXT records.
#
# Token: CF_DNS_API_TOKEN from the environment, else from ../../.env. It is
# handed to docker by NAME (-e VAR), never on a command line.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
img=${CADDY_IMAGE:-server-caddy}
probe_name=${DNS01_PROBE_NAME:-dns01-probe.marinesensitivity.org}
timeout_s=${DNS01_PROBE_TIMEOUT:-240}
name=caddy-dns01-probe-$$
tmp=$(mktemp -d)
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT

if [ -z "${CF_DNS_API_TOKEN:-}" ] && [ -f "$repo/.env" ]; then
  CF_DNS_API_TOKEN=$(grep -E '^CF_DNS_API_TOKEN=' "$repo/.env" | tail -1 | cut -d= -f2- | tr -d "\"'" || true)
fi
[ -n "${CF_DNS_API_TOKEN:-}" ] || { echo "DNS01_PROBE_FAIL CF_DNS_API_TOKEN is not set (server .env)"; exit 1; }
export CF_DNS_API_TOKEN

# the preview vhost's tls block, verbatim (tab-indented `tls {` .. its closing `}`)
tls_block=$(awk '
  /^preview\.marinesensitivity\.org \{/ {in_v=1; next}
  in_v && /^\}/ {in_v=0}
  in_v && /^\ttls \{/ {in_t=1}
  in_t {print}
  in_t && /^\t\}/ {in_t=0}
' "$repo/caddy/Caddyfile")
echo "$tls_block" | grep -q 'dns cloudflare' \
  || { echo "DNS01_PROBE_FAIL no 'tls { dns cloudflare ... }' block in the preview vhost"; exit 1; }

cat > "$tmp/Caddyfile" <<EOF
{
	admin off
	http_port 18080
	https_port 18443
	acme_ca https://acme-staging-v02.api.letsencrypt.org/directory
}

$probe_name:18443 {
$tls_block
	respond "dns01 probe"
}
EOF
chmod 644 "$tmp/Caddyfile"

echo "dns01 probe: $probe_name via $img (Let's Encrypt staging, timeout ${timeout_s}s)"
docker run -d --name "$name" -e CF_DNS_API_TOKEN \
  -v "$tmp/Caddyfile:/etc/caddy/Caddyfile:ro" \
  "$img" caddy run --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null

t0=$(date +%s)
while :; do
  logs=$(docker logs "$name" 2>&1 || true)
  if echo "$logs" | grep -q '"certificate obtained successfully".*"'"$probe_name"'"'; then
    echo "DNS01_PROBE_OK $probe_name obtained in $(( $(date +%s) - t0 ))s"
    exit 0
  fi
  if echo "$logs" | grep -qE '"could not get certificate from issuer"|"job failed"'; then
    echo "$logs" | grep -E '"level":"error"' | tail -5
    echo "DNS01_PROBE_FAIL issuance failed (token scope? zone? see the errors above)"
    exit 1
  fi
  if [ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" != "true" ]; then
    echo "$logs" | tail -10
    echo "DNS01_PROBE_FAIL caddy exited (config or token rejected)"
    exit 1
  fi
  if [ $(( $(date +%s) - t0 )) -ge "$timeout_s" ]; then
    echo "$logs" | tail -10
    echo "DNS01_PROBE_FAIL timed out after ${timeout_s}s"
    exit 1
  fi
  sleep 3
done
