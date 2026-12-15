'use strict';
// The demo's story, scene by scene. Each scene gets (page, state); state carries the ids.
const d = require('./demo.cjs');

// Scroll the window so a section's top sits just under the sticky top bar.
async function reveal(page, target, settleMs = 1200) {
  await target.evaluate((n) => window.scrollBy({ top: n.getBoundingClientRect().top - 88, behavior: 'smooth' }));
  await d.pause(page, settleMs);
}

async function intro(page) {
  await page.mouse.move(720, 420);
  await d.chapter(page, d.KICKER, 'DiAGRI',
    'AI agents for plant-growth research: from a research question to a labelled report, '
    + 'with people in charge of every action on the tent.', null, 5600);
}

async function login(page) {
  await d.sub(page, 'Sign in to the DiAGRI workbench as the on-site operator', 1200);
  await d.typeInto(page, '#login-name', 'dev', 'login name', 110);
  await d.typeInto(page, '#login-secret', d.SECRET, 'login secret', 40);
  await d.click(page, 'button[type="submit"]', 'Sign in', 2600);
}

async function tour(page) {
  await d.sub(page, 'My inbox: everything that waits for a person, most urgent first', 3200);
  await d.click(page, 'a[href="#/environment"]', 'nav Live environment', 1200);
  await d.sub(page, 'Live environment: the simulated tent’s sensors and channels, refreshed every 5 s', 4200);
  await d.click(page, 'a[href="#/safety"]', 'nav Safety limits', 1200);
  await d.sub(page, 'Safety limits are approved by a person and enforced in code. No AI agent can change them.', 1400);
  await d.readThrough(page, 'main', { step: 260, ms: 1400, maxSteps: 4 });
  await d.sub(page, '', 0);
}


// --- the study, set up through the guide's one-page sheet ---------------------------------------
const GUIDE = {
  crop: 'strawberry', cultivar: 'Albion', batch: 'batch-1', factor: 'light',
  treatments: [['l40', 'light 40 %', '40'], ['l60', 'light 60 %', '60'], ['l80', 'light 80 %', '80']],
  control: 'l40',
  variables: ['canopy_area_growth', 'air_temperature', 'air_relative_humidity', 'co2_concentration'],
  endpoint: 'canopy_area_growth', method: 'paired_block', effect: '0.15',
  layout: 'series', blocks: '2', units: 'tent-1', stages: 'vegetative',
};

// Points at a field and fills it in one go (typing every value would make the scene minutes long).
async function put(page, target, value, label) {
  const el = await d.find(page, target, label);
  await d.point(page, el);
  await el.fill(String(value));
  d.log('fill', label);
  await d.pause(page, 200);
}

// The guide is one page: a block per step (div.guide-slot[data-step]), each opened in place by its
// own button ("Fill in yourself", or "Change" once it shows a value), and one save in the foot.
const slot = (page, step) => page.locator(`div.guide-slot[data-step="${step}"]`);

// Opens a step's block, unless its card is already open (the question's opens by itself).
async function openStep(page, step) {
  const card = slot(page, step).locator('form.guide-form');
  if (!(await card.count())) await d.click(page, slot(page, step).locator('button.guide-block-edit'), `open ${step}`, 900);
  return d.find(page, card, `${step} card`);
}

// Saves the open card and waits until the block is drawn again in its place, closed.
async function saveStep(page, step, label) {
  const card = slot(page, step).locator('form.guide-form');
  await d.click(page, card.locator('button[type="submit"]'), `${label}: save`, 900);
  await d.waitFor(page, `${step} saved`, async () => (await card.count()) === 0
    && (await slot(page, step).locator('button.guide-block-edit').count()) > 0, 30_000);
  await d.pause(page, 700);
}

// Ticks or unticks a box to the wanted state, clicking only when it differs.
async function setBox(page, box, wanted, label) {
  if ((await box.isChecked()) === wanted) return;
  await d.click(page, box, label, 300);
}

