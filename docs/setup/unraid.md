# Unraid (telemetry, open files and allowlisted controls)

The Unraid integration reads telemetry through Unraid's GraphQL API,
optionally lists open array files through a small read-only plugin endpoint
(`homelab-ops`), and can run a small, fixed allowlist of container and VM
controls when the connection has a write-enabled API key and the dashboard's
control policy allows the action. The app never gets a shell on the host and
never accepts a GraphQL document, arbitrary action name or target from the
browser.

## 1. Read-only GraphQL API key

1. In the Unraid web interface open **Settings → Management Access → API Keys**
   (on Unraid 7.2/7.3 the path is the same; the API is built in).
2. Choose **Create API Key** (or **Add**), give it a name such as
   `nexdeck-read-only`, and pick the read-only/viewer role rather than an
   administrator role.
3. Copy the key once. In the dashboard open the Unraid integration and paste
   it into **API key**; the field is stored encrypted and never shown again.
4. The **URL** is the host's GraphQL address, for example
   `https://<UNRAID_HOST>` (the adapter posts to `/graphql` and sends the key
   as `x-api-key`). **Ignore TLS errors** is only for a locally managed
   self-signed certificate.

Only documented read queries are sent. A key that lacks read permission for a
part (for example Docker or VMs) produces a per-part error; the other cards on
the same connection still render.

### Common API and schema errors

- **`Cannot query field "domains" on type "Vms"` on Unraid 7.2**: 7.3 exposes
  `vms { domains { id name state } }`, while 7.2 exposes
  `vms { domain { name state } }`. The adapter asks with 7.3 first and falls
  back once to the 7.2 shape when the server rejects `domains` as an unknown
  schema field, then remembers which shape answered. Other GraphQL errors are
  not treated as schema drift.
- **Missing fields / `Cannot query field ...` for another part**: the
  installed Unraid version differs from the fields the adapter expects. Run
  `scripts/verify-read-only-connectivity.py` in schema-check mode to compare
  the live schema with the adapter, and do not treat the missing part as an
  empty healthy list.
- **`Forbidden resource`**: the API key's role cannot read that part (or the
  service behind it is switched off). Give the key read access, or leave that
  part unavailable; the adapter reports the refusal instead of inventing
  zeroes.

## 2. Install the homelab-ops plugin (done by the operator)

The plugin exists because Unraid's official GraphQL API does not expose every
host feature the dashboard can show (open files today; more read-only
endpoints can be added the same way). The plugin is read-only: it only lists
open file descriptors that processes already hold under `/mnt/user/`.

The dashboard does not install anything on the Unraid host. The operator
installs `deploy/unraid/homelab-ops.plg`:

1. Copy `deploy/unraid/homelab-ops.plg` to `/boot/config/plugins/` on the
   Unraid host, then open **Plugins → Install Plugin** and install it; or use
   the `pluginURL`
   (`https://raw.githubusercontent.com/xscottyd/homelab-ops/feat/homelab-ops/deploy/unraid/homelab-ops.plg`)
   in **Plugin Manager → Install**.
2. The plugin installs:
   - `/usr/local/emhttp/plugins/homelab-ops/open-files.php` — the endpoint;
   - `/usr/local/emhttp/plugins/homelab-ops/router.php` — the built-in-server
     router, which serves only `/open-files.php` and returns 404 for every
     other path (no directory listings or other files);
   - `/etc/rc.d/rc.homelab-ops` — the `start|stop|restart|status` service
     script.
   At install and on every `rc.homelab-ops start`, it also writes
   `/etc/nginx/conf.d/homelab-ops.conf` and reloads nginx. That nginx server
   block terminates TLS using Unraid's existing webGUI certificate and proxies
   only `/open-files.php` to the loopback listener.
3. The install script creates `/boot/config/plugins/homelab-ops`, generates a
   token at `/boot/config/plugins/homelab-ops/token` (`openssl rand -hex 24`,
   falling back to `/dev/urandom` with `od`/`tr`) with mode `0600` if it is
   missing, writes the default HTTPS port `8443` to
   `/boot/config/plugins/homelab-ops/https_port` if that file is missing, and
   starts the listener.

### Listener, TLS and token

`/etc/rc.d/rc.homelab-ops` resolves `php` from `PATH` (then `/usr/bin/php` or
`/usr/local/bin/php`) and starts the PHP built-in server as root on
`127.0.0.1:8099` only — port `8099` is loopback-only and never exposed to the
LAN. It is started with `php -n` so Unraid's `php.ini` (which auto-prepends
Dynamix's `local_prepend.php`) is not loaded; with the stock ini the prepend
redeclares its CSRF helper and every request fails with HTTP 500. The PID file is `/var/run/homelab-ops-open-files.pid` and output is
appended to `/var/log/homelab-ops-open-files.log`.

