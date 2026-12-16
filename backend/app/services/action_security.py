"""The central, declarative action policy for control operations.

Only operations listed here may touch infrastructure from a dashboard card.
The registry is explicit: a missing entry is not a permitted action. It holds,
for each integration kind, the confirmed actions with their risk level and a
validator for the target the card must have offered.

Risk levels
-----------
``normal``
    A routine state change (start, pause, unpause). It still needs the board
    ``act`` right, a fresh step-up and an idempotency key, but no second
    confirmation beyond pressing the button.
``destructive``
    A change that interrupts something (stop, restart). The UI asks for an
    extra confirmation; the request contract is the same.

Denied integration kinds
------------------------
Home Assistant, AdGuard Home, OPNsense and Frigate are read-only in this
dashboard by decision (master-plan section 5). They are listed in
``DENIED_KINDS`` and ``register_control`` refuses to register anything for
them, so an action on such a kind can never become reachable by accident.

Later slices (Unraid, Proxmox, Docker updates) add their confirmed operations
through :func:`register_control`; they do not need to change the enforcement
path in ``routers/widgets.py``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..security import step_up_is_fresh

#: The header a browser must send with a registered control action.
IDEMPOTENCY_HEADER = "Idempotency-Key"
IDEMPOTENCY_LIMIT = 200

RISK_NORMAL = "normal"
RISK_DESTRUCTIVE = "destructive"
RISKS = (RISK_NORMAL, RISK_DESTRUCTIVE)

#: Integration kinds whose actions are refused at policy level, always.
DENIED_KINDS = frozenset({"homeassistant", "adguard", "opnsense", "frigate"})

#: Registered action names are exact members of their list: no path syntax,
#: no dots standing in for another service. The dot is allowed only inside a
#: future confirmed name (for instance an Unraid compose action), never as a
#: way to reach an adapter action that was not registered.
_ACTION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")

#: A container id or name: one plain segment, no traversal, no query and no
#: colon (itself a path/query separator in httpx and in Docker API paths).
_CONTAINER_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

TargetValidator = Callable[[Mapping[str, Any], Mapping[str, Any]], bool]


@dataclass(frozen=True)
class ControlAction:
    """One confirmed control operation: its name, risk and target rule."""

    action: str
    risk: str
    target_validator: TargetValidator


class ActionPolicyRefused(Exception):
    """A control action refused by policy; ``code`` is stable for the browser."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


#: Internal copy-on-write store. ``REGISTRY`` is a live read-only view of it.
_CURRENT: dict[str, Mapping[str, ControlAction]] = {}

#: Read-only view of every registered integration kind and its actions.
REGISTRY: Mapping[str, Mapping[str, ControlAction]] = MappingProxyType(_CURRENT)


def register_control(kind: str, actions: dict[str, ControlAction]) -> None:
    """Register confirmed actions for an integration kind.

    Refuses denied kinds and malformed entries. Later slices and tests use this;
    the widget route already enforces whatever is registered.
    """
    if not isinstance(kind, str) or not kind.strip() or kind != kind.strip():
        raise ValueError("An integration kind must be a non-empty name.")
    if kind in DENIED_KINDS:
        raise ValueError(f"The integration kind {kind!r} is denied control actions and cannot be registered.")
    if not actions:
        raise ValueError("A registration needs at least one action.")
    for name, entry in actions.items():
        if not isinstance(entry, ControlAction):
            raise ValueError(f"The entry for {name!r} must be a ControlAction.")
        if name != entry.action:
            raise ValueError(f"The action key {name!r} does not match the entry's action {entry.action!r}.")
        if not isinstance(name, str) or not _ACTION_NAME.fullmatch(name):
            raise ValueError(f"The action name {name!r} is not a plain registered name.")
        if entry.risk not in RISKS:
            raise ValueError(f"The action {name!r} has an unknown risk level {entry.risk!r}.")
        if not callable(entry.target_validator):
            raise ValueError(f"The action {name!r} needs a callable target validator.")
    merged = dict(_CURRENT.get(kind, {}))
    merged.update(actions)
    _CURRENT[kind] = MappingProxyType(merged)


def policy_for(kind: str, action_id: str) -> ControlAction | None:
    """The registered entry for this integration kind and action, or None."""
    return _CURRENT.get(kind, {}).get(action_id)


