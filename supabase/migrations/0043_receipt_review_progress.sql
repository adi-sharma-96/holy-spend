begin;
create table receipt_review_progress (
    user_id uuid not null references auth.users(id) on delete cascade,
    transaction_id uuid not null references transactions(id) on delete cascade,
    evidence text not null,
    answers jsonb not null check (jsonb_typeof(answers)='array'),
    version bigint not null default 1,
    approval_hash text,
    primary key(user_id,transaction_id)
);
alter table receipt_review_progress enable row level security;
alter table receipt_review_progress force row level security;
create policy owner_progress on receipt_review_progress
    using(user_id=app.current_user_id())
    with check(user_id=app.current_user_id() and exists (
        select from transactions t where t.id=transaction_id and t.user_id=app.current_user_id()));
create index receipt_inference_lookup on receipt_choices(user_id,item_id)
    where decision='inferred';
do $$ begin
    if exists(select from pg_roles where rolname='expense_app') then
        grant select,insert,update on receipt_review_progress to expense_app;
    end if;
end $$;
commit;
