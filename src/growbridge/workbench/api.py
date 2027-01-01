"""HTTP routes of the workbench (architecture §5.2 and §10), mounted under ``/wb``.

Who the caller is comes from the server alone: an operator session cookie, or a per-role model
bearer token. Fields in a request body that claim an identity, a permission or an entry are
ignored. Model roles may read and may submit a draft run sheet, nothing else.
"""

import hmac
import logging
import sqlite3
from collections.abc import Mapping
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import Field

from growbridge import __version__
from growbridge.agents.conversation import ConversationLog
from growbridge.agents.harness import HarnessRegistry
from growbridge.archive.db import is_busy
from growbridge.archive.models import Entry
from growbridge.archive.store import Archive
from growbridge.compute.service import ComputeService
from growbridge.config import Settings
from growbridge.control.agent_authority import AgentAuthorityService
from growbridge.control.driver import ChamberDriver
from growbridge.export.service import ExportService, ExportSources, LazyPseudonym
from growbridge.guide.services import GuideServices
from growbridge.jsonsafe import json_safe
from growbridge.literature.store import SOURCES_DIR, SourceStore
from growbridge.observer.alerts import AlertBook
from growbridge.observer.device_notes import DeviceNotes
from growbridge.ports import Actor, ControlPort, Denied
from growbridge.research.analysis import ConfirmatoryRunner
from growbridge.research.holdout import HoldoutRegistry
from growbridge.vocab import Variable
from growbridge.workbench.admin import add_admin_routes
from growbridge.workbench.agents_status import add_agent_status_routes
from growbridge.workbench.analysis import add_analysis_routes
from growbridge.workbench.auth import (
    SESSION_SECONDS,
    Operators,
    allowed_origins,
    entry_for,
    host_only,
)
from growbridge.workbench.autonomy import add_autonomy_routes
from growbridge.workbench.catalog import add_catalog_routes
from growbridge.workbench.common import SecretBody
from growbridge.workbench.compute import add_compute_routes
from growbridge.workbench.device_writes import (  # noqa: F401  # its bodies stay importable here
    MAX_IRRIGATION_SECONDS,
    Irrigation,
    ManualWrite,
    add_device_write_routes,
)
from growbridge.workbench.devices import DeviceParts
from growbridge.workbench.events import WorkbenchEventStore, add_event_routes
from growbridge.workbench.evidence import add_evidence_routes
from growbridge.workbench.evidence_relations import add_evidence_relation_routes
from growbridge.workbench.export import add_export_routes
from growbridge.workbench.governance_routes import build_governance_parts, mount_governance_routes
from growbridge.workbench.greenhouses import add_greenhouse_routes
from growbridge.workbench.guide import add_guide_routes
from growbridge.workbench.holdouts import add_holdout_routes
from growbridge.workbench.manual_tasks import add_manual_task_routes
from growbridge.workbench.model_tasks import add_model_task_routes
from growbridge.workbench.pwa import add_pwa_routes
from growbridge.workbench.reads import add_read_routes
from growbridge.workbench.records import (
    add_alert_routes,
    add_record_routes,
    experiment_scope,
)
from growbridge.workbench.round_cards import add_round_card_routes
from growbridge.workbench.rounds import ProjectBudget, add_round_routes
from growbridge.workbench.scope import project_read, stage_read
from growbridge.workbench.stage_routes import (  # noqa: F401  # re-exported for tests
    Approve,
    Draft,
    Handback,
    Note,
    Pause,
    Resume,
    add_stage_routes,
    runtime_json,
)
from growbridge.workflow import denials
from growbridge.workflow.access import Access, refuse_role_token
from growbridge.workflow.device_test import DeviceTests
from growbridge.workflow.hand_control import HandControl
from growbridge.workflow.locks import GreenhouseLocks
from growbridge.workflow.model_actions import ModelActionLedger
from growbridge.workflow.naming import STAGE_NAME_KEYS, stage_names
from growbridge.workflow.operator_pump_off import OperatorPumpOff
from growbridge.workflow.permissions import REAUTH_SECONDS, require_operator
from growbridge.workflow.service import WorkflowService
from growbridge.workflow.tasks import TaskBoard

