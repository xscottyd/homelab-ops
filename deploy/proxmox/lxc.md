# Deploy homelab-ops on a Proxmox LXC

This runbook describes a small, unprivileged Debian LXC on Proxmox VE. It is a
plan, not a record of a completed deployment: the image build and the LXC
deployment still have to be executed and verified on the real Proxmox host.

Values written as `<PLACEHOLDER>` are intentionally unknown here. Choose them
on the target system; never copy live IDs, storage names, bridge names,
templates or addresses from another environment.

## Starting budget

- Unprivileged Debian LXC
- 2 vCPU
- 2 GiB RAM
- 512 MiB swap
- 16 GiB root disk

Docker runs inside the LXC, not on the Proxmox VE host. Never use a privileged
LXC for this, do not disable AppArmor, and do not install Docker directly on
the PVE host.

## 1. Create the LXC (on the Proxmox VE host)

Pick a Debian template already present in `<TEMPLATE>` storage. The example
uses explicit placeholders for every environment-specific value.

```bash
pct create <CTID> <TEMPLATE> \
  --hostname homelab-ops \
  --unprivileged 1 \
  --cores 2 \
  --memory 2048 \
  --swap 512 \
  --rootfs <STORAGE>:16 \
  --net0 name=eth0,bridge=<BRIDGE>,ip=<IP/CIDR>,gw=<GATEWAY> \
  --features nesting=1,keyctl=1 \
  --start 1
```

`nesting=1` lets Docker create its namespaces inside the container.
`keyctl=1` is needed by some container runtimes and tools. Both are rootless
friendly; neither requires a privileged LXC.

Check the result from the PVE host:

```bash
pct status <CTID>
pct exec <CTID> -- cat /etc/os-release
```

## 2. Install Docker (inside the LXC)

Enter the container from the PVE host:

```bash
pct enter <CTID>
```

Then install Docker from the official Docker repository for the Debian
release reported by `/etc/os-release`:

```bash
apt-get update
apt-get install -y ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $(. /etc/os-release && echo \"$VERSION_CODENAME\") stable" \
  > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker
```

Verify the storage driver is `overlay2`:

```bash
docker info --format '{{.Driver}}'
```

The command should print `overlay2`. Also check that Docker can run a
container:

```bash
docker run --rm hello-world
```

If nesting is not viable on the chosen storage or host configuration, stop
here and use a small Debian VM instead. Do not work around the problem by
making the LXC privileged or by disabling AppArmor.

### VM fallback

If unprivileged LXC nesting cannot be made to work, create a Debian VM with
the same 2 vCPU / 2 GiB / 16 GiB budget (or slightly more disk), install
Docker from the official repository as above, and continue with section 3.
The application, Compose file and backup rules are the same.

## 3. Get the checkout and build locally

These commands run from a development checkout, or inside the LXC after
copying or cloning the repository there. Building inside the LXC is simplest
for a first deployment.

```bash
git clone <REPO_URL> homelab-ops
cd homelab-ops
cp .env.example .env
# Edit .env: set a strong NEXDECK_SECRET_KEY and the LAN address if needed.
docker build -t homelab-ops:local .
```

`NEXDECK_SECRET_KEY` encrypts stored credentials and signs sessions. Generate
one with `openssl rand -base64 48`, set it once, and keep it. If it is left
empty, homelab-ops generates `data/secret.key` on first start; either way, back
up the file.

## 4. Start and smoke-test

From the repository root inside the LXC:

```bash
docker compose up -d
curl -fsS http://127.0.0.1:5175/api/health
docker compose restart
curl -fsS http://127.0.0.1:5175/api/health
docker compose logs --tail=100 homelab-ops
```

Both health checks must succeed. Inspect the logs for startup errors before
opening the UI at `http://<LXC-LAN-IP>:5175`.

Useful checks:

```bash
docker compose ps
docker inspect --format '{{.State.Status}}' homelab-ops
```

Do not expose port 5175 to the internet. Keep it on the LAN or bind it to a
loopback/reverse-proxy address during deployment.

## 5. Reverse proxy and LAN firewall

- Keep the Compose port reachable only from the trusted LAN.
- If a reverse proxy terminates TLS, set `NEXDECK_PUBLIC_URL` to the LAN URL
  and name the proxy in `NEXDECK_TRUSTED_PROXIES` so cookies and sign-in
  redirects use the right scheme.
- Server-Sent Events need a proxy that does not buffer. For nginx, disable
  `proxy_buffering` on the location; Caddy and Traefik need no extra setting.
- Allow only the LAN networks you intend to use. Do not publish the Docker
  API or mount `/var/run/docker.sock` unless Docker integration is a deliberate
  decision.
- Keep the Proxmox VE management interface off the public internet.

## 6. Backups

Back up the whole `./data` directory, including:

- the SQLite database,
- `secret.key`,
- uploads and caches.

A simple cold backup from the repository root:

```bash
docker compose stop
tar -czf "homelab-ops-backup-$(date +%F).tar.gz" data
docker compose start
```

Store the archive somewhere separate from the LXC. Losing `secret.key` makes
existing stored credentials unreadable; changing it invalidates sessions and
requires re-entering integration credentials.

## 7. Upgrade and rollback

Before an upgrade, take a backup and keep the previous image available.

```bash
docker compose stop
docker build -t homelab-ops:local .
docker compose up -d
curl -fsS http://127.0.0.1:5175/api/health
```

To roll back, check out the previous revision (or retag/rebuild the previous
image), restore the matching `data` backup if the schema changed, then:

```bash
docker compose up -d
curl -fsS http://127.0.0.1:5175/api/health
```

Keep the old image tag until the new one has been healthy for a while.

## 8. Credential rotation

- Rotate integration API keys and passwords inside homelab-ops, then revoke the
  old credentials at the source.
- Rotating `NEXDECK_SECRET_KEY` invalidates stored encrypted secrets and
  sessions. Set the new value deliberately, restart, and re-enter the affected
  credentials.
- Rotate Proxmox, SSH and reverse-proxy credentials through their own tools;
  this runbook does not store or generate real secrets.

## What still needs verification

This document was written without access to a Proxmox host, Docker daemon or
live LXC. The image build, health checks, restart behaviour, storage driver
and full deployment must be executed and observed on the real Proxmox/LXC
host before this runbook is treated as verified.
