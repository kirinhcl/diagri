"""A small valid rulebook text and its loaded forms, shared by the rulebook tests."""

from growbridge.planning.rulebook import load_rulebook

VALID_TEXT = """\
version = 1

[[source]]
id = "S04"
citation = "A. Author. A book on experimental design. Publisher, 2000."
role = "rules"

[[source]]
id = "S06"
citation = "B. Author. A lookup table. Publisher, 2010."
url = "https://example.org/table"
role = "lookup"

[[rule]]
id = "R-001"
layer = "protocol"
enforcement = "code"
text_en = "Every experiment names a control."
text_zh = "每个实验都要指定对照。"
checked_by = ["missing_control"]
sources = [{ source = "S04", locator = "ch. 2" }]

[[rule]]
id = "R-002"
layer = "run_sheet"
enforcement = "review"
text_en = "Randomize the placement of units."
text_zh = "随机安排单元位置。"
sources = [{ source = "S04", locator = "ch. 3" }, { source = "S06", locator = "table 1" }]

[[rule]]
id = "R-003"
layer = "run_sheet"
enforcement = "guidance"
text_en = "Label every tray before the run."
text_zh = "试验前给每个托盘贴标签。"
sources = [{ source = "S06", locator = "table 2" }]
"""


def replaced(text: str, rule_id: str, by: str) -> str:
    """``text`` with ``replaced_by = by`` added to the rule ``rule_id``."""
    marker = f'id = "{rule_id}"\n'
    assert text.count(marker) == 1, rule_id
    return text.replace(marker, f'{marker}replaced_by = "{by}"\n')


BOOK = load_rulebook(VALID_TEXT)
REPLACED = load_rulebook(replaced(VALID_TEXT, "R-001", by="R-003"))
