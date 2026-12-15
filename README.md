# homelab-ops

homelab-ops is a LAN-oriented homelab operations dashboard. It is a modified fork of [nexdeck](https://github.com/DerKezorm/nexdeck), keeping the upstream `NEXDECK_` environment prefix and internal compatibility so upstream fixes can be carried forward. See [NOTICE.md](NOTICE.md) for attribution and [LICENSE](LICENSE) for the AGPL-3.0-or-later licence.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL%20v3-3fb6d4)](LICENSE)
[![Integrations](https://img.shields.io/badge/integrations-240-3fb6d4)](#the-services-it-speaks-to)

The upstream feature documentation is preserved in [docs/upstream-nexdeck.md](docs/upstream-nexdeck.md). Product-specific deployment notes live in [deploy/proxmox/lxc.md](deploy/proxmox/lxc.md).

## Run with Compose

The production Compose file builds the local image and keeps runtime data in `./data`:

```bash
cp .env.example .env
# edit .env, especially NEXDECK_SECRET_KEY
docker build -t homelab-ops:local .
docker compose up -d
```

Open `http://<host-lan-ip>:5175`. The default setup is intended for a trusted LAN; do not expose it directly to the internet without a reverse proxy and firewall rules.

> **Back up `data/` and `data/secret.key`.** The database and `secret.key` are required to restore the installation. `secret.key` encrypts stored credentials and signs sessions; losing it makes existing secrets unreadable, and changing it invalidates sessions.

The Compose file does not mount `/var/run/docker.sock` by default. Add Docker integration deliberately, after reading the security notes in the upstream documentation.

## Local development

Backend (Python 3.13):

```bash
cd backend
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload --port 8000
```

Frontend (Node 22, in a second terminal):

```bash
cd frontend
npm ci
npm run dev
```

The Vite dev server proxies `/api` to the backend. The Compose development override uses demo data in a separate `./data-dev` directory:

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

## Configuration

The Compose file passes through the settings below. `.env.example` is the starting point; keep the `NEXDECK_` prefix for upstream compatibility.

| Variable | Default | Purpose |
|---|---|---|
| `NEXDECK_SECRET_KEY` | generated into `/data/secret.key` | Encrypts stored API keys and signs sessions. Set it once and keep it. |
| `NEXDECK_PUBLIC_URL` | empty | How browsers reach homelab-ops. Needed for OpenID Connect and Web Push. |
| `NEXDECK_DEMO` | `0` | Start every widget with invented data. |
| `NEXDECK_LOG_LEVEL` | `INFO` | `DEBUG` logs every adapter request. |
| `NEXDECK_ALLOW_LOOPBACK_TARGETS` | `0` | Let notification channels, Web Push, RSS cards and reachability checks call `127.0.0.1`. Administrator-configured connections are not affected. |
| `NEXDECK_UPLOAD_QUOTA_MB` | `200` | What one account may store in `/data/uploads`. `0` means no ceiling. |
| `NEXDECK_KEEP_ACTION_LOG_DAYS` | `90` | How long the record of who pressed what is kept. `0` keeps it forever. |
| `NEXDECK_KEEP_NOTICES_DAYS` | `90` | How long messages in the notice centre are kept. |
| `NEXDECK_KEEP_OUTAGES_DAYS` | `365` | How long finished outages and maintenance windows are kept. |
| `NEXDECK_KEEP_EVENTS_DAYS` | `365` | How long chronicle entries are kept. |
| `NEXDECK_WORKSHOP_TOKEN` | empty | Optional key for a private Workshop repository. |
| `NEXDECK_WORKSHOP_CLIENT_ID` | upstream Workshop Client ID | Public Client ID used when administrators share cards through GitHub. |
| `PUID`, `PGID` | `1000` | Owner of files in the data volume. |
| `DOCKER_GID` | detected | Group of an explicitly mounted Docker socket. |

Less frequently changed settings:

| Variable | Default | Purpose |
|---|---|---|
| `NEXDECK_DATA_DIR` | `/data` | Where the database, key file, uploads and caches live. |
| `NEXDECK_STATIC_DIR` | set in the image | The built frontend. Empty means API only. |
| `NEXDECK_COOKIE_SECURE` | `auto` | Set the Secure cookie flag from the request scheme; `always` and `never` force it. |
| `NEXDECK_SESSION_DAYS` | `30` | Days a browser stays signed in without activity. |
| `NEXDECK_BCRYPT_ROUNDS` | `12` | Password-hash cost. Lower is faster and weaker. |
| `NEXDECK_DB_POOL_SIZE` | `20` | Database connections held open. |
| `NEXDECK_DB_MAX_OVERFLOW` | `20` | Additional connections allowed under load. |
| `NEXDECK_REQUEST_THREADS` | `24` | Worker threads for synchronous routes. |
| `NEXDECK_HISTORY_RAW_HOURS` | `1` | Raw-sample retention before minute aggregation. |
| `NEXDECK_HISTORY_MINUTE_HOURS` | `24` | Minute-average retention. |
| `NEXDECK_HISTORY_HOUR_DAYS` | `90` | Hour-average retention. |
| `NEXDECK_HISTORY_DAY_DAYS` | `730` | Day-average retention. |
| `NEXDECK_LOG_HISTORY_HOURS` | `6` | Container-log retention. |
| `NEXDECK_HEALTH_INTERVAL_SECONDS` | `30` | Default reachability-check interval. |
| `NEXDECK_OUTAGE_THRESHOLD_SECONDS` | `120` | Downtime required before an outage is announced. |
| `NEXDECK_ICON_CACHE_DAYS` | `30` | Fetched-logo cache lifetime. |
| `NEXDECK_UPDATE_CHECK` | `0` | Ask GitHub for newer homelab-ops and service releases. Off by default. |
| `NEXDECK_CORS_ORIGINS` | empty | Browser origins allowed to call the API. `*` is refused with credentialed sessions. |
| `NEXDECK_BACKUP_EVERY_HOURS` | `24` | Automatic snapshot interval. `0` disables snapshots. |
| `NEXDECK_TRUSTED_PROXIES` | empty | Reverse proxies whose forwarding headers are trusted. |

A guard test keeps these tables in step with the settings in code. Reverse-proxy and OIDC details remain in the [upstream feature documentation](docs/upstream-nexdeck.md).

## The services it speaks to

**240 integrations,** inherited from the Nexdeck baseline, are listed here. Their widget and credential details live in [docs/adapters.md](docs/adapters.md).

**Hosts and containers.** Docker, Proxmox VE, Proxmox Backup Server, ProxMenux, Kopia, Duplicati, Portainer, Pterodactyl, Calagopus, AMP, Nomad, Cup, Coolify, Gitea, Forgejo, GitLab, Semaphore UI, Meilisearch, Synology DSM, Unraid, TrueNAS, openmediavault, Glances, dashdot, Beszel, Prometheus, InfluxDB, Alertmanager, Grafana, Scrutiny, UPS through PeaNUT, NUT, Wake-on-LAN, Backrest, Zerobyte, Komodo, Arcane, Dockhand, Kubernetes, UrBackup, Elasticsearch and OpenSearch, Netdata, Pulse, Ollama, Garage, llama.cpp, Open WebUI, Watchtower, ArchiveTeam Warrior, What's Up Docker, Zabbix, nextrmnl, PatchMon, GoatCounter, Jenkins, Cronicle, Container registry, Synapse, Woodpecker CI, Umami.

**Network.** Public IP address, Cloudflare, UniFi, MikroTik, SNMP (switches and network devices), FRITZ!Box, OPNsense, pfSense, FortiGate, OpenWrt, Traefik, Caddy, Nginx Proxy Manager, nginx ignition, Pi-hole, AdGuard Home, Technitium, NextDNS, Tailscale, Headscale, NetBird, Pangolin, wg-easy, NetBox, Gluetun, authentik, Keycloak, CrowdSec, Wazuh, Maltrail, Shlink, Speedtest Tracker, MySpeed, nexpulse, nexsift, Uptime Kuma, UptimeRobot, Healthchecks, ChangeDetection.io, n8n, Blocky, Gatus, NetAlertX, Pocket ID.

**Media.** Plex, Jellyfin, Emby, Tautulli, Tracearr, Jellystat, Radarr, Sonarr, Lidarr, Readarr, Prowlarr, autobrr, NeutArr, Bazarr, SABnzbd, NZBGet, qBittorrent, Qui, Transmission, Deluge, rTorrent, MeTube, Seerr, Overseerr, Jellyseerr, ReadMeABook, Nexview, nexcrate, nexbeat, Maintainerr, Reclaimerr, Tdarr, Unmanic, FileFlows, RomM, Sportarr, Tube Archivist, Real-Debrid, M3U Editor, Minecraft, aria2, pyLoad, Jackett, Ombi, slskd, Owncast, Kodi, PeerTube, rclone, Stash, xTeVe, Your Spotify.

**Home and files.** Home Assistant, Frigate, Reolink, evcc, Immich, Nextcloud, FileBrowser Quantum, Syncthing, SFTPGo, Syncthing Relay, Paperless-ngx, Papra, Firefly III, Actual Budget, Mealie, Grocy, Vikunja, nexlore, nexpaper, nexdiary, nextasks, nexnotes, nexcanvas, nexbrand, Kimai, Dawarich, wger, Audiobookshelf, Navidrome, Komga, Kavita, Calibre-Web, BookOrbit, Ghostfolio, Homebox, PhotoPrism, Piwigo, Tandoor Recipes, Wallos, OctoPrint, Spoolman, Moonraker, Bambuddy, openHAB, Homebridge, Node-RED, ESPHome, Tasmota, Fronius, OpenDTU, Shelly, BookStack, Wiki.js, Trilium, Memos, KitchenOwl, LubeLogger, Planka, Traccar, Anchor.

**Feeds, weather and messages.** Hacker News, YouTube, GitHub, share prices, Twitch, RSS, Miniflux, FreshRSS, Karakeep, Linkwarden, Linkding, iCal and CalDAV, Weather, ntfy, Gotify, nexmail, IMAP, Mailpit, Readeck, Steam, Mastodon, Lemmy, mailcow, Stalwart.

## Documentation

- [Upstream nexdeck documentation](docs/upstream-nexdeck.md)
- [Proxmox LXC deployment runbook](deploy/proxmox/lxc.md)
- [Upstream operating notes: backups, restoring, updating](docs/operating.md)
- [Upstream integrations and widgets](docs/adapters.md)
- [Docker labels](docs/labels.md)
- [Board files and provisioning](docs/provisioning.md)
- [Kiosk displays](docs/kiosk.md)
- [API](docs/api.md)
- [External AI access through MCP](docs/mcp.md)

## Licence

AGPL-3.0-or-later. See [LICENSE](LICENSE). Upstream attribution is in [NOTICE.md](NOTICE.md).
