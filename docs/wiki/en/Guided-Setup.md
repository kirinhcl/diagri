# Set up research with the guide

[简体中文](../zh-CN/Guided-Setup.md)

This page is for an operator who wants to set up a research protocol by writing the research question and reviewing a draft, instead of filling in the whole protocol form, and then start a round from it. With a model configured, the AI drafts every part of the protocol from your question; you check each part on one page, change what you want, and save. Without a model, the same page is filled in by hand, and every option comes from the system's own lists and rules. Either way, only your own click saves, and the model never makes a choice for you.

> **Status.** The guide has run only in the tests and has not been run against a real model or a real device. See [Status and known limitations](Status-and-Known-Limitations.md). Its routes are in [`workbench/guide.py`](../../../src/growbridge/workbench/guide.py) and [`workbench/guide_draft.py`](../../../src/growbridge/workbench/guide_draft.py); its pages are the `guide*.js` files under [`web/workbench/pages/`](../../../src/growbridge/web/workbench/pages/).

## Start the guide

There are two ways in, both in the console at `/workbench`:

- **New project.** On the projects page, fill in the form "New project with the guide": the project name and the call budget (100 calls and 10 dollars are filled in; change them if you like). The console creates the project, sets the budget, and opens the guide. Setting a budget needs a re-authentication, as on the project page; your login counts as one for the whole session, so no password is asked again while you are logged in. A deployment without a model call budget has no budget route; the console then skips the budget, says so, and opens the guide anyway.
- **Existing project.** On a project page, in the protocols section, press "Set up or change the protocol with the guide". The guide starts from the project's most recently saved protocol: every block shows its value, marked "Kept from the last version", and nothing is drafted until you press "Draft".

Every answer is kept on the server as you give it. The guide page's address stays valid, so bookmark it if you want to come back to a guide you have not saved yet: no page lists unsaved guides, and the button on the project page always starts a new guide.

## Write the question, then draft

The page opens on the research question. Write it in a sentence or a paragraph, and the hypothesis if you have one.

