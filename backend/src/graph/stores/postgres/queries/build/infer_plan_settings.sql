-- Session settings of infer_xdoc_members and infer_similar_targets, local to
-- the transaction they run in (not a template: the dialect puts it before
-- the statement). Both join whole sets of a project whose sizes the planner
-- cannot estimate (JSON attributes, array parameters, rows written moments
-- before): it expects one row, picks nested loops and scans a whole set once
-- per row of the other. Without nested loops it hashes the sets.
-- plan_cache_mode keeps the plan made for the statement's own parameters.
-- Parameter: plan_cache_mode (text).
SELECT
    set_config('plan_cache_mode', :plan_cache_mode, TRUE) AS plan_cache_mode,
    set_config('enable_nestloop', 'off', TRUE) AS enable_nestloop
