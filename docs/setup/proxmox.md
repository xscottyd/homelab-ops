# Proxmox VE (read-only cards, snapshots and task tracking)

Nexdeck reads node, guest and storage telemetry from the Proxmox VE API over
read-only `GET` requests and can create a snapshot of one guest. The `storage`
widget is read-only: it adds no mutations and no action buttons. The single
guest card offers one control action, **Take snapshot**; rollback, snapshot
deletion, stop, backup, migration and resize are not implemented.

## Read endpoints used

- `GET /api2/json/version` and `GET /api2/json/nodes` for the connection test
  and node state (offline nodes are reported as offline, not as zero usage).
- `GET /api2/json/cluster/resources?type=vm` for guest cards and the connection
  test's permission check.
- `GET /api2/json/cluster/resources?type=storage` for the `storage` widget
  (per-node datastore entries: storage name, node, plugin type, content,
  status, active/enabled/shared flags, used and maxdisk/total).
- `GET /api2/json/access/permissions` to report which read rights the token
  itself holds.

The adapter sends nothing else for storage: no `POST`, `PUT` or `DELETE` call,
no generic POST helper and no write payload. An HTTP 403/401 on the storage
endpoint surfaces as an `AdapterError` instead of an empty healthy list. An
empty `/nodes` response keeps the existing `no_nodes` diagnostic because a
privilege-separated token without its own ACLs sees no node at all.

Storage rows distinguish offline (`active` false, status other than
`available`, or the node itself offline), disabled (`enabled` false), unknown
(`used`/`total` missing or null, shown as `?` with no percentage) and a genuine
zero (`used: 0` with a real total). Lists are bounded to 50 datastores and five
content names per row.

## Snapshot action and task tracking

The single-guest card (`proxmox.guest`) offers **Take snapshot** with a
confirmation and a snapshot-name blank. The node, guest type (`qemu` or `lxc`)
and integer vmid are taken from the card's latest read, not from the request;
the central action policy checks that the card offered that exact guest, that
the request has a signed-in password session, a fresh five-minute step-up, an
`Idempotency-Key`, and that the target is a plain node name and positive
integer vmid. An unknown guest type offers no action rather than guessing.

There is one write endpoint:

- `POST /api2/json/nodes/{node}/{qemu|lxc}/{vmid}/snapshot`

  Form fields: `snapname` (validated as `^[A-Za-z][A-Za-z0-9_-]{0,39}$`) and,
  for `qemu` guests only, an optional `vmstate` boolean (`1` to include memory
  state, `0` when explicitly sent as false). A `vmstate` request for an `lxc`
  guest is refused before any HTTP call. The endpoint returns a UPID string;
  a returned UPID is never treated as success.

Task tracking reads:

- `GET /api2/json/nodes/{node}/tasks/{upid}/status`

  Documented shape: `{data: {status: "running"|"stopped", exitstatus: "OK" |
  "WARNINGS: n" | "ERROR: ...", upid, node, type, pid}}`. Only `status ==
  "stopped"` with an `exitstatus` starting `OK` is success. `WARNINGS: n` is
  finished with warnings (not a failure, and reported as warnings rather than
  quietly OK). `ERROR: ...` or any other stopped exit status is a failure and
  is raised as an `AdapterError`. Polling is bounded to at most 10 polls and a
  hard deadline of at most 60 seconds; if the deadline is reached while the
  task runs, the result is an honest **still running** message carrying the
  UPID. The mutation is never retried.

The task's UPID is stored on the durable `ActionJob` record as
`remote_task_id`; a failed task keeps the UPID too so the task can be looked up
in Proxmox. The action needs `VM.Snapshot` on the allowed guest. Creating a
snapshot does not delete or roll back anything.

## Privilege-separated token and roles

Use a dedicated token user with **Privilege Separation** enabled. Never use
`root@pam` or a `root@pam` API token for Nexdeck. With Privilege Separation on
a token inherits nothing from its user and needs its own ACL entries.

The read/audit role covers the cards; the guest-control role is granted only on
the guests Nexdeck may act on; the backup-storage role is granted only on the
selected backup storage. None of these roles grants migration, deletion,
rollback or access to unrelated storage.

Run as root on a Proxmox node (placeholders in angle brackets are intentional;
do not paste secrets into tickets or commits):

```bash
pveum role add NexdeckRead \
  --privs "Sys.Audit,VM.Audit,Datastore.Audit,Datastore.Read"
pveum role add NexdeckGuestControl \
  --privs "VM.PowerMgmt,VM.Snapshot,VM.Backup"
pveum role add NexdeckBackupStorage \
  --privs "Datastore.AllocateSpace"

pveum user add nexdeck@pve --comment "Nexdeck API token user"
pveum user token add nexdeck@pve dashboard --privsep 1 --comment "Nexdeck dashboard"

# Read/audit on the cluster.
pveum acl modify / --tokens 'nexdeck@pve!dashboard' --roles NexdeckRead

# Guest controls only on the guests that are allowed, one line per <VMID>.
pveum acl modify /vms/<VMID> --tokens 'nexdeck@pve!dashboard' --roles NexdeckGuestControl

# Space allocation only on the selected backup storage.
pveum acl modify /storage/<BACKUP_STORAGE> --tokens 'nexdeck@pve!dashboard' --roles NexdeckBackupStorage
```