The public endpoint is nginx HTTPS on port `8443` (configurable through
`/boot/config/plugins/homelab-ops/https_port`; restart
`/etc/rc.d/rc.homelab-ops restart` after changing it). The generated
`/etc/nginx/conf.d/homelab-ops.conf` listens on `8443 ssl` for IPv4 and IPv6,
and the plugin adds `include /etc/nginx/conf.d/homelab-ops.conf;` to
`/etc/nginx/nginx.conf` right after its existing `servers.conf` include (Unraid's
nginx does not glob `conf.d/*.conf`; the line is added once and removed on
plugin uninstall). The `/open-files.php` location sets `auth_request off;` and
`allow all;`: Unraid's `nginx.conf` http block carries
`satisfy any; allow 127.0.0.1; deny all; auth_request /auth-request.php;`, and
without those two overrides the webGUI login check rejects non-loopback clients
(404 from the auth subrequest → 500, or `deny all` → 403). The endpoint
authenticates itself with the token header instead. It
uses the certificate/key discovered from Unraid's live webGUI nginx config
(`/etc/nginx/conf.d/*.conf`, such as `webgui.conf`, or `/etc/nginx/nginx.conf`;
a bundled certificate with its private key uses the same path for both). When
the webGUI carries no `ssl_certificate` directive (webGUI TLS switched off, as
it is by default on an HTTP-only setup) the plugin falls back to Unraid's own
certificate store under `/boot/config/ssl/certs`: the first
`<host>_unraid_bundle.pem` (or other `*.pem`) that holds both a PEM
certificate and a private key, else the `cert.pem` + `key.pem` pair. The
generated block reuses that certificate; if Unraid has never generated one,
log in to the webGUI once (or open Settings → Management Access) so the
bundle exists. If no usable certificate pair is found, the plugin logs the
reason to `/var/log/homelab-ops-open-files.log` and does not write a broken
nginx config; the service remains unavailable until the certificate can be
discovered.

The endpoint accepts only `GET /open-files.php` and requires the header
`X-Homelab-Ops-Token` to match the token file. It reads the token file on
every request, compares with `hash_equals`, and returns JSON with
`generated_at`, `truncated` and `files` (at most 200 entries; each entry has
`pid`, `process`, `user`, `mode`, `path` and `share`, with
`process`/`user`/`mode`/`share` possibly `null`). Errors from the endpoint are
JSON: `405` `{"error":"method"}`, `401` `{"error":"unauthorized"}`, `503`
`{"error":"token_missing"}` and `500` `{"error":"proc_unreadable"}`; the
nginx block also denies non-`GET` requests before proxying.

The scan reads only `/proc/<pid>/fd` symlinks (and `/proc/<pid>/comm` for the
process name), optionally enriches with `smbstatus -b` / `smbstatus -L` for
SMB user and lock mode, and never walks `/mnt/user`, opens file contents or
runs `du`.

Read the token on the Unraid terminal (it is a secret; do not paste it into
the repository, tickets or chat logs):

```bash
cat /boot/config/plugins/homelab-ops/token
```

Check the listener and log:

```bash
/etc/rc.d/rc.homelab-ops status
tail -n 50 /var/log/homelab-ops-open-files.log
```

Restart after changing the HTTPS port or updating PHP:

```bash
/etc/rc.d/rc.homelab-ops restart
```

Verify the endpoint from the dashboard host with placeholders replaced. The
self-signed default needs `-k`; with a trusted webGUI certificate omit `-k`:

```bash
curl -k -sS -H "X-Homelab-Ops-Token: <token>" https://<unraid-host>:8443/open-files.php | head -c 400
```

Removing the plugin stops the listener, removes
`/etc/nginx/conf.d/homelab-ops.conf` and reloads nginx. The
`/boot/config/plugins/homelab-ops` directory (token and `https_port`) is left
in place so a reinstall keeps them; delete that directory manually if you
want the token discarded.

## 3. Dashboard integration, firewall and troubleshooting

### Integration fields

| Field | Meaning |
|---|---|
| **Open-files helper URL** | Base URL of the plugin's HTTPS listener, for example `https://<unraid-host>:8443`. Leave empty to use the host from **URL** on port `8443`. Plain `http://` is rejected by the client. |
| **Open-files helper token** | The value of `/boot/config/plugins/homelab-ops/token`; secret, stored encrypted and never returned by the API. |