log = logging.getLogger(__name__)

COOKIE = "growbridge_operator"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MIN_ROLE_TOKEN_LENGTH = 32
STATUS_BY_CODE = {
    "state": 409,
    "session": 401,
    "locked": 429,
    "lock_taken": 409,
    "greenhouse_busy": 409,
    "unavailable": 503,  # an optional store it was built without, or a locked database
}


# --- request bodies ----------------------------------------------------------------------------


class Login(SecretBody):
    name: str = Field(min_length=1, max_length=64)
    secret: str = Field(min_length=1, max_length=256)


class Reauth(SecretBody):
    secret: str = Field(min_length=1, max_length=256)


# --- error mapping -----------------------------------------------------------------------------


def refusal(error: Denied, status: int | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=STATUS_BY_CODE.get(error.code, 403) if status is None else status,
        content={
            "detail": {
                "code": error.code,
                "reason": error.reason,
                "params": json_safe(error.params),
                "message": json_safe(str(error)),
            }
        },
    )


def not_found(error: Denied) -> JSONResponse:
    """The same body as ``refusal``, answered 404. Return it; raising ``error`` would be a 409."""
    return refusal(error, 404)


def database_locked() -> Denied:
    """No write waits for a lock (``Database.never_wait``), so the person presses again. It does
    not say that nothing happened: a device test may have run and lack only its record."""
    return Denied(
        "unavailable",
        "another program holds the database, so this could not be recorded; try again",
        reason="database_locked",
    )


