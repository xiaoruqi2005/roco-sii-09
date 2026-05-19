# Output Format Emphasis Report

Date: 2026-05-19
Target:
- `/inspire/qb-ilm2/project/26summer-camp-09/26220235/code-final/prompting/plan_prompter.py`
- `/inspire/qb-ilm2/project/26summer-camp-09/26220235/code-final/prompting/dialog_prompter.py`

Change summary:
- Added a new `[Strict Output Format]` block to both prompting flows.
- The final output format is now shown as a fixed template instead of only descriptive instructions.
- Parse-failure feedback now repeats the exact required shape:
  - `EXECUTE`
  - `NAME <robot> ACTION <action>`
  - no extra text after the action lines
- Dialog user prompts now also restate the exact final shape on normal calls and on the last forced-finalization call.
- Initialized retry-branch locals (`parse_succ`, `llm_plans`) defensively so feedback serialization does not depend on an earlier parse branch.

Intent:
- Further reduce formatting drift where the model produces extra explanation around `EXECUTE` or mixes action validity errors with output-shape errors.

Validation:
- Ran `python -m py_compile` on the two modified files
- Result: passed
