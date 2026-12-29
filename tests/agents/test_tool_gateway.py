"""Tests for unified ``ToolGateway``, ``RunPermit``, 7-step checks, and loopback MCP."""

from __future__ import annotations

import asyncio
import hashlib

import httpx
import pytest
from agent_helpers import EchoInput, FakeBudget, make_tool
from pydantic import BaseModel, ConfigDict

from growbridge.agents.budget import CallBudget, PatientBudget
from growbridge.agents.handlers_common import bind_task, bound_task_id
from growbridge.agents.role_registry import CONTROL_TOOLS
from growbridge.agents.tool_gateway import (
    AutonomyTier,
    GatewayAuditEntry,
    LoopbackMCPGatewayServer,
    RunPermit,
    ToolGateway,
    _extract_chamber_ids,
)
from growbridge.agents.tools import Tool, Toolset
from growbridge.archive.db import Database
from growbridge.archive.models import Budget
from growbridge.ports import Denied
from growbridge.sim.clock import FakeClock


class ChamberInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_id: str
    note: str = ""


class MultiChamberInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chamber_ids: list[str]
    project_id: str | None = None
    task_id: str | None = None


def _chamber_tool(name: str = "inspect_chamber") -> Tool:
    async def handler(args: ChamberInput):
        return {"chamber": args.chamber_id, "bound_task": bound_task_id()}

    return Tool(
        name=name, description="Inspect one chamber.", input_model=ChamberInput, handler=handler
    )


def _multi_chamber_tool(name: str = "compare_chambers") -> Tool:
    async def handler(args: MultiChamberInput):
        return {"chambers": args.chamber_ids}

    return Tool(
        name=name,
        description="Inspect multiple chambers.",
        input_model=MultiChamberInput,
        handler=handler,
    )


def test_run_permit_is_immutable_and_rejects_control_tools():
    for ctrl in ("run_pump", "start_approved_stage", "set_light"):
        with pytest.raises(Denied) as exc:
            RunPermit.issue(
                project_id="p1",
                task_id="t1",
                role="controller",
                tool_allowlist=["inspect_chamber", ctrl],
            )
        assert (exc.value.code, exc.value.reason) == ("model_role", "tool_not_allowed")

    permit = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="controller",
        tool_allowlist=["inspect_chamber"],
        allowed_chambers=["CH-01"],
        autonomy_tier="L2",
        budget_usd_cap=5.0,
    )
    assert permit.autonomy_tier is AutonomyTier.L2
    assert permit.allowed_chambers == frozenset({"CH-01"})
    with pytest.raises(AttributeError):
        permit.role = "other"  # type: ignore[misc]


async def test_gateway_step1_revocation_close_and_deadline_expiry():
    clock = FakeClock()
    ts = Toolset("planner", [make_tool("ping"), make_tool("save_plan_draft", writes=True)])
    permit = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="planner",
        tool_allowlist=["ping", "save_plan_draft"],
        deadline_monotonic=clock.monotonic() + 10.0,
        exempt_from_deadline=["save_plan_draft"],
    )
    gw = ToolGateway(ts, permit, clock=clock)

    ok = await gw.call("ping", {"text": "hi"})
    assert not ok.is_error

    # Advance past deadline: normal tool denied at step 1, exempt deliverable still passes
    clock.advance(15.0)
    expired = await gw.call("ping", {"text": "late"})
    assert expired.is_error and "permit_expired" in expired.content
    assert gw.audit_log[-1].step_failed == 1
    assert gw.audit_log[-1].denial_code == "permit_expired"

    exempt_ok = await gw.call("save_plan_draft", {"text": "final"})
    assert not exempt_ok.is_error

    # Explicit revocation denies even exempt tools and clears visible schemas
    gw.revoke("operator takeover")
    assert gw.schemas() == []
    revoked = await gw.call("save_plan_draft", {"text": "after"})
    assert revoked.is_error and "permit_revoked" in revoked.content
    assert gw.audit_log[-1].step_failed == 1

    # Close denies with permit_closed
    gw.close()
    closed = await gw.call("ping", {"text": "after close"})
    assert closed.is_error and "permit_closed" in closed.content


