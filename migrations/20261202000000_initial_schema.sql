-- Resume Review & Community Portal: initial schema
-- Tables, indexes, Row Level Security, and the private `resumes` storage bucket.
--
-- Access model:
--   * Public visitors never talk to Supabase directly. The FastAPI backend validates
--     submissions and writes with the server-only secret key (which bypasses RLS).
--   * Admins (rows in admin_profiles) may READ submissions via RLS; nobody else can.
--   * anon has no table access at all.

-- ---------------------------------------------------------------------------
-- Helpers
-- ---------------------------------------------------------------------------
create or replace function public.set_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

-- ---------------------------------------------------------------------------
-- admin_profiles: who is an administrator (provisioned server-side only)
-- ---------------------------------------------------------------------------
create table public.admin_profiles (
  id         uuid primary key references auth.users (id) on delete cascade,
  email      text not null unique check (email = lower(email)),
  role       text not null default 'admin' check (role in ('admin')),
  created_at timestamptz not null default now()
);

create or replace function public.is_admin()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select exists (
    select 1 from public.admin_profiles
    where id = (select auth.uid()) and role = 'admin'
  );
$$;

revoke all on function public.is_admin() from public, anon;
grant execute on function public.is_admin() to authenticated, service_role;

-- ---------------------------------------------------------------------------
-- candidates
-- ---------------------------------------------------------------------------
create table public.candidates (
  id                   uuid primary key default gen_random_uuid(),
  full_name            text not null check (char_length(full_name) between 1 and 100),
  email                text not null check (char_length(email) between 3 and 254),
  phone                text check (phone is null or phone ~ '^\+[1-9][0-9]{6,14}$'),
  linkedin_url         text check (linkedin_url is null or char_length(linkedin_url) <= 300),
  resume_path          text not null unique,
  job_search_challenge text not null check (job_search_challenge in (
                         'Finding the relevant jobs',
                         'No Response from the Recruiters',
                         'Not able to crack Interviews',
                         'Not able to Track Applications',
                         'Other')),
  pain_points          text check (pain_points is null or char_length(pain_points) <= 5000),
  created_at           timestamptz not null default now()
);

create index candidates_created_at_idx on public.candidates (created_at desc);
create index candidates_email_idx      on public.candidates (lower(email));
create index candidates_challenge_idx  on public.candidates (job_search_challenge);

-- ---------------------------------------------------------------------------
-- reviewers
-- ---------------------------------------------------------------------------
create table public.reviewers (
  id                       uuid primary key default gen_random_uuid(),
  full_name                text not null check (char_length(full_name) between 1 and 100),
  email                    text not null check (char_length(email) between 3 and 254),
  resume_path              text not null unique,
  contribution_description text not null check (char_length(contribution_description) between 1 and 5000),
  created_at               timestamptz not null default now()
);

create index reviewers_created_at_idx on public.reviewers (created_at desc);
create index reviewers_email_idx      on public.reviewers (lower(email));

-- ---------------------------------------------------------------------------
-- meetings (from Calendly). One row per Calendly invitee; the invitee URI is the
-- idempotency key, so duplicate webhook deliveries never create duplicate rows.
-- ---------------------------------------------------------------------------
create table public.meetings (
  id                   uuid primary key default gen_random_uuid(),
  calendly_event_uri   text not null,
  calendly_invitee_uri text not null unique,
  invitee_name         text,
  invitee_email        text,
  scheduled_at         timestamptz not null,
  event_end_time       timestamptz not null,
  meeting_status       text not null default 'scheduled'
                         check (meeting_status in ('scheduled', 'cancelled', 'rescheduled')),
  meeting_url          text,
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now()
);

create index meetings_scheduled_at_idx on public.meetings (scheduled_at desc);
create index meetings_event_uri_idx    on public.meetings (calendly_event_uri);
create index meetings_status_idx       on public.meetings (meeting_status);
create index meetings_email_idx        on public.meetings (lower(invitee_email));

create trigger meetings_set_updated_at
  before update on public.meetings
  for each row execute function public.set_updated_at();

-- ---------------------------------------------------------------------------
-- Row Level Security
-- ---------------------------------------------------------------------------
alter table public.admin_profiles enable row level security;
alter table public.candidates     enable row level security;
alter table public.reviewers      enable row level security;
alter table public.meetings       enable row level security;

-- Belt and braces: remove the default grants so only explicit access remains.
revoke all on public.admin_profiles, public.candidates, public.reviewers, public.meetings from anon, authenticated;
grant select on public.admin_profiles, public.candidates, public.reviewers, public.meetings to authenticated;

create policy "admins read candidates" on public.candidates
  for select to authenticated using ((select public.is_admin()));

create policy "admins read reviewers" on public.reviewers
  for select to authenticated using ((select public.is_admin()));

create policy "admins read meetings" on public.meetings
  for select to authenticated using ((select public.is_admin()));

create policy "admins read own profile" on public.admin_profiles
  for select to authenticated using (id = (select auth.uid()));

-- No insert/update/delete policies: all writes go through the backend's secret key.

-- ---------------------------------------------------------------------------
-- Storage: PRIVATE `resumes` bucket, PDF only, 10 MB max
-- ---------------------------------------------------------------------------
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('resumes', 'resumes', false, 10485760, array['application/pdf'])
on conflict (id) do update
  set public = false,
      file_size_limit = excluded.file_size_limit,
      allowed_mime_types = excluded.allowed_mime_types;

-- Admins may read resume objects (e.g. to create signed URLs from the browser if ever needed).
-- Uploads/deletes happen only through the backend's secret key, so no write policies exist.
create policy "admins read resumes" on storage.objects
  for select to authenticated
  using (bucket_id = 'resumes' and (select public.is_admin()));