def is_denied_kind(kind: str) -> bool:
    """Whether this integration kind may never have control actions."""
    return kind in DENIED_KINDS


def is_controlled_kind(kind: str) -> bool:
    """Whether this integration kind has registered control actions."""
    return kind in _CURRENT


def clean_idempotency_key(raw: str | None) -> str:
    """The idempotency key a request carries, or a policy refusal."""
    if raw is None:
        raise ActionPolicyRefused(
            "idempotency_key_required",
            f"A control action needs an {IDEMPOTENCY_HEADER} header.",
        )
    key = raw.strip()
    if not key or len(key) > IDEMPOTENCY_LIMIT or not _IDEMPOTENCY_KEY.fullmatch(key):
        raise ActionPolicyRefused(
            "idempotency_key_required",
            f"The {IDEMPOTENCY_HEADER} header must be 1 to {IDEMPOTENCY_LIMIT} plain characters (letters, digits, . _ : -).",
        )
    return key


def _same_target(given: Mapping[str, Any], offered: Mapping[str, Any]) -> bool:
    """The request's parameters are exactly the ones the card last offered."""
    if set(given) != set(offered):
        return False
    for key, value in offered.items():
        other = given.get(key)
        if type(value) is not type(other) or value != other:
            return False
    return True


def _target_bound(
    entry: ControlAction,
    action_id: str,
    params: Mapping[str, Any],
    offered: Sequence[tuple[str, dict[str, Any], list[Any]]],
) -> bool:
    """Whether the card last offered this action for this very target."""
    for offered_id, offered_params, asks in offered:
        if offered_id != action_id:
            continue
        # A blank the card declared (an Ask) is supplied by whoever presses the
        # action, so it is not part of the fixed target that must match. Every
        # other parameter still has to be exactly what was offered, and every
        # declared blank has to be present before the adapter is reached.
        ask_names = {
            str(one.get("name") or "") if isinstance(one, Mapping) else str(getattr(one, "name", "") or "")
            for one in (asks or ())
        } - {""}
        if ask_names - set(params):
            continue
        fixed_given = {key: value for key, value in params.items() if key not in ask_names}
        fixed_offered = {key: value for key, value in offered_params.items() if key not in ask_names}
        if not _same_target(fixed_given, fixed_offered):
            continue
        try:
            if entry.target_validator(params, offered_params):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def check_action_policy(
    *,
    kind: str,
    action_id: str,
    auth_kind: str,
    session: Any | None,
    permission: str | None,
    idempotency_key: str | None,
    params: Mapping[str, Any],
    offered: Sequence[tuple[str, dict[str, Any], list[Any]]],
) -> ControlAction | None:
    """Check a control action before any adapter is called.

    Returns the registered entry for a permitted control action, or ``None``
    when the kind is not a controlled one (an ordinary widget action keeps its
    existing behaviour). Raises :class:`ActionPolicyRefused` on every refusal.

    Checks run in this order: denied kind / allowlist, authenticated browser
    session, board ``act`` permission, five-minute step-up, idempotency key,
    then target binding against the card's latest read.
    """
    if is_denied_kind(kind):
        raise ActionPolicyRefused("no_such_action", "This service offers no control actions.")
    entry = policy_for(kind, action_id)
    if entry is None:
        if is_controlled_kind(kind):
            raise ActionPolicyRefused("no_such_action", "This card is not offering that action.")
        return None
    if auth_kind != "session" or session is None or getattr(session, "revoked", False):
        raise ActionPolicyRefused(
            "control_needs_session",
            "Control actions need a signed-in browser session, not a kiosk, token or home-network session.",
            403,
        )
    if getattr(session, "kind", "password") != "password":
        raise ActionPolicyRefused(
            "control_needs_session",
            "Control actions need a signed-in browser session, not a kiosk, token or home-network session.",
            403,
        )
    if permission not in ("act", "owner"):
        raise ActionPolicyRefused("forbidden", "You may look at this board, but not act on it.", 403)
    if not step_up_is_fresh(session):
        raise ActionPolicyRefused(
            "step_up_required",
            "Confirm your password before running this control action.",
            403,
        )
    clean_idempotency_key(idempotency_key)
    if not _target_bound(entry, action_id, params, offered):
        raise ActionPolicyRefused(
            "target_not_bound",
            "That target is not one this card is currently offering for this action.",
        )
    return entry


