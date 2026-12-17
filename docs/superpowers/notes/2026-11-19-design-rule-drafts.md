# Design rule drafts, first batch

Drafted 2026-11-19 from candidate rows 4, 6, 7 and 9 of
`2026-11-19-design-guideline-candidates.md`. Nothing here is used until every row is answered (see
[Decisions](#decisions)). The rows were answered on 2026-11-20.

## Purpose

The planner gets the design rulebook on every design task (spec §6). This note proposes the first rules,
distilled from the four candidate sources that are free to read in full. Each rule is written in our own
words (the repository is public, so no source text is quoted), names its layer and how it is enforced,
and points to the exact section, table or figure it comes from. It also proposes which of the six existing
protocol finding codes each rule backs (spec §5.4 step 5).

Enforcement follows spec §7: **code** only where an existing finding code already checks the rule (its group
name is in `checked_by`); **review** where a person can tick it by eye from the protocol, the run sheet or
the tent; **guidance** where only the planner can act on it.

## How to answer

Reply with each numbered row and yes, no or edit, for example: `1 yes, 2 no, 3 edit: <new wording>`.

- Rows 1–15 are rules. An edit can change any field, including layer or enforcement.
- Rows M1–M6 are the proposed mapping of the six protocol codes to rules; answer them the same way.
- Rule ids are provisional until the rulebook is published.
- Items under "Considered, not drafted" have no number. Name one if you want it drafted.

## Sources

| Id | Citation (from the candidates note) | URL | Read |
|---|---|---|---|
| S04 | ASA, CSSA, SSSA. *Crop Science* Controlled Environment Research Guidelines. Adopted January 2008, revised March 2024. | https://sciencesocieties.org/publications/journals/author-resources/cs-instructions/controlled-environment-research | Full text of the web page: "Experimental Design Issue" (Limitations of CES research; Repeating experiments and replicating treatments; Quality assurance) and "Monitoring and Control Systems" (introduction; Temperature; Light; Humidity; Carbon Dioxide, each with its measurement and reporting part). No page numbers; locators give headings and paragraph numbers. |
| S06 | Porter AS, Evans-Fitz.Gerald C, McElwain JC, Yiotis C, Elliott-Kingston C (2015). How well do you know your growth chambers? Testing for chamber effect using plant traits. *Plant Methods* 11:44. doi:10.1186/s13007-015-0088-0 | https://pmc.ncbi.nlm.nih.gov/articles/PMC4578792/ | Full text: Abstract, Background, Results and discussion (with its three subsections), Conclusions, Methods, Table 1 and figure captions. Online article without page numbers; locators give sections and paragraph numbers. |
| S07 | Hammer PA, Hopper DA (1997). Experimental design. Chapter 13 in Langhans RW, Tibbitts TW (eds), *Plant Growth Chamber Handbook*. Iowa Agriculture and Home Economics Experiment Station Special Report 99; North Central Regional Research Publication 340 | https://www.controlledenvironments.org/wp-content/uploads/sites/6/2017/06/Ch13.pdf (linked from https://www.controlledenvironments.org/growth-chamber-handbook) | Full chapter, from the PDF's text layer (a scan with OCR; the two columns come out interleaved and the figure tables are partly garbled, but every section reads through). Printed page numbers cannot be told apart reliably in that layer, so locators give section headings (Introduction; Standard Conditions; Variable Environmental Conditions; Common Experimental Problems; Randomization; Blocking; Replication; Conclusions; Example Designs and Analysis) and figure numbers (Figs. 1–5). |
| S09 | International Committee for Controlled Environment Guidelines (ICCEG) (2004). Minimum guidelines for measuring and reporting environmental parameters for experiments on plants in growth rooms and chambers. Brochure, March 2004, condensed from ANSI/ASAE EP411.4 (2002) | https://www.controlledenvironments.org/wp-content/uploads/sites/6/2017/06/Minimum-Guidelines-Brochure-version-A4.pdf (linked from https://www.controlledenvironments.org/minimum-guidelines-for-measuring-and-reporting-environmental-parameters-for-experiments-on-plants-in-growth-rooms-and-chambers/) | Full brochure, A4 version, both sides: Introduction; "Additional considerations" (Radiation, Temperature, Atmospheric moisture, Carbon dioxide, Experimental design issues, example report); the minimum guidelines table with footnotes 1–3. A folded single sheet without page numbers; locators give the panel heading, bullet, or table row and column. |

## Rules

### 1 · R-001 Name the experimental unit

- **id:** R-001
- **layer:** protocol
- **enforcement:** review
- **text_en:** Fix the experimental unit first. When a treatment is set through the tent controller (light, exhaust, fan or pump), one tent in one round is a single unit and its pots are repeated measurements of it. Set experimental_unit to match and base the analysis method on unit-level values (pot mean per tent-round, or pots nested in units), never on pots as independent replicates.
- **text_zh:** 先定实验单位。处理通过帐篷控制器（灯、排风、风扇或水泵）设定时，一顶帐篷在一轮中就是一个实验单位，里面的各盆只是对这个单位的重复测量。协议的 experimental_unit 要与此一致，分析方法要基于单位层面的值（每顶帐篷每轮的盆均值，或把盆嵌套在单位内的模型），不能把盆当作独立重复。
- **sources:** S04 "Experimental Design Issue" › "Repeating experiments and replicating treatments", paras. 1, 2 and 4; S07 "Variable Environmental Conditions", para. 2; S07 "Replication", para. 1; S06 "Background", para. 4.
- **why for DiAGRI:** AC5 settings act on the whole tent (architecture §6.3). The code counts units as (round, tent), but nothing checks that `experimental_unit` and `analysis.method` say the same, so a person does.

### 2 · R-002 Two units per treatment at least

- **id:** R-002
- **layer:** protocol
- **enforcement:** code
- **checked_by:** `no_replication`
- **text_en:** Give every treatment, the control included, at least two independent units: more tents in the same round, or the same tent in more rounds. Extra pots in one tent-round add no replication, and a single round with one tent per treatment cannot separate the treatment from the tent.
- **text_zh:** 每个处理（包括对照）至少要有两个独立单位：同一轮里多用几顶帐篷，或同一顶帐篷多做几轮。同一帐篷同一轮里多放几盆不增加重复；只做一轮、两顶帐篷各施一个处理，无法区分处理效应和帐篷效应。
- **sources:** S04 "Experimental Design Issue" › "Repeating experiments and replicating treatments", paras. 2 and 4; S07 "Variable Environmental Conditions", paras. 2–3; S07 "Conclusions"; S07 "Example Designs and Analysis", Fig. 5 and its ANOVA table; S06 "Background", para. 4; S09 "Additional considerations" › "Experimental design issues", bullet 1.
- **why for DiAGRI:** `no_replication` already counts distinct (round, tent) units per treatment and blocks when any treatment has fewer than two.

### 3 · R-003 Count the error degrees of freedom

- **id:** R-003
- **layer:** protocol
- **enforcement:** guidance
- **text_en:** Before fixing the number of rounds, count the degrees of freedom left for unit-level error after the round (block), tent and treatment terms are removed. If none remain, the treatment cannot be tested however many pots there are; add rounds or tents until some remain, and state the count in the analysis plan.
- **text_zh:** 确定轮数之前，先算出扣除轮次（区组）、帐篷和处理各项之后，单位层面误差还剩几个自由度。若为零，无论有多少盆都无法检验处理效应，应增加轮次或帐篷直到有剩余，并在分析计划里写明这个数。
- **sources:** S07 "Example Designs and Analysis", Fig. 4 and Fig. 5 with their ANOVA tables (no error term left for the chamber-level factor); S07 "Replication", impact (3) on the precision of the error variance.
- **why for DiAGRI:** two units per treatment is necessary, not enough: two tents over two rounds with treatments swapped passes `no_replication` yet leaves no error term for the treatment, which is the case of S07 Fig. 4.

### 4 · R-004 Balanced blocks

- **id:** R-004
- **layer:** protocol
- **enforcement:** code
- **checked_by:** `unbalanced_block`
- **text_en:** Every block must contain each treatment equally often, normally once. In a single-tent series a block is a set of consecutive rounds; with several tents each round is a block.
- **text_zh:** 每个区组里，各处理出现的次数必须相同，通常各一次。单帐篷系列中，区组是相邻的若干轮；多帐篷时，一轮就是一个区组。
- **sources:** S07 "Blocking", paragraph on assigning treatments within blocks (complete and balanced blocks); S07 "Example Designs and Analysis", Figs. 2 and 3 (time periods as blocks).
- **why for DiAGRI:** `unbalanced_block` flags any block in which treatments appear unequally often; `randomize_series` and `randomize_tents` build balanced blocks.

### 5 · R-005 Block over time, never run treatments in stretches

- **id:** R-005
- **layer:** protocol
- **enforcement:** code
- **checked_by:** `confounded_with_time`
- **text_en:** Do not run all rounds of one treatment and then all rounds of another. Conditions drift between rounds (lamp ageing, sensor drift, season), so group consecutive rounds into blocks that each hold every treatment; the drift then falls into the block term rather than into the treatment comparison.
- **text_zh:** 不要先把一个处理的轮次全部做完再做另一个处理。轮与轮之间条件会漂移（灯具老化、传感器漂移、季节），所以要把相邻轮次组成区组，每个区组都包含全部处理，让漂移落在区组项里，而不是混进处理比较。
- **sources:** S07 "Common Experimental Problems" (variation among runs in the same chamber over time; blocking over trials); S07 "Blocking", paragraph on confounding (treatments must not be confounded with a source of heterogeneity); S06 "Background", para. 2 (lamp decay and sensor drift during long experiments); S09 "Additional considerations" › "Radiation", bullet 1.
- **why for DiAGRI:** in a single-tent series rounds are the only replication, so drift over time is the main nuisance; `confounded_with_time` flags allocations in which each treatment fills one unbroken stretch of rounds.

### 6 · R-006 Allocate by the seeded randomizer only

- **id:** R-006
- **layer:** protocol
- **enforcement:** code
- **checked_by:** `seed_mismatch`
- **text_en:** Let the seeded randomizer decide which treatment each round or tent receives, with a separate draw within every block, and record the seed. Do not order rounds by hand or for convenience, and do not hand-match groups on plant size; hand-made assignment can mask real effects and bias the comparison.
- **text_zh:** 每轮或每顶帐篷分到哪个处理，由带种子的随机化程序决定，每个区组内单独抽取，并登记种子。不要手工排顺序、图方便排，也不要为了让各组植株大小相近而人工搭配；人工平衡的分配会掩盖真实差异，使比较产生偏差。
- **sources:** S07 "Randomization" (assignment by a chance device; the two costs of balancing groups by hand; haphazard is not random); S07 "Blocking", paragraph requiring a separate randomization within each block; S07 "Example Designs and Analysis", text to Fig. 2 (temperatures allocated to runs at random).
- **why for DiAGRI:** `seed_mismatch` (a hint, not blocking) flags allocations that cannot be regenerated from the recorded seed, which is what a hand-edited order looks like.

### 7 · R-007 Several tents: tent and round are both nuisance factors

- **id:** R-007
- **layer:** protocol
- **enforcement:** guidance
- **text_en:** With two or more tents, treat tent and round as two separate nuisance sources: aim for each treatment to occupy each tent equally often over the series (a Latin rectangle) and keep both tent and round as terms in the analysis. If a treatment is tied to one tent (e.g. its fixture), state in the protocol that it is confounded with that tent and repeat it over rounds.
- **text_zh:** 有两顶及以上帐篷时，把帐篷和轮次当作两个独立的干扰来源：尽量让每个处理在整个系列里在每顶帐篷出现同样多次（拉丁矩形），并在分析中保留帐篷和轮次两项。若某个处理只能在一顶帐篷里做（例如灯具固定），要在协议里写明它与帐篷混杂，并跨轮重复。
- **sources:** S07 "Blocking", paragraphs on two-way elimination of heterogeneity (Latin square and Latin rectangle, chambers by time periods); S07 "Example Designs and Analysis", Fig. 3 and the paragraph on confounding that cannot be avoided (lamp fixtures); S04 "Experimental Design Issue" › "Repeating experiments and replicating treatments", para. 2 (more chambers or a Latin square).
- **why for DiAGRI:** guidance, not review, because `randomize_tents` shuffles treatments over tents independently in each round, so tent balance is not guaranteed and the planner cannot fix it by hand without tripping `seed_mismatch`; a balanced multi-tent randomizer may be worth a later change.

### 8 · R-008 Pilot round before comparing tents

- **id:** R-008
- **layer:** protocol
- **enforcement:** guidance
- **text_en:** Before the first confirmatory series that compares tents, and after a tent is repaired or re-equipped, run a pilot round with identical settings in every tent and compare a quick whole-plant trait. If a tent differs, look for a fault (sensor, fan, lamp), fix it and repeat the pilot; a difference with no fault found calls for more units.
- **text_zh:** 第一次跨帐篷比较的确认性系列之前，以及某顶帐篷维修或更换设备之后，先做一轮先导：所有帐篷用相同设定，比较一个能快速测量的整株性状。若某顶帐篷不同，先查故障（传感器、风扇、灯具），修好后重做先导；查不出原因的差异，要用更多实验单位来应对。
- **sources:** S06 "Background", para. 5 (pilot in one's own chambers before experimenting); S06 "Results and discussion" › "Recommendations for detecting resolvable and unresolved chamber effects", para. 2; S06 "Conclusions"; S06 Fig. 3 (stepwise detection); S06 Abstract (effects found in four of eight nominally identical chambers).
- **why for DiAGRI:** applies once a second tent is in use; with one tent every round shares the same tent, so a between-tent pilot is impossible and the tent effect is common to all rounds (S07 "Example Designs and Analysis", text to Fig. 2).

### 9 · R-009 Record the minimum environment

- **id:** R-009
- **layer:** protocol
- **enforcement:** review
- **text_en:** List in the protocol's variables the minimum environment record: canopy air temperature, humidity (RH or VPD), PPFD, photoperiod (plus daily light integral if light ramps), CO2 when a sensor is present or CO2 is studied, and water added. Temperature and light belong in every study; humidity matters most for growth and water-use questions.
- **text_zh:** 协议的 variables 要包含最低限度的环境记录：冠层处的气温和湿度（相对湿度或 VPD）、PPFD、光周期（光照渐变时加日累积光量 DLI）、有 CO2 传感器或研究 CO2 时的 CO2，以及浇水量。温度和光照任何研究都需要；湿度对生长和水分利用类问题最重要。
- **sources:** S09 minimum guidelines table, rows Radiation (PAR, photoperiod), Temperature (air), Atmospheric moisture (VPD, RH), Carbon dioxide, Watering; S09 table footnote 2 (integral when light is ramped) and footnote 3 (CO2 when records exist or it is studied); S04 "Monitoring and Control Systems", para. 3.
- **why for DiAGRI:** `variables` is the only protocol field that says what is measured, and a reviewer can read it against this list.

### 10 · R-010 Same non-treatment conditions in every round

- **id:** R-010
- **layer:** run_sheet
- **enforcement:** review
- **text_en:** Keep every non-treatment condition the same across tents and rounds of a series: pot size and substrate, watering amount and timing, photoperiod and climate targets. Record them at the start of each round so the rounds can be shown to be comparable.
- **text_zh:** 同一系列中，所有非处理条件在各帐篷、各轮之间保持一致：盆的大小和基质、浇水量和时间、光周期、气候目标值。每轮开始时记录这些条件，以便证明各轮可比。
- **sources:** S07 "Standard Conditions", para. 1 (measuring the environment so runs at different times or in different chambers can be compared); S09 "Additional considerations" › "Experimental design issues", bullet 3; S09 minimum guidelines table, rows Substrate and Watering.
- **why for DiAGRI:** across rounds, anything else that changes is mixed into the treatment effect; the reviewer compares this stage's run sheet with the same stage in earlier rounds, and checks pots and substrate in the tent (no field for them yet, spec §14).

### 11 · R-011 Pot positions

- **id:** R-011
- **layer:** run_sheet
- **enforcement:** review
- **text_en:** Pot positions: either re-draw all positions at random at least weekly, or use fixed position blocks placed identically every round and entered in the analysis. Either way keep measured plants off the tent walls; fill edge spots with spare plants that are not measured.
- **text_zh:** 盆位：要么每周至少一次把全部盆位重新随机排列，要么设固定的位置区组，每轮放在同样位置并纳入分析。两种做法都要让被测植株远离帐篷边壁，边缘位置放不测量的备用植株。
- **sources:** S04 "Monitoring and Control Systems", para. 2; S06 "Results and discussion" › "Recommendations for detecting resolvable and unresolved chamber effects", para. 2 (random placement and rotation within a chamber); S07 "Blocking", paragraph on guard plants left unmeasured; S07 "Example Designs and Analysis", text to Fig. 2 (blocks in the same position in every run).
- **why for DiAGRI:** the run sheet has no field for pot positions or rotation (spec §7, §14), so this is checked in the tent; the two options reconcile S04 (move pots) with S07 (fixed position blocks).

### 12 · R-012 Climate probe position and logging interval

- **id:** R-012
- **layer:** run_sheet
- **enforcement:** review
- **text_en:** Mount the controller's air temperature and humidity probe level with the uppermost leaves, roughly mid-tent, raise it as plants grow, and give that position in feedback rules. Keep the sampling interval at one hour or less so both the lit and the dark part of each day have readings and CO2, if logged, is read hourly or more often.
- **text_zh:** 控制器的气温和湿度探头放在冠层顶部、生长区中部附近，植株长高后随之上移，并把这个位置写进反馈规则。采样间隔不超过一小时，保证每个光期和暗期都有读数，记录 CO2 时也至少每小时一个读数。
- **sources:** S09 minimum guidelines table, rows Temperature (air), Atmospheric moisture and Carbon dioxide, columns "Where to measure" and "When to measure"; S04 "Monitoring and Control Systems" › "Temperature" and › "Humidity", each in its measurement and reporting part.
- **why for DiAGRI:** `FeedbackRule.position` holds the probe position and `sampling.interval_seconds` is on the run sheet; the `sampling` code only checks that the interval is positive and not longer than the maximum gap.

### 13 · R-013 Light levels from a local PPFD reading

- **id:** R-013
- **layer:** run_sheet
- **enforcement:** code
- **checked_by:** `uncalibrated`
- **text_en:** A light level meant to give a target PPFD must rest on a PPFD reading taken in this tent at canopy height, not on the dimmer percentage, a fixture rating or another setup's figure. Light set points whose evidence lacks such a local reading count as uncalibrated.
- **text_zh:** 用来达到目标 PPFD 的灯光档位，必须依据在本帐篷冠层高度实测的 PPFD，而不是调光百分比、灯具标称值或别处装置的数字。证据里没有这种本机实测的灯光设定值，视为未校准。
- **sources:** S04 "Monitoring and Control Systems", para. 1 (displayed values can differ from actual conditions); S04 "Monitoring and Control Systems" › "Light", measurement and reporting part, "Growth chambers" paragraph; S09 minimum guidelines table, row Radiation (PAR) and footnote 2.
- **why for DiAGRI:** architecture §6.2 converts literature PPFD to lamp settings through local readings; `check_evidence` raises `uncalibrated` for set points whose evidence card is marked uncalibrated. It trusts the card's flag (default true) and does not itself confirm that a reading exists.

### 14 · R-014 PPFD measurement schedule

- **id:** R-014
- **layer:** run_sheet
- **enforcement:** review
- **text_en:** Measure PPFD (400-700 nm) at several canopy-height positions at the start and end of each round and at least every two weeks between, once the lights have been on for an hour or more. Record mean and SD, the sensor, lamp model and lamp height. Lamp output falls with use, so do not carry readings over from earlier rounds.
- **text_zh:** 每轮开始和结束时，以及中间至少每两周一次，在冠层高度的多个位置测量 PPFD（400–700 nm），测量时间不早于开灯后一小时。记录均值和标准差、所用传感器、灯具型号和灯高。灯具输出会随使用时间下降，不要沿用前几轮的读数。
- **sources:** S09 minimum guidelines table, row Radiation (PAR), all columns; S09 "Additional considerations" › "Radiation", bullets 1–3; S04 "Monitoring and Control Systems" › "Light", measurement and reporting part, "Growth chambers" paragraph; S07 "Standard Conditions", para. 1 (light decay in long studies).
- **why for DiAGRI:** the light channel is a dimmer level, not a PPFD, and manual tasks recur daily at a fixed time, so a fortnightly reading cannot be scheduled exactly; the reviewer checks that the readings exist. S04 asks for monthly readings in long runs and S09 every two weeks; the draft takes the stricter.

### 15 · R-015 Check the controller's sensors independently

- **id:** R-015
- **layer:** run_sheet
- **enforcement:** review
- **text_en:** Before each round, compare the controller's temperature and humidity readings, and any CO2 or PPFD sensor, with an independent calibrated instrument at the same spot; note the date and offsets. The controller's own display can be off through drift or placement; with a large offset, fix or recalibrate before the round starts.
- **text_zh:** 每轮开始前，在同一位置用独立且经过校准的仪器核对控制器的温度、湿度读数，以及任何 CO2 或 PPFD 传感器，记下日期和偏差。控制器自身的显示可能因漂移或安放位置而失准；偏差较大时，先修正或重新校准再开始本轮。
- **sources:** S04 "Monitoring and Control Systems", paras. 1 and 3; S06 "Conclusions" (independent sensors used regularly to catch drift in built-in ones); S09 "Introduction" (regular calibration of all sensors).
- **why for DiAGRI:** feedback rules move the exhaust and fan on the AC5 readings, so a drifted probe changes the treatment itself, not only the record.

### Totals

15 rules: protocol 9 (code 4, review 2, guidance 3), run_sheet 6 (code 1, review 5). All `text_en` together:
4536 characters (limit 6000); the longest `text_en` is 374 characters and the longest `text_zh` 145 (limit
400 each).

## Mapping of the six protocol finding codes

| # | Finding code | Backed by | Basis |
|---|---|---|---|
| M1 | `unknown_treatment` | unmapped until rows 1, 3, 5, 11 are read | None of S04, S06, S07, S09 speaks to allocations naming an undefined treatment; it is a consistency check on the protocol itself. |
| M2 | `missing_control` | unmapped until rows 1, 3, 5, 11 are read | S07 "Standard Conditions" mentions untreated plants only as a way to confirm chamber settings when experiments are repeated, not as a comparison arm, so it does not back this code. |
| M3 | `no_replication` | R-002 | S04, S06, S07 and S09 all treat one chamber (tent) under one setting as one unit and require more chambers or repeats over time. |
| M4 | `unbalanced_block` | R-004 | S07 "Blocking": every treatment equally often in every block. |
| M5 | `confounded_with_time` | R-005 | S07 "Common Experimental Problems" and "Blocking"; S06 "Background", para. 2. |
| M6 | `seed_mismatch` | R-006 | S07 "Randomization" and "Blocking". |

R-013 also carries a code (`uncalibrated`), but it is a run-sheet code, not one of the six.

## Decisions

**2026-11-20.** Every row was adopted as drafted:

- R-001 to R-015: confirmed with the layer, enforcement, text and sources shown above. They go into
  rulebook version 2 in this order.
- M1 `unknown_treatment` and M2 `missing_control`: stay unmapped until candidate rows 1, 3, 5 and 11 are
  read.
- M3 to M6: confirmed. `no_replication` is backed by R-002, `unbalanced_block` by R-004,
  `confounded_with_time` by R-005 and `seed_mismatch` by R-006.
- R-013 keeps the run-sheet code `uncalibrated`. The check is looser than the rule (known when the row
  was answered): an evidence card counts as calibrated unless it is marked otherwise, so only
  cards marked uncalibrated are caught.

## Considered, not drafted

- **Pot size limits growth stage and field claims** (S04 "Limitations of CES research"): small pots restrict
  roots, so conclusions should stay with young plants and not be carried to the field. A growing-condition
  caution, not a design check; revisit with candidate row 12 (pot size, Lookup). Equal pots across
  treatments is already in R-010.
- **Pot studies in uncontrolled environments** (same S04 section): not DiAGRI's setting.
- **Greenhouse radiation measurement** (S04 "Light", "Greenhouses" paragraph): candidate row 10 is out of
  scope.
- **Describing the tent in reports** (S04 "Quality assurance"; S09 table, row Room or chamber properties):
  make, model, inside dimensions, maximum plant height, lamp type, barrier under lamps, air flow direction.
  A one-off record of the tent; it belongs in the device record or the report, not the protocol or the run
  sheet.
- **Reporting light and dark periods separately, with SD, skipping the first hour after a switch** (S04
  "Temperature" and "Humidity" measurement parts; S09 table): work for the report and summary code, not the
  planner.
- **Air exchange rate and room location when CO2 is not studied** (S04 "Carbon Dioxide" measurement part):
  DiAGRI does not measure air exchange; could become a reporting item.
- **Air velocity once per experiment** (S09 table, row Air velocity, footnote 3): only when records exist;
  there is no anemometer in the setup.
- **Liquid-culture pH, EC, solution temperature and nutrient solution** (S09 table): only if hydroponics is
  used.
- **Spectrum and red to far-red ratio, leaf versus air temperature, swings of on-off control** (S04 "Light"
  and "Temperature"; S09 "Additional considerations"): cautions for interpreting results, no design action.
- **Moving plants between tents to smooth out tent effects** (S09 "Experimental design issues", bullet 2):
  S06 ("Recommendations…", para. 2) advises against it where possible because it hides which chamber caused
  an effect and widens the spread; in DiAGRI, moving pots between tents with different settings would also
  mix treatments. Left to the researcher.
- **Standard or check plants to confirm settings when experiments are repeated** (S07 "Standard
  Conditions", para. 2): in a single tent every plant gets the treatment; revisit with several tents.
- **Aiming at about 30 error degrees of freedom** (S07 "Replication"): out of reach at tent level; R-003
  asks only for a non-zero count stated in the plan.
- **Incomplete block designs need a statistician** (S07 "Blocking"): DiAGRI's randomizers build only
  complete blocks.
- **Blocks shaped along measured light contours** (S07 "Blocking"): overlaps architecture §6.3 (position or
  measured PPFD as block or covariate) and R-011; could become its own guidance rule later.
- **Treatments applied per pot inside one tent** (S07 Fig. 1): would make the pot the unit, but the run
  sheet cannot express a per-pot treatment yet.
- **Species-specific trait ranking for detecting chamber effects** (S06 "Recommendations…", para. 1: fresh
  weight, flower count, carbon isotopes in *Vicia faba*): kept generic in R-008.
- **Physical randomization devices** (S07 "Randomization": discs, cards, tables, dice): replaced by the
  seeded program.
- **Consult a statistician at the planning stage** (S07 "Conclusions"; "Example Designs and Analysis"): not
  something the planner can act on alone; the researcher's review covers it.