class GuardedRoute(APIRoute):
    """Turns ``Denied`` raised anywhere in a route (dependencies included) into a response, and
    the error of a database that another program holds into 503."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                return await handler(request)
            except Denied as error:
                return refusal(error)
            except sqlite3.OperationalError as error:
                if not is_busy(error):
                    raise
                # the route as it is declared: no id and nothing the person sent
                text = "%s %s answers 503: another program holds a database"
                log.warning(text, request.method, self.path_format)
                return refusal(database_locked())

        return guarded


VARIABLE_FIELDS = ("id", "label_en", "label_zh", "unit", "method", "min", "max", "deprecated")


def variable_json(variable: Variable) -> dict:
    """What the measurement form needs of a catalog variable."""
    return {name: getattr(variable, name) for name in VARIABLE_FIELDS}


def origin_matches_host(origin: str | None, host: str) -> bool:
    """The Origin must name the very address the request arrived on."""
    if not origin:
        return False
    named = (urlsplit(origin).hostname or "").strip("[]").lower()
    return named == host_only(host).strip("[]")


# --- the workbench -----------------------------------------------------------------------------


class Workbench:
    def __init__(
        self,
        workflow: WorkflowService,
        control: ControlPort,
        archive: Archive,
        operators: Operators,
        settings: Settings,
        role_tokens: Mapping[str, str],
        alerts: AlertBook | None = None,
        tasks: TaskBoard | None = None,
        budget: ProjectBudget | None = None,
        runner: ConfirmatoryRunner | None = None,
        holdout: HoldoutRegistry | None = None,
        compute: ComputeService | None = None,
        conversation: ConversationLog | None = None,
        access: Access | None = None,
        locks: GreenhouseLocks | None = None,
        notes: DeviceNotes | None = None,
        guide: GuideServices | None = None,
        tests: DeviceTests | None = None,
        hand: HandControl | None = None,
        events: WorkbenchEventStore | None = None,
        model_actions: ModelActionLedger | None = None,
        authorities: Mapping[str, AgentAuthorityService] | None = None,
        drivers: Mapping[str, ChamberDriver] | None = None,
        harness_registry: HarnessRegistry | None = None,
    ):
        self.access = access  # multi-user rules; None when multi_user is off
        self.locks = locks
        self.device_tests = tests
        self.workflow = workflow
        self.control = control
        self.archive = archive
        self.operators = operators
        self.settings = settings
        self.alerts = alerts
        self.clock = workflow.clock
        self.events = events or WorkbenchEventStore(workflow.store.db, self.clock)
        self.local_devices = tuple(settings.device_ids)
        gov_parts = build_governance_parts(
            workflow,
            self.clock,
            self.local_devices,
            access=access,
            model_actions=model_actions,
            authorities=authorities,
            drivers=drivers,
            harness_registry=harness_registry,
        )
        self.model_actions = gov_parts.model_actions
        self.governance = gov_parts.governance
        self.harness_store = gov_parts.harness_store
        for role, token in role_tokens.items():
            if len(token) < MIN_ROLE_TOKEN_LENGTH:
                raise ValueError(
                    f"the token of role {role!r} is shorter than {MIN_ROLE_TOKEN_LENGTH} characters"
                )
        self.roles = dict(role_tokens)
        self.origins = allowed_origins(settings)
        self.router = APIRouter(prefix="/wb", route_class=GuardedRoute)
        self.router.events = self.events  # type: ignore[attr-defined]
        self._dependencies()
        self._session_routes()
        add_stage_routes(
            self.router,
            self.anyone,
            self.operator,
            self.fresh,
            workflow,
            self.events,
            self.governance,
            access=access,
        )
        local = str(settings.device)
        pump_off = OperatorPumpOff(
            control,
            workflow.store,
            self.clock,
            local,
            access,
            hand,
            control_for=workflow.control_for,
            local_devices=self.local_devices,
        )
        writes = (self.router, self.operator, self.on_site, workflow, control)
        add_device_write_routes(
            *writes,
            access,
            pump_off,
            settings=settings,
            local_devices=self.local_devices,
        )
        add_record_routes(
            self.router,
            self.operator,
            self.fresh,
            workflow,
            archive,
            self.clock,
            settings,
            self.local_devices,
            access=access,
        )
        self._read_routes()
        reads = (self.router, self.operator, workflow, archive, control, self.clock)
        add_read_routes(
            *reads,
            tasks=tasks,
            budget=budget,
            alerts=alerts,
            compute=compute,
            max_pump_seconds=settings.max_pump_seconds,
            access=access,
            notes=notes,
            device_id=local,
            local_devices=self.local_devices,
            settings=settings,
        )
        add_round_routes(
            self.router,
            self.operator,
            self.fresh,
            workflow,
            tasks,
            budget,
            archive,
            conversation,
            access=access,
            holdout=holdout,
            events=self.events,
            locks=locks,
        )
        add_agent_status_routes(
            self.router,
            self.operator,
            workflow,
            archive,
            control,
            self.clock,
            tasks=tasks,
            budget=budget,
            conversation=conversation,
            access=access,
            locks=locks,
            local_device=local,
            local_devices=self.local_devices,
            events=self.events,
            harness_store=self.harness_store,
            model_actions=self.model_actions,
            governance=self.governance,
        )
        mount_governance_routes(
            self.router,
            self.operator,
            self.fresh,
            workflow,
            gov_parts,
            self.clock,
            settings,
            access=access,
            events=self.events,
        )
        add_event_routes(
            self.router,
            self.operator,
            workflow,
            self.events,
            access=access,
            revalidate=self._revalidate_operator,
        )
        add_pwa_routes(self.router)
        if workflow.autonomy is not None:
            add_autonomy_routes(self.router, self.fresh, workflow.autonomy)
        self._export_routes(archive, runner, holdout)
        sources = SourceStore(self.settings.data_dir / SOURCES_DIR, writable=False)
        add_evidence_routes(self.router, self.operator, archive, workflow, access, sources)
        add_evidence_relation_routes(self.router, self.operator, archive, access)
        store = None if guide is None else guide.store
        add_catalog_routes(self.router, self.operator, self.fresh, workflow, store, access)
        add_round_card_routes(self.router, self.operator, archive, workflow, holdout, access)
        if guide is not None:
            add_guide_routes(self.router, self.operator, workflow, guide, access)
        add_manual_task_routes(
            self.router, self.operator, self.on_site, workflow, archive, control, self.clock, access
        )
        if runner is not None:
            args = (self.router, self.operator, self.fresh, workflow, archive, runner, holdout)
            add_analysis_routes(*args, access=access)
        if holdout is not None:
            add_holdout_routes(self.router, self.operator, self.fresh, workflow, holdout, access)
        if compute is not None and tasks is not None:
            add_compute_routes(self.router, self.operator, self.fresh, compute, tasks, access)
        if tasks is not None and budget is not None:
            add_model_task_routes(
                self.router, self.fresh, tasks, budget, access, events=self.events
            )
        if access is not None and locks is not None:
            devices = None
            if hand is not None:
                devices = DeviceParts(
                    self.on_site,
                    hand,
                    control,
                    settings,
                    pump_off,
                    control_for=workflow.control_for,
                )
            add_greenhouse_routes(
                self.router, self.operator, self.fresh, locks, access, self.device_tests, devices
            )
            routes = (self.router, self.operator, self.fresh, operators, locks, workflow.store)
            add_admin_routes(*routes, access, on_session_change=self.events.notify_waiters)

    def _export_routes(
        self, archive: Archive | None, runner: ConfirmatoryRunner | None, holdout: Any
    ) -> None:
        """The result downloads; they need an archive to export from."""
        if archive is None:
            return
        folder = self.settings.data_dir / "export"
        sources = ExportSources(
            workflow=self.workflow,
            archive=archive,
            runner=runner,
            holdout=holdout,
            pseudonym=LazyPseudonym(folder / "pseudonym.key"),
            software_version=__version__,
            max_run_output_bytes=self.settings.export_max_run_output_bytes,
        )
        service = ExportService(sources, self.settings.export_max_bytes, folder / "tmp")
        add_export_routes(self.router, self.operator, service, self.workflow, self.access)

    # --- who is calling ------------------------------------------------------------------------

    def find_entry(self, request: Request) -> Entry | None:
        """The entry from the listener that accepted the connection and the Host it names."""
        server = request.scope.get("server")
        port = server[1] if server else None
        return entry_for(request.headers.get("host", ""), self.settings, port)

    def entry_of(self, request: Request) -> Entry:
        entry = self.find_entry(request)
        if entry is None:
            raise Denied(
                "entry", "this address is not a registered entry", reason="unknown_address"
            )
        return entry

    def check_browser(self, request: Request) -> None:
        """Same CSRF pattern as the existing UI: allowed Origin plus the UI header."""
        if request.method in SAFE_METHODS:
            return
        origin = request.headers.get("origin")
        host = request.headers.get("host", "")
        allowed = origin in self.origins and origin_matches_host(origin, host)
        if not allowed or request.headers.get("x-growbridge-ui") != "1":
            raise Denied(
                "entry",
                "the request did not come from the workbench page",
                reason="not_from_page",
            )

    def model_actor(self, header: str, request: Request) -> Actor:
        scheme, _, value = header.partition(" ")
        matched = None
        for role, token in self.roles.items():  # no early exit: every token is compared
            if hmac.compare_digest(value.strip().encode(), token.encode()):
                matched = role
        if scheme.lower() != "bearer" or matched is None:
            raise Denied("session", "authentication required", reason="not_signed_in")
        return Actor(kind="model", id=matched, entry=self.find_entry(request))

    def operator_actor(self, request: Request) -> Actor:
        token = request.cookies.get(COOKIE)
        if not token:
            raise Denied("session", "authentication required", reason="not_signed_in")
        self.check_browser(request)
        actor = self.operators.actor(token, self.control.recovery_number())
        if actor.entry is not self.entry_of(request):
            raise Denied(
                "entry",
                "this session belongs to another entry address",
                reason="session_other_entry",
            )
        return actor

    def _revalidate_operator(self, request: Request) -> Actor | None:
        """Re-check an active SSE stream's operator session and current role; None once invalid."""
        try:
            actor = self.operator_actor(request)
            require_operator(actor, self.clock.now())
            return actor
        except Denied:
            return None

    def _dependencies(self) -> None:
        async def principal(request: Request) -> Actor:
            header = request.headers.get("authorization")
            if header is not None:
                return self.model_actor(header, request)
            return self.operator_actor(request)

        async def operator(actor: Annotated[Actor, Depends(principal)]) -> Actor:
            require_operator(actor, self.clock.now())
            return actor

        async def reader(actor: Annotated[Actor, Depends(principal)]) -> Actor:
            refuse_role_token(self.access, actor)  # with several operators, before any lookup
            return actor

        async def fresh(actor: Annotated[Actor, Depends(principal)]) -> Actor:
            require_operator(actor, self.clock.now(), recent=True)
            return actor

        async def on_site(actor: Annotated[Actor, Depends(operator)]) -> Actor:
            if actor.entry is not Entry.LAN:
                raise Denied(
                    "entry",
                    "this action is only available on the on-site entry",
                    reason="onsite_only",
                )
            return actor

        self.anyone, self.operator, self.fresh, self.on_site = principal, operator, fresh, on_site
        self.reader = reader

    # --- session -------------------------------------------------------------------------------

    def _session_routes(self) -> None:
        router, anyone, operator = self.router, self.anyone, self.operator

        @router.post("/login")
        async def login(request: Request, body: Login, response: Response):
            entry = self.entry_of(request)
            self.check_browser(request)
            recovery = self.control.recovery_number()
            source = request.client.host if request.client else ""
            token = await self.operators.login_async(
                body.name, body.secret, entry, recovery, source
            )
            response.set_cookie(
                COOKIE,
                token,
                max_age=SESSION_SECONDS,
                httponly=True,
                samesite="strict",
                secure=entry is Entry.OVERLAY,
                path="/wb",
            )
            return {"operator": body.name, "entry": entry.value, "reauth_seconds": REAUTH_SECONDS}

        @router.post("/logout")
        async def logout(
            request: Request, response: Response, actor: Annotated[Actor, Depends(operator)]
        ):
            self.operators.logout(request.cookies.get(COOKIE, ""))
            self.events.notify_waiters()
            response.delete_cookie(COOKIE, path="/wb")
            return {"operator": None}

        @router.post("/reauth")
        async def reauth(
            request: Request, body: Reauth, actor: Annotated[Actor, Depends(operator)]
        ):
            await self.operators.reauthenticate_async(request.cookies.get(COOKIE, ""), body.secret)
            return {"reauth_seconds": REAUTH_SECONDS}

        @router.get("/me")
        async def me(actor: Annotated[Actor, Depends(anyone)]):
            return {
                "kind": actor.kind,
                "id": actor.id,
                "operator": actor.id if actor.kind == "operator" else None,
                "entry": actor.entry.value if actor.entry else None,
                "reauth_at": actor.reauth_at,
                "timezone": self.settings.report_timezone,
                "multi_user": self.access is not None,
                "multi_device": len(self.local_devices) > 1,
                "role": actor.role,
                "greenhouses": [] if self.locks is None else list(self.locks.held_by(actor.id)),
            }

    def sees_receipt(self, actor: Actor, stage_id: str | None) -> bool:
        """A receipt is its stage's; one of no stage is the administrators'."""
        access = self.access
        if access is None or actor.kind != "operator" or access.is_admin(actor):
            return True
        return stage_id is not None and access.sees_stage(actor, stage_id)

    # --- reads ---------------------------------------------------------------------------------

    def _read_routes(self) -> None:
        router, reader = self.router, self.reader
        Anyone = Annotated[Actor, Depends(reader)]  # noqa: N806

        @router.get("/stages/{stage_id}")
        async def stage(stage_id: str, actor: Anyone):
            stage_read(self.access, actor, stage_id, lambda: denials.unknown("stage", stage_id))
            runtime = self.workflow.stage(stage_id)
            body = runtime_json(runtime)
            if actor.kind != "operator":
                # Models get the stage as they always did (project id included) but not its round:
                # naming the round would let a model aim a run-sheet draft at it.
                return body
            store = self.workflow.store
            row = store.find_stage(stage_id)  # the runtime does not name its round
            return {
                **body,
                "round_id": row.round_id if row else None,
                "state_at": row.state_at if row else None,  # the console proves a finished window
                "project_id": row.project_id if row else runtime.project_id,
                **(stage_names(store, row) if row else dict.fromkeys(STAGE_NAME_KEYS)),
            }

        @router.get("/experiments/{experiment_id}/variables")
        async def variables(experiment_id: str, actor: Anyone):
            """The variables a measurement of this experiment may name, as the entry form offers:
            the declared manual ones (a declared sensor or factor variable is always refused)."""
            experiment_scope(self.workflow, self.access, actor, experiment_id, project_read)
            declared = self.workflow.store.declared_variables(experiment_id)
            entries = (self.workflow.catalog.get(name) for name in sorted(declared))
            manual = [entry for entry in entries if entry is not None and entry.kind == "manual"]
            return {
                "experiment_id": experiment_id,
                "variables": [variable_json(entry) for entry in manual],
            }

        # ``path``: a care write's request id holds ``<care id>/<step id>`` (executor/engine.py)
        @router.get("/receipts/{request_id:path}")
        async def receipt(request_id: str, actor: Anyone):
            record = None
            seen_controls: set[int] = set()
            controls = (
                self.control,
                *(self.workflow.control_for(dev_id) for dev_id in self.local_devices),
            )
            for ctrl in controls:
                if id(ctrl) in seen_controls:
                    continue
                seen_controls.add(id(ctrl))
                candidate = ctrl.receipt(request_id)
                if candidate is not None and self.sees_receipt(actor, candidate.stage_id):
                    record = candidate
                    break
            if record is None:
                return not_found(  # another's receipt answers as an unknown request id
                    Denied(
                        "state",
                        "Unknown request id",
                        reason="unknown_request",
                        params={"request_id": request_id},
                    )
                )
            return record.model_dump(mode="json")

        if self.alerts is not None:
            add_alert_routes(
                self.router, self.reader, self.operator, self.alerts, access=self.access
            )