async def test_gateway_step2_allowlist_and_control_tools_defense_in_depth():
    # Even if RunPermit.issue is bypassed and RunPermit is built directly with a control tool,
    # Step 2 still denies it and schemas() hides it.
    ts = Toolset("controller", [make_tool("ping"), make_tool("run_pump"), make_tool("other")])
    raw_permit = RunPermit(
        run_id="run-raw",
        project_id="p1",
        task_id="t1",
        role="controller",
        tool_allowlist=frozenset({"ping", "run_pump"}),
    )
    gw = ToolGateway(ts, raw_permit)

    assert gw.names == ("ping",)
    assert [s["name"] for s in gw.schemas()] == ["ping"]

    for ctrl in ("run_pump", next(iter(CONTROL_TOOLS))):
        res = await gw.call(ctrl, {"text": "x"})
        assert res.is_error and "control_tool_forbidden" in res.content
        assert gw.audit_log[-1].step_failed == 2

    unlisted = await gw.call("other", {"text": "x"})
    assert unlisted.is_error and "tool_not_allowed" in unlisted.content
    assert gw.audit_log[-1].step_failed == 2


async def test_gateway_step3_chamber_project_and_task_scope():
    ts = Toolset("steward", [_chamber_tool(), _multi_chamber_tool()])
    permit = RunPermit.issue(
        project_id="proj-A",
        task_id="task-A",
        role="steward",
        tool_allowlist=["inspect_chamber", "compare_chambers"],
        allowed_chambers=["CH-01", "CH-02"],
    )
    gw = ToolGateway(ts, permit)

    ok = await gw.call("inspect_chamber", {"chamber_id": "CH-01"})
    assert not ok.is_error and '"bound_task": "task-A"' in ok.content

    bad_chamber = await gw.call("inspect_chamber", {"chamber_id": "CH-03"})
    assert bad_chamber.is_error and "chamber_out_of_scope" in bad_chamber.content
    assert gw.audit_log[-1].step_failed == 3

    bad_list = await gw.call("compare_chambers", {"chamber_ids": ["CH-01", "CH-06"]})
    assert bad_list.is_error and "chamber_out_of_scope" in bad_list.content
    assert gw.audit_log[-1].step_failed == 3

    bad_proj = await gw.call("compare_chambers", {"chamber_ids": ["CH-01"], "project_id": "proj-B"})
    assert bad_proj.is_error and "project_out_of_scope" in bad_proj.content
    assert gw.audit_log[-1].step_failed == 3

    bad_task = await gw.call(
        "compare_chambers", {"chamber_ids": ["CH-01"], "task_id": "task-OTHER"}
    )
    assert bad_task.is_error and "task_out_of_scope" in bad_task.content
    assert gw.audit_log[-1].step_failed == 3


async def test_gateway_step4_web_isolation_latch_and_reads_web_check():
    async def fail_web(_args: EchoInput):
        raise Denied("unavailable", "offline")

    failing_web = Tool(
        name="search_web",
        description="web",
        input_model=EchoInput,
        handler=fail_web,
        reads_web=True,
    )
    ok_web = make_tool("search_papers", reads_web=True)
    writer = make_tool("write_note", writes=True)
    quarantined = make_tool("propose_evidence_card", writes=True, quarantined_write=True)
    sandbox = make_tool("run_local_analysis", sandbox=True)
    reader = make_tool("query_evidence")

    ts = Toolset("literature", [failing_web, ok_web, writer, quarantined, sandbox, reader])

    # Permit without reads_web=True blocks web tools at Step 4
    no_web_permit = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="researcher",
        tool_allowlist=["search_papers", "query_evidence"],
        reads_web=False,
    )
    gw_no_web = ToolGateway(ts, no_web_permit)
    assert "search_papers" not in gw_no_web.names
    denied_web = await gw_no_web.call("search_papers", {"text": "q"})
    assert denied_web.is_error and "web_read_not_permitted" in denied_web.content
    assert gw_no_web.audit_log[-1].step_failed == 4

    # Permit with reads_web=True latches ONLY after successful web read
    web_permit = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="literature",
        tool_allowlist=[
            "search_web",
            "search_papers",
            "write_note",
            "propose_evidence_card",
            "run_local_analysis",
            "query_evidence",
        ],
        reads_web=True,
    )
    gw = ToolGateway(ts, web_permit)

    err = await gw.call("search_web", {"text": "q"})
    assert err.is_error and gw.web_restricted is False

    ok = await gw.call("search_papers", {"text": "lettuce"})
    assert not ok.is_error and gw.web_restricted is True

    # Write and sandbox tools are now hidden and denied at Step 4
    visible = {s["name"] for s in gw.schemas()}
    assert "write_note" not in visible and "run_local_analysis" not in visible
    assert {"propose_evidence_card", "query_evidence"} <= visible

    blocked_w = await gw.call("write_note", {"text": "x"})
    blocked_s = await gw.call("run_local_analysis", {"text": "x"})
    assert blocked_w.is_error and "web_isolation_restricted" in blocked_w.content
    assert blocked_s.is_error and "web_isolation_restricted" in blocked_s.content
    assert not (await gw.call("propose_evidence_card", {"text": "card"})).is_error
    assert not (await gw.call("query_evidence", {"text": "q"})).is_error


