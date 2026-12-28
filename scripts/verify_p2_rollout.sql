-- Check the receipt review tables without reading any purchases.
begin read only;
do $$
declare
    tbl regclass;
    reader regrole := to_regrole('expense_tracker_reader');
begin
    foreach tbl in array array['public.receipt_choices'::regclass,
                               'public.receipt_review_progress'::regclass]
    loop
        if not (select relrowsecurity and relforcerowsecurity from pg_class where oid = tbl)
           or not has_table_privilege('expense_app', tbl, 'SELECT')
           or not has_table_privilege('expense_app', tbl, 'INSERT')
           or has_table_privilege('expense_app', tbl, 'UPDATE') <> (tbl = 'public.receipt_review_progress'::regclass)
           or has_table_privilege('expense_app', tbl, 'DELETE, TRUNCATE')
           or (reader is not null and has_table_privilege(reader::oid, tbl, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE'))
        then
            raise exception 'Unexpected receipt review permissions or RLS on %', tbl;
        end if;
        raise notice '% passed RLS and runtime privilege checks', tbl;
    end loop;
    if reader is null then
        raise notice 'Hosted reader role absent. Check privileges before enabling hosted access.';
    else
        raise notice 'Hosted reader has no receipt review access';
    end if;
end $$;
commit;
