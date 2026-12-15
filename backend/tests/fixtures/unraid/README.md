# Unraid GraphQL fixtures

Sanitized, synthetic GraphQL responses used by the Unraid adapter tests. No
live host was contacted to produce them.

- `v73_responses.json` — Unraid 7.3 shape, including `vms.domains` with two
  running domains (`Hermes`, `Cosmos`) and synthetic ids.
- `v72_responses.json` — legacy 7.2 shape, including `vms.domain`.
- `partial_forbidden_docker.json` — 7.3 responses where only the `docker` part
  is refused with a GraphQL error.

All names, ids, capacities and container entries are synthetic placeholders;
no API keys, host addresses, disk serials or other personal data are present.