async def test_gateway_step5_budget_quota_and_step7_audit_trail():
    recorded: list[GatewayAuditEntry] = []
    ts = Toolset("orchestrator", [make_tool("ping")])
    permit = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="orchestrator",
        tool_allowlist=["ping"],
        max_tool_calls=2,
        budget_usd_cap=0.50,
    )
    gw = ToolGateway(ts, permit, budget=FakeBudget(), on_audit=recorded.append)

    assert not (await gw.call("ping", {"text": "1"})).is_error
    gw.record_spend(0.50)
    cap_err = await gw.call("ping", {"text": "2"})
    assert cap_err.is_error and "budget_cap_exceeded" in cap_err.content
    assert gw.audit_log[-1].step_failed == 5

    # Separate quota test for max_tool_calls
    permit_q = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="orchestrator",
        tool_allowlist=["ping"],
        max_tool_calls=1,
    )
    gw_q = ToolGateway(ts, permit_q)
    assert not (await gw_q.call("ping", {"text": "1"})).is_error
    q_err = await gw_q.call("ping", {"text": "2"})
    assert q_err.is_error and "tool_call_quota_exceeded" in q_err.content
    assert gw_q.audit_log[-1].step_failed == 5

    assert len(recorded) == 2
    assert [e.seq for e in recorded] == [1, 2]
    assert recorded[0].status == "ok" and recorded[0].duration_ms >= 0.0
    assert recorded[1].status == "denied" and recorded[1].denial_code == "budget_cap_exceeded"


async def test_loopback_mcp_server_auth_sha256_tools_and_post_close_revocation():
    ts = Toolset("steward", [_chamber_tool(), make_tool("run_pump")])
    permit = RunPermit.issue(
        project_id="p1",
        task_id="t-mcp",
        role="steward",
        tool_allowlist=["inspect_chamber"],
        allowed_chambers=["CH-01"],
    )
    gw = ToolGateway(ts, permit)

    # Non-loopback bind is strictly forbidden
    with pytest.raises(ValueError, match="127.0.0.1"):
        LoopbackMCPGatewayServer(gw, host="0.0.0.0")
    with pytest.raises(ValueError, match="127.0.0.1"):
        LoopbackMCPGatewayServer(gw, host="localhost")

    server = LoopbackMCPGatewayServer(gw)
    endpoint = await server.start()
    try:
        assert endpoint.host == "127.0.0.1"
        assert endpoint.url.startswith("http://127.0.0.1:")
        # Raw token is redacted in repr and never stored on the server
        assert endpoint.token not in repr(endpoint)
        assert server.token_sha256_hex == hashlib.sha256(endpoint.token.encode("utf-8")).hexdigest()
        assert endpoint.token not in str(server.__dict__)

        async with httpx.AsyncClient(timeout=5.0) as http:
            # Missing / wrong bearer token rejected with 401
            r_missing = await http.post(
                endpoint.url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
            assert r_missing.status_code == 401

            r_wrong = await http.post(
                endpoint.url,
                headers={"Authorization": "Bearer wrong-token"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            assert r_wrong.status_code == 401

            headers = {"Authorization": f"Bearer {endpoint.token}"}

            # Initialize + tools/list exposes ONLY allowed tools (no CONTROL_TOOLS)
            r_init = await http.post(
                endpoint.url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 3, "method": "initialize"},
            )
            assert r_init.status_code == 200
            assert r_init.json()["result"]["serverInfo"]["name"] == "diagri-tool-gateway"

            r_list = await http.post(
                endpoint.url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
            )
            assert r_list.status_code == 200
            listed_names = [t["name"] for t in r_list.json()["result"]["tools"]]
            assert listed_names == ["inspect_chamber"]

            # Valid chamber call succeeds through 7-step gateway
            r_ok = await http.post(
                endpoint.url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "inspect_chamber", "arguments": {"chamber_id": "CH-01"}},
                },
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["result"]["isError"] is False
            assert "CH-01" in r_ok.json()["result"]["content"][0]["text"]

            # Out-of-scope chamber and CONTROL_TOOLS denied by gateway
            r_scope = await http.post(
                endpoint.url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "inspect_chamber", "arguments": {"chamber_id": "CH-99"}},
                },
            )
            assert r_scope.status_code == 200
            assert r_scope.json()["result"]["isError"] is True
            assert "chamber_out_of_scope" in r_scope.json()["result"]["content"][0]["text"]

            r_ctrl = await http.post(
                endpoint.url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "run_pump", "arguments": {"text": "x"}},
                },
            )
            assert r_ctrl.status_code == 200
            assert r_ctrl.json()["result"]["isError"] is True
            assert "control_tool_forbidden" in r_ctrl.json()["result"]["content"][0]["text"]
    finally:
        await server.close()

    # Post-close: token digest wiped, permit revoked, direct reuse returns 401, socket closed
    assert server.active is False
    assert server.token_sha256_hex is None
    assert gw.revoked is True and gw.closed is True

    status, _, _ = await server.handle_http_request(
        "POST",
        "/mcp",
        {"Authorization": f"Bearer {endpoint.token}"},
        b'{"jsonrpc":"2.0","id":8,"method":"tools/list"}',
    )
    assert status == 401

    async with httpx.AsyncClient(timeout=2.0) as http:
        with pytest.raises(httpx.ConnectError):
            await http.post(
                endpoint.url,
                headers={"Authorization": f"Bearer {endpoint.token}"},
                json={"jsonrpc": "2.0", "id": 9, "method": "tools/list"},
            )


class NestedChambersInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chambers: object


async def test_gateway_step3_nested_chambers_and_dict_keys_cannot_bypass_scope():
    assert _extract_chamber_ids({"chambers": [{"chamber_id": "CH-99"}]}) == {"CH-99"}
    assert _extract_chamber_ids({"chambers": {"CH-99": {"temp": 25}}}) == {"CH-99"}
    assert _extract_chamber_ids({"chambers": "CH-99"}) == {"CH-99"}
    assert _extract_chamber_ids({"device_ids": [{"device_id": "CH-04"}]}) == {"CH-04"}

    async def handler(args: NestedChambersInput):
        return {"ok": True}

    nested_tool = Tool(
        name="batch_chambers",
        description="Batch chamber query.",
        input_model=NestedChambersInput,
        handler=handler,
    )
    permit = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="steward",
        tool_allowlist=["batch_chambers"],
        allowed_chambers=["CH-01"],
    )
    gw = ToolGateway(Toolset("steward", [nested_tool]), permit)

    for payload in (
        {"chambers": [{"chamber_id": "CH-99"}]},
        {"chambers": {"CH-99": {"temp": 25}}},
        {"chambers": "CH-99"},
    ):
        res = await gw.call("batch_chambers", payload)
        assert res.is_error and "chamber_out_of_scope" in res.content
        assert gw.audit_log[-1].step_failed == 3

    allowed = await gw.call("batch_chambers", {"chambers": {"CH-01": {"temp": 22}}})
    assert not allowed.is_error


async def test_gateway_concurrent_mcp_web_isolation_serialized():
    """Concurrent MCP tools/call cannot race past the web-isolation latch."""
    web_started = asyncio.Event()

    async def slow_web(_args: EchoInput):
        web_started.set()
        await asyncio.sleep(0.05)
        return {"hits": ["paper-1"]}

    web_tool = Tool(
        name="search_web",
        description="Slow web search.",
        input_model=EchoInput,
        handler=slow_web,
        reads_web=True,
    )
    write_tool = make_tool("write_note", writes=True)
    permit = RunPermit.issue(
        project_id="p1",
        task_id="t1",
        role="literature",
        tool_allowlist=["search_web", "write_note"],
        reads_web=True,
    )
    gw = ToolGateway(Toolset("literature", [web_tool, write_tool]), permit)

    async with LoopbackMCPGatewayServer(gw) as endpoint:
        headers = {"Authorization": f"Bearer {endpoint.token}"}
        async with httpx.AsyncClient(timeout=5.0) as http:
            t_web = asyncio.create_task(
                http.post(
                    endpoint.url,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "search_web", "arguments": {"text": "q"}},
                    },
                )
            )
            await web_started.wait()
            r_write = await http.post(
                endpoint.url,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "write_note", "arguments": {"text": "inject"}},
                },
            )
            r_web = await t_web

    assert r_web.json()["result"]["isError"] is False
    assert r_write.json()["result"]["isError"] is True
    assert "web_isolation_restricted" in r_write.json()["result"]["content"][0]["text"]


