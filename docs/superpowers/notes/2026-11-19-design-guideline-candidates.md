# Experimental-design guideline candidates for the planner

Lookup date: 2026-11-19. Only the confirmed rows (see [Decisions](#decisions-2026-11-19))
are sources of the planner's design rulebook.

## Decisions (2026-11-19)

The recommended picks were adopted on 2026-11-19:

- Yes: rows 1, 2, 3, 4, 5, 6, 7, 9 and 11, with the role given in each row.
- No: row 8 (row 7 covers it).
- Row 10 (greenhouse guidelines), my call from the project's scope: **no** for now. DiAGRI runs in grow
  tents under electric light only (architecture §1), which behave like small growth rooms or chambers, so
  row 9 applies. In the code, "greenhouse" is the name of the multi-user lock unit
  (`workbench/greenhouses.py`), not a sunlit greenhouse. Revisit if a sunlit greenhouse is ever used.
- Row 12 (pot size), my call: **yes, as Lookup**, behind a design check that pot volume is equal across
  treatments and recorded. Crop-specific pot advice still belongs with crop-condition evidence cards.

## Purpose

Without a reference, the planner's designs can differ a lot from run to run and from what a statistician
would do. The plan is a fixed rulebook: numbered rules, written in our own words, each citing a source
from this list with page or section. The planner gets the whole rulebook on every design task, and the
rules that code can check go into `check_experimental_design`. The repository is public, so no source
text is copied into it; rules are paraphrases with locators.

## How to answer

Reply with each numbered row and yes or no, for example: `1 yes, 2 no, 7 yes`.

- "Role" says how I would use the source. **Rules**: distil numbered rules from it. **Lookup**: a long
  reference the rules point to for depth, not distilled whole.
- "My pick" is my recommendation only.
- "Access" is what I checked on 2026-11-19. To distil rules with page numbers someone has to read the full
  text; sources marked *not checked* need a library copy.
- Items under "Considered, not proposed" have no number. Name one if you want it promoted.

## What each source would govern in DiAGRI

| DiAGRI design decision (architecture §6.3, §6.5) | Rows |
|---|---|
| Experimental unit; a tent-level factor makes the tent the unit (pseudoreplication) | 1, 3, 4, 5 |
| Rounds as replicates; blocks over time; one tent reused across rounds | 1, 4, 5 |
| Pilot round to test for a tent or chamber effect | 6 |
| Pot positions: randomisation, rotation, edge effects | 4, 7, 8 |
| Sample size and detectable difference | 1, 2 |
| Where and how to measure environment; units to report | 9, 10 |
| Freezing the confirmatory analysis; exploratory vs confirmatory | 11 |
| Pot volume as a hidden factor | 12 |

## Candidates

All DOIs were resolved on Crossref on 2026-11-19 (title, authors, volume and pages match). Descriptions
come from abstracts, publisher pages or later papers citing the source, not from a full read; the full
text is read when rules are distilled.

### General design principles

| # | Source | Covers | Role | Access | My pick |
|---|---|---|---|---|---|
| 1 | Casler MD (2015). Fundamentals of experimental design: guidelines for designing successful experiments. *Agronomy Journal* 107(2):692–705. doi:10.2134/agronj2013.0114 | Replication, randomisation and blocking for agricultural experiments; written as practical guidance | Rules | not checked | yes |
| 2 | Mead R, Gilmour SG, Mead A (2012). *Statistical Principles for the Design of Experiments: Applications to Real Experiments.* Cambridge University Press. doi:10.1017/CBO9781139020879 | Full textbook (586 pp.), revision of R. Mead's *Design of Experiments*; treatment structure, blocking, sample size | Lookup | book, paid | yes |
| 3 | Hurlbert SH (1984). Pseudoreplication and the design of ecological field experiments. *Ecological Monographs* 54(2):187–211. doi:10.2307/1942661 | Defines pseudoreplication; already cited in architecture §6.3 | Rules | not checked | yes |

### Growth chambers and controlled environments

| # | Source | Covers | Role | Access | My pick |
|---|---|---|---|---|---|
| 4 | ASA, CSSA, SSSA. *Crop Science* Controlled Environment Research Guidelines. Adopted January 2008, revised March 2024. [sciencesocieties.org](https://sciencesocieties.org/publications/journals/author-resources/cs-instructions/controlled-environment-research) | A journal's requirements for chamber studies: when the chamber is the experimental unit, replication across chambers, moving pots, repeated runs | Rules | free web page | yes |
| 5 | Potvin C, Tardif S (1988). Sources of variability and experimental designs in growth chambers. *Functional Ecology* 2(1):123–130. doi:10.2307/2389472 | Variation within a chamber over time, between chambers and their interaction (as described by citing papers) | Rules | not checked | yes |
| 6 | Porter AS, Evans-Fitz.Gerald C, McElwain JC, Yiotis C, Elliott-Kingston C (2015). How well do you know your growth chambers? Testing for chamber effect using plant traits. *Plant Methods* 11:44. doi:10.1186/s13007-015-0088-0 | Chamber effect in 4 of 8 chambers; recommends a pilot study in one's own chambers; already cited in architecture §6.3 | Rules | open access | yes |
| 7 | Hammer PA, Hopper DA (1997). Experimental design. Chapter 13 in Langhans RW, Tibbitts TW (eds), *Plant Growth Chamber Handbook*. Iowa Agriculture and Home Economics Experiment Station Special Report 99; North Central Regional Research Publication 340 | Design for growth-chamber studies, by the committee that wrote the chamber guidelines | Rules | free PDF on [controlledenvironments.org](https://www.controlledenvironments.org/growth-chamber-handbook) | yes |
| 8 | Hammer PA, Langhans RW (1972). Experimental design considerations for growth chamber studies. *HortScience* 7(5):481–483. doi:10.21273/HORTSCI.7.5.481 | Physical and biological variation inside one chamber; designs to improve precision | Lookup | not checked | no: row 7 is the same first author's later and fuller treatment |

### Measuring and reporting the environment

| # | Source | Covers | Role | Access | My pick |
|---|---|---|---|---|---|
| 9 | International Committee for Controlled Environment Guidelines (ICCEG) (2004). Minimum guidelines for measuring and reporting environmental parameters for experiments on plants in growth rooms and chambers. Brochure, March 2004, condensed from ANSI/ASAE EP411.4 (2002) | What to measure, where, how often and in which units | Rules | free on [controlledenvironments.org](https://www.controlledenvironments.org/) | yes |
| 10 | Both AJ, Benjamin L, Franklin J, Holroyd G, Incoll LD, Lefsrud MG, Pitkin G (2015). Guidelines for measuring and reporting environmental parameters for experiments in greenhouses. *Plant Methods* 11:43. doi:10.1186/s13007-015-0083-5 | The ICCEG guidelines for greenhouses: radiation, temperature, gases, water, nutrients, structure and control | Rules | open access (PMC4567830) | *conditional*: yes if greenhouse experiments are in scope |

### Analysis plan

| # | Source | Covers | Role | Access | My pick |
|---|---|---|---|---|---|
| 11 | Nosek BA, Ebersole CR, DeHaven AC, Mellor DT (2018). The preregistration revolution. *PNAS* 115(11):2600–2606. doi:10.1073/pnas.1708274114 | Separating confirmatory from exploratory analysis; already cited in architecture §9.1 | Rules | not checked | yes |

### Growing conditions that confound a design

| # | Source | Covers | Role | Access | My pick |
|---|---|---|---|---|---|
| 12 | Poorter H, Bühler J, van Dusschoten D, Climent J, Postma JA (2012). Pot size matters: a meta-analysis of the effects of rooting volume on plant growth. *Functional Plant Biology* 39(11):839–850. doi:10.1071/FP12049 | Doubling pot volume raised biomass about 43% on average; suggests keeping biomass under about 1 g per litre of pot | Lookup | not checked | *conditional*: yes as a design check; it is a growing condition, so it may belong with crop-condition evidence cards instead |

## Considered, not proposed

- **MIAPPE** (Minimum Information About a Plant Phenotyping Experiment): a reporting standard for metadata,
  not design guidance; `export_miappe` was retired in favour of the training-dataset export.

## Sources consulted

- Crossref REST API (`api.crossref.org/works`), 2026-11-19, for every DOI above.
- Publisher and committee pages: sciencesocieties.org (row 4), controlledenvironments.org (rows 7, 9),
  PMC (rows 6, 10), publish.csiro.au (row 12).
