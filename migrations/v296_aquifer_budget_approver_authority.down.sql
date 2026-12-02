-- Roll back v296. This removes the only database check on who may approve an aquifer budget
-- and reopens O1: the app role could mint approved budgets again. Data is untouched.
BEGIN;
SET LOCAL lock_timeout = '15s';
DROP TRIGGER IF EXISTS trg_water_allocation_budget_guard_approver ON irrigation_water_allocations;
DROP FUNCTION IF EXISTS guard_water_allocation_budget_approver();
COMMIT;
