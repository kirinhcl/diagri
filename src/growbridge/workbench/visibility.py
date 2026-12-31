"""Every GET route of the workbench and the visibility rule it follows (multi-user).

``tests/workbench/test_workbench_multi_user_reads.py`` fails when a GET route is missing here, and
checks each rule's routes with two operators. A new read route needs an entry and a check.

- project, stage, round, receipt: the object's project owner (and administrators); anyone else
  gets the route's own answer for an id that does not exist.
- device: the lock holder of the local greenhouse, or of the greenhouse named (and
  administrators).
- alerts, inbox, compute: filtered item by item.
- public: every signed-in operator (evidence cards are literature, the device's capabilities
  are the hardware's fixed ranges the forms check against, and the design rulebook is a fixed
  published text: none is anyone's data). The catalog is public too; it hides a proposal's guide
  session and project from all but its proposer and administrators.
- static: fixed unauthenticated PWA shell metadata (``/wb/pwa/*``), needed before sign-in to load
  the manifest, icon and static-shell Service Worker; carries no user, project or device data.
- self: the caller's own session and locks. admin: administrators only.

A model role token reaches only ``/wb/me`` and the stage, experiment-variables, receipt and alert
reads; with multi-user on, those four refuse it (``model_role``, ``role_token_unscoped``): the
token is bound to no task, so there is no project it could be scoped to.
"""

READ_RULES: dict[str, str] = {
    "/wb/alerts": "alerts",
    "/wb/compute": "compute",
    "/wb/devices/{device_id}/notes": "device",
    "/wb/environment": "device",
    "/wb/capabilities": "public",
    "/wb/catalog": "public",
    "/wb/evidence": "public",
    "/wb/evidence/relations": "public",
    "/wb/evidence/{card_id}/source": "public",  # a round card is checked in the route
    "/wb/experiments/{experiment_id}/variables": "project",
    "/wb/guide/sample-size": "public",
    "/wb/guide/sessions/{session_id}": "project",
    "/wb/guide/sessions/{session_id}/review": "project",
    "/wb/guide/sessions/{session_id}/steps/{step}": "project",
    "/wb/holdouts": "project",
    "/wb/inbox": "inbox",
    "/wb/me": "self",
    "/wb/me/events": "self",
    "/wb/projects": "project",
    "/wb/projects/{project_id}": "project",
    "/wb/projects/{project_id}/agents": "project",
    "/wb/projects/{project_id}/events": "project",
    "/wb/projects/{project_id}/export": "project",
    "/wb/projects/{project_id}/harness": "project",
    "/wb/projects/{project_id}/model-actions": "project",
    "/wb/projects/{project_id}/conversation": "project",
    "/wb/protocols/{protocol_id}/analysis": "project",
    "/wb/pwa/icon.svg": "static",
    "/wb/pwa/manifest.webmanifest": "static",
    "/wb/pwa/sw.js": "static",
    "/wb/receipts/{request_id:path}": "receipt",
    "/wb/rulebook": "public",
    "/wb/rounds/{round_id}": "round",
    "/wb/rounds/{round_id}/report": "round",
    "/wb/rounds/{round_id}/export": "round",
    "/wb/safety": "device",
    "/wb/stages/{stage_id}": "stage",
    "/wb/stages/{stage_id}/history": "stage",
    "/wb/stages/{stage_id}/manual-tasks": "stage",
    "/wb/stages/{stage_id}/measurements": "stage",
    "/wb/stages/{stage_id}/readings": "stage",
    "/wb/stages/{stage_id}/run-sheet": "stage",
    "/wb/greenhouses": "self",
    "/wb/greenhouses/{greenhouse_id}/tests": "device",  # that greenhouse's holder
    "/wb/greenhouses/{greenhouse_id}/devices": "device",  # that greenhouse's holder
    "/wb/admin/operators": "admin",
    "/wb/admin/locks": "admin",
}
