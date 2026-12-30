-- A saved Fit rating must refresh the listing's dashboard summary. The page
-- joins Fit live by the summary's fit fingerprint, so a rating saved under a
-- new fingerprint (a re-rate after the CandidateProfile changed) stayed
-- hidden: rated listings keep their summary across profile changes, and
-- nothing marked it stale when the new rating arrived.
create trigger dashboard_fit_assessment_revision
  after insert or delete or update of fit_score, strengths, gaps, rated_at
  on public.job_match_assessments
  for each row execute function public.bump_dashboard_job_revision();

-- Refresh summaries that already miss a rating made with the active profile.
insert into public.dashboard_summary_job_state(user_id, job_id, job_revision)
select distinct s.user_id, s.job_id, 2
from public.dashboard_job_summaries s
join public.candidate_profiles cp
  on cp.user_id = s.user_id and cp.is_active
join public.job_match_assessments a
  on a.user_id = s.user_id and a.job_id = s.job_id and a.candidate_profile_id = cp.id
where a.evaluation_fingerprint is distinct from s.summary->>'fit_fingerprint'
on conflict (user_id, job_id) do update
  set job_revision = public.dashboard_summary_job_state.job_revision + 1,
      updated_at = now();
