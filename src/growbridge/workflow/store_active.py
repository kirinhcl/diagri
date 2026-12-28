"""SQL of the workflow store that says which stage is under way and which was started last.

Re-exported from ``growbridge.workflow.store``; import from there.
"""

from growbridge.workflow.states import StageState

S = StageState

# A stage under way, as SQL over ``wf_stages s``: a restart puts waiting drafts into recovery
# check too, and those hold no rights; one whose prior state is unknown counts as under way.
UNDER_WAY = (
    f"(s.state IN ('{S.RUNNING.value}', '{S.PAUSED.value}', '{S.MANUAL.value}') OR"
    f" (s.state = '{S.RECOVERY_CHECK.value}' AND s.prior_state IS NOT '{S.PENDING_REVIEW.value}'))"
)

# The latest start of each stage is looked up in every tick, and the history only grows.
START_INDEX = "CREATE INDEX wf_history_starts ON wf_history(stage_id) WHERE event = 'start'"

# ORDER BY over ``wf_stages s``: a stage under way first, then the one started last by the order
# of the history, never by a clock, which may have been set back between two starts. A stage whose
# start the history does not hold comes after those it does (NULL sorts last); only among such
# stages does the start time decide.
LAST_STARTED_FIRST = (
    f"{UNDER_WAY} DESC, (SELECT MAX(h.id) FROM wf_history h"
    " WHERE h.stage_id = s.stage_id AND h.event = 'start') DESC, s.started_at DESC, s.rowid DESC"
)
