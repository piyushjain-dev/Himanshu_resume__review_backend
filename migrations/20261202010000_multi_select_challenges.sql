-- Candidates can now pick MORE THAN ONE job search challenge (checkboxes).
-- job_search_challenge: text -> text[]; existing answers become one-element arrays.

alter table public.candidates drop constraint if exists candidates_job_search_challenge_check;
drop index if exists public.candidates_challenge_idx;

alter table public.candidates
  alter column job_search_challenge type text[] using array[job_search_challenge];

alter table public.candidates
  add constraint candidates_job_search_challenge_check check (
    cardinality(job_search_challenge) between 1 and 5
    and job_search_challenge <@ array[
      'Finding the relevant jobs',
      'No Response from the Recruiters',
      'Not able to crack Interviews',
      'Not able to Track Applications',
      'Other'
    ]::text[]
  );

create index candidates_challenge_idx on public.candidates using gin (job_search_challenge);
