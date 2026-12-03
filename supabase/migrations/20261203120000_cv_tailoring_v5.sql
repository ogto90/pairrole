-- CV tailoring v5: owner-confirmed guardrails on base CVs, and the accepted
-- tailoring plan, guard report and requirement coverage on tailored CVs.
--
-- Every column is nullable, so older rows (including tailored_cv_v4
-- artifacts) stay valid and readable. The table keeps its existing row-level
-- security and its service_role-only grants; new columns inherit them.

alter table public.cv_versions
  add column tailoring_guardrails jsonb,
  add column tailoring_guardrails_sha256 text,
  add column tailoring_guardrails_confirmed_at timestamptz,
  add column cv_template_contract text,
  add column tailoring_plan jsonb,
  add column tailoring_report jsonb,
  add column tailoring_coverage jsonb;

alter table public.cv_versions
  add constraint cv_versions_tailoring_guardrails_sha256_check
    check (tailoring_guardrails_sha256 is null or tailoring_guardrails_sha256 ~ '^[0-9a-f]{64}$'),
  add constraint cv_versions_tailoring_guardrails_pair_check
    check ((tailoring_guardrails is null) = (tailoring_guardrails_sha256 is null)),
  add constraint cv_versions_tailoring_guardrails_object_check
    check (tailoring_guardrails is null or jsonb_typeof(tailoring_guardrails) = 'object'),
  add constraint cv_versions_tailoring_guardrails_confirmation_check
    check (tailoring_guardrails_confirmed_at is null or tailoring_guardrails_sha256 is not null),
  add constraint cv_versions_tailoring_guardrails_base_only
    check (is_base or (tailoring_guardrails is null and tailoring_guardrails_sha256 is null
                       and tailoring_guardrails_confirmed_at is null and cv_template_contract is null)),
  add constraint cv_versions_cv_template_contract_check
    check (cv_template_contract is null or btrim(cv_template_contract) <> ''),
  add constraint cv_versions_tailoring_result_tailored_only
    check (not is_base or (tailoring_plan is null and tailoring_report is null and tailoring_coverage is null)),
  add constraint cv_versions_tailoring_result_shape_check
    check ((tailoring_plan is null or jsonb_typeof(tailoring_plan) = 'object')
           and (tailoring_report is null or jsonb_typeof(tailoring_report) = 'object')
           and (tailoring_coverage is null or jsonb_typeof(tailoring_coverage) = 'array'));

comment on column public.cv_versions.tailoring_guardrails is
  'Base CV only: tailoring guardrails parsed from the CV comment block. Trusted only once confirmed.';
comment on column public.cv_versions.tailoring_guardrails_sha256 is
  'SHA-256 of the canonical guardrails JSON; part of the tailoring cache identity.';
comment on column public.cv_versions.tailoring_guardrails_confirmed_at is
  'When the owner confirmed exactly these guardrails. Null blocks tailoring while guardrails exist.';
comment on column public.cv_versions.cv_template_contract is
  'Base CV only: the CV template contract the source follows, or null when it cannot be tailored.';
comment on column public.cv_versions.tailoring_plan is
  'Tailored CV only: the accepted model plan that the renderer applied.';
comment on column public.cv_versions.tailoring_report is
  'Tailored CV only: guard results, warnings, trims, page count and changed-unit ratio.';
comment on column public.cv_versions.tailoring_coverage is
  'Tailored CV only: job-requirement coverage reported by the plan, including gaps.';
