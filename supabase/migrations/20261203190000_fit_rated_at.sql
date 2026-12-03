-- Re-rate replaces a Fit result in place (one row per evaluation fingerprint),
-- so created_at no longer says when the shown score was produced. rated_at is
-- set on insert and again on every re-rate; existing rows start at created_at.
alter table public.job_match_assessments add column rated_at timestamptz;
update public.job_match_assessments set rated_at = created_at;
alter table public.job_match_assessments
  alter column rated_at set default now(),
  alter column rated_at set not null;
