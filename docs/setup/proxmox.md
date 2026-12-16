# Proxmox VE (read-only storage telemetry)

Nexdeck reads node, guest and storage telemetry from the Proxmox VE API over
read-only `GET` requests. The `storage` widget is read-only: it adds no
mutations and no action buttons. The existing guest start, shutdown and reboot
actions and the fuller privilege-separated role are covered by later slices,
not by this page.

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

## Minimal read permissions

Create a dedicated API token (for example under **Datacenter -> Permissions ->
API Tokens**) with Privilege Separation enabled and grant the token its own
ACLs:

| Path | Privilege | Why |
|---|---|---|
| `/nodes` | `Sys.Audit` | Node state and figures; without it the node list can be empty or without figures. |
| `/vms` | `VM.Audit` | Guest list for the guest and map cards. |
| `/storage` | `Datastore.Audit` | Datastore configuration and status for the `storage` widget. |
| `/storage/<datastore>` | `Datastore.Read` | Reading datastore status/content on storages where Proxmox applies the finer privilege. |

`PVEAuditor` covers the read rights on a cluster where built-in roles are
acceptable; a custom role limited to the rows above is the recommended target
for the later privilege-separated runbook. Storage telemetry needs no
`Datastore.Allocate*`, `Datastore.AllocateSpace`, `VM.PowerMgmt` or
`VM.Snapshot` right.

## Testing the token

Run from an administrative host with the token secret kept out of shell
history and logs; replace the placeholders and do not paste real values into a
ticket or commit:

```bash
curl -sk -H "Authorization: PVEAPIToken=<TOKEN_ID>=<TOKEN_SECRET>" \
  "https://<PVE_HOST>:8006/api2/json/nodes"
curl -sk -H "Authorization: PVEAPIToken=<TOKEN_ID>=<TOKEN_SECRET>" \
  "https://<PVE_HOST>:8006/api2/json/cluster/resources?type=storage"
```

On a Proxmox node the same read can be checked with:

```bash
pvesh get /cluster/resources --type storage --output-format json
```

Expected results:

- `/nodes` returns at least one node; an empty `data` array is the `no_nodes`
  diagnostic, not an empty cluster.
- `/cluster/resources?type=storage` returns the datastore entries, or an empty
  list only when the token can see nodes but the cluster has no datastore
  entries it may read. A 403 or 401 is a permission or credential failure and
  is reported as an error.
- Rows with `used: 0` and a real `maxdisk`/`total` are true zeros; rows without
  `used` or `total` stay unknown (`?`).

## Later slices

The full privilege-separated custom role, snapshot listing/creation, backup
and task tracking, and their negative tests are separate slices. Do not widen
this token for read-only storage telemetry.