def create_workbench(
    workflow: WorkflowService,
    control: ControlPort,
    archive: Archive,
    operators: Operators,
    settings: Settings,
    role_tokens: Mapping[str, str],
    alerts: AlertBook | None = None,
    tasks: TaskBoard | None = None,
    budget: ProjectBudget | None = None,
    runner: ConfirmatoryRunner | None = None,
    holdout: HoldoutRegistry | None = None,
    compute: ComputeService | None = None,
    conversation: ConversationLog | None = None,
    access: Access | None = None,
    locks: GreenhouseLocks | None = None,
    notes: DeviceNotes | None = None,
    guide: GuideServices | None = None,
    tests: DeviceTests | None = None,
    hand: HandControl | None = None,
    events: WorkbenchEventStore | None = None,
    model_actions: ModelActionLedger | None = None,
    authorities: Mapping[str, AgentAuthorityService] | None = None,
    drivers: Mapping[str, ChamberDriver] | None = None,
    harness_registry: HarnessRegistry | None = None,
) -> APIRouter:
    """The ``/wb`` router. ``alerts`` adds the alert list and mark-as-read routes when given;
    ``tasks`` and ``budget`` together add the call budget and research goal routes; ``runner``
    adds the analysis freeze and run routes (``holdout`` guards what they may analyse);
    ``compute`` (with ``tasks``) adds the balance and task budget routes; ``conversation`` (with
    the goal routes) records each goal and adds the project conversation read."""
    args = (workflow, control, archive, operators, settings, role_tokens)
    more = (alerts, tasks, budget, runner, holdout, compute, conversation)
    users = {
        "access": access,
        "locks": locks,
        "tests": tests,
        "hand": hand,
        "events": events,
        "model_actions": model_actions,
        "authorities": authorities,
        "drivers": drivers,
        "harness_registry": harness_registry,
    }
    return Workbench(*args, *more, notes=notes, guide=guide, **users).router