async def test_gateway_step3_get_task_status_child_query_and_step6_rebind():
    class TaskQueryInput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        task_id: str

    async def status_handler(args: TaskQueryInput):
        return {"queried": args.task_id, "bound": bound_task_id()}

    status_tool = Tool(
        name="get_task_status",
        description="Read child task status.",
        input_model=TaskQueryInput,
        handler=status_handler,
    )
    other_tool = Tool(
        name="mutate_task",
        description="Task-scoped action.",
        input_model=TaskQueryInput,
        handler=status_handler,
    )
    ts = Toolset("orchestrator", [status_tool, other_tool])

    # Default visible_task_ids=None permits orchestrator get_task_status on child tasks
    permit_open = RunPermit.issue(
        project_id="p1",
        task_id="orch-parent",
        role="orchestrator",
        tool_allowlist=["get_task_status", "mutate_task"],
    )
    gw_open = ToolGateway(ts, permit_open)
    with bind_task("unrelated-outer-task"):
        child_ok = await gw_open.call("get_task_status", {"task_id": "child-task-1"})
        assert not child_ok.is_error
        # Step 6 unconditionally switches bound_task to permit.task_id, then restores outer binding
        assert '"bound": "orch-parent"' in child_ok.content
        assert bound_task_id() == "unrelated-outer-task"

        # Non-status tools still strictly enforce task_id == permit.task_id
        other_denied = await gw_open.call("mutate_task", {"task_id": "child-task-1"})
        assert other_denied.is_error and "task_out_of_scope" in other_denied.content

    # Explicit visible_task_ids restricts get_task_status to permit.task_id + visible_task_ids
    permit_pinned = RunPermit.issue(
        project_id="p1",
        task_id="orch-parent",
        role="orchestrator",
        tool_allowlist=["get_task_status"],
        visible_task_ids=["child-allowed"],
    )
    gw_pinned = ToolGateway(ts, permit_pinned)
    assert not (await gw_pinned.call("get_task_status", {"task_id": "child-allowed"})).is_error
    bad = await gw_pinned.call("get_task_status", {"task_id": "child-foreign"})
    assert bad.is_error and "task_out_of_scope" in bad.content


async def test_gateway_step5_enforces_real_call_budget_and_patient_budget(tmp_path):
    clock = FakeClock()
    db = Database(tmp_path / "budget.db")
    try:
        call_budget = CallBudget(db, clock)
        call_budget.set("p1", Budget(max_calls=10, max_cost=1.0))
        patient = PatientBudget(call_budget)

        ts = Toolset("orchestrator", [make_tool("ping")])
        permit = RunPermit.issue(
            project_id="p1",
            task_id="t1",
            role="orchestrator",
            tool_allowlist=["ping"],
        )
        gw = ToolGateway(ts, permit, budget=patient)

        assert not (await gw.call("ping", {"text": "before"})).is_error
        call_budget.charge("p1", 1.0)
        denied = await gw.call("ping", {"text": "after"})
        assert denied.is_error and "budget_cap_exceeded" in denied.content
        assert gw.audit_log[-1].step_failed == 5
    finally:
        db.close()


async def test_loopback_mcp_close_does_not_hang_with_idle_client_and_hardens_http():
    ts = Toolset("orchestrator", [make_tool("ping")])
    permit = RunPermit.issue(
        project_id="p1", task_id="t1", role="orchestrator", tool_allowlist=["ping"]
    )
    gw = ToolGateway(ts, permit)
    server = LoopbackMCPGatewayServer(gw)
    endpoint = await server.start()

    # Open a raw TCP client and leave it idle (no bytes sent)
    reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
    try:
        # Malformed Content-Length -> 400 (not 500)
        r_bad, w_bad = await asyncio.open_connection(endpoint.host, endpoint.port)
        w_bad.write(b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: not-an-int\r\n\r\n")
        await w_bad.drain()
        resp_bad = await asyncio.wait_for(r_bad.read(1024), timeout=2.0)
        assert b"HTTP/1.1 400 Bad Request" in resp_bad
        w_bad.close()

        # Transfer-Encoding: chunked -> 411 Length Required
        r_ch, w_ch = await asyncio.open_connection(endpoint.host, endpoint.port)
        w_ch.write(b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n")
        await w_ch.drain()
        resp_ch = await asyncio.wait_for(r_ch.read(1024), timeout=2.0)
        assert b"HTTP/1.1 411 Length Required" in resp_ch
        w_ch.close()

        # Falsy non-dict params ([] / false / "") -> 400 Bad Request
        for bad_params in (b"[]", b"false", b'""'):
            status, _, _ = await server.handle_http_request(
                "POST",
                "/mcp",
                {"Authorization": f"Bearer {endpoint.token}"},
                b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":' + bad_params + b"}",
            )
            assert status == 400

        # Closing while idle TCP client is still connected must finish promptly (<1s)
        await asyncio.wait_for(server.close(), timeout=1.0)
        assert server.active is False
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
