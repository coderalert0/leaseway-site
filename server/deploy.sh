#!/bin/bash
# Usage: server/deploy.sh [user@host]   (default root@5.78.157.32)
#
# Puts the well pages on the shared Hetzner box, next to Leaseway's pack server (coderalert0/leaseway-app):
#   /srv/leaseway-pages/app    serve.py, build_data.py, static/ (pages.css + the site's CSS, icons and badge),
#                              guides/ (the site's guide sources, read for their titles), owned by root
#   /srv/leaseway-pages/data   pages-<stamp>.sqlite and the current.sqlite symlink (user leasewaypages)
#   /srv/leaseway-pages/logs   daily refresh logs
#   /opt/leaseway-pages        compose project "leaseway-pages": container leaseway-pages (:8080 on mapsheet_edge)
#   leaseway-pages-refresh.timer  06:30 America/Chicago, after the nightly pack run; reads /srv/leaseway/publish/v1
# HTTPS is the box's edge Caddy (/opt/edge, repo coderalert0/hetzner-edge): it routes wells.5-78-157-32.sslip.io to
# leaseway-pages:8080. This script never touches it, the pack server, other apps, or the data folder's contents.
set -euo pipefail
host="${1:-root@5.78.157.32}"
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/.." && pwd)"

ssh "$host" 'id leasewaypages >/dev/null 2>&1 || useradd --system --home-dir /srv/leaseway-pages --shell /usr/sbin/nologin leasewaypages
mkdir -p /srv/leaseway-pages/app/static/img /srv/leaseway-pages/app/guides /srv/leaseway-pages/data /srv/leaseway-pages/logs /opt/leaseway-pages
chown leasewaypages:leasewaypages /srv/leaseway-pages/data /srv/leaseway-pages/logs
chmod 755 /srv/leaseway-pages /srv/leaseway-pages/data'

rsync -az "$here/serve.py" "$here/build_data.py" "$host:/srv/leaseway-pages/app/"
rsync -az "$here/static/pages.css" "$repo/style.css" "$repo/icon.png" "$repo/favicon-32.png" "$host:/srv/leaseway-pages/app/static/"
rsync -az "$repo/img/app-store-badge.svg" "$repo/img/og.png" "$repo/img/icon-512.png" "$host:/srv/leaseway-pages/app/static/img/"
rsync -az --delete "$repo"/src/pages/guides/*.md "$host:/srv/leaseway-pages/app/guides/"
rsync -az "$here/files/docker-compose.yml" "$host:/opt/leaseway-pages/"
rsync -az "$here/files/leaseway-pages-refresh.service" "$here/files/leaseway-pages-refresh.timer" "$host:/etc/systemd/system/"

ssh "$host" bash -s <<'REMOTE'
set -euo pipefail
chown -R root:root /srv/leaseway-pages/app
chmod -R go-w,a+rX /srv/leaseway-pages/app
systemctl daemon-reload
systemctl enable --now leaseway-pages-refresh.timer >/dev/null
[ -e /srv/leaseway-pages/data/current.sqlite ] || systemctl start --no-block leaseway-pages-refresh.service
cd /opt/leaseway-pages
printf 'PAGES_UID=%s\nPAGES_GID=%s\n' "$(id -u leasewaypages)" "$(id -g leasewaypages)" > .env
docker network inspect mapsheet_edge >/dev/null 2>&1 || { echo "network mapsheet_edge missing (see coderalert0/hetzner-edge)"; exit 1; }
mkdir -p .docker && { [ -f .docker/config.json ] || echo '{}' > .docker/config.json; }
export DOCKER_CONFIG=/opt/leaseway-pages/.docker
docker compose -p leaseway-pages up -d --force-recreate 2>&1 | tail -3
sleep 3
docker compose -p leaseway-pages ps --format "{{.Service}}: {{.State}} {{.Status}}"
systemctl list-timers leaseway-pages-refresh.timer --no-pager | head -2
REMOTE
curl -s -o /dev/null -w "%{http_code} https://wells.5-78-157-32.sslip.io/healthz\n" --retry 3 --retry-delay 2 --retry-all-errors \
  https://wells.5-78-157-32.sslip.io/healthz || true
