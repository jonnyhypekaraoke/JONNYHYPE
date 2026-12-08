-- SHOW BATTLE: round pair + one-point vote hardening.
-- LOCAL / DEVELOPMENT ONLY. This file is NOT applied to production.
-- Historical vote rows are preserved; the new score constraint is NOT VALID so old values remain untouched.

create table if not exists public.sb_round_pairs (
  event_id bigint not null references public.sb_events(event_id) on delete cascade,
  vote_round integer not null check (vote_round >= 1),
  singer_one_id text not null references public.sb_singers(singer_id),
  singer_two_id text not null references public.sb_singers(singer_id),
  created_at timestamptz not null default now(),
  constraint sb_round_pairs_pkey primary key (event_id, vote_round),
  constraint sb_round_pairs_two_distinct_singers check (singer_one_id <> singer_two_id)
);

alter table public.sb_round_pairs enable row level security;
revoke all on table public.sb_round_pairs from public, anon, authenticated;
grant all on table public.sb_round_pairs to service_role;

create or replace function public.sb_get_round_pair(p_event_id bigint, p_vote_round integer)
returns jsonb
language sql
security invoker
set search_path to 'pg_catalog', 'public'
as $function$
  select to_jsonb(p)
  from public.sb_round_pairs p
  where p.event_id = p_event_id and p.vote_round = p_vote_round
  limit 1;
$function$;

create or replace function public.sb_admin_set_round_pair(
  p_event_id bigint,
  p_vote_round integer,
  p_singer_one_id text,
  p_singer_two_id text
)
returns jsonb
language plpgsql
security invoker
set search_path to 'pg_catalog', 'public'
as $function$
declare
  current_round integer;
  is_open_now boolean;
  found_singers integer;
begin
  if p_event_id is null or p_vote_round is null or p_vote_round < 1
     or p_singer_one_id is null or p_singer_two_id is null
     or p_singer_one_id = p_singer_two_id then
    return jsonb_build_object('ok', false, 'message', 'Seleziona esattamente due cantanti diversi.');
  end if;

  select vote_round, is_open into current_round, is_open_now
  from public.sb_control where id = 1 for update;

  if coalesce(is_open_now, false) then
    return jsonb_build_object('ok', false, 'message', 'Chiudi le votazioni prima di cambiare la coppia.');
  end if;
  if p_vote_round <> coalesce(current_round, 0) + 1 then
    return jsonb_build_object('ok', false, 'message', 'La manche selezionata non è la prossima manche.');
  end if;
  if not exists (select 1 from public.sb_events where event_id = p_event_id and status = 'active') then
    return jsonb_build_object('ok', false, 'message', 'Nessuna serata attiva.');
  end if;

  select count(*) into found_singers
  from public.sb_singers
  where singer_id in (p_singer_one_id, p_singer_two_id);
  if found_singers <> 2 then
    return jsonb_build_object('ok', false, 'message', 'Uno o entrambi i cantanti non esistono.');
  end if;

  insert into public.sb_round_pairs(event_id, vote_round, singer_one_id, singer_two_id)
  values (p_event_id, p_vote_round, p_singer_one_id, p_singer_two_id)
  on conflict (event_id, vote_round) do update
    set singer_one_id = excluded.singer_one_id,
        singer_two_id = excluded.singer_two_id,
        created_at = now();

  return jsonb_build_object('ok', true, 'event_id', p_event_id, 'vote_round', p_vote_round,
    'singer_one_id', p_singer_one_id, 'singer_two_id', p_singer_two_id);
end;
$function$;

-- New singer votes are always exactly one point.
-- NOT VALID preserves all existing historical scores while enforcing score = 1 on new/updated rows.
alter table public.sb_singer_votes drop constraint if exists sb_singer_votes_score_valid;
alter table public.sb_singer_votes
  add constraint sb_singer_votes_score_one check (score = 1) not valid;

-- Remove the obsolete overload that accepted a public 10–20 score.
drop function if exists public.sb_cast_singer_vote(uuid, text, integer);

create or replace function public.sb_cast_singer_vote(p_voter_id uuid, p_singer_id text)
returns jsonb
language plpgsql
security definer
set search_path to 'pg_catalog', 'public'
as $function$
declare
  opened boolean;
  active_event bigint;
  current_round integer;
  inserted integer;
begin
  if p_voter_id is null or p_singer_id is null then
    return jsonb_build_object('ok', false, 'message', 'Voto non valido.');
  end if;

  select c.is_open, e.event_id, c.vote_round
    into opened, active_event, current_round
  from public.sb_control c
  join public.sb_events e on e.status = 'active'
  where c.id = 1
  order by e.event_number desc
  limit 1
  for share of c, e;

  if not coalesce(opened, false) or active_event is null then
    return jsonb_build_object('ok', false, 'message', 'Le votazioni sono chiuse.');
  end if;

  if not exists (
    select 1 from public.sb_round_pairs p
    where p.event_id = active_event
      and p.vote_round = current_round
      and p_singer_id in (p.singer_one_id, p.singer_two_id)
  ) then
    return jsonb_build_object('ok', false, 'message', 'Questo cantante non fa parte della coppia della manche.');
  end if;

  insert into public.sb_singer_votes(event_id, vote_round, voter_id, singer_id, score)
  values (active_event, current_round, p_voter_id, p_singer_id, 1)
  on conflict (event_id, vote_round, voter_id, singer_id) do nothing;

  get diagnostics inserted = row_count;
  if inserted = 0 then
    return jsonb_build_object('ok', false, 'message', 'Hai già votato questo cantante in questo turno.');
  end if;

  return jsonb_build_object('ok', true, 'message', 'Voto al cantante registrato: 1 punto.');
end;
$function$;

-- All public voting and state access must pass through the Edge Function.
revoke execute on function public.sb_get_round_pair(bigint, integer) from public, anon, authenticated;
revoke execute on function public.sb_admin_set_round_pair(bigint, integer, text, text) from public, anon, authenticated;
revoke execute on function public.sb_cast_singer_vote(uuid, text) from public, anon, authenticated;
revoke execute on function public.sb_cast_team_vote(uuid, text) from public, anon, authenticated;
revoke execute on function public.sb_public_state(uuid) from public, anon, authenticated;
revoke execute on function public.sb_public_state() from public, anon, authenticated;
revoke execute on function public.sb_admin_pin_set_open(text, boolean) from public, anon, authenticated;

grant execute on function public.sb_get_round_pair(bigint, integer) to service_role;
grant execute on function public.sb_admin_set_round_pair(bigint, integer, text, text) to service_role;
grant execute on function public.sb_cast_singer_vote(uuid, text) to service_role;
grant execute on function public.sb_cast_team_vote(uuid, text) to service_role;
grant execute on function public.sb_public_state(uuid) to service_role;
grant execute on function public.sb_public_state() to service_role;
grant execute on function public.sb_admin_pin_set_open(text, boolean) to service_role;
