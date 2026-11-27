"""Per-agent policy loaded from YAML: which tools and actions an agent may use.

Deny by default: a tool not in ``tools.allow`` is not allowed, and an action not
listed under ``actions`` is treated as ``mode: deny``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MODES = ("auto", "approval", "deny")


class PolicyError(ValueError):
    """Raised when a policy file is missing, unreadable or invalid."""


@dataclass(frozen=True)
class ActionRule:
    mode: str
    approver_role: str | None = None


DENY = ActionRule(mode="deny")


@dataclass(frozen=True)
class Policy:
    agent: str
    allowed_tools: frozenset[str] = frozenset()
    actions: dict[str, ActionRule] = field(default_factory=dict)
    approval_if_amount_over: float | None = None
    threshold_approver_role: str | None = None

    def tool_allowed(self, tool: str) -> bool:
        return tool in self.allowed_tools

    def action(self, name: str) -> ActionRule:
        """Return the rule for ``name``; unlisted actions are denied."""
        return self.actions.get(name, DENY)


def _mapping(value: Any, where: str, src: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PolicyError(f"{src}: '{where}' must be a mapping")
    return value


def load_policy(path: str | Path) -> Policy:
    src = str(path)
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise PolicyError(f"{src}: cannot read policy file ({e})") from e
    except yaml.YAMLError as e:
        raise PolicyError(f"{src}: invalid YAML ({e})") from e
    data = _mapping(data, "<root>", src)

    agent = data.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        raise PolicyError(f"{src}: 'agent' is required and must be a non-empty string")

    allow = _mapping(data.get("tools"), "tools", src).get("allow") or []
    if not isinstance(allow, list) or not all(isinstance(t, str) for t in allow):
        raise PolicyError(f"{src}: 'tools.allow' must be a list of tool names")

    actions: dict[str, ActionRule] = {}
    for name, spec in _mapping(data.get("actions"), "actions", src).items():
        spec = _mapping(spec, f"actions.{name}", src)
        mode = spec.get("mode")
        if mode not in MODES:
            raise PolicyError(
                f"{src}: action '{name}' has unknown mode {mode!r}; "
                f"expected one of {', '.join(MODES)}"
            )
        role = spec.get("approver_role")
        if role is not None and not isinstance(role, str):
            raise PolicyError(f"{src}: action '{name}' approver_role must be a string")
        actions[str(name)] = ActionRule(mode=mode, approver_role=role)

    thresholds = _mapping(data.get("thresholds"), "thresholds", src)
    limit = thresholds.get("approval_if_amount_over")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, float))):
        raise PolicyError(f"{src}: 'thresholds.approval_if_amount_over' must be a number")
    t_role = thresholds.get("approver_role")
    if t_role is not None and not isinstance(t_role, str):
        raise PolicyError(f"{src}: 'thresholds.approver_role' must be a string")

    return Policy(agent=agent, allowed_tools=frozenset(allow), actions=actions,
                  approval_if_amount_over=limit, threshold_approver_role=t_role)
