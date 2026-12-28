// Two report refusals are each given in two cases: for what the report says about its snapshots, and
// for the round it is to deliver (agents/handlers_report.py, agents/report_rounds.py). The params do
// not tell the cases apart, so one text has to be true for both.
import assert from "node:assert/strict";
import { test } from "node:test";

import { messageParts } from "../../src/growbridge/web/workbench/messages.js";
import { testCtx } from "./support/render-page.mjs";

// The params as tests/dispatch/test_dispatch_report_round.py and
// tests/agents/test_report_delivers_own_round.py pin them for each case.
const CASES = [
  ["snapshots_other_protocol", "the report names another protocol", { protocol_id: "protocol-2" }],
  ["snapshots_other_protocol", "the round to deliver runs another protocol", { protocol_id: "protocol-other" }],
  ["snapshot_round_mismatch", "an experiment has a wrong label", { experiment_id: "exp-e4", stated_round: 5, round: 4 }],
  ["snapshot_round_mismatch", "no snapshot belongs to the round to deliver", { experiment_id: "exp-e1", stated_round: 3, round: 1 }],
];
const WORDING = {
  en: {
    snapshots_other_protocol: [/protocol the report names, or /, /round it is to deliver uses a different protocol/],
    snapshot_round_mismatch: [/experiment in the wrong round, or /, /round it is to deliver/],
    details: /technical details/,
    ranIn: (round) => `ran in round ${round}`,
  },
  zh: {
    snapshots_other_protocol: [/报告所写的方案下采集的，或者/, /要交付的轮次用的是另一个方案/],
    snapshot_round_mismatch: [/实验写错了轮次，或者/, /要交付的轮次/],
    details: /技术详情/,
    ranIn: (round) => `第 ${round} 轮运行`,
  },
};

for (const lang of ["en", "zh"]) {
  for (const [code, when, params] of CASES) {
    test(`${lang} ${code} is true when ${when}`, () => {
      const { text, details } = messageParts(testCtx({ lang }), "denial", code, params);

      for (const either of WORDING[lang][code]) assert.match(text, either);
      assert.match(text, WORDING[lang].details);
      if ("round" in params) assert.ok(text.includes(WORDING[lang].ranIn(params.round)), text);
      // the details the text points to hold the ids and the round the report gave
      const shown = JSON.stringify(details);
      for (const [name, value] of Object.entries(params)) {
        assert.ok(shown.includes(`${JSON.stringify(name)}:${JSON.stringify(value)}`), `${name} in ${shown}`);
        if (name.endsWith("_id")) assert.ok(!text.includes(value), text);
      }
    });
  }
}