The dashboard calls `GET https://<host>:8443/open-files.php` (or the base URL
from **Open-files helper URL**) with the header `X-Homelab-Ops-Token: <token>`.
There is no shell account or key-based login involved; the only open-files
inputs are the validated integration fields. The nginx block reuses the webGUI
certificate: if a trusted certificate is installed the dashboard can verify it;
with Unraid's default self-signed certificate the integration's existing
insecure toggle applies.

### Firewall

The nginx listener binds TCP port `8443` (`0.0.0.0`/`::`), so restrict port
`8443` on the Unraid host to the dashboard host (for example
`<DASHBOARD_HOST_IP>`) in the host firewall. Port `8099` is bound only to
`127.0.0.1` by the PHP listener and is never reachable from the LAN. Do not
publish port `8443` through another reverse proxy or the internet; this nginx
server block is the only front end, and the host firewall plus the token are
the controls.

### Troubleshooting

- **Listener not running / no PHP in `PATH`**:
  `/etc/rc.d/rc.homelab-ops status` prints `stopped` (or `unavailable`).
  Check `/var/log/homelab-ops-open-files.log` for `php binary not found`;
  provide PHP so `command -v php`, `/usr/bin/php` or `/usr/local/bin/php`
  resolves, then run `/etc/rc.d/rc.homelab-ops restart`.
- **Nginx block missing / certificate not found**: status prints
  `unavailable (nginx config missing)`, `/etc/nginx/conf.d/homelab-ops.conf`
  is absent, and the log says `no ssl_certificate directive in nginx config
  and no certificate bundle under /boot/config/ssl/certs`,
  `certificate file not readable`, `does not contain a PEM certificate`,
  `not a certificate key bundle` or `certificate key file not readable`. Check
  that Unraid's live webGUI nginx config (`/etc/nginx/conf.d/webgui.conf` or
  another `*.conf` in `/etc/nginx/conf.d/`, or `/etc/nginx/nginx.conf`) has
  readable `ssl_certificate` / `ssl_certificate_key` paths, or that
  `/boot/config/ssl/certs` holds a `<host>_unraid_bundle.pem` (certificate and
  private key in one PEM), or a `cert.pem` + `key.pem` pair. If no certificate
  exists yet, open the Unraid webGUI once to let it generate its self-signed
  bundle. Then run `/etc/rc.d/rc.homelab-ops restart` to regenerate the block
  and reload nginx.
- **HTTP 404 from nginx**: only `/open-files.php` is served; `/` and every
  other path are intentionally 404. If `/open-files.php` itself returns 404,
  the plugin may not be installed, `/etc/nginx/conf.d/homelab-ops.conf` may be
  missing because it was removed by a system regeneration, or the helper URL
  points at the wrong host/port. Confirm the plugin is listed under
  **Plugins**, run `/etc/rc.d/rc.homelab-ops status` and
  `/etc/rc.d/rc.homelab-ops restart`, make sure the URL uses the configured
  HTTPS port (`8443` by default or `/boot/config/plugins/homelab-ops/https_port`),
  and check the nginx reload output in the log.
- **HTTP 401 `{"error":"unauthorized"}`**: the header is missing or does not
  match `/boot/config/plugins/homelab-ops/token`. Copy the current token with
  `cat` on the Unraid terminal and paste it into **Open-files helper token**;
  check for stray whitespace.
- **HTTP 500 `{"error":"proc_unreadable"}`**: the listener could not list
  `/proc`. Check the listener process is running as root and that `/proc` is
  mounted and readable from that environment.
- **HTTP 503 `{"error":"token_missing"}`**: the token file is missing or
  unreadable; reinstall the plugin or recreate it with `openssl rand -hex 24`
  and mode `0600`, then paste the new value into the integration.

## 4. What the app can and cannot do

Each open-files refresh performs an HTTPS `GET` request to
`https://<host>:8443/open-files.php` (or the base URL from **Open-files helper
URL**) with the `X-Homelab-Ops-Token` header; plain `http://` is rejected. No
shell session or command string is built from widget input: the open-files
widget has no options, and the only inputs are the validated integration
fields. The `open_files` card is owner/admin-only and cannot be placed on a
shared or kiosk board.

The plugin endpoint is the enforcement point: nginx serves only TLS on the
configured HTTPS port and proxies only `/open-files.php` to the loopback PHP
listener (`127.0.0.1:8099`, never exposed directly). The PHP endpoint accepts
only `GET`, checks the token with a constant-time comparison on every request,
never exposes the token, and returns only the bounded JSON document built from
`/proc/<pid>/fd` symlinks (optionally enriched with `smbstatus`). Any other
path is 404. The app never gets an interactive session or a shell on the host,
and the plugin is read-only.