The token command prints the secret once. Enter the token ID
(`nexdeck@pve!dashboard`) and secret in Nexdeck's connection settings; never
commit or paste them into a chat or ticket.

### Verify the token's permissions

Check the effective privileges of the token itself, not just the user:

```bash
pveum user token permissions nexdeck@pve dashboard
```

Expected result: `Sys.Audit`, `VM.Audit`, `Datastore.Audit` and
`Datastore.Read` on `/`; `VM.PowerMgmt`, `VM.Snapshot` and `VM.Backup` only on
the listed `/vms/<VMID>` paths; `Datastore.AllocateSpace` only on the selected
`/storage/<BACKUP_STORAGE>`. It must not show `VM.Migrate`, `VM.Remove`,
`VM.Snapshot.Rollback`, `Datastore.AllocateTemplate`, or write privileges on
unrelated storage. Also confirm in the UI that `Datacenter > Permissions > API
Tokens` lists the token with Privilege Separation enabled.

A read-only connection test can be done from an administrative host without
putting the secret in shell history:

```bash
curl -sk -H "Authorization: PVEAPIToken=<TOKEN_ID>=<TOKEN_SECRET>" \
  "https://<PVE_HOST>:8006/api2/json/nodes"
curl -sk -H "Authorization: PVEAPIToken=<TOKEN_ID>=<TOKEN_SECRET>" \
  "https://<PVE_HOST>:8006/api2/json/cluster/resources?type=storage"
```

On a Proxmox node the read can also be checked with:

```bash
pvesh get /cluster/resources --type storage --output-format json
```

Expected results: `/nodes` returns at least one node; an empty `data` array is
the `no_nodes` diagnostic, not an empty cluster. `/cluster/resources?type=storage`
returns the datastore entries, or an empty list only when the token can see
nodes but the cluster has no readable datastore entries. A 403 or 401 is a
permission or credential failure and is reported as an error, not as an empty
healthy list.

## Rotation and revocation

To rotate the token secret, create a replacement token (or remove and re-add
it), update the secret in Nexdeck, then verify again:

```bash
pveum user token remove nexdeck@pve dashboard
pveum user token add nexdeck@pve dashboard --privsep 1 --comment "Nexdeck dashboard"
# Re-apply the ACL lines above if the token's ACL entries are no longer listed.
pveum user token permissions nexdeck@pve dashboard
```

Removing the token revokes API access immediately. To revoke the whole
integration, remove the token and the user:

```bash
pveum user token remove nexdeck@pve dashboard
pveum user delete nexdeck@pve
```

If a token was created for `root@pam`, delete that token
(`pveum user token remove root@pam <TOKEN>`) and create the dedicated
privilege-separated token instead; Nexdeck must never be configured with
`root@pam`.

## Common failures

- **HTTP 403 / `auth_failed`**: the token lacks its own ACL entry, usually
  because Privilege Separation is on and only the user was granted rights.
  Run `pveum user token permissions nexdeck@pve dashboard` and check the
  `/vms/<VMID>` and `/storage/<BACKUP_STORAGE>` paths. A snapshot specifically
  needs `VM.Snapshot` on that guest. An empty `/nodes` or figures missing from a
  node means `Sys.Audit` on `/nodes` is missing for the token itself.
- **Unknown guest / guest gone**: the guest was removed or no longer matches
  the card's latest read. Refresh the card and pick the guest again. The action
  only accepts the node, type and vmid the card last offered.
- **Task ERROR**: the POST returned a UPID, but
  `GET /nodes/{node}/tasks/{upid}/status` finished with an `ERROR: ...` exit
  status (for example an unsupported storage backend, or `vmstate` requested
  on an LXC guest). Read the task log in Proxmox
  (`pvesh get /nodes/<NODE>/tasks/<UPID>/log`) and fix the cause; Nexdeck does
  not retry the mutation. A task still running at the deadline is reported as
  still running with its UPID, not as success.
- **Snapshot name refused**: use a letter followed by up to 39 letters, digits,
  underscores or hyphens; empty names, dots, spaces, slashes, question marks,
  names over 40 characters and names starting with a digit or hyphen are
  rejected before any request leaves Nexdeck.
- **No live mutation test has been run from this repository yet**: the
  endpoints and task-status semantics above follow the documented Proxmox VE
  API; live snapshot acceptance still requires a Scott-approved disposable LXC
  and time window.
