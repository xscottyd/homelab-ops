# Unraid (read-only telemetry and open files)

The Unraid integration reads telemetry through Unraid's GraphQL API and,
optionally, lists open array files through a restricted SSH forced command.
It never sends mutations to Unraid and the app never gets a shell on the host.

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

## 2. Install the open-files helper (done by the operator)

The dashboard does not install anything on the Unraid host. The operator installs
`deploy/unraid/open-files-agent.py` as the root-owned executable
`/usr/local/bin/homelab-ops-open-files` and restricts a dedicated SSH account
to it, following `deploy/unraid/install-open-files-agent.md`. The helper only
reads `/proc/<pid>/fd` symlinks (optionally calling `smbstatus`); it never
walks `/mnt/user`, reads file contents or runs `du`.

The dedicated account needs permission to read `/proc/<pid>/fd` for the
processes to be listed. Keep the forced-command restriction even if the
account is allowed to read those descriptors; never give the key an
unrestricted shell.

## 3. Restricted SSH account and forced command

Create a dedicated account (for example `<ACCOUNT>`) with no usable password
and add one line to `/home/<ACCOUNT>/.ssh/authorized_keys`:

```text
command="/usr/local/bin/homelab-ops-open-files",restrict,no-pty,no-agent-forwarding,no-X11-forwarding,no-port-forwarding ssh-ed25519 <PUBLIC_KEY> nexdeck-open-files
```

The `command=` forces the helper regardless of what the client asks to run;
`restrict` and the explicit `no-*` options disable PTY allocation, agent
forwarding, X11 forwarding and port forwarding. The helper ignores extra
arguments scanning `/proc` only. Verify the permissions from
`deploy/unraid/install-open-files-agent.md`: the `.ssh` directory is `0700`,
`authorized_keys` is `0600` and owned by the account.

### Generate and install the dedicated key (the operator, interactively)

The operator generates the key on the dashboard machine, never in the repository and
never in the app:

```bash
ssh-keygen -t ed25519 -f <KEY_FILE> -C "nexdeck-open-files"
```

Paste the single public-key line from `<KEY_FILE>.pub` into the restricted
`authorized_keys` line above (replacing `<PUBLIC_KEY>` and keeping the
`command=`/`restrict` options on the same line). Paste the **private** key
contents into the integration's **SSH private key** field; it is a secret
field, stored encrypted and never returned by the API. Do not copy the private
key to the host or commit it anywhere.

### Record and verify the host key

On a trusted terminal, the operator obtains the host key and verifies its
fingerprint out of band (for example against the fingerprint shown in the
Unraid terminal):

```bash
ssh-keyscan -t ed25519 -p <SSH_PORT> <UNRAID_HOST>
ssh-keygen -lf <SCANNED_KEY_FILE>
```

Paste the verified single `known_hosts` line into **SSH host key** (a bare
`ssh-ed25519 ...` line is also accepted and gets the host/port prefix). The
field is stored encrypted like the private key. Every call uses
`StrictHostKeyChecking=yes` with a private `0600` temporary
`UserKnownHostsFile`, `GlobalKnownHostsFile=/dev/null`, and deletes the
temporary key and known-hosts files in a `finally` block.

### Integration fields

| Field | Meaning |
|---|---|
| **SSH host** | Host to reach for open files. Empty uses the host from **URL**. |
| **SSH user** | The restricted account whose `authorized_keys` forces the helper. |
| **SSH port** | SSH port, default `22`. |
| **SSH private key** | Dedicated private key; secret, encrypted. |
| **SSH host key** | One verified `known_hosts` line; secret, encrypted. |

## 4. What the app can and cannot do

Each open-files refresh spawns `ssh` with a fixed argument array
(`asyncio.create_subprocess_exec`, no shell, no command string built from
widget input): `BatchMode=yes`, `IdentitiesOnly=yes`,
`StrictHostKeyChecking=yes`, `ConnectTimeout=5`, a dedicated `-i` key,
`UserKnownHostsFile=<temporary file>`, `PreferredAuthentications=publickey`,
`PasswordAuthentication=no`, `KbdInteractiveAuthentication=no`, `-T`, `-p`,
`<user>@<host>`, and the fixed remote command
`/usr/local/bin/homelab-ops-open-files`. The open-files widget has no options;
the only inputs are the validated integration fields. The `open_files` card
is owner/admin-only and cannot be placed on a shared or kiosk board.

The server-side `command=` is the enforcement point: even a direct SSH attempt
with this key cannot run `id`, `reboot` or a shell, and a PTY request is
refused. The app never gets an interactive session.

## 5. Revoke and rotate

1. Remove the restricted line from `/home/<ACCOUNT>/.ssh/authorized_keys` (or
   lock/delete the dedicated account). Direct SSH access with the old key is
   now refused.
2. Generate a new dedicated key and install its public line with the same
   `command=`/`restrict` options.
3. Paste the new private key into the integration's **SSH private key** and
   save.
4. If the host key changed, capture and verify a new line and update
   **SSH host key** as well.
5. Reload the open-files card and confirm it returns entries or a clear
   helper error instead of an empty healthy list. Destroy the old private key
   wherever it was kept.

For a suspected leak, revoke the `authorized_keys` line first, then rotate the
key and the integration fields. Rotating the SSH key does not require
restarting Unraid or changing the GraphQL API key.
