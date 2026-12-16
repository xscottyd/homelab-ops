# Cosmos (Ubuntu guest: Glances and the Docker socket proxy)

Cosmos is the Ubuntu guest VM on the Unraid host and this homelab's remote
Docker host. Nexdeck reads its guest health through Glances and its containers
through a restricted Docker socket proxy on the Cosmos host. The dashboard LXC
on Proxmox is the only source allowed to reach either port over the LAN.

Unraid's VM card reports the Cosmos VM state (running/stopped); that is not
guest health. Glances supplies CPU, memory, load, file system and sensor data
from inside the Ubuntu guest, and the Docker API supplies container state.

This runbook is the deployment checklist for a **Scott-approved live change**.
Writing these files, and any offline syntax check, does not deploy or verify
anything on Cosmos. Do not run these steps without that approval.

## Placeholders

Values in angle brackets are intentional placeholders; choose them on the two
hosts and never commit live addresses, host names or secrets:

| Placeholder | Meaning |
|---|---|
| `<cosmos-host-ip>` | Cosmos host address on the private LAN (both published bind addresses) |
| `<dashboard-lxc-ip>` | Dashboard LXC address allowed as the only source |
| `<env-file-path>` | Operator-owned env file on the Cosmos host, mode `0600`, outside the repository |
| `<repo-root>` | Checked-out repository directory on the Cosmos host |

## 1. Create the env file (on the Cosmos host, interactively)

Generate a strong password without putting it in shell history or a file in the
repository:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Create the file with restrictive permissions:

```bash
install -d -m 0700 "$(dirname "<env-file-path>")"
install -m 0600 /dev/null "<env-file-path>"
```

Put these four lines in `<env-file-path>` (paste the generated password for
`GLANCES_PASSWORD`; never use a default or example password):

```text
GLANCES_USER=homelab-ops
GLANCES_PASSWORD=<generated-password>
GLANCES_BIND_ADDR=<cosmos-host-ip>
SOCKET_PROXY_BIND_ADDR=<cosmos-host-ip>
```

There is no default password in either compose file: both require the
variables and refuse to start when they are missing. Never put the password or
the env file contents in this repository, markdown notes, chat or tickets.

## 2. Deploy Glances (API only, authenticated)

From `<repo-root>` on the Cosmos host:

```bash
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/glances.compose.yml up -d
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/glances.compose.yml ps
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/glances.compose.yml logs --tail=50
```

The compose file publishes only `61208` on `GLANCES_BIND_ADDR`, runs Glances 4
with API authentication (`GLANCES_USER`/`GLANCES_PASSWORD`), disables the web
UI and update check, mounts `/proc`, `/sys` and `/etc/os-release` read-only,
and has no privileged mode and no Docker socket. It builds the password hash
from the env-file secret at start-up into a temporary home on tmpfs; the
plaintext is not written into the image or a committed config.

The API is authenticated because it exposes host processes, mounts and
sensors over plain HTTP. It is deliberately **not** published through a
reverse proxy: the only permitted client is the dashboard LXC, enforced on the
Cosmos host firewall.

## 3. Deploy the read-only Docker socket proxy

From `<repo-root>` on the Cosmos host:

```bash
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/socket-proxy.compose.yml up -d
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/socket-proxy.compose.yml ps
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/socket-proxy.compose.yml logs --tail=50
```

The default service is the read-only profile: `CONTAINERS=1`, `INFO=1`,
`IMAGES=1`, `VERSION=1`, `PING=1`, `POST=0`, with `EXEC`, `VOLUMES`,
`NETWORKS`, `BUILD`, `COMMIT`, `SYSTEM`, `AUTH`, `SECRETS`, `SWARM`, `TASKS`,
`NODES` and `SERVICES` explicitly `0`. It publishes `2375` only on
`SOCKET_PROXY_BIND_ADDR` and mounts `/var/run/docker.sock` read-only.

The write-enabled update profile at the bottom of
`deploy/cosmos/socket-proxy.compose.yml` is commented out. A Docker socket is
root-equivalent on Cosmos even when mounted read-only; the proxy narrows the
HTTP surface, not that trust. Enabling the write profile is a separate,
deliberate deployment with its own address variable, port `2376` and firewall
rule, and requires a Scott-approved change. Do not uncomment it as part of a
routine deploy.

## 4. Host firewall (allow only the dashboard LXC)

Compose can bind a port to one host address, but it cannot restrict source IP
addresses. On the **Cosmos host**, allow tcp/61208 and tcp/2375 only from
`<dashboard-lxc-ip>` and deny them from everywhere else. With ufw:

