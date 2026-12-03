-- 20261106110502 kept summaries of applied, rated or archived listings when the
-- profile changes, and let the page RPCs show them. The duplicate lookup was
-- left out: it still required the matched listing's summary to be built for
-- the current profile revision. After any profile edit, a listing applied to
-- earlier no longer matched its twin from another source, so the twin returned
-- to Ready to rate and a saved "same listing" decision stopped hiding it.
-- Accept the preserved summary in the duplicate lookup with the same rule the
-- rows themselves use. Patch both page RPCs in place and fail on any drift.
DO $migration$
DECLARE
  target_function regprocedure;
  function_definition text;
  old_expression constant text := 'and ps.profile_revision = us.profile_revision';
  new_expression constant text := 'and (ps.profile_revision = us.profile_revision or not public.dashboard_summary_profile_refresh_needed(p_user_id, h.id))';
BEGIN
  FOREACH target_function IN ARRAY ARRAY[
    'public.dashboard_job_attention_page(uuid,text,text,integer,text,text,text,integer,integer,jsonb,integer)'::regprocedure,
    'public.dashboard_job_page(uuid,text,text,integer,text,text,text,integer,integer,jsonb,integer)'::regprocedure
  ] LOOP
    function_definition := pg_get_functiondef(target_function);
    IF (length(function_definition) - length(replace(function_definition, old_expression, ''))) / length(old_expression) <> 1 THEN
      RAISE EXCEPTION 'Expected exactly one duplicate-match profile check in %', target_function;
    END IF;
    EXECUTE replace(function_definition, old_expression, new_expression);
  END LOOP;
END;
$migration$;