// With a model on, saving the first question asks it to draft the other blocks. The draft is waited
// for (the blocks are typed over only once it has landed), so nothing typed is overwritten.
async function draftLanded(page, state) {
  const view = await d.api(page, `/guide/sessions/${state.sessionId}`);
  const busy = await page.locator('.guide-block-waiting').count();
  return !(view.sheet && view.sheet.drafting === true) && busy === 0;
}

async function guideQuestion(page, state) {
  const step = await openStep(page, 'question');
  await d.sub(page, 'The research question and the hypothesis: the only part the guide needs before anything else', 300);
  await d.typeInto(page, step.locator('textarea[name="question"]'), d.QUESTION, 'question', 16);
  await d.typeInto(page, step.locator('textarea[name="hypothesis"]'), d.HYPOTHESIS, 'hypothesis', 16);
  await saveStep(page, 'question', 'question');
  const view = await d.api(page, `/guide/sessions/${state.sessionId}`);
  if (!(view.sheet && view.sheet.model)) return;
  await d.sub(page, 'With the question saved, the guide’s AI drafts the other blocks. Each one is checked and set by a person.', 600);
  const mark = d.RECORD ? await d.lapseStart(page, 'the guide drafts the other blocks', 4) : null;
  await d.waitFor(page, 'guide draft landed', () => draftLanded(page, state), d.TIMEOUT.reply);
  if (mark) await d.lapseEnd(page, mark);
  await d.sub(page, '', 0);
}

async function guideCrop(page) {
  const step = await openStep(page, 'crop');
  await d.sub(page, 'The crop: strawberry (Fragaria × ananassa), cultivar Albion', 300);
  await d.click(page, step.locator(`input[name="crop"][value="${GUIDE.crop}"]`), 'strawberry', 700);
  await d.typeInto(page, step.locator('input[name="cultivar"]'), GUIDE.cultivar, 'cultivar', 60);
  await put(page, step.locator('input[name="batch"]'), GUIDE.batch, 'batch');
  await saveStep(page, 'crop', 'crop');
}

// Exactly as many treatment rows as the study has: a draft may have proposed more or fewer.
async function treatmentRows(page, step) {
  const rows = step.locator('.row-group-row');
  while ((await rows.count()) > GUIDE.treatments.length) {
    await d.click(page, rows.last().locator('button', { hasText: 'Remove this treatment' }), 'Remove a treatment', 500);
  }
  while ((await rows.count()) < GUIDE.treatments.length) {
    await d.click(page, step.locator('button', { hasText: 'Add a treatment' }), 'Add a treatment', 600);
  }
}

// The factor is chosen first: choosing it moves the level column to that factor, so the levels
// typed afterwards are the light levels.
async function guideTreatments(page, state) {
  const step = await openStep(page, 'treatments');
  await d.sub(page, 'One factor, the light level, at three levels; 40 % is the control', 300);
  await d.click(page, step.locator(`input[name="factor"][value="${GUIDE.factor}"]`), 'factor light', 600);
  await treatmentRows(page, step);
  for (const [i, [id, name, level]] of GUIDE.treatments.entries()) {
    await put(page, step.locator('input[name="id"]').nth(i), id, `treatment ${id} id`);
    await put(page, step.locator('input[name="name"]').nth(i), name, `treatment ${id} name`);
    await put(page, step.locator('input[name="level"]').nth(i), level, `treatment ${id} level`);
    await step.locator('input[name="description"]').nth(i).fill('');
  }
  await d.choose(page, step.locator('select[name="control"]'), GUIDE.control, 'control treatment');
  await saveStep(page, 'treatments', 'treatments');
  await checkTreatments(page, state);
}

// The saved treatments vary the light level and nothing else (a drafted second factor would be kept
// on a treatment whose id the draft already used).
async function checkTreatments(page, state) {
  const view = await d.api(page, `/guide/sessions/${state.sessionId}`);
  const entry = (view.steps || []).find((item) => item.step === 'treatments');
  const saved = (entry && entry.chosen && entry.chosen.answer && entry.chosen.answer.treatments) || [];
  const ids = saved.map((row) => row.id).join(',');
  const factors = new Set(saved.flatMap((row) => Object.keys(row.factors || {})));
  if (ids !== GUIDE.treatments.map(([id]) => id).join(',') || factors.size !== 1 || !factors.has(GUIDE.factor)) {
    throw new Error(`treatments saved as ${JSON.stringify(saved)}`);
  }
}

