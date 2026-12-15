"""What a guided step offers to choose from. Options come from the system only (the catalog, a
checked crop table, fixed lists), never from a model. Pure: same input, same options, same order."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from growbridge.archive.models import Model
from growbridge.guide.crops import CROPS, Crop
from growbridge.guide.ncbi import TaxonHit
from growbridge.guide.steps import StepId
from growbridge.vocab.catalog import Catalog, Variable

DEFAULT_ANALYSIS: dict[str, Any] = {"max_missing_fraction": 0.2, "max_deviation_fraction": 0.1}
DEFAULT_EXPERIMENTAL_UNIT = "tent"


class Option(Model):
    id: str
    value: dict[str, Any]
    label_en: str
    label_zh: str


class StepOptions(Model):
    step: StepId
    options: tuple[Option, ...] = ()
    defaults: dict[str, Any] = {}


RANK_ZH = {"species": "种", "subspecies": "亚种", "varietas": "变种", "forma": "变型"}


def crop_label(hit: TaxonHit) -> str:
    return hit.common_name or hit.scientific_name


def taxon_option(hit: TaxonHit) -> Option:
    """An option for a taxon NCBI returned: its name, rank, id and GenBank division."""

    def label(rank: str) -> str:
        return f"{hit.scientific_name} · {rank} · {hit.curie} · {hit.genbank_division}"

    return Option(
        id=f"ncbi-{hit.taxid}",
        value={"crop": crop_label(hit), "crop_taxon": hit.curie},
        label_en=label(hit.rank),
        label_zh=label(RANK_ZH.get(hit.rank, hit.rank)),
    )


def crop_option(crop: Crop) -> Option:
    """The option for a crop of the table."""
    return Option(
        id=crop.key,
        value={"crop": crop.label_en, "crop_taxon": crop.taxon},
        label_en=crop.label_en,
        label_zh=crop.label_zh,
    )


def crop_of_taxon(taxon: str, crops: Sequence[Crop]) -> Crop | None:
    """The first crop of ``crops`` that is ``taxon``, whatever name it was found under."""
    return next((crop for crop in crops if crop.taxon == taxon), None)


def hit_options(hits: Sequence[TaxonHit], crops: Sequence[Crop]) -> tuple[Option, ...]:
    """The options for the taxa NCBI returned, in its order: the table's crop for a taxon the
    table has (a synonym or another spelling of it), so choosing it adds no second entry for the
    same taxon; otherwise the taxon itself. Each option once."""
    found: dict[str, Option] = {}
    for hit in hits:
        same = crop_of_taxon(hit.curie, crops)
        option = taxon_option(hit) if same is None else crop_option(same)
        found.setdefault(option.id, option)
    return tuple(found.values())


def _crop_options(crops: Sequence[Crop]) -> tuple[Option, ...]:
    return tuple(crop_option(c) for c in crops)


def _variable_options(catalog: Catalog, kinds: tuple[str, ...], shape: str) -> tuple[Option, ...]:
    def value(v: Variable) -> dict[str, Any]:
        if shape == "factor":
            return {"factor": v.id, "unit": v.unit}
        return {"variable": v.id, "kind": v.kind, "unit": v.unit}

    return tuple(
        Option(id=v.id, value=value(v), label_en=v.label_en, label_zh=v.label_zh)
        for v in catalog.variables
        if v.kind in kinds and not v.deprecated
    )


def _analysis_options() -> tuple[Option, ...]:
    return (
        Option(
            id="paired_block",
            value={"method": "paired_block"},
            label_en="Paired blocks",
            label_zh="配对区组",
        ),
        Option(
            id="two_group",
            value={"method": "two_group"},
            label_en="Two groups",
            label_zh="两组比较",
        ),
    )


def _scale_options() -> tuple[Option, ...]:
    return (
        Option(
            id="series",
            value={"layout": "series"},
            label_en="Run in series",
            label_zh="连续轮次",
        ),
        Option(
            id="tents",
            value={"layout": "tents"},
            label_en="Side by side in tents",
            label_zh="多帐篷并行",
        ),
    )


def _factor_in_every_treatment(value: Mapping[str, Any], answer: Mapping[str, Any]) -> bool:
    return all(value["factor"] in row.get("factors", {}) for row in answer["treatments"])


# Per step: whether a picked option's value is in the answer, so "from the list" stays true of it.
_IN_ANSWER: Mapping[str, Callable[[Mapping[str, Any], Mapping[str, Any]], bool]] = {
    "crop": lambda value, answer: (
        answer["crop"] == value["crop"] and answer["crop_taxon"] == value["crop_taxon"]
    ),
    "treatments": _factor_in_every_treatment,
    "measures": lambda value, answer: value["variable"] in answer["variables"],
    "analysis": lambda value, answer: answer["method"] == value["method"],
    "scale": lambda value, answer: answer["layout"] == value["layout"],
}


def option_in_answer(step: StepId, option: Option, answer: Mapping[str, Any]) -> bool:
    """Whether the value of ``option``, picked at ``step``, is in the parsed ``answer`` (as
    dumped): the same crop and species, a factor every treatment has, a listed variable, the same
    method or layout. A step that offers nothing has no option in any answer."""
    check = _IN_ANSWER.get(step)
    return check is not None and check(option.value, answer)


def options_for(
    step: StepId, catalog: Catalog, seed: int, crops: Sequence[Crop] = CROPS
) -> StepOptions:
    if step == "crop":
        return StepOptions(step=step, options=_crop_options(crops))
    if step == "treatments":
        return StepOptions(step=step, options=_variable_options(catalog, ("factor",), "factor"))
    if step == "measures":
        return StepOptions(
            step=step, options=_variable_options(catalog, ("sensor", "manual"), "measure")
        )
    if step == "analysis":
        return StepOptions(step=step, options=_analysis_options(), defaults=dict(DEFAULT_ANALYSIS))
    if step == "scale":
        defaults = {"randomization_seed": seed, "experimental_unit": DEFAULT_EXPERIMENTAL_UNIT}
        return StepOptions(step=step, options=_scale_options(), defaults=defaults)
    return StepOptions(step=step)
