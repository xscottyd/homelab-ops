# Home Assistant (read-only)

Nexdeck reads selected Home Assistant entities over the REST API and, when
available, keeps them current through Home Assistant's WebSocket API. It never
calls Home Assistant services and never offers or accepts widget actions.

## Connection and least-privilege token

The connection needs the Home Assistant URL (for example
`http://homeassistant:8123`) and a long-lived access token. Create the token
under **Profile → Security → Long-lived access tokens** and paste it into the
integration's password field; it is stored encrypted and is never shown back.

- Use a dedicated Home Assistant user for Nexdeck rather than a personal or
  administrator account where the read endpoints allow it.
- Home Assistant long-lived tokens are not scoped to individual entities and do
  not have a read-only role: a token carries its user's permissions. Keep the
  token's user minimal and review which entities that account can see.
- The token is only for Nexdeck's server. Do not put it in YAML exports, logs,
  screenshots, tickets or shell history.
- Prefer HTTPS. The **Ignore TLS errors** option relaxes certificate checking
  for both REST and `wss://`; use it only for a locally managed self-signed
  certificate.

### Rotation and revocation

1. Create a second long-lived token for the same Home Assistant user.
2. Update the connection's token in Nexdeck and run **Test connection**.
3. Confirm a widget refreshes, then revoke the old token in Home Assistant's
   token list.
4. If a token may have leaked, revoke it first, then issue and install a new
   one. Rotation does not require restarting Home Assistant.

## Read-only contract

The adapter's widgets are `entity`, `entities`, `summary` and `history`. It only
issues `GET` requests to:

- `/api/config` (connection test),
- `/api/states` and `/api/states/{entity_id}`,
- `/api/history/period/{start}` (history card).

Over WebSocket it sends `get_states` and subscribes to `state_changed` events.
It does not call `/api/services/...`, does not emit `WidgetData.actions` or
item-level actions, and the adapter's `action()` entry point fails closed with
`AdapterError(code="read_only")`. The separate Home-page service-call routes
are also removed; the Home page only reads state, history and catalogue data.

## Entity selection and the watch map

- The `entity` widget takes one `entity_id`; `entities`, `summary` and
  `history` take `entity_ids`, one per line.
- On `summary` and `history`, a line may label itself after a `|`
  (`sensor.living_room_temperature | Living room`). The label is presentation
  only and is not part of the entity id.
- Empty or whitespace-only selection is refused with `missing_entity`.
- A summary entity whose attributes list `entity_id` members (a Home Assistant
  group) expands one level into those members. Like history, it is bounded:
  `summary` reads at most 50 entities and `history` draws at most 8 lines.
- Numeric aggregates (`sum`, `mean`, `min`, `max`) leave out `unavailable` and
  `unknown` states. The summary's status becomes `warn` when a selected entity
  is missing or unavailable, and the secondary row reports how many were
  usable. Missing history yields `unknown`/empty rather than synthetic points.

### Configuring the common telemetry presentations

All four use the existing `summary` widget; no separate widget kinds are
needed.

| Presentation | `entity_ids` | `aggregation` | Notes |
|---|---|---|---|
| Unavailable / unknown entities | entities to watch | `count_unavailable` | Counts states that are `unavailable` or `unknown`; others still warn. |
| Lights on | light entities or a light group | `count_on` | Counts `on`, `open`, `opening` or `unlocked`; unavailable/unknown are excluded. |
| People home | `person.*` (or tracker) entities | `count_home` | Counts only state `home`; a light that is `on` is not counted. |
| Selected sensors | sensor entities | `sum`, `mean`, `min` or `max` | Averages/min/max/sum only numeric usable states; mixed units yield no unit. |

Use the `entities` widget when individual rows are wanted instead of one
number. The existing `sum`, `mean`, `min`, `max`, `count` and `count_on`
aggregation ids are unchanged.

### How WebSocket updates are bounded

One listener task per enabled Home Assistant integration authenticates, loads
all states once with `get_states`, and subscribes to `state_changed` with
`subscribe_events`.

Home Assistant sends every `state_changed` event on that subscription; there is
no per-entity server filter in this flow. The client keeps `ctx.cache["hass_states"]`
current from the frames and maintains a cached watch map from entity id to the
widget ids whose options select it. A line's `| label` is stripped, duplicates
inside one widget are collapsed, and widgets with absent or empty entity
options add no entries. When the watch map is invalidated after a widget
change, the next event rebuilds it.

On an event, the live state cache is updated. Only when the entity is in the
watch map does the listener call `_touch`, which schedules a refresh of the
matching widgets and enforces a one-second floor per widget. An unrelated
entity update schedules no refresh. On disconnect or a new connection the
stale `hass_states` for that integration is cleared, and the next `get_states`
loads a fresh map. Until the WebSocket has states, the adapter falls back to
REST `/api/states`.

### Why `subscribe_entities` is not used yet

Home Assistant's `subscribe_entities` command can restrict server-side updates
to selected entities, but its availability, message shape, compressed/partial
updates and initial-state behaviour depend on the installed Home Assistant
version. The live version was not reachable during this offline work, so the
wire format was not guessed. The listener therefore keeps the proven
`get_states` + `subscribe_events` flow with client-side watch-map filtering:
network traffic still includes all `state_changed` events, while widget
refreshes stay bounded to selected entities. Adopt `subscribe_entities` only
after capturing and testing a sanitized live proof against the actual installed
version, while preserving initial state, partial updates, reconnect clearing
and REST fallback.

## History range and the recorder limit

The history card asks `/api/history/period` for `1h`, `6h`, `24h` or `7d`.
Home Assistant's recorder keeps roughly **10 days** of history by default
(`purge_keep_days`), and `/api/history/period` can return gaps or nothing for
periods beyond retention.

There is deliberately no 30-day range yet. Home Assistant long-term statistics
are a separate API with different aggregation and entity support, and the
InfluxDB source that could supply longer retention has not been validated.
Adding a 30-day option to the history card would silently show missing data.
The card will stay bounded to its current ranges until long-term statistics or
a validated InfluxDB source actually has the data.

## Compatibility notes

- The adapter targets modern token-authenticated Home Assistant releases,
  including 2024.x releases such as 2024.7.x and later. It uses the
  long-standing REST state/history endpoints and the WebSocket handshake
  `auth_required` → `auth` (with the long-lived token) → `auth_ok`, then
  `get_states` and `subscribe_events`.
- Very old pre-token releases (0.7x-era) used a different authentication model
  and are not supported.
- `unavailable` and `unknown` states, `person` states (`home` / `not_home`),
  group `entity_id` attributes and the history query parameters
  (`filter_entity_id`, `minimal_response`, `no_attributes`,
  `significant_changes_only`) are handled as documented above.
- The WebSocket URL is derived from the configured URL (`http://` → `ws://`,
  `https://` → `wss://`) plus `/api/websocket`. The **Ignore TLS errors** setting
  applies to the WebSocket as well as REST.
- `subscribe_entities` is not assumed; see its limitation above.