async function guideMeasures(page) {
  const step = await openStep(page, 'measures');
  await d.sub(page, 'What is measured: canopy area growth by hand, the tent climate by the sensors', 300);
  const boxes = step.locator('input[name="variable"]');
  for (const variable of GUIDE.variables) {
    await setBox(page, boxes.and(page.locator(`[value="${variable}"]`)), true, `variable ${variable}`);
  }
  for (const value of await boxes.evaluateAll((nodes) => nodes.map((node) => node.value))) {
    if (!GUIDE.variables.includes(value)) await setBox(page, boxes.and(page.locator(`[value="${value}"]`)), false, `not ${value}`);
  }
  await d.choose(page, step.locator('select[name="endpoint"]'), GUIDE.endpoint, 'main outcome');
  await saveStep(page, 'measures', 'measures');
}

async function guideAnalysis(page) {
  const step = await openStep(page, 'analysis');
  await d.sub(page, 'The analysis plan, fixed before any data exist', 300);
  await d.click(page, step.locator(`input[name="method"][value="${GUIDE.method}"]`), 'paired blocks', 600);
  await d.typeInto(page, step.locator('input[name="target_effect"]'), GUIDE.effect, 'target effect', 80);
  await saveStep(page, 'analysis', 'analysis');
}

async function guideScale(page) {
  const step = await openStep(page, 'scale');
  await d.sub(page, 'One tent, so the treatments run in series: two blocks of three rounds', 300);
  await d.click(page, step.locator(`input[name="layout"][value="${GUIDE.layout}"]`), 'run in series', 600);
  await d.typeInto(page, step.locator('input[name="blocks"]'), GUIDE.blocks, 'blocks', 80);
  await put(page, step.locator('textarea[name="units"]'), GUIDE.units, 'units');
  await put(page, step.locator('textarea[name="stages"]'), GUIDE.stages, 'stages');
  await saveStep(page, 'scale', 'scale');
}

// The foot below the blocks: the review's checks and the one save, which submits the full protocol
// form folded under it. Saving brings up the round step in the sheet's place.
async function guideReview(page, state) {
  const foot = page.locator('.guide-sheet-foot');
  const save = foot.locator('button.guide-save:not([disabled])');
  await d.find(page, save, 'the sheet’s save, ready', 30_000);
  await d.sub(page, 'The whole protocol: 6 rounds, the treatment order randomized within each block', 400);
  await d.readThrough(page, foot, { step: 300, ms: 1100, maxSteps: 4 });
  await d.click(page, save, 'Save the protocol', 900);
  const next = d.section(page, 'Round and goal');
  await d.find(page, next, 'round step');
  await d.sub(page, 'Saved as a versioned protocol. Last step: open round 1', 1600);
  await d.click(page, next.locator('button', { hasText: 'Create the round' }), 'Create the round', 1500);
  await d.find(page, next.locator('textarea[name="goal"]'), 'goal form');
  const detail = await d.api(page, `/projects/${state.projectId}`);
  if (!detail.rounds || !detail.rounds.length) throw new Error('no round was created');
  state.roundId = detail.rounds[0].round_id;
  await d.sub(page, 'Round 1 of 6 is open, in “designing”. It has no stage yet: the run sheet will come from the planner agent', 3000);
}

