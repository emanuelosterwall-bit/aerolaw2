-- Regulation notices tables
create table if not exists public.regulation_notices (
  id uuid primary key default gen_random_uuid(),
  source text not null default 'EASA',
  title text not null,
  status text,
  published_at timestamptz,
  resend_email_id text not null,
  email_subject text,
  email_html text,
  email_text text,
  easa_url text not null,
  easa_html text,
  easa_text text,
  created_at timestamptz not null default now()
);

create unique index if not exists regulation_notices_unique
  on public.regulation_notices(resend_email_id, easa_url);

create table if not exists public.regulation_notice_ai (
  id uuid primary key default gen_random_uuid(),
  notice_id uuid not null references public.regulation_notices(id) on delete cascade,
  user_id uuid not null,
  summary text,
  matched_manual_id uuid,
  matched_section_id uuid,
  suggested_change text,
  confidence numeric,
  created_at timestamptz not null default now(),
  unique (notice_id, user_id)
);

alter table public.regulation_notices enable row level security;

create policy "reg_notices_read_all"
  on public.regulation_notices
  for select
  using (true);

alter table public.regulation_notice_ai enable row level security;

create policy "reg_notice_ai_read_own"
  on public.regulation_notice_ai
  for select
  using (auth.uid() = user_id);

create policy "reg_notice_ai_insert_own"
  on public.regulation_notice_ai
  for insert
  with check (auth.uid() = user_id);
