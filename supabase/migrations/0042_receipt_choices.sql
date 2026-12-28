begin;
create table receipt_choices (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    item_id uuid not null,
    evidence_revision bigint not null,
    anchor_id uuid,
    anchor_revision bigint,
    scope jsonb not null,
    raw_name text not null,
    lookup_key text not null,
    normalization_version smallint not null default 1,
    identifier text,
    target text,
    decision text not null check (decision in ('once','remember','unknown','inferred','forget','restore')),
    preview text not null,
    predecessor uuid,
    created_at timestamptz not null default clock_timestamp(),
    unique(user_id,id),
    foreign key(user_id,predecessor) references receipt_choices(user_id,id),
    unique(user_id,item_id,preview),
    unique(user_id,predecessor),
    check ((decision='unknown') = (anchor_id is null)),
    check ((decision in ('forget','restore')) = (predecessor is not null))
);
create index receipt_choice_lookup on receipt_choices(user_id,scope,lookup_key);
create index receipt_choice_anchor on receipt_choices(user_id,anchor_id);
alter table receipt_choices enable row level security;
alter table receipt_choices force row level security;
create policy own_choice_read on receipt_choices for select using(user_id=app.current_user_id());
create policy own_choice_write on receipt_choices for insert with check (
    user_id=app.current_user_id()
    and exists(select 1 from transaction_items i where i.user_id=app.current_user_id()
        and i.id=receipt_choices.item_id and i.evidence_revision=receipt_choices.evidence_revision)
    and (anchor_id is null or exists(select 1 from transaction_items a
        where a.user_id=app.current_user_id() and a.id=receipt_choices.anchor_id
        and a.evidence_revision=receipt_choices.anchor_revision))
);
do $$ begin
    if exists(select from pg_roles where rolname='expense_app') then
        grant select,insert on receipt_choices to expense_app;
    end if;
end $$;
commit;
