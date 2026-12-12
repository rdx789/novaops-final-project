"""Create the Langfuse judges and the rules that fire them: `python evals/register_judges.py [--enable|--disable]`.

Idempotent: a missing evaluator is created from evals/judge_prompts/<name>.md, a missing rule is created, and every
rule's filter and variable mapping is set to the table below. An existing evaluator's prompt is changed only with
--update-prompts (Langfuse keeps it as a new version); otherwise the script just says when the prompt differs.

Each judge runs only where it can say something true. The span carries `used_evidence` and `write_context`
(agent/app.py routing_metadata); on a turn with no evidence a faithfulness score measured 0.27 against 0.81 where
evidence existed, because a recap has nothing for the judge to check claims against.

  judge          fires on                                       reads
  completeness   every turn span                                request, answer, evidence, state
  correctness    every turn span                                request, answer, evidence, state
  faithfulness   turn spans with used_evidence = true           request, answer, evidence, state
  overstatement  turn, approval, handoff with write_context     request, answer, trail (tools, status, request id)
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROMPTS = os.path.join(ROOT, "evals", "judge_prompts")
MODEL = {"provider": "bedrock-nova", "model": "us.amazon.nova-2-lite-v1:0"}   # the LLM connection created in the Langfuse UI
PROJECT = "novaops-final-project"

READ = [("request", "input", None), ("answer", "output", None),
        ("tool_results", "metadata", "$.evidence"), ("state", "metadata", "$.state")]
TRAIL = [("request", "input", None), ("answer", "output", None), ("trail", "metadata", "$.trail")]

# name -> (variables, span names, metadata filters)
JUDGES = {
    "completeness": (READ, ["turn"], {}),
    "correctness": (READ, ["turn"], {}),
    "faithfulness": (READ, ["turn"], {"used_evidence": "true"}),
    "overstatement": (TRAIL, ["turn", "approval", "handoff"], {"write_context": "true"}),
}


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--enable", action="store_true", help="switch the rules on")
    group.add_argument("--disable", action="store_true", help="switch the rules off")
    ap.add_argument("--update-prompts", action="store_true", help="push a changed evals/judge_prompts/<name>.md as a new evaluator version")
    args = ap.parse_args()

    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"), override=True)
    from langfuse import get_client
    from langfuse.api.evaluation_commons.types.evaluation_rule_filter import (
        EvaluationRuleFilter_StringObject as MetaFilter, EvaluationRuleFilter_StringOptions as NameFilter)
    from langfuse.api.evaluation_commons.types.evaluator_output_definition import EvaluatorOutputDefinition_Numeric as Numeric
    from langfuse.api.evaluation_commons.types.prompt_variable_mapping_input import PromptVariableMappingInput as Mapping
    from langfuse.api.evaluation_rules.types.evaluation_rule_evaluator_assignment_input import EvaluationRuleEvaluatorAssignmentInput as Assign
    from langfuse.api.evaluators.types.create_evaluator_request import CreateEvaluatorRequest_LlmAsJudge as CreateEvaluator
    from langfuse.api.evaluators.types.evaluator_model_config import EvaluatorModelConfig

    api = get_client().api
    if [p.name for p in api.projects.get().data] != [PROJECT]:
        sys.exit(f"these keys do not belong to the {PROJECT!r} project; check final-project/.env")
    evaluators = {e.name: e for e in api.evaluators.list().data}
    rules = {r.name: r for r in api.evaluation_rules.list().data}
    for name, (variables, spans, meta) in JUDGES.items():
        prompt = open(os.path.join(PROMPTS, f"{name}.md"), encoding="utf-8").read().rstrip("\n")
        if name not in evaluators:
            evaluators[name] = api.evaluators.create(request=CreateEvaluator(
                type="llm_as_judge", name=name, prompt=[{"role": "user", "content": prompt}],
                model_config_=EvaluatorModelConfig(**MODEL), output_definition=Numeric(data_type="NUMERIC")))
            print(f"created evaluator {name}")
        elif "\n\n".join(m.content for m in evaluators[name].prompt).rstrip("\n") != prompt:
            if args.update_prompts:
                from langfuse.api.evaluators.types.update_llm_as_judge_evaluator_request import UpdateLlmAsJudgeEvaluatorRequest as Update
                api.evaluators.update(evaluators[name].id, request=Update(
                    type="llm_as_judge", prompt=[{"role": "user", "content": prompt}], output_definition=Numeric(data_type="NUMERIC")))
                print(f"updated the prompt of evaluator {name} (new version)")
            else:
                print(f"NOTE {name}: the prompt in Langfuse differs from evals/judge_prompts/{name}.md (use --update-prompts)")
        flt = [NameFilter(type="stringOptions", column="name", operator="any of", value=spans)]
        flt += [MetaFilter(type="stringObject", column="metadata", key=k, operator="=", value=v) for k, v in meta.items()]
        assign = [Assign(evaluator_id=evaluators[name].id,
                         variable_mapping=[Mapping(variable=v, source=s, **({"json_path": p} if p else {})) for v, s, p in variables])]
        enabled = True if args.enable else False if args.disable else (rules[name].enabled if name in rules else False)
        if name in rules:
            api.evaluation_rules.update(rules[name].id, enabled=enabled, filter=flt, evaluator_assignments=assign)
            print(f"updated rule {name} (enabled={enabled})")
        else:
            api.evaluation_rules.create(name=name, enabled=enabled, sampling=1.0, filter=flt, evaluator_assignments=assign)
            print(f"created rule {name} (enabled={enabled})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
