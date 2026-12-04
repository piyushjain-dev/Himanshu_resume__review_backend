-- Redesign: new wording for the candidate checkboxes (5 -> 6 options) and a new
-- "How would you like to help?" multi-select for reviewers.

-- Candidates: rename existing answers to the new wording, then allow the 6 new options.
alter table public.candidates drop constraint if exists candidates_job_search_challenge_check;

update public.candidates set job_search_challenge = (
  select array_agg(case c
      when 'Finding the relevant jobs'       then 'Finding relevant jobs'
      when 'No Response from the Recruiters' then 'No response from recruiters'
      when 'Not able to crack Interviews'    then 'Cracking interviews'
      when 'Not able to Track Applications'  then 'Tracking applications'
      when 'Other'                           then 'Something else'
      else c end order by ord)
  from unnest(job_search_challenge) with ordinality as t(c, ord)
);

alter table public.candidates
  add constraint candidates_job_search_challenge_check check (
    cardinality(job_search_challenge) between 1 and 6
    and job_search_challenge <@ array[
      'Finding relevant jobs',
      'No response from recruiters',
      'Cracking interviews',
      'Tracking applications',
      'Resume not shortlisted',
      'Something else'
    ]::text[]
  );

-- Reviewers: new multi-select. Older rows were collected before this question existed, so they stay null;
-- the API requires at least one option for every new submission.
alter table public.reviewers add column if not exists help_types text[];

alter table public.reviewers drop constraint if exists reviewers_help_types_check;
alter table public.reviewers
  add constraint reviewers_help_types_check check (
    help_types is null or (
      cardinality(help_types) between 1 and 4
      and help_types <@ array[
        'Review resumes',
        'Run mock interviews',
        'Refer candidates',
        'Share career advice'
      ]::text[]
    )
  );
