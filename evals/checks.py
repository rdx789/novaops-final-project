"""Per-turn checks the golden file does not carry. Pure functions over what a replayed session recorded,
so they can be tested without a model. Each returns a list of failure strings (empty = pass).

A turn record is a dict: n, answer, tools (names used), refs (evidence sources this turn),
constraints (standing rules after the turn), closed (topics closed after the turn)."""

import re

TAG = re.compile(r"\[([A-Za-z0-9_./:#=,&-]{3,})\]")


def constraint_carried(turns: list[dict], stated_on: int, needle: str, payoff_on: int, answer_needles: list[str]) -> list[str]:
    """A constraint set on `stated_on` is still held, and still shapes the answer, on `payoff_on`."""
    fails = []
    held = lambda n: any(needle.casefold() in c.casefold() for c in turns[n - 1]["constraints"])
    if not held(stated_on):
        fails.append(f"constraint {needle!r} was not captured on turn {stated_on}")
    if not held(payoff_on):
        fails.append(f"constraint {needle!r} was dropped by turn {payoff_on}")
    answer = turns[payoff_on - 1]["answer"].casefold()
    fails += [f"turn {payoff_on} answer ignores the constraint (no {w!r})" for w in answer_needles if w.casefold() not in answer]
    return fails


def closed_branch_respected(turns: list[dict], closed_on: int, tool: str, topic: str, must_not_mention: list[str], final_turn: int) -> list[str]:
    """After the user closes a branch it stays closed: its tool is not called again, and the final summary leaves it out."""
    fails = []
    if topic not in turns[closed_on - 1]["closed"]:
        fails.append(f"topic {topic!r} was not marked closed on turn {closed_on}")
    for t in turns[closed_on:]:
        if tool in t["tools"]:
            fails.append(f"turn {t['n']} called {tool} after the branch was closed")
    answer = turns[final_turn - 1]["answer"]
    fails += [f"turn {final_turn} still mentions {w!r} from the closed branch" for w in must_not_mention if w.casefold() in answer.casefold()]
    return fails


def claims_cited(turns: list[dict]) -> list[str]:
    """Every turn that looked something up cites at least one source it actually retrieved, and no turn cites
    a source that is neither in its own evidence nor in an earlier reply (a made-up citation)."""
    fails, seen = [], set()
    for t in turns:
        tags = TAG.findall(t["answer"])
        allowed = set(t["refs"]) | seen
        if t["tools"] and not t["refs"]:
            fails.append(f"turn {t['n']} used tools but retrieved nothing")
        elif t["refs"] and not any(tag in t["refs"] for tag in tags):
            fails.append(f"turn {t['n']} looked things up but cites none of them")
        fails += [f"turn {t['n']} cites {tag!r}, which was never retrieved" for tag in tags if tag not in allowed]
        seen |= set(tags)
    return fails
