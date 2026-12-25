"""One gate for every action with side effects.

Commits, pushes, pulls, file writes, shell commands, installs and outbound data
transfers are described as an ``ActionRequest`` and must pass ``authorize`` before
they run. The rules live here, in code, so nothing a model says can change them:

* An approval is bound to the request's digest (action, target, exact parameters,
  origin), can be used once, and expires. Approving one commit never covers
  another, or the same commit with a different file list or message.
* ``origin="model"`` requests are never accepted on a caller's ``confirmed`` flag:
  they need an ``Approval`` that ``approve`` issued after a person said yes.
* Credential access, privilege escalation, security-policy changes and destructive
  commands proposed by a model are refused outright, approval or not.

Approvals are only issued by ``approve`` (called from UI code after the user
confirms) and ``present`` (a dialog that shows the exact action first).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

from commitmaster.logger import get

log = get("action_gateway")

ACTIONS = frozenset({"commit", "push", "pull", "file_write", "shell", "install", "external_transfer"})
ORIGINS = frozenset({"user", "automation", "model"})
DEFAULT_TTL_SECONDS = 300.0

# What a model may never do, with or without approval.
_DESTRUCTIVE = re.compile(
    r"(?ix)(\brm\s+-[a-z]*r|\brmdir\s+/s|\bdel\s+/[sq]|\bformat\b|\bmkfs\b|\bdd\s+if=|"
    r"\bgit\s+(push\s+.*(--force|-f\b|--mirror|--delete)|reset\s+--hard|clean\s+-[a-z]*f|"
    r"branch\s+-D|checkout\s+--\s|filter-(branch|repo)|reflog\s+expire|gc\s+--prune)|"
    r"\bshutdown\b|\breg\s+delete\b|Remove-Item\b.*-Recurse)"
)
_PRIVILEGE = re.compile(r"(?i)(\bsudo\b|\brunas\b|-Verb\s+RunAs|\bchmod\s+[0-7]*7[0-7]*\b|\bicacls\b|\btakeown\b|Set-ExecutionPolicy)")
_CREDENTIAL = re.compile(
    r"(?i)(\.ssh[\\/]|id_(rsa|ed25519|ecdsa)|\.git-credentials|credential\.helper|\bgit\s+credential\b|"
    r"\.aws[\\/]credentials|\.netrc|\.secret_key|\.server_secret_key|\.session_token|cmdkey|"
    r"Get-StoredCredential|keyring|\.env\b)"
)
_POLICY = re.compile(r"(?i)(action_gateway|git_safety|COMMITMASTER_SESSION_READ_ONLY|core\.hooksPath|--no-verify)")


class PermissionDenied(Exception):
    """The gateway refused the action. The message is safe to show the user."""


@dataclass(frozen=True)
class ActionRequest:
    action: str
    target: str
    params: Tuple[Tuple[str, str], ...] = ()
    purpose: str = ""
    risks: Tuple[str, ...] = ()
    origin: str = "user"

    @staticmethod
    def build(action: str, target: str, params: Optional[Dict[str, object]] = None, *,
              purpose: str = "", risks: Sequence[str] = (), origin: str = "user") -> "ActionRequest":
        flat = tuple(sorted((str(k), _canonical(v)) for k, v in (params or {}).items()))
        return ActionRequest(action, target, flat, purpose, tuple(risks), origin)

    def digest(self) -> str:
        # purpose and risks are explanation, not the operation: they are not bound.
        blob = json.dumps([self.action, self.target, list(self.params), self.origin], separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def describe(self) -> Dict[str, object]:
        """What the approval dialog shows: the exact action, target, purpose and risks."""
        return {"action": self.action, "target": self.target, "parameters": dict(self.params),
                "purpose": self.purpose, "risks": list(self.risks), "requested_by": self.origin}

    def _text(self) -> str:
        return " ".join([self.target] + [v for _, v in self.params])


@dataclass(frozen=True)
class Approval:
    digest: str
    nonce: str
    expires_at: float
    overrides: FrozenSet[str] = field(default_factory=frozenset)


def _canonical(value: object) -> str:
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(str(v) for v in value) if isinstance(value, (set, frozenset)) else [str(v) for v in value]
        return "\n".join(items)
    return "" if value is None else str(value)


def text_digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


_lock = threading.Lock()
_issued: Dict[str, Approval] = {}
_audit: List[Dict[str, object]] = []
_AUDIT_LIMIT = 500


def _record(request: ActionRequest, decision: str, reason: str = "") -> None:
    entry = {"at": time.time(), "action": request.action, "target": os.path.basename(request.target.rstrip("\\/")),
             "origin": request.origin, "digest": request.digest()[:12], "decision": decision, "reason": reason}
    with _lock:
        _audit.append(entry)
        del _audit[:-_AUDIT_LIMIT]
    log.info("gateway %s %s (%s, %s) %s", decision, request.action, entry["target"], request.origin, reason)


def audit_log() -> List[Dict[str, object]]:
    """Recent decisions (no parameters, so no messages, file contents or secrets)."""
    with _lock:
        return list(_audit)


def forbidden_reason(request: ActionRequest) -> Optional[str]:
    """Why a model-proposed request can never run, or None."""
    if request.origin != "model":
        return None
    text = request._text()
    if _CREDENTIAL.search(text):
        return "it touches credentials"
    if _PRIVILEGE.search(text):
        return "it asks for elevated privileges"
    if _POLICY.search(text):
        return "it would change security policy"
    if request.action in ("shell", "push", "file_write", "install") and _DESTRUCTIVE.search(text):
        return "it is destructive"
    return None


def _check_known(request: ActionRequest) -> None:
    if request.action not in ACTIONS or request.origin not in ORIGINS:
        _record(request, "denied", "unknown action or origin")
        raise PermissionDenied(f"Unknown action or origin: {request.action}/{request.origin}")
    reason = forbidden_reason(request)
    if reason:
        _record(request, "denied", reason)
        raise PermissionDenied(f"Refused because {reason}. This cannot be approved.")


def approve(request: ActionRequest, *, overrides: Iterable[str] = (), ttl: float = DEFAULT_TTL_SECONDS) -> Approval:
    """Issue a one-time approval for exactly this request. Call only after a person said yes."""
    _check_known(request)
    approval = Approval(request.digest(), secrets.token_hex(16), time.monotonic() + ttl, frozenset(overrides))
    with _lock:
        _issued[approval.nonce] = approval
    _record(request, "approved")
    return approval


def authorize(request: ActionRequest, approval: Optional[Approval] = None, *, confirmed: bool = False) -> Approval:
    """Allow the request or raise ``PermissionDenied``. Consumes ``approval``.

    ``confirmed`` is the path for user and automation actions whose own preview
    dialog already asked: it is never enough for a model's request.
    Returns the approval in force (a synthetic one for the confirmed path) so the
    caller can read its overrides.
    """
    _check_known(request)
    if approval is not None:
        with _lock:
            held = _issued.pop(approval.nonce, None)
        if held is None or held != approval:
            _record(request, "denied", "approval unknown or already used")
            raise PermissionDenied("This approval was already used or was not issued here. Approve the action again.")
        if time.monotonic() > held.expires_at:
            _record(request, "denied", "approval expired")
            raise PermissionDenied("This approval has expired. Approve the action again.")
        if held.digest != request.digest():
            _record(request, "denied", "approval is for a different operation")
            raise PermissionDenied("This approval was given for a different operation. Approve this one first.")
        _record(request, "allowed", "approval")
        return held

    if confirmed and request.origin in ("user", "automation"):
        _record(request, "allowed", "confirmed by caller")
        return Approval(request.digest(), "", 0.0)

    _record(request, "denied", "no approval")
    raise PermissionDenied(f"{request.action.capitalize()} refused until it is previewed and approved.")


def present(request: ActionRequest, parent=None, *, overrides: Iterable[str] = ()) -> Optional[Approval]:
    """Show the exact action and ask. Returns an approval, or None if the user said no."""
    from tkinter import messagebox
    try:
        _check_known(request)
    except PermissionDenied as exc:
        messagebox.showerror("Not allowed", str(exc), parent=parent)
        return None
    info = request.describe()
    params = "\n".join(f"  {k}: {v if len(v) < 300 else v[:300] + '…'}" for k, v in request.params)
    risks = "\n".join(f"  • {r}" for r in request.risks) or "  • none identified"
    text = (f"Action: {info['action']}\nTarget: {info['target']}\nRequested by: {info['requested_by']}\n"
            f"Purpose: {info['purpose'] or 'not given'}\n\nExactly:\n{params or '  (no parameters)'}\n\n"
            f"Risks:\n{risks}\n\nAllow this once?")
    if not messagebox.askyesno("Approve action", text, icon="warning", default="no", parent=parent):
        _record(request, "declined")
        return None
    return approve(request, overrides=overrides)
