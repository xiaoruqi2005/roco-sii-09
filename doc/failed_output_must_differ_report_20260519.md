# Failed Output Must Differ Report

Date: 2026-05-19
Target:
- `/inspire/qb-ilm2/project/26summer-camp-09/26220235/code-final/prompting/plan_prompter.py`
- `/inspire/qb-ilm2/project/26summer-camp-09/26220235/code-final/prompting/dialog_prompter.py`
- `/inspire/qb-ilm2/project/26summer-camp-09/26220235/code-final/prompting/feedback.py`

Change summary:
- Added a hard retry guard in both `SingleThreadPrompter` and `DialogPrompter`.
- If a new model output is exactly identical to the immediately previous failed output, the system now rejects it directly and returns feedback requiring a different next output.
- Added matching prompt/feedback language so the model is explicitly told not to repeat the same failed `EXECUTE` block unchanged.

Behavior:
- Parse failure:
  - the next retry must differ from the failed response
- Environment-feedback failure:
  - the next retry must differ from the failed plan
- Identical retry:
  - is treated as a failure even before normal parse/environment validation continues

Validation:
- Ran `python -m py_compile` on the three modified files
- Result: passed
