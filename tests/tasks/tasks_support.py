from growbridge.archive.models import Budget, ResearchTask


def build_task(task_id="t1", **overrides) -> ResearchTask:
    fields = {
        "id": task_id,
        "project_id": "p1",
        "question": "does far-red shorten flowering?",
        "owner_role": "research",
        "budget": Budget(max_calls=10, max_cost=5.0),
        "trigger_event_id": f"trig-{task_id}",
        "correlation_id": "corr-1",
    }
    return ResearchTask(**{**fields, **overrides})