## 5. Allowlisted container and VM controls

Controls are off the read path and reach Unraid only through fixed mutations
defined in the adapter. The target is passed as the GraphQL variable `$id`,
never interpolated into the query text, and the adapter validates it as a
plain name/id (no whitespace, `/ \ ? : { } " '`, no `..`, at most 128
characters) before sending. Each action is bound to the id/name returned by
the card's latest read; a browser-supplied target that the card did not
offer is refused.

### What is allowed

| Widget | Action id | Unraid mutation | Risk |
|---|---|---|---|
| `unraid.docker` | `start` | `docker.start(id: $id)` | normal |
| `unraid.docker` | `stop` | `docker.stop(id: $id)` | destructive |
| `unraid.docker` | `restart` | `docker.restart(id: $id)` | destructive |
| `unraid.docker` | `update` | `docker.updateContainer(id: $id)` | destructive |
| `unraid.vms` | `start` | `vm.start(id: $id)` | normal |
| `unraid.vms` | `stop` | `vm.stop(id: $id)` | destructive |
| `unraid.vms` | `reboot` | `vm.reboot(id: $id)` | destructive |

Each widget row offers only the actions that fit its latest state (for
example a running container offers restart, stop and update; a stopped one
offers start and update).

### Deliberately absent

These are not registered and cannot be sent through this adapter:
`removeContainer`, `forceStop`, `reset`, `updateAllContainers`, any
array/parity mutation (start/stop/parity check/format), and any arbitrary
GraphQL text or target. Unknown action names raise `no_such_action` before
any HTTP request is made. There is no retry or alternate endpoint on failure.

### API key permissions: read and write keys

Use separate Unraid API keys for reading and writing:

- Keep the telemetry/open-files setup on a **read-only** key (`nexdeck-read-only`,
  as in section 1) for monitoring-only connections.
- For a connection that should offer controls, create a **separate
  write-enabled key** in **Settings → Management Access → API Keys**
  (for example `nexdeck-control`) with the Docker and VM control permissions
  it needs, in addition to read access for the cards that connection shows.
  Do not reuse the read-only key for writes, and do not give the read key
  write permission.
- The integration has one API key field per connection. Enter the write key
  only on the connection that needs controls, and keep the separate read key
  for any read-only connection. Revoke or rotate the two keys independently.

If the key is read-only or missing a permission, Unraid returns a GraphQL
error such as `Forbidden resource` or HTTP 403; the action fails with an
actionable `permission`/`auth_failed` message that includes the upstream
text and never reports success. A missing container/VM surfaces as
`not_found`; other failures surface as `action_failed`.

### Dashboard gate and job record

Every control action goes through the central control policy and is refused
unless all of these hold:

- a signed-in **browser session** (kiosk, API-token and home-network
  passwordless sessions are read-only and refused);
- the board grants **act** or owner permission (a view-only share is
  refused);
- a fresh **step-up** confirmation (password, plus TOTP when enabled; valid
  for five minutes);
- an **`Idempotency-Key`** header (a replay of the same key returns the
  recorded job instead of running the mutation twice);
- the action is registered for `unraid` and its target exactly matches the
  id/name the card last offered.

Each attempt is recorded as an `ActionLog` row and, through the action route,
as a durable `ActionJob` with the actor, target, action, risk and result.
The UI asks for extra confirmation on the destructive/update actions.

### Live mutation testing warning

Do not test these mutations against production containers, VMs, the array or
`updateAllContainers` (which is not exposed at all). Live mutation testing
waits for **Scott's named disposable container or VM and an approved time
window**; then read the resulting state back from Unraid and verify the
audit/job record. Until then, tests use mocked GraphQL fixtures only.

## 6. Revoke and rotate

1. On the Unraid terminal write a new token with restrictive permissions:

   ```bash
   (umask 077; openssl rand -hex 24 > /boot/config/plugins/homelab-ops/token)
   chmod 600 /boot/config/plugins/homelab-ops/token
   ```

   There is no listener restart needed: the endpoint reads the token file on
   each request.
2. Paste the new token value into the integration's **Open-files helper token**
   and save. The old value is rejected immediately with HTTP 401
   `{"error":"unauthorized"}`.
3. Reload the open-files card and confirm it returns entries or a clear helper
   error instead of an empty healthy list.

For a suspected leak, rotate the token first, update the integration, and
confirm port `8443` is restricted to the dashboard host or stop the listener
with `/etc/rc.d/rc.homelab-ops stop`. Rotating the token does not require
restarting Unraid or changing the GraphQL API key.