- **With a model**, the button under the question says "Draft". Pressing it saves the question as your own answer, then asks the AI once for every other block. A hypothesis you wrote is kept; without one, the AI drafts it.
- **Without a model**, the button says "Save this step", nothing is drafted, and the page says nothing about AI. See [Without a model](#without-a-model).

The page does not wait for the AI. While it drafts, every block says "The AI is drafting…", and you can still change the question or fill in any block yourself. A block you change while the draft is on its way keeps your value when the draft comes back. A guide makes one draft at a time: reloaded, or opened in another tab, while the AI drafts, the page shows the same waiting state and no "Draft again" button, and shows the draft once it lands (it asks every few seconds). A second request to draft meanwhile is refused, so no second model call is made.

One draft is one model call, counted against the project's call budget. The call is limited to 90 seconds and is not retried; the model and its settings are the `[roles.guide]` entry of the [configuration](Configuration-Reference.md). The AI is given only the question, the hypothesis if you wrote one, the page language, the catalog's factors and variables that are not deprecated, the names and scientific names of the deployment's crop table (not their IDs), the two analysis methods, the two layouts, the default thresholds and the guide's limits, and the blocks you have already chosen. It gets nothing from other projects, with one exception: the crop table is shared by the whole deployment, so it can include species that were looked up in other projects (only their names and scientific names are given).

If the draft fails, a line at the top says why (the project has no call budget, its calls or its cost are used up, the AI took too long, the call failed, or the AI did not answer in the required form), with a "Draft again" button; the blocks keep what they showed before. "Draft again" is also there after a draft succeeds, if you want a new one.

## The one-page draft

Below the question, the page shows the six blocks of the protocol, one per row: research question (with the hypothesis), crop, treatments, measurements, analysis plan and scale. Each row shows:

- **The value**, with a mark saying where it came from (see [Where each answer comes from](#where-each-answer-comes-from)).
- **Why**, for a value the AI drafted: the reason it gave. A value you chose has no reason.
- **Notes** when something needs you:
  - *The catalog has no "…"; a new entry has to be proposed first.* The AI wanted a factor or variable the [variable catalog](Variable-Catalog.md) does not hold, so the block stays empty. For a measurement the block lists up to three entries the AI drafted (each already checked by the server), each with a **Propose** button that opens a form filled with the draft, and a **Fill in one yourself** button for an empty form. The form previews the whole entry before it is sent, and a problem the server finds is written under its field. Each drafted entry shows the state of its proposal, and cannot be proposed again while one is waiting or in effect. A form you opened stays open, with what you typed, when the page updates; only sending it or **Cancel** closes it. A proposal is not part of the catalog until an administrator (on a single-user bench, you) confirms it, after signing in again: with **Confirm** in this block, or on the **Catalog** page. Once it is in effect the block offers **Draft the measures again** (while no draft is on its way) and **Choose yourself**. A confirmed entry can never change its definition. A treatments block works the same way for a treatment factor: the drafted factor names the device channel (light, exhaust or fan; the pump is not offered, because no sheet may start it automatically) and the way it is applied (a level, or hours a day), and the form asks for both. The administrator sees the kind and this device link before confirming.
  - *The AI could not draft this block.* Its answer for the block did not pass the step's own checks, so it was left out. Fill the block in yourself.
  - *Could not verify the species: …* A drafted crop is checked by its scientific name, first against the deployment's crop table, then against NCBI Taxonomy. When neither knows the name (or NCBI cannot be reached, or the lookup is turned off), the block stays empty and names the names that were tried. A name NCBI knows as one of the table's species is drafted as that crop of the table. A drafted name that is empty or longer than 100 characters is not a scientific name: the crop block is left out ("The AI could not draft this block") and nothing is sent to NCBI.
  - *Counted from the AI's estimate of the standard deviation, … and the target effect … The standard deviation is the AI's assumption: check it.* The AI does not count blocks or rounds itself. It estimates a standard deviation of the primary endpoint (never between plants inside one tent) and says where the estimate comes from; the system then counts the blocks (a series) or rounds (tents) with the same sample-size estimate the scale editor uses ([Research Methodology](Research-Methodology.md)). In series it is the standard deviation of the differences between two treatments within blocks (paired blocks), or of the values of whole rounds under the same treatment (two groups). For tents side by side it is for one tent per treatment, from round to round, and the note adds *Each round counts as one replicate: having several tents per treatment in a round does not reduce the number of rounds.* If the estimate is wrong, open the scale and let the editor estimate the count from the standard deviation you know. An estimate above the guide's limit (100 blocks or 200 rounds) leaves the scale empty ("The AI could not draft this block"); it usually means the effect and the standard deviation are in different units. Tents side by side are checked against the treatments (yours when you kept them, else the drafted ones): every round must hold each treatment equally often, so the number of tents must be a multiple of the number of treatments. A drafted scale with, say, one tent for two treatments is left empty ("The AI could not draft this block"); with one tent, choose *Run in series*.
  - *The spread of the primary endpoint is unknown, so this is treated as a pilot experiment.* When the AI cannot estimate the standard deviation, the scale is drafted as a pilot of 2 blocks (or rounds), the same size the editor's "I don't know" button fills in, and the conclusion may be "uncertain".
  - *There is no usable target effect yet, so this is treated as a pilot experiment …* The AI estimated the standard deviation, but the analysis block has no target effect to count from (it was not drafted, or did not pass its checks), so the scale is the same pilot. The note names the estimate; once the analysis is filled in, the scale asks to be looked at again.
  - *The research question has changed; this draft was made for the earlier one.* After you change the question, every drafted block says so. Draft again, or confirm each block with "Change".
  - *An earlier step changed; please check this one.* A block that depends on one you changed.
- **"Change"** (or **"Fill in yourself"** for an empty block) opens that block's editor in its place, filled with the value shown, with the keyboard at its first field. Confirming it saves the block as your choice; "Cancel" closes it and sends nothing. Either way the keyboard goes back to the block's "Change" button. The draft's state at the top is read out by screen readers as it changes.

### What each block holds

- **Research question.** Your question and the hypothesis. The system offers nothing here; it keeps your words.
- **Crop.** One of the crops the system knows, or a species name and its NCBI Taxonomy ID. The cultivar and the batch have their own fields. When the deployment looks species up, the editor has a lookup box: type one scientific name and press "Look up" (or Enter). The species NCBI confirms for it join the list, the first one selected; nothing is chosen until you save the block. A name NCBI knows as a species of the crop table (a synonym, another spelling) selects that crop of the table rather than listing it twice. The box says when NCBI finds nothing, when a name is not a scientific name, or when NCBI cannot be reached; every lookup and NCBI's answer are recorded with the guide. The editor also links to NCBI Taxonomy, for looking a species up yourself. A species ID comes only from the deployment's crop table or from NCBI's answer, never from the model.
- **Treatments.** The factor you change, and each treatment's short ID, name, level and, if you like, a description; one treatment is the control. The other factors stay as they were. With two factors (for example the light held at one level while the photoperiod changes), choosing the other factor shows that factor's levels, and the levels typed for the first one are kept; a treatment left without a number for a factor is refused when you save, not saved without that factor.
- **Measurements.** At least one variable of the [variable catalog](Variable-Catalog.md), and the main outcome among the variables measured by hand. A variable the catalog no longer offers stays on a reopened block, marked as gone, until you change it.
- **Analysis plan.** Paired blocks or two groups, the target effect (the smallest difference worth finding, in the unit of the main outcome) and the exclusion rules. The largest share of missing data starts at 0.2 and the largest share of deviating runs at 0.1. An analysis script hash the last version declared is shown read-only in the editor; the save asks whether the new version keeps it.
- **Scale.** In series or side by side in tents, the number of blocks and rounds, and the names of the units and stages. The random seed is set by the system, never by the model, so the allocation can be reproduced; the allocation is made from that seed by the system's own randomization, with two exceptions: when the last version's hand-written allocation table is kept (the scale editor says so, and says when a changed scale means the table will be made again from the seed instead), and when you edit the allocation yourself in the full protocol form. If you know the standard deviation of the main outcome from earlier work, the editor can estimate the number of blocks, or of rounds for tents side by side, and says under the field which standard deviation the chosen layout needs; if you do not, the experiment is treated as a pilot and its conclusion is uncertain.

The guide composes experiments up to a size: at most 100 blocks in series, 200 rounds in tents, 50 units, 20 treatments, 20 stages and 2000 allocations. An estimate above 100 blocks in series, or 200 rounds in tents, is not filled in; the editor asks you to check that the target effect and the standard deviation use the same unit. A larger experiment is set up with the protocol form on the project page; a larger version the guide starts from keeps its allocation table, and the checks name the limit it passes.

## Checks and save

Below the blocks, the guide composes the protocol from what the blocks show, drafted values included, and lists what stops the save: blocks not answered yet, problems to solve, findings that block the design, and hints. Each block and problem links to the block to change, which opens in its place (blocking findings link to the scale).

The **"Save the protocol"** button cannot be pressed while a check fails, while any block shows a draft made for an earlier question, or while nothing has changed since the protocol was last saved (saving would only store the same protocol again as a new version); it says why beside it. Pressing it does, in order:

1. **Accept the draft.** Every block still showing a drafted value is recorded as your choice, with the mark "AI draft" (`POST /wb/guide/sessions/{session_id}/accept`). This is all or nothing: if a block shows a stale draft or no longer passes its step's checks, nothing is recorded.
2. **Save the protocol.** The protocol is built by the full protocol form, exactly as when you fill that form in by hand, and saved through `POST /wb/protocols`, like the project page. The same values give the same protocol digest.
3. **Note the save.** The guide records which protocol and version were saved.

If any part is refused, the reason is shown beside the button and nothing after it is sent. If the protocol is saved but the guide cannot note it, the button is replaced by what was saved and a "Try again" button, so the same protocol is not saved twice.

**The full protocol form** is folded under the button ("See the full protocol form"). It holds the same protocol, for those who want to check every field. Its own save button goes through the same three steps. A field you change there is noted with the save as edited. While the save button cannot be pressed, the fold holds only the reason, not the form. If the blocks change while you are editing the form (a draft lands, or you change a block), the form keeps what you typed, opens, and says so; "Show the form for the blocks as they are now" replaces it with the new values, losing your changes in it. Saving the form as it is records the fields that differ from the blocks as edited. An open form you have not typed into is filled again with the new values and stays open.

If the last version of the protocol declared an analysis script hash, it is shown above the button with a "keep" box, ticked at first. The hash goes on the new version only if you leave the box ticked and save the same protocol id.

Once the protocol is saved and nothing has been chosen since, the guide opens on the round step. Its **"Change the protocol"** button shows the one-page draft again, for the same guide, so you can change blocks and save the next version; pressing it sends nothing. The page's address then ends in `?change=1`, so a reload keeps the one-page draft open; saving takes that away again. The save button waits until you change a block or draft again.

## Round and goal

After the save you can create a round of the protocol and state the goal. The round uses the protocol's latest version at the moment you create it, which is what `POST /wb/rounds` binds; that is the version you just saved unless another one was saved since. Both are optional: you can skip this step and do it later from the project page. The goal box starts with your research question; you can change it before you send it. When the goal is sent, the step links to the round page.

## Where each answer comes from

Every block carries one of four marks:

| Mark | Meaning |
| --- | --- |
| AI draft | The AI drafted the value and you have not changed it. Only these blocks show a reason. |
| From the list | You took one of the options the system offered, and its value is in the answer (the server checks this). Values you typed beside it in the same editor, such as the cultivar and batch beside a listed crop or the levels and descriptions of a listed factor, are part of the same answer and carry the same mark. |
| Your own | You typed the value yourself. |
| Kept from the last version | You started from a protocol the project already had and did not change this value. |

How a drafted value is recorded:

- The save records each drafted block with the source `model` and a reference to the draft it came from. Opening a drafted block and confirming it without changing anything keeps it the AI's; change any field and it becomes your own (or "From the list", if you chose a listed option).
- The research question is always your own. When the AI drafted only the hypothesis, the question block is recorded as your own, with a note that the hypothesis came from the draft. The hypothesis keeps its AI mark until you change it, and "Draft again" drafts it again; a hypothesis you wrote or changed is kept.
- A block saved from the draft and opened again later (for example after "Change the protocol") stays the AI's when you confirm it unchanged.
- A species that NCBI found, rather than the crop table, is added to the deployment's crop table with the ID NCBI gave when the draft is accepted, or when you save the crop block with a species you looked up. A species the table already has, under whatever name it was found, is never added again.
- A draft is only shown. Nothing the AI drafts is recorded as a choice until you press save or confirm the block yourself.

When you change an early block, the blocks after it that depend on it are marked "An earlier step changed; please check this one" until you look at them again. Keeping the last version keeps its allocation and its numbers of rounds and blocks as they were, as long as the layout, the units, the count in the scale editor and the treatments stay the same.

## The catalog page

The **Catalog** page lists the proposals of the deployment, the ones waiting for confirmation first, each with its entry, its state (waiting, in effect, released, conflict, rejected, withdrawn), who proposed it, whether the AI drafted it, and who confirmed it and when. The link to the guide session is shown only to the proposer and to administrators. An administrator confirms or rejects a waiting proposal (a fresh sign-in is asked for), and the proposer or an administrator withdraws it with a reason. **Fill in a new entry yourself** proposes an entry without the guide. A conflict with the packaged catalog says whether the local entry is still in effect, and gives both definition digests in its technical details. The packaged entries are listed below, read only, so you can check for duplicates first.

## Without a model

When the deployment has no model for the guide, the page has no "Draft" button and no text about AI. After the question, every block you have not answered offers "Fill in yourself", and each editor offers the system's own options as before. The checks, the save button, the folded protocol form and the round step work the same way.

## See also

- [Run a research round](Run-a-Research-Round.md)
- [Variable catalog](Variable-Catalog.md)
- [Research methodology](Research-Methodology.md)
- [Configuration reference](Configuration-Reference.md)
- [HTTP, workbench and MCP interfaces](API-Reference.md)
