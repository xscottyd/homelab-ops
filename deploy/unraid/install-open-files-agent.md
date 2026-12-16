# Install the Unraid open-files helper

This runbook installs `deploy/unraid/open-files-agent.py` on the Unraid host
and restricts a dedicated SSH account to that helper as a forced command.
The dashboard application never gets a general shell: every SSH session for
this key runs the helper, which ignores its arguments and returns one bounded
JSON document.

The helper only reads `/proc/<pid>/fd` symlinks and optionally runs
`smbstatus`. It never walks `/mnt/user`, never opens file contents and never
runs `du`.

Values in `<ANGLE_BRACKETS>` are placeholders for the operator to choose on the
target host. No credentials, private keys or host keys belong in this
repository.

## 1. Prerequisites on the Unraid host

Confirm Python 3 is available for the helper (stdlib only, no packages
needed):

```bash
python3 --version
```

If `python3` is not on the host, install it through Unraid's supported
package/plugin path before continuing. The agent runs as the restricted SSH
account, so that account must be allowed to read `/proc/<pid>/fd` for the
processes you want to see (notably `smbd`).

## 2. Install the script

Copy `deploy/unraid/open-files-agent.py` to the host from the repository
machine, then install it as a root-owned executable:

```bash
# on the repository machine
scp deploy/unraid/open-files-agent.py <ADMIN_USER>@<UNRAID_HOST>:/tmp/open-files-agent.py

# on the Unraid host
install -o root -g root -m 0755 /tmp/open-files-agent.py /usr/local/bin/homelab-ops-open-files
rm -f /tmp/open-files-agent.py
```

Verify it runs and emits JSON:

```bash
/bin/bash /usr/local/bin/homelab-ops-open-files | python3 -m json.tool
```

The output has exactly these keys at the top level:
`generated_at`, `truncated`, `files`. Each file entry has
`pid`, `process`, `user`, `mode`, `path`, `share`; `user`, `mode` and `share`
may be `null`. At most 200 entries are emitted and `truncated` is `true` when
more were seen.

## 3. Create the restricted SSH account

Create a dedicated account and its authorized-keys directory. Use a shell
that OpenSSH can invoke for the forced command; the forced command and
`restrict` options prevent an interactive shell.

```bash
useradd --create-home --home-dir /home/<ACCOUNT> --shell /bin/bash <ACCOUNT>
passwd -l <ACCOUNT>
install -d -o <ACCOUNT> -g <ACCOUNT> -m 0700 /home/<ACCOUNT>/.ssh
touch /home/<ACCOUNT>/.ssh/authorized_keys
chown <ACCOUNT>:<ACCOUNT> /home/<ACCOUNT>/.ssh/authorized_keys
chmod 0600 /home/<ACCOUNT>/.ssh/authorized_keys
```

Generate a dedicated client key on the dashboard machine (interactively;
never commit it). If the helper needs to read other users' `/proc/<pid>/fd`
entries and the dedicated account is denied by the kernel, use the same
forced-command restriction on a dedicated key installed for an account that
can read those descriptors; never give that key an unrestricted shell.

```bash
# on the dashboard machine
ssh-keygen -t ed25519 -f <KEY_FILE> -C "nexdeck-open-files"
```

## 4. Restrict the account to the forced command

Append one line to `/home/<ACCOUNT>/.ssh/authorized_keys`. The `command=`
forces the helper regardless of what the client asks to run; `restrict`
disables PTY allocation, agent forwarding, X11 forwarding and port
forwarding. The explicit `no-*` options repeat the important denials for
older OpenSSH servers.

```bash
command="/usr/local/bin/homelab-ops-open-files",restrict,no-pty,no-agent-forwarding,no-X11-forwarding,no-port-forwarding <PUBLIC_KEY_LINE>
```

Replace `<PUBLIC_KEY_LINE>` with the single public-key line produced by
`ssh-keygen` (for example the contents of `<KEY_FILE>.pub`). Do not paste the
private key anywhere on the host.

Reload or leave `sshd` as is if per-key options are used; no global sshd
change is required. If you want to limit which accounts may sign in, manage
that through the existing `AllowUsers`/`Match` configuration on the host
rather than widening this key.

Verify the resulting file has the required permissions and one forced-command
line:

```bash
ls -ld /home/<ACCOUNT> /home/<ACCOUNT>/.ssh /home/<ACCOUNT>/.ssh/authorized_keys
cat /home/<ACCOUNT>/.ssh/authorized_keys
```

## 5. Test the forced command from the dashboard machine

Use strict host-key checking with the host key already present in
`known_hosts` (verify it out of band first). The helper ignores extra
arguments, so both commands below must return the same bounded JSON and never
a shell:

```bash
ssh -i <KEY_FILE> -o IdentitiesOnly=yes -o BatchMode=yes \
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile=<KNOWN_HOSTS_FILE> \
  -p <SSH_PORT> <ACCOUNT>@<UNRAID_HOST>
```

```bash
ssh -i <KEY_FILE> -o IdentitiesOnly=yes -o BatchMode=yes \
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile=<KNOWN_HOSTS_FILE> \
  -p <SSH_PORT> <ACCOUNT>@<UNRAID_HOST> "id; cat /etc/passwd"
```

Expected: JSON with `generated_at`, `truncated`, `files`, not command output
from `id` or `cat`. A request that tries to allocate a PTY should be refused:

```bash
ssh -tt -i <KEY_FILE> -o IdentitiesOnly=yes -o BatchMode=yes \
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile=<KNOWN_HOSTS_FILE> \
  -p <SSH_PORT> <ACCOUNT>@<UNRAID_HOST>
```

## 6. Troubleshooting

- `open-files-agent: permission denied reading /proc`: the SSH account cannot
  list `/proc`. Use an account that can read `/proc/<pid>/fd`, keeping the
  forced command and `restrict` options above.
- Empty `files` list with `truncated: false`: either no process has a
  descriptor under `/mnt/user/`, or `smbstatus` is unavailable (the helper
  still lists `/proc` paths and leaves `user`/`mode` as `null`).
- `truncated: true`: more than 200 open array files were seen; only the first
  200 sorted entries are returned.
- No JSON at all: check `/usr/local/bin/homelab-ops-open-files` is executable
  and its `python3` interpreter exists.
