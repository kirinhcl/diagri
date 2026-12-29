// Which stage controls the page offers in which state. The server stays the judge: this only
// decides what is shown, and a refused action still shows the server's reason.

// Irrigation needs the on-site entry; the server refuses it elsewhere with code "entry".
const LAN_ONLY = new Set(["irrigation"]);

const ACTIONS_BY_STATE = new Map([
  ["pending_review", ["approve", "start", "draft"]],
  ["running", ["pause", "stop", "takeover"]],
  ["paused", ["resume", "stop", "takeover"]],
  ["manual", ["manual", "irrigation", "handback", "stop"]],
  ["recovery_check", ["onsite_check"]],
]);

// Switching the pump off is offered in every state, a finished or unknown one included: with one
// operator there is no Greenhouses page to do it from, and the server needs no takeover for it.
const ALWAYS = ["pump_off"];

function actionsOf(stageState) {
  return [...(ACTIONS_BY_STATE.get(String(stageState)) || []), ...ALWAYS];
}

// The actions to offer for this state on this entry, in display order (a fresh array). A pause that
// the server says ends by itself comes with one more, first: to keep the stage paused.
export function availableActions(stageState, entry, resumesByItself = false) {
  const actions = actionsOf(stageState).filter((action) => entry === "lan" || !LAN_ONLY.has(action));
  return stageState === "paused" && resumesByItself === true ? ["keep_paused", ...actions] : actions;
}

// Approval is the human gate over a proposed run sheet: it goes ahead only for the digest the review
// block showed. "unread" when nothing was reviewed, "changed" when the sheet read again (or the one
// the server approved) has another digest, or none.
export function sheetCheck(reviewedDigest, currentDigest) {
  if (!reviewedDigest) return "unread";
  return reviewedDigest === currentDigest ? "same" : "changed";
}

// The approve request names the digest that was reviewed; the server refuses a sheet that differs.
export const approveBody = (reviewedDigest) => ({ expected_digest: reviewedDigest });

// The actions this state would offer but the entry holds back; shown disabled with the reason.
export function heldByEntry(stageState, entry) {
  if (entry === "lan") return [];
  return actionsOf(stageState).filter((action) => LAN_ONLY.has(action));
}
