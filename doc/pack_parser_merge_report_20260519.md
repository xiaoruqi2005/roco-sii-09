# Pack/Parser Merge Report

Date: 2026-05-19
Source:
- `/inspire/hdd/project/26summer-camp-09/26220235/code_v1.0_s/rocobench/envs/task_pack.py`
- `/inspire/hdd/project/26summer-camp-09/26220235/code_v1.0_s/prompting/parser.py`
Target:
- `/inspire/qb-ilm2/project/26summer-camp-09/26220235/code-final/rocobench/envs/task_pack.py`
- `/inspire/qb-ilm2/project/26summer-camp-09/26220235/code-final/prompting/parser.py`

Merged changes:
- Merged the packing-task prompt, slot-order, serialized-execution, priority-item, and strategy-hint logic from `code_v1.0_s` into `code-final/rocobench/envs/task_pack.py`.
- Restored `PACK_PLAN_PROMPT` and `chat_mode_prompt()` in `code-final/rocobench/envs/task_pack.py` so the file is internally consistent.
- Merged the packing-specific parser behavior from `code_v1.0_s` into `code-final/prompting/parser.py`, including:
  - duplicate-PICK rejection inside one `EXECUTE` block
  - pack WAIT handling with fixed four-waypoint hold behavior
  - blocking-contact filtering before PICK
  - candidate grasp-site scoring
  - pack-specific canonical PICK/PLACE path generation
  - pack target-height adjustment on PLACE
  - pack path-count validation and empty-path guard
- Preserved `code-final` parser behavior that was not in the source files:
  - strict `EXECUTE` block validation
  - `parse_pick_and_place()` using the last pick stage
  - existing split place/release flow when `use_preplace=True`

Validation:
- Ran `python -m py_compile` on:
  - `code-final/rocobench/envs/task_pack.py`
  - `code-final/prompting/parser.py`
- Result: passed.

Conflict handling:
- No unresolved manual conflict markers remain.
- Merge was resolved by keeping `code-final` parser-only features and layering in the requested packing enhancements from `code_v1.0_s`.