# ---------------------------------------------------------------------------
# Docker container lifecycle (the first registered control operations)
# ---------------------------------------------------------------------------


def _container_target(params: Mapping[str, Any], offered_params: Mapping[str, Any]) -> bool:
    """A container id or name the card offered, safe as one URL path segment."""
    value = params.get("id")
    if not isinstance(value, str) or not value:
        return False
    if ".." in value or ":" in value or "?" in value or "/" in value or "\\" in value:
        return False
    if not _CONTAINER_TARGET.fullmatch(value):
        return False
    offered = offered_params.get("id")
    return isinstance(offered, str) and value == offered


_UNRAID_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_UNRAID_BAD_CHARS = frozenset('/\\?:{}"\'')


def _unraid_target(params: Mapping[str, Any], offered_params: Mapping[str, Any]) -> bool:
    """A container name or VM id the card offered, safe as a GraphQL variable."""
    value = params.get("id")
    if not isinstance(value, str) or not value or len(value) > 128:
        return False
    if ".." in value or any(char.isspace() or char in _UNRAID_BAD_CHARS for char in value):
        return False
    if not _UNRAID_TARGET.fullmatch(value):
        return False
    offered = offered_params.get("id")
    return isinstance(offered, str) and value == offered


def _docker_control_actions() -> dict[str, ControlAction]:
    # The same names as ``adapters.docker.CONTAINER_ACTIONS`` plus the mediated
    # ``update`` workflow; the adapter test keeps the two lists in step.
    return {
        name: ControlAction(
            action=name,
            risk=RISK_DESTRUCTIVE if name in ("stop", "restart", "update") else RISK_NORMAL,
            target_validator=_container_target,
        )
        for name in ("start", "stop", "restart", "pause", "unpause", "update")
    }


# ---------------------------------------------------------------------------
# Unraid container and VM controls
# ---------------------------------------------------------------------------


def _unraid_control_actions() -> dict[str, ControlAction]:
    # The same names as ``adapters.unraid.UNRAID_CONTROL_ACTIONS``; the
    # Unraid action tests keep the two lists in step.
    return {
        name: ControlAction(
            action=name,
            risk=RISK_NORMAL if name == "start" else RISK_DESTRUCTIVE,
            target_validator=_unraid_target,
        )
        for name in ("start", "stop", "restart", "update", "reboot")
    }


# ---------------------------------------------------------------------------
# Proxmox guest snapshots
# ---------------------------------------------------------------------------

_PROXMOX_NODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_PROXMOX_TARGET_KEYS = frozenset({"node", "type", "vmid"})


def _proxmox_target(params: Mapping[str, Any], offered_params: Mapping[str, Any]) -> bool:
    """The guest the card last read, with a plain node name and a positive integer vmid."""
    if set(offered_params) != _PROXMOX_TARGET_KEYS:
        return False
    node, kind, vmid = params.get("node"), params.get("type"), params.get("vmid")
    if not isinstance(node, str) or ".." in node or not _PROXMOX_NODE.fullmatch(node):
        return False
    if kind not in ("qemu", "lxc"):
        return False
    if isinstance(vmid, bool) or not isinstance(vmid, int) or vmid <= 0:
        return False
    offered_vmid = offered_params.get("vmid")
    if isinstance(offered_vmid, bool) or not isinstance(offered_vmid, int) or offered_vmid != vmid:
        return False
    return node == offered_params.get("node") and kind == offered_params.get("type")


def _proxmox_control_actions() -> dict[str, ControlAction]:
    # The same names as ``adapters.proxmox.PROXMOX_CONTROL_ACTIONS``; the
    # Proxmox action tests keep the two lists in step. Creating a snapshot is
    # additive, so it carries RISK_NORMAL.
    return {
        "snapshot": ControlAction(
            action="snapshot",
            risk=RISK_NORMAL,
            target_validator=_proxmox_target,
        ),
    }


register_control("docker", _docker_control_actions())
register_control("unraid", _unraid_control_actions())
register_control("proxmox", _proxmox_control_actions())
