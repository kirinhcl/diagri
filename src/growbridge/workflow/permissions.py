"""Who may drive the workflow. Identities come from the server, never from model output."""

from collections.abc import Collection

from growbridge.ports import Actor, Denied

# How long a login, or a later POST /wb/reauth, counts as the re-authentication that approvals,
# takeovers and the other guarded operations ask for: as long as an operator login lasts
# (workbench.auth.SESSION_SECONDS), so nothing asks for the password again while the login holds.
# Lowering this one value tightens every such check again; that is a new decision, and the test
# holding it equal to the session length (test_workflow_permissions) changes with it.
REAUTH_SECONDS = 8 * 3600


def require_kind(actor: Actor, allowed: Collection[str]) -> None:
    """Deny an identity whose kind is not in ``allowed``; model identities get their own code."""
    if actor.kind in allowed:
        return
    if actor.kind == "model":
        raise Denied(
            "model_role",
            "model roles have no stage or approval controls",
            reason="model_no_controls",
            params={"role": actor.id},
        )
    raise Denied("not_operator", f"{actor.kind} identities may not do this", reason="not_operator")


def require_operator(actor: Actor, now: float, recent: bool = False) -> None:
    """The actor must be an authenticated operator, with a re-authentication (the login counts)
    within REAUTH_SECONDS if asked."""
    require_kind(actor, ("operator",))
    if recent and (actor.reauth_at is None or now - actor.reauth_at > REAUTH_SECONDS):
        raise Denied(
            "reauth_required",
            f"re-authenticate within {REAUTH_SECONDS} seconds",
            reason="reauth_required",
        )
