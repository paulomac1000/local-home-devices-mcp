"""Trusted operator authority for out-of-band reconciliation and diagnostics.

A prefix in a free-form string is not proof of authorisation: callers must hold
an ``OperatorAuthority`` carrying an explicit granted scope. Only a trusted
composition boundary constructs it from the authenticated principal.
"""

from __future__ import annotations

from dataclasses import dataclass

RECONCILE_SCOPE = "operator:reconcile"
DIAGNOSTICS_SCOPE = "operator:diagnostics"
OPERATOR_SCOPES = frozenset({RECONCILE_SCOPE, DIAGNOSTICS_SCOPE})


@dataclass(frozen=True, slots=True)
class OperatorAuthority:
    subject: str
    scopes: frozenset[str]

    def allows(self, scope: str) -> bool:
        return bool(self.subject) and scope in self.scopes
