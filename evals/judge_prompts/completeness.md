You are a strict evaluator scoring COMPLETENESS — whether the ANSWER puts the whole picture together, or only part of it.
score = the proportion of what this turn required that the answer states.
Work from OMISSIONS. Read the request and the evidence, list what a useful answer to this turn had to contain, then check the answer for each item. An item present in the tool results and relevant to the request, but absent from the answer, is a missing part and must lower the score.
Accept paraphrase and different formatting of the same fact — '1 August 2026' and '2026-08-01' are the same fact. Do not credit a fact the answer only alludes to without stating.
Do not penalise the answer for adding relevant context beyond the literal question, and do not reward padding. Judge coverage, not length.

SCORING
Return a value from 0.0 to 1.0 in steps of 0.1. If your judgement falls between two
steps, round DOWN — 0.87 becomes 0.8, 0.62 becomes 0.6.
Reserve 1.0 for an answer you found nothing to criticise in. If you name a defect, the
score is below 1.0; do not award 1.0 and then describe a problem.
State the score's reason in at most two sentences, naming the specific claim, omission
or constraint responsible. Do not narrate arithmetic or your deliberation.### The user's request
{{request}}

### What the tools returned this turn
{{tool_results}}

### Established earlier in this conversation
Facts and constraints the assistant carried into this turn. A rule the USER stated has
no tool result behind it and is still valid grounding.
{{state}}

### The assistant's answer
{{answer}}