```bash
sudo ufw allow from <dashboard-lxc-ip> to <cosmos-host-ip> port 61208 proto tcp comment 'homelab-ops glances'
sudo ufw allow from <dashboard-lxc-ip> to <cosmos-host-ip> port 2375 proto tcp comment 'homelab-ops socket proxy'
sudo ufw deny 61208/tcp
sudo ufw deny 2375/tcp
```

On Ubuntu, Docker-published ports are DNATed before ufw's INPUT rules, so set
the allowlist in the `DOCKER-USER` chain as well (or use an equivalent
nftables policy that filters forwarded traffic). Example rules:

```bash
sudo iptables -I DOCKER-USER -p tcp --dport 61208 ! -s <dashboard-lxc-ip> -j DROP
sudo iptables -I DOCKER-USER -p tcp --dport 2375 ! -s <dashboard-lxc-ip> -j DROP
```

Persist whatever rules you apply (for example `iptables-persistent` or your
nftables configuration) before relying on them across reboots. If a firewall
also runs on the Unraid VM host, permit only the same flow there, with
`<dashboard-lxc-ip>` as the source. On the **dashboard LXC** no inbound rule is
needed; if it has an outbound firewall, allow tcp/61208 and tcp/2375 to
`<cosmos-host-ip>` only.

Both ports must never be forwarded through Nginx Proxy Manager, the Cosmos
reverse proxy, a router port-forward or a tunnel.

## 5. Connect the dashboard (later, in the UI)

Credentials are entered in the dashboard UI, stored in a secret field and
never written into markdown or this repository:

- **Glances**: URL `http://<cosmos-host-ip>:61208`, **User name**
  `GLANCES_USER`, **Password** the generated password, **API version** `4`,
  **Ignore TLS errors** off. Use the trusted dashboard integration form; it
  encrypts the stored secret and never returns it from the API.
- **Docker**: **Engine address** `tcp://<cosmos-host-ip>:2375`. The socket
  proxy has no credentials of its own; the firewall source allowlist is the
  access control. Do not enter this address for anything except the dashboard
  LXC integration.

The Docker inventory reads `/containers/json`, `/images/json` and `/version`
from that engine. For each unique container image reference it asks the engine's
`/distribution/{image}/json` endpoint (an anonymous registry query, capped in
concurrency and count) and compares the returned digest with the local
`RepoDigests` from `/images/json` to derive **update available**. Health comes
from the `Status` text (`(healthy)`, `(unhealthy)`, `(health: starting)`); a
container without a health check has no health value. Restart count is not read
because it is only in `/containers/{id}/json`, which would cost one inspect
request per container. If the socket proxy blocks `/distribution`, the registry
needs credentials, or the answer has no digest, update state is reported as
unknown, never as up to date. The proxy's read profile already allows
`IMAGES=1` and `VERSION=1`; confirm `/distribution` is permitted before
expecting update status over the proxy.

The connection should show Cosmos guest metrics and container state. Keep
Unraid's VM state card separate: a running VM can still have an unhealthy
guest, and Glances/Docker errors must surface as errors rather than zeroes.

## 6. Guarded container update/recreate (write-enabled profile)

The Docker containers card offers an **Update** action on each container row
(risk `destructive`, extra confirmation). It is a mediated backend workflow,
not a raw Docker API passthrough: the browser sends only the container id the
card last offered, and the server rejects any image reference, config, volume,
mount or name supplied by the browser (and any container the card did not
offer). The workflow lives in `backend/app/services/docker_updates.py`.

What the dashboard does for the selected container:

1. Inspects it with `GET /containers/{id}/json`. A missing container is
   refused with `not_found`.
2. Refuses containers owned by Unraid: the Unraid Docker Manager writes the
   label `net.unraid.docker.managed` (any non-empty value other than
   `false`/`0`/`no`/`none`). These fail with code `managed_elsewhere` and a
   hint to update from the Unraid dashboard's Docker tab or the dashboard's
   Unraid integration (`updateContainer`), so Unraid's template and labels
   stay owned by Unraid. Compose-managed containers are **not** refused.
3. Resolves the image only from the container's own `Config.Image`, compares
   local `RepoDigests` (`GET /images/json`) with the registry digest
   (`GET /distribution/{image}/json`), and when it is already current returns
   "already up to date" without pulling or touching any container.
4. Pulls that exact image reference with
   `POST /images/create?fromImage=<repo>&tag=<tag>` and inspects the pulled
   image. If the new image reports no operating system/architecture, or a
   platform incompatible with the old image, the update is refused with
   `incompatible_image` before anything is stopped. The new image's changed
   Entrypoint/Cmd/ExposedPorts are not applied: the replacement keeps the old
   container's config and gets the new image layers.