async function project(page, state) {
  await d.chapter(page, 'Chapter 1', 'Set up the study with the guide',
    'The guided setup turns a research question into a protocol on one page: '
    + 'crop, treatments, measurements, analysis plan and scale.');
  await d.click(page, 'a[href="#/projects"]', 'nav Projects', 1400);
  const form = d.section(page, 'New project with the guide');
  await reveal(page, form);
  await d.sub(page, 'A new project with a model budget: at most 100 model calls and $10 of API spend', 500);
  await d.typeInto(page, form.locator('input[name="name"]'), d.PROJECT_NAME, 'project name', 45);
  await d.click(page, form.locator('button[type="submit"]'), 'Create and start the guide', 1800);
  await page.waitForURL(/#\/guide\//, { timeout: 15_000 });
  state.sessionId = decodeURIComponent(page.url().split('#/guide/')[1].split('?')[0]);
  const created = (await d.api(page, '/projects')).projects.find((p) => p.name === d.PROJECT_NAME);
  if (!created) throw new Error('the project was not created');
  state.projectId = created.project_id;
  if (d.RECORD && !(await d.api(page, `/projects/${state.projectId}`)).budget) throw new Error('the budget was not set');
  await guideQuestion(page, state);
  await guideCrop(page);
  await guideTreatments(page, state);
  await guideMeasures(page);
  await guideAnalysis(page);
  await guideScale(page);
  await guideReview(page, state);
}

async function askPlan(page, state) {
  await d.chapter(page, 'Chapter 2', 'Ask the agents',
    'The orchestrator takes the question and delegates; the planner designs a run sheet. Agents propose, people approve.');
  const step = d.section(page, 'Round and goal');
  await d.sub(page, 'The guide’s last step sends the question to the orchestrator, as the goal of round 1', 400);
  await d.typeInto(page, step.locator('textarea[name="goal"]'), d.ASK_PLAN, 'goal', 16);
  const before = await d.conversationLength(page, state.projectId);
  await d.click(page, step.locator('button[type="submit"]'), 'Send the goal', 1000);
  await d.waitFor(page, 'goal accepted',
    async () => (await d.conversationLength(page, state.projectId)) > before, 15_000);
  await d.goHash(page, `#/projects/${state.projectId}`, 2200);
  await reveal(page, d.section(page, 'Conversation'));
  await d.sub(page, 'The project page: the goal is now in the conversation with the agents', 1600);
  if (!d.RECORD) return;
  let mark = await d.lapseStart(page, 'orchestrator reads the project', 4);
  await d.waitFor(page, 'first orchestrator reply', () => d.agentReplied(page, state.projectId, before),
    d.TIMEOUT.reply, () => d.followChat(page));
  await d.lapseEnd(page, mark);
  await d.followChat(page);
  await d.pause(page, 1200);
  await d.sub(page, 'The orchestrator delegates to the planner and says what a one-tent design can and cannot show', 600);
  await d.readLatestReply(page);
  await d.pause(page, 1500);
  await d.sub(page, 'Planner at work: device limits → protocol → draft → validation → saved for review', 0);
  mark = await d.lapseStart(page, 'planner designs and validates the run sheet', 16);
  const ready = d.stable(async () => {
    const r = await d.api(page, `/rounds/${state.roundId}`);
    const stage = (r.stages || []).find((s) => s.state === 'pending_review');
    if (stage) state.stageId = stage.stage_id;
    return Boolean(stage) && (await d.agentsIdle(page, state.projectId));
  });
  await d.waitFor(page, 'run sheet waiting for review', ready, d.TIMEOUT.planner, () => d.followChat(page));
  await d.lapseEnd(page, mark);
  await d.sub(page, '', 0);
  await d.followChat(page);
  await d.pause(page, 1500);
  await d.sub(page, 'The orchestrator reports back: what the run sheet sets up and what to check before approving', 600);
  await d.readLatestReply(page);
  await d.pause(page, 2000);
  await d.sub(page, '', 0);
}

async function review(page, state) {
  await d.chapter(page, 'Chapter 3', 'Review, approve, start',
    'Nothing touches the tent until a person has read the exact run sheet and approved its digest.');
  await d.click(page, 'a[href="#/"]', 'nav My inbox', 1600);
  await d.sub(page, 'The inbox now shows the stage waiting for review', 1800);
  await d.click(page, page.locator(`a[href="#/stages/${state.stageId}"]`), 'stage link', 2400);
  const sheet = d.section(page, 'Run sheet');
  await d.sub(page, 'The run sheet exactly as it would be approved: duration, sampling, timed actions, manual tasks, digest', 400);
  await d.readThrough(page, sheet, { step: 240, ms: 1800, maxSteps: 12 });
  await d.sub(page, 'The findings of the automatic checks: a blocking one would stop the approval', 2200);
  const controls = d.section(page, 'Controls');
  await reveal(page, controls);
  await d.sub(page, 'Only a person can approve and start a stage. The agents have no such tools.', 1200);
  await d.click(page, controls.locator('button', { hasText: 'Approve run sheet' }), 'Approve run sheet', 600);
  await d.handleDialogs(page);
  await d.pause(page, 1400);
  await d.sub(page, 'Approved: the record binds the operator, the time and the reviewed digest', 2400);
  await d.click(page, controls.locator('button', { hasText: 'Start stage' }), 'Start stage', 600);
  await d.handleDialogs(page);
  await d.waitFor(page, 'stage started',
    async () => (await d.api(page, `/stages/${state.stageId}`)).state !== 'pending_review', 60_000);
  await d.sub(page, 'The stage is running', 1800);
}

// What the video may claim about the manual tasks, counted from the stage's own listing. Only
// occurrences already judged count (not "upcoming" or "open"), and only "done" is on time (late,
// skipped and missed are not); with nothing judged yet no count is claimed. The 30 November 2026
// recording had to cover a fixed "every task on time" over a stage where 2 of 21 measurements
// were missed.
const UNJUDGED = new Set(['upcoming', 'open']);
async function taskSummary(page, stageId) {
  const who = 'here by a helper script standing in for the person on site';
  const listing = (await d.api(page, `/stages/${stageId}/manual-tasks`)).occurrences || [];
  const judged = listing.filter((item) => !UNJUDGED.has(item.status));
  if (!judged.length) return `Manual tasks are recorded ${who}`;
  const done = judged.filter((item) => item.status === 'done').length;
  const count = done === judged.length ? `All ${judged.length}` : `${done} of ${judged.length}`;
  return `${count} manual tasks due so far done on time, ${who}`;
}

async function stage(page, state) {
  await d.chapter(page, 'Chapter 4', 'The stage runs',
    'The executor follows the approved run sheet: deterministic code, no AI model in the loop. '
    + 'Here the simulated days are fast-forwarded.');
  await d.click(page, 'a[href="#/environment"]', 'nav Live environment', 1200);
  await d.sub(page, 'Live environment: each channel’s level against what the run sheet wants right now', 1000);
  if (d.RECORD) {
    const mark = await d.lapseStart(page, 'simulated days pass', 6);
    await d.pause(page, 12_000);
    await d.lapseEnd(page, mark);
  } else {
    await d.pause(page, 3000);
  }
  await d.goHash(page, `#/stages/${state.stageId}`, 2200);
  await d.sub(page, 'The stage page: curves, manual tasks and measurements fill in as the days pass', 1200);
  const env = d.section(page, 'Environment');
  const tasks = d.section(page, 'Manual tasks');
  await reveal(page, env);
  if (d.RECORD) {
    const mark = await d.lapseStart(page, 'the simulated stage, fast-forwarded', 20);
    let ticks = 0;
    const ended = async () => ['ended', 'stopped'].includes((await d.api(page, `/stages/${state.stageId}`)).state);
    await d.waitFor(page, 'stage ended', ended, d.TIMEOUT.stage, async () => {
      ticks += 1;
      if (ticks % 8 === 0) await reveal(page, (ticks / 8) % 2 ? tasks : env, 0);
    });
    await d.lapseEnd(page, mark);
    await d.click(page, page.locator('button', { hasText: 'Refresh now' }), 'Refresh now', 2500);
  }
  await d.sub(page, 'Stage over: the executor wrote the end actions, read them back and ended the stage', 600);
  await d.readThrough(page, d.section(page, 'History'), { step: 240, ms: 1500, maxSteps: 5 });
  await reveal(page, env, 600);
  await d.sub(page, 'The whole window: temperature, humidity and CO₂ follow the light schedule day by day', 3800);
  await d.sub(page, await taskSummary(page, state.stageId), 600);
  await d.readThrough(page, tasks, { step: 240, ms: 1500, maxSteps: 3 });
  await d.sub(page, 'Daily canopy measurements per plant. Raw records are append-only; a correction points to the original.', 600);
  await d.readThrough(page, d.section(page, 'Measurements'), { step: 260, ms: 1500, maxSteps: 4 });
  await d.sub(page, '', 0);
}

async function analysis(page, state) {
  await d.chapter(page, 'Chapter 5', 'Verify, freeze, analyse',
    'The researcher agent checks the data, freezes an immutable snapshot and analyses it. '
    + 'The server labels the report from the frozen data alone.');
  await d.goHash(page, `#/projects/${state.projectId}`, 2400);
  const chat = d.section(page, 'Conversation');
  await reveal(page, chat);
  const before = await d.sendChat(page, state.projectId, state.roundId, d.ASK_REPORT, 'analysis request');
  if (!d.RECORD) return;
  let mark = await d.lapseStart(page, 'orchestrator checks the round', 4);
  await d.waitFor(page, 'orchestrator reply', () => d.agentReplied(page, state.projectId, before),
    d.TIMEOUT.reply, () => d.followChat(page));
  await d.lapseEnd(page, mark);
  await d.followChat(page);
  await d.pause(page, 1200);
  await d.sub(page, 'The orchestrator checks the round and the stage, then hands the work to the researcher', 600);
  await d.readLatestReply(page);
  await d.sub(page, 'Researcher at work: inspect the data → freeze a snapshot → analyse → publish', 0);
  mark = await d.lapseStart(page, 'researcher verifies, freezes, analyses, publishes', 18);
  const done = d.stable(async () => {
    const r = await d.api(page, `/rounds/${state.roundId}`);
    state.roundState = r.state;
    return r.state === 'delivered' && (await d.agentsIdle(page, state.projectId));
  });
  await d.waitFor(page, 'round delivered', done, d.TIMEOUT.analysis, () => d.followChat(page));
  await d.lapseEnd(page, mark);
  await d.sub(page, '', 0);
  await d.followChat(page);
  await d.pause(page, 1500);
  await d.sub(page, 'The orchestrator’s summary: what the report says and what to do next', 600);
  await d.readLatestReply(page, { maxSteps: 24 });
  await d.pause(page, 1500);
}

async function report(page, state) {
  await d.chapter(page, 'Chapter 6', 'The report',
    'Published, archived with its digest, and labelled by the server: what the data can and cannot support.');
  await d.goHash(page, `#/rounds/${state.roundId}`, 2400);
  if (!d.RECORD) {
    await d.find(page, d.section(page, 'Summary'), 'round summary');
    return;
  }
  const block = d.section(page, 'Report');
  await reveal(page, block);
  await d.sub(page, 'Label and conclusion come from the server’s checks on the frozen data, not from the model', 3200);
  await d.sub(page, 'Why this label, limitations, open questions and a proposal for the next round', 600);
  await d.readThrough(page, block, { step: 220, ms: 2100, maxSteps: 22 });
  await d.sub(page, '', 0);
}

async function outro(page) {
  await d.overlay(page, 'sub', '');
  await d.overlay(page, 'card', 'What you just saw', 'DiAGRI', null, [
    'Agents propose, audit and analyse: orchestrator, planner, auditor, researcher',
    'People approve and start: re-authenticated, bound to the reviewed digest',
    'Deterministic execution under hard safety limits, with no AI in the control loop',
    'Every step traceable: append-only raw data, frozen snapshots, labelled reports',
  ]);
  await d.pause(page, 8000);
}

const ORDER = [intro, login, tour, project, askPlan, review, stage, analysis, report, outro];
module.exports = { ORDER };
