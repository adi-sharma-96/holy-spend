begin;
-- A reviewed mapping is distinct from a global merchant or a product choice.
create table price_store_aliases (
    user_id uuid not null references auth.users(id) on delete cascade,
    observed text not null check (btrim(observed) <> ''),
    retailer text not null check (btrim(retailer) <> ''),
    branch text not null check (btrim(branch) <> ''),
    primary key (user_id, observed)
);
alter table price_store_aliases enable row level security;
alter table price_store_aliases force row level security;
create policy owner_store on price_store_aliases for select using (user_id=app.current_user_id());
revoke all on price_store_aliases from public;
do $$ begin
    if to_regrole('anon') is not null then
        revoke all on price_store_aliases from anon;
    end if;
    if to_regrole('authenticated') is not null then
        revoke all on price_store_aliases from authenticated;
    end if;
    if to_regrole('expense_app') is not null then
        grant select on price_store_aliases to expense_app;
    end if;
    if to_regrole('expense_tracker_reader') is not null then
        grant select on price_store_aliases to expense_tracker_reader;
    end if;
end $$;
commit;