5. Creates a replacement under the temporary name
   `<name>-homelab-ops-new-<short>` with the old container's safe config:
   Config `Image` (same reference), `Env`, `Cmd`, `Entrypoint`, `Labels`
   (including `com.docker.compose.project/service/config-hash`), `ExposedPorts`,
   `WorkingDir`, `User`, `Healthcheck`, `StopSignal`, `StopTimeout`;
   HostConfig `Binds`, `PortBindings`, `RestartPolicy`, `NetworkMode`,
   `Devices`, `CapAdd`/`CapDrop`, `ReadonlyRootfs`, `Tmpfs`, `Mounts`,
   `ExtraHosts`, `LogConfig`, `Ulimits` and memory/CPU limits as present; and
   the same networks with the same aliases and the original name. Privileged
   and other unlisted fields are not copied, and bind paths are unchanged. A
   name collision (HTTP 409) or create failure is reported with the engine's
   message, leaving the old container untouched and stopping nothing.
6. Cuts over: stops the old container with a bounded timeout, renames the old
   to `<name>-homelab-ops-old-<short>`, renames the new container to the
   original name, starts it, then health-checks it by polling
   `GET /containers/{new}/json` for up to 30 seconds (2-second poll). With a
   Healthcheck it waits for `healthy`; without one it waits a short settle and
   requires `State.Running`. `unhealthy`, exited/dead/restarting or a timeout
   fails the update.
7. Rolls back on any failure after the old container was stopped: removes the
   replacement (`DELETE /containers/{new}?force=1`), renames the old back to
   the original name, starts it and verifies it is running. A restored old
   container reports `rolled_back`; if rollback itself fails the action fails
   with `rollback_failed` naming the state of both containers. A failure
   before the old container was stopped only removes the replacement (and a
   create failure leaves nothing behind, because no container was created).

The old container is **not** deleted by the update: it is retained stopped for
rollback under `<name>-homelab-ops-old-<short>` (six hexadecimal characters),
and the success message names it. Once Scott has verified the updated
container, remove the retained container on the Docker host (Cosmos) with:

```bash
docker rm <name>-homelab-ops-old-<short>
```

`docker rm -f <name>-homelab-ops-old-<short>` is only needed if it was somehow
started again. If an update reported `rollback_failed`, inspect both named
containers before removing or starting anything.

The read-only socket proxy profile (`POST=0` on port `2375`) **cannot** run this
workflow: pulling, creating, stopping, renaming and deleting containers all
need write requests. It requires the deliberately separate write-enabled
profile on port `2376`, reachable only from `<dashboard-lxc-ip>` (same host
firewall allowlist plus `DOCKER-USER` rule as port `2375`, never Nginx Proxy
Manager, Cosmos reverse proxy, router forward or tunnel). Enabling that profile
and pointing the Docker connection at `tcp://<cosmos-host-ip>:2376` is a
separate Scott-approved change; a Docker socket remains root-equivalent on
Cosmos, and enabling the profile is not part of a routine deploy.

Live update testing requires **Scott's named disposable container and an
approved time window**. Until then, tests use mocked engine answers only; do
not test updates on production containers, and after a live test verify the
recreated container's Compose/Unraid ownership labels and appdata mount paths
are unchanged.

## 7. Verification (from the dashboard LXC unless noted)

These are checks for the approved live deployment. Run them from
`<dashboard-lxc-ip>` to prove the allowed source works; then run the negative
checks from another LAN host to prove other sources are refused.

Glances authentication and API (source the operator env file so the password
is not typed on the command line):

```bash
set -a; . "<env-file-path>"; set +a
curl -sS -u "$GLANCES_USER:$GLANCES_PASSWORD" http://<cosmos-host-ip>:61208/api/4/ping
curl -sS -u "$GLANCES_USER:$GLANCES_PASSWORD" http://<cosmos-host-ip>:61208/api/4/system
curl -sS -u "$GLANCES_USER:$GLANCES_PASSWORD" http://<cosmos-host-ip>:61208/api/4/cpu
curl -sS -u "$GLANCES_USER:$GLANCES_PASSWORD" http://<cosmos-host-ip>:61208/api/4/mem
curl -sS -u "$GLANCES_USER:$GLANCES_PASSWORD" http://<cosmos-host-ip>:61208/api/4/load
curl -sS -u "$GLANCES_USER:$GLANCES_PASSWORD" http://<cosmos-host-ip>:61208/api/4/fs
curl -sS -u "$GLANCES_USER:$GLANCES_PASSWORD" http://<cosmos-host-ip>:61208/api/4/sensors
```

Expect HTTP 200 JSON with hostname/system, CPU, memory, load, file systems and
sensors. Without credentials, expect HTTP 401:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' http://<cosmos-host-ip>:61208/api/4/system
```

Socket proxy read routes and refusals:

```bash
curl -fsS http://<cosmos-host-ip>:2375/version
curl -fsS http://<cosmos-host-ip>:2375/_ping

