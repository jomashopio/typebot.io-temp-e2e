# Typebot behind Cloudflare

These files live on the Docker host, independently of the builder and viewer
images. For an image update, keep the Compose project name, the host Caddyfile,
the Caddy data volume and the monitor's SQLite state. Recreate only the services
whose images changed. Never run `docker compose down -v` during an upgrade.

## Cloudflare dashboard

Keep both A records proxied with automatic TTL, pointing to the origin address
from the private deployment inventory. Keep the Cloudflare Managed Ruleset
enabled and the HTTP to HTTPS redirect in place. Keep authentication, chat and
API responses out of cache.

The active configuration rule **Typebot - Full (strict) for chat and admin**
sets SSL to Strict with this filter, without changing zone-wide TLS.

```text
(http.host in {"chat.jomashop.com" "typebot-admin.jomashop.com"})
```

Cloudflare stores these settings separately. Deploying the Docker images or
copying this directory does not manage DNS, TLS rules or WAF rules.

## Host prerequisites

- Use the existing `nurix-typebot-e2e` Compose stack. Bind
  `./Caddyfile:/etc/caddy/Caddyfile:ro` and retain `caddy-data:/data`.
  Publish HTTPS through Caddy only.
- Set `TYPEBOT_BUILDER_HOST=typebot-admin.jomashop.com`,
  `TYPEBOT_VIEWER_HOST=chat.jomashop.com` and supply `CADDY_ACME_EMAIL`
  to Caddy. Preserve the viewer build that accepts a single trusted visitor IP
  and its `NURIX_FORWARD_CLIENT_IP=true` setting.
- Restore the two-host Origin CA certificate and matching private key under
  `/data/typebot-origin/` as `origin.pem` and `origin.key` inside Caddy.
  Keep the key private and the volume backup encrypted. If the key is lost,
  generate a new key on the origin and issue a replacement certificate for
  just these hosts. Renew the current certificate before 2041-12-19 UTC.
  Switching to DNS only requires a publicly trusted certificate and a change
  to the direct-request restriction first.
- The host uses systemd, cgroup v2, IPv4 egress through `eth+`, iptables
  cgroup matching and a default-deny outbound policy. The monitor drop-in
  permits its own HTTPS probes to resolved Cloudflare IPv4 addresses only
  for the duration of each check. Review [Cloudflare's address list](https://www.cloudflare.com/ips/)
  when updating both Caddy address lists and the helper's IPv4 ranges.

## Restore from a checkout

Use a trusted checkout as root on the prepared host. Run from
`scripts/monitoring`. Preserve the existing monitor database under
`/var/lib/typebot-monitor` for history and error deduplication. The
log forwarder and its credentials are managed separately.

```sh
set -eu
install -D -m 0644 typebot_monitor.py /usr/local/lib/typebot-monitor/typebot_monitor.py
install -D -m 0750 cloudflare/typebot-monitor-cf /usr/local/sbin/typebot-monitor-cf
install -m 0644 typebot-monitor.service typebot-monitor.timer /etc/systemd/system/
install -D -m 0644 cloudflare/10-cloudflare.conf /etc/systemd/system/typebot-monitor.service.d/10-cloudflare.conf
install -m 0644 typebot-monitor.logrotate /etc/logrotate.d/typebot-monitor
systemctl daemon-reload
```

On a fresh host, copy `cloudflare/Caddyfile` to the Compose directory before
starting Caddy. For a running stack, back up the existing file first. Validate
the candidate inside Caddy, then write it in place to preserve the bind mount.
The following uses the production Compose directory.

```sh
set -eu
candidate="$PWD/cloudflare/Caddyfile"
cd /opt/nurix-typebot-e2e
backup=$(mktemp ./Caddyfile.backup.XXXXXXXX)
cp -p Caddyfile "$backup"
docker compose exec -T caddy caddy validate --config - --adapter caddyfile < "$candidate"
cat "$candidate" > Caddyfile
if ! docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile; then
  cat "$backup" > Caddyfile
  docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
  exit 1
fi
```

## Verify after deployment

```sh
systemctl enable --now typebot-monitor.timer
systemctl start typebot-monitor.service
python3 /usr/local/lib/typebot-monitor/typebot_monitor.py --report --hours 1
```

Run the two curl checks **from outside the host** because its egress guard
limits probes to the systemd service.

```sh
curl -fsSi https://chat.jomashop.com/api/healthz
curl -fsSi -X POST https://typebot-admin.jomashop.com/api/healthz
```

Expect HTTP 200, a CF-Ray header and
an OK health payload on each. Verify the signed-in admin workspace, a public
chat response and HTTP 403 for a direct request to the origin with the correct
hostname and Origin CA trust. If a reload causes a regression, restore the
saved Caddyfile in place and reload it while keeping both DNS records proxied.
