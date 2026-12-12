"""Plan log: every planner call's exact input and output, one JSON line each, for replaying a planner change.

Set NOVAOPS_PLAN_LOG=<file> to switch it on. The prompt-replay-test skill needs the inputs a decision really
received in a real session; recording them here means a planner experiment needs no extra capture run.
"""
import json
import os
import threading

_LOCK = threading.Lock()


def logged(planner, path: str):
    """The same planner, plus one appended line per call. A write failure never changes what the planner returns."""
    def wrapper(request, history, constraints, group, closed, retrieved):
        plan = planner(request, history, constraints, group, closed, retrieved)
        try:
            line = json.dumps({"request": request, "history": history, "constraints": list(constraints), "group": group,
                               "closed": list(closed), "retrieved": list(retrieved),
                               "plan": plan.model_dump() if hasattr(plan, "model_dump") else str(plan)},
                              ensure_ascii=False, default=str)
            with _LOCK, open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except (OSError, TypeError, ValueError):
            pass  # a full disk or an unserialisable value must not fail the user's turn
        return plan
    return wrapper


def from_env(planner):
    path = os.environ.get("NOVAOPS_PLAN_LOG", "").strip()
    return logged(planner, path) if path else planner