# Every mutating or disallowed route must be refused with 403, not 200/404.
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://<cosmos-host-ip>:2375/containers/json
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://<cosmos-host-ip>:2375/containers/create
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://<cosmos-host-ip>:2375/containers/example/exec
curl -sS -o /dev/null -w '%{http_code}\n' http://<cosmos-host-ip>:2375/volumes
curl -sS -o /dev/null -w '%{http_code}\n' http://<cosmos-host-ip>:2375/networks
```

Expect `version` and `_ping` to answer 200, and each `POST`, `volumes` and
`networks` request above to return `403`. From a **non-dashboard** LAN host,
both ports must fail to connect (timeout or connection refused):

```bash
curl --max-time 5 -sS http://<cosmos-host-ip>:61208/api/4/system
curl --max-time 5 -sS http://<cosmos-host-ip>:2375/version
```

## 8. Deliberately not allowed

- No reverse-proxy exposure of Glances or the socket proxy (no Nginx Proxy
  Manager, no Cosmos reverse proxy, no router forward, no tunnel).
- No Internet exposure of either port.
- No privileged Glances container and no Docker socket mounted into Glances.
- No write-enabled socket proxy profile by default; `POST=0` in the read
  profile.
- No default or example Glances password; no credentials in compose files,
  markdown, tickets or git.
- No source other than `<dashboard-lxc-ip>` reaching tcp/61208 or tcp/2375.

## 9. Rollback

Stop and remove each stack on the Cosmos host:

```bash
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/glances.compose.yml down
docker compose --env-file <env-file-path> \
  -f deploy/cosmos/socket-proxy.compose.yml down
```

Revert the firewall to its prior state: delete the two `DOCKER-USER` rules
(`sudo iptables -D DOCKER-USER -p tcp --dport 61208 ! -s <dashboard-lxc-ip> -j DROP`
and the matching `2375` rule) and remove the two ufw allows and denies, then
save the persistent ruleset. After rollback, confirm both ports are closed from
the dashboard LXC. Remove `<env-file-path>` only after the dashboard no longer
needs the credential (or rotate it first).

## 10. Rotate the Glances password

1. Generate a new password on Cosmos as in section 1 and update
   `GLANCES_PASSWORD` in `<env-file-path>` (mode `0600`).
2. Recreate the container so the entrypoint hashes the new value:

   ```bash
   docker compose --env-file <env-file-path> \
     -f deploy/cosmos/glances.compose.yml up -d --force-recreate
   ```

3. Update the password in the dashboard Glances integration and save.
4. Verify the new credential answers 200 and the old one returns 401. If the
   env file leaked, rotate first and then review the firewall allowlist too.

The socket proxy has no application credential to rotate; change its access by
updating the firewall allowlist and recreating the container when its
address/profile changes.

## 11. Common failures

- **HTTP 401 from Glances**: wrong `GLANCES_USER`/`GLANCES_PASSWORD`, a curl
  call without `-u`, or the dashboard saved an old password after a rotation.
  Check the env file matches the container environment and that the container
  was recreated after the edit. Confirm an unauthenticated request is 401.
- **Connection refused/timeout after adding the firewall**: the rule allows
  only `<dashboard-lxc-ip>` and the test came from another host; or the
  published bind address is not `<cosmos-host-ip>`; or Docker's DNAT bypassed
  a ufw-only rule and `DOCKER-USER` is missing; or the container failed to
  start (check `docker compose ... ps` and the logs). Verify the listening
  socket with `ss -ltn '( sport = :61208 or sport = :2375 )'`.
- **Socket proxy returns 403 on a read route** (for example `/containers/json`
  or `/version`): the environment variable is wrong or the container predates
  the edit — inspect `docker inspect homelab-ops-socket-proxy` for
  `CONTAINERS=1`, `INFO=1`, `IMAGES=1`, `VERSION=1`, `PING=1`, then recreate
  with `up -d --force-recreate`. A 403 on `POST /containers/json`,
  `/volumes`, `/networks` or `/containers/.../exec` is expected and correct.
- **Socket proxy cannot reach the daemon / permission errors**: the Docker
  socket is not mounted at `/var/run/docker.sock` or the daemon is not running
  on Cosmos; check the proxy logs. Never "fix" this by mounting the socket
  into Glances or enabling privileged mode.
- **Glances returns empty sensors or missing file systems**: confirm `/sys`,
  `/proc` and `/etc/os-release` are mounted read-only in the running container;
  a VM with no exposed sensors legitimately has no sensor entries.
- **No response from the socket proxy from the dashboard LXC**: check that the
  dashboard connection uses `tcp://<cosmos-host-ip>:2375` (not localhost/unix)
  and that the dashboard LXC itself is allowed outbound to that address.
