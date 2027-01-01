-- Tailoring rules move out of the base CV. They used to live in a LaTeX
-- comment block inside the CV file, which tied them to one file and put
-- instructions in a document the owner might send to someone. Now each user
-- keeps one set of rules, edited on Profile, that applies to whichever base
-- CV is active. Rules that do not fit the active CV are skipped, not fatal.
--
-- The owner writes the rules in the app, so saving them is the confirmation;
-- the CV-file confirmation columns on cv_versions stay for history only.

create table public.tailoring_rules (
  user_id uuid primary key references auth.users(id) on delete cascade,
  rules_toml text not null check (char_length(rules_toml) between 1 and 100000),
  rules jsonb not null check (jsonb_typeof(rules) = 'object'),
  rules_sha256 text not null check (rules_sha256 ~ '^[0-9a-f]{64}$'),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

comment on table public.tailoring_rules is
  'One owner-written set of CV tailoring rules per user (TOML as typed, parsed JSON and its SHA-256).';

alter table public.tailoring_rules enable row level security;
revoke all on table public.tailoring_rules from public, anon, authenticated;
grant select, insert, update, delete on table public.tailoring_rules to service_role;
