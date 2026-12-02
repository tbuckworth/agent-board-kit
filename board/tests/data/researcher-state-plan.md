---
run_id: run-1
status: complete
current_step: 11
experiment_plan:
- id: E2
  experiment_id: exp-002
  execution_order: 1
  component: Check calibration
  status: INCONCLUSIVE
  source: /unrelated/run/state.md
  pass_criteria: >-
    Private criteria text must not reach the checklist.
  component_ids:
  - ignored-nested-list
- id: E1
  experiment_id: exp-001
  execution_order: 2
  component: Compare conditions
  status: NOT_RUN_FAIL_FAST
- id: E3
  experiment_id: exp-003
  execution_order: 3
  component: Repeat the control
  status: NOT_RUN_FAIL_FAST
- id: E4
  experiment_id: exp-004
  execution_order: 4
  component: Confirm the measurement
  status: NOT_RUN_FAIL_FAST
---
# Workflow notes
## Step 6 complete — return to decomposition
## Step 11 complete
