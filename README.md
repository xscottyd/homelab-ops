# homelab-ops

homelab-ops is a LAN-oriented homelab operations dashboard. It is a modified fork of [nexdeck](https://github.com/DerKezorm/nexdeck), keeping the upstream `NEXDECK_` environment prefix and internal compatibility so upstream fixes can be carried forward. See [NOTICE.md](NOTICE.md) for attribution and [LICENSE](LICENSE) for the AGPL-3.0-or-later licence.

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

## Documentation

- [Upstream nexdeck documentation](docs/upstream-nexdeck.md)
- [Proxmox LXC deployment runbook](deploy/proxmox/lxc.md)
- [Upstream operating notes: backups, restoring, updating](docs/operating.md)
- [Upstream integrations and widgets](docs/adapters.md)

## Licence

AGPL-3.0-or-later. See [LICENSE](LICENSE). Upstream attribution is in [NOTICE.md](NOTICE.md).
