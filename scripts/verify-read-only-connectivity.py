#!/usr/bin/env python3
"""Read-only connectivity checks for an Unraid GraphQL endpoint.

Phase A1 implements ``--schema``: one GraphQL introspection query is sent at
startup (never during polling) and the fields the Unraid adapter relies on are
validated. On drift the tool exits non-zero, printing the exact GraphQL error
message and a version hint.

Credentials come from ``UNRAID_URL`` / ``UNRAID_API_KEY`` or are prompted for
with ``getpass`` and are never printed, logged or echoed. TLS verification is
on by default; ``--insecure`` opts out explicitly.

Only documented read-only requests are made (GraphQL introspection POST to
``/graphql``). Standard library only.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from typing import Any

#: Shown with every drift failure so an operator can tell the API generations apart.
VERSION_HINT = "Unraid 7.3 exposes vms.domains; 7.2 exposes vms.domain — check the API version."

#: Fields the adapter's PARTS queries and VM parsing read, relative to Query.
REQUIRED_PATHS: tuple[str, ...] = (
    "info.os.uptime",
    "info.cpu.brand",
    "metrics.cpu.percentTotal",
    "metrics.memory.percentTotal",
    "metrics.memory.used",
    "metrics.memory.total",
    "array.state",
    "array.capacity.kilobytes.used",
    "array.capacity.kilobytes.total",
    "array.capacity.kilobytes.free",
    "array.parities.name",
    "array.parities.status",
    "array.parities.temp",
    "array.disks.name",
    "array.disks.status",
    "array.disks.temp",
    "array.disks.fsSize",
    "array.disks.fsUsed",
    "docker.containers.names",
    "docker.containers.state",
    "vms.domains.id",
    "vms.domains.name",
    "vms.domains.state",
)


def build_introspection_query() -> str:
    """One read-only introspection query returning every type and its fields."""
    return """{
  __schema {
    queryType { name }
    types {
      name
      kind
      fields {
        name
        type {
          kind
          name
          ofType {
            kind
            name
            ofType {
              kind
              name
              ofType { kind name }
            }
          }
        }
      }
    }
  }
}"""


def graphql_error_messages(payload: Any) -> list[str]:
    """The exact upstream GraphQL error messages, in order."""
    if not isinstance(payload, dict):
        return []
    errors = payload.get("errors")
    if not isinstance(errors, list):
        return []
    messages: list[str] = []
    for error in errors:
        if isinstance(error, dict):
            message = error.get("message")
            messages.append(str(message) if message is not None else "Unknown GraphQL error")
        elif error:
            messages.append(str(error))
    return messages


def _schema_from_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    schema = data.get("__schema")
    return schema if isinstance(schema, dict) else None


def _unwrap_type(type_ref: Any) -> str | None:
    """The named type inside NON_NULL/LIST wrappers, or None."""
    current = type_ref
    while isinstance(current, dict):
        kind = str(current.get("kind") or "")
        if kind in ("NON_NULL", "LIST"):
            current = current.get("ofType")
            continue
        name = current.get("name")
        return str(name) if name is not None else None
    return None


def missing_schema_fields(payload: Any) -> list[str]:
    """Compare the introspected schema against the paths the adapter reads.

    Returns GraphQL-style messages for every first missing field on a path.
    """
    schema = _schema_from_payload(payload)
    if schema is None:
        return []
    query_type = schema.get("queryType")
    root_name = str(query_type.get("name") or "Query") if isinstance(query_type, dict) else "Query"
    raw_types = schema.get("types")
    types: dict[str, dict[str, Any]] = {
        str(entry.get("name")): entry
        for entry in raw_types or []
        if isinstance(entry, dict) and entry.get("name")
    } if isinstance(raw_types, list) else {}

    problems: list[str] = []
    for path in REQUIRED_PATHS:
        segments = path.split(".")
        type_name = root_name
        for index, segment in enumerate(segments):
            type_info = types.get(type_name)
            raw_fields = type_info.get("fields") if isinstance(type_info, dict) else None
            fields = {
                str(entry.get("name")): entry
                for entry in raw_fields or []
                if isinstance(entry, dict) and entry.get("name")
            } if isinstance(raw_fields, list) else {}
            if segment not in fields:
                problem = f'Cannot query field "{segment}" on type "{type_name}".'
                if problem not in problems:
                    problems.append(problem)
                break
            if index == len(segments) - 1:
                break
            target = _unwrap_type(fields[segment].get("type"))
            if target is None or target not in types:
                problem = f'Cannot query field "{segments[index + 1]}" on type "{target or type_name}".'
                if problem not in problems:
                    problems.append(problem)
                break
            type_name = target
    return problems


def check_schema_payload(payload: Any) -> list[str]:
    """GraphQL errors verbatim, or the fields missing from the returned schema."""
    errors = graphql_error_messages(payload)
    if errors:
        return errors
    if _schema_from_payload(payload) is None:
        return ["Unraid returned no GraphQL schema for introspection."]
    return missing_schema_fields(payload)


def format_drift_report(problems: list[str]) -> str:
    """The exact messages followed by the version hint."""
    lines = [problem for problem in problems if problem]
    if not lines:
        return ""
    lines.append(VERSION_HINT)
    return "\n".join(lines)


def resolve_credentials(url: str = "") -> tuple[str, str]:
    """URL and API key from the environment or an interactive prompt (never echoed)."""
    target = (url or os.environ.get("UNRAID_URL") or "").strip()
    if not target:
        target = input("Unraid URL: ").strip()
    key = os.environ.get("UNRAID_API_KEY", "")
    if not key:
        key = getpass.getpass("Unraid API key: ")
    return target.rstrip("/"), key.strip()


def post_graphql(
    url: str,
    api_key: str,
    query: str,
    *,
    verify_tls: bool = True,
    timeout: float = 15.0,
) -> Any:
    """Send one read-only GraphQL request over stdlib urllib."""
    request = urllib.request.Request(
        f"{url.rstrip('/')}/graphql",
        data=json.dumps({"query": query}).encode("utf-8"),
        headers={"x-api-key": api_key, "Content-Type": "application/json"},
        method="POST",
    )
    context = ssl.create_default_context()
    if not verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
        return json.loads(response.read().decode("utf-8"))


def _parse_json(body: str) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only Unraid connectivity checks.",
    )
    parser.add_argument("--schema", action="store_true", help="run one GraphQL introspection query at startup and check required fields")
    parser.add_argument("--url", default=os.environ.get("UNRAID_URL", ""), help="Unraid base URL (default: UNRAID_URL or prompt)")
    parser.add_argument("--insecure", action="store_true", help="skip TLS certificate verification (not recommended)")
    args = parser.parse_args(argv)
    if not args.schema:
        parser.error("--schema is required; only schema checking is implemented in this phase")

    url, api_key = resolve_credentials(args.url)
    if not url or not api_key:
        print("A Unraid URL and API key are required.", file=sys.stderr)
        return 2

    try:
        payload = post_graphql(url, api_key, build_introspection_query(), verify_tls=not args.insecure)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        messages = graphql_error_messages(_parse_json(body))
        if messages:
            print(format_drift_report(messages), file=sys.stderr)
        else:
            print(f"Unraid answered with HTTP {error.code}.", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        print(f"Could not read the Unraid schema: {error}", file=sys.stderr)
        return 1

    problems = check_schema_payload(payload)
    if problems:
        print(format_drift_report(problems), file=sys.stderr)
        return 1
    print("Unraid GraphQL schema matches the fields this adapter reads.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
