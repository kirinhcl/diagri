from rulebook_fixtures import BOOK
from workbench_support import SECRET, Bench

from growbridge.planning.findings import block


def test_review_findings_carry_rule_ids(tmp_path):
    bench = Bench(tmp_path, rulebook=BOOK)
    bench.operators.add("alice", SECRET)
    try:
        assert bench.login(bench.lan).status_code == 200
        bench.pending()
        bench.workflow.validate = lambda _sheet: [
            block("missing_control", "m", variant="undefined", control="c")
        ]
        body = bench.lan.get("/wb/stages/stage-1/run-sheet").json()
        assert body["findings"][0]["rules"] == ["R-001"] and body["blocking"] is True
    finally:
        bench.db.close()


def test_draft_findings_carry_rule_ids(tmp_path):
    bench = Bench(tmp_path, rulebook=BOOK)
    try:
        round_id = bench.seed_round()
        bench.workflow.validate = lambda _sheet: [
            block("missing_control", "m", variant="undefined", control="c")
        ]
        body = {"round_id": round_id, "run_sheet": bench.sheet().model_dump(mode="json")}
        response = bench.post(bench.lan, "/wb/drafts/run-sheet", body, headers=bench.model())
        assert response.status_code == 200
        assert response.json()["findings"][0]["rules"] == ["R-001"]
    finally:
        bench.db.close()
