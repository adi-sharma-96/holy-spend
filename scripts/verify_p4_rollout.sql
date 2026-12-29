begin read only;
do $$
declare
    role_name text;
    protected_table regclass;
    tbl regclass := 'public.price_store_aliases';
begin
    -- check_enable_rls skips built-in OIDs below FirstNormalObjectId even
    -- with FORCE RLS. Standalone bootstrap can allocate IDs in that range.
    foreach protected_table in array array[
        'public.transactions'::regclass, 'public.transaction_items'::regclass,
        'public.transaction_adjustments'::regclass, 'public.receipt_files'::regclass,
        'public.receipts'::regclass, 'public.user_product_aliases'::regclass,
        'public.product_review_decisions'::regclass, 'public.receipt_document_events'::regclass, tbl
    ] loop
        if not exists (
            select from pg_class c where c.oid=protected_table and c.oid >= 16384 and c.relrowsecurity
            and exists (select from pg_policy p where p.polrelid=c.oid and p.polcmd in ('r','*'))
            and (c.relforcerowsecurity or not exists (
                select from pg_roles r where r.rolname in ('expense_app','expense_tracker_reader')
                and pg_has_role(r.oid,c.relowner,'USAGE')
            ))
        ) then
            raise exception 'Check owner isolation on % before deploying', protected_table;
        end if;
    end loop;
    if not (select relrowsecurity and relforcerowsecurity from pg_class where oid=tbl)
       or (select count(*) from pg_policy where polrelid=tbl) <> 1
       or not exists (select from pg_policy where polrelid=tbl and polname='owner_store' and polcmd='r'
                      and pg_get_expr(polqual,polrelid) = '(user_id = app.current_user_id())')
       or not exists (select from taxonomy_nodes n
                      where n.id='cc34ac9a-bdf8-59de-b1e1-ca261a954af0'
                      and n.stable_key='food_dining.groceries.produce.vegetables.nightshades.green_bell_peppers'
                      and n.is_assignable and n.parent_id='39bc80b0-9ac4-5b8d-b49f-936e5899dbbd'
                      and n.version_id='c39450a8-ead7-53d3-821f-956df5f5eba5')
       or (select count(*) from taxonomy_node_closure
           where descendant_id='cc34ac9a-bdf8-59de-b1e1-ca261a954af0') <> 6 then
        raise exception 'Missing store isolation or incomplete green bell pepper path';
    end if;
    if not exists (select from taxonomy_versions
                   where id='c39450a8-ead7-53d3-821f-956df5f5eba5'
                   and content_hash='01645e78454d1fef8bf46bcc06c1e22f5d5c89288ab1fb97d113533bcc07b46a') then
        raise exception 'Taxonomy content hash differs from the current generated catalog';
    end if;
    foreach role_name in array array['anon','authenticated'] loop
        if to_regrole(role_name) is null then continue; end if;
        if has_table_privilege(role_name,tbl,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE') then
            raise exception 'Unexpected price store access for %',role_name;
        end if;
    end loop;
    foreach role_name in array array['expense_app','expense_tracker_reader'] loop
        if role_name='expense_tracker_reader' and to_regrole(role_name) is null then continue; end if;
        if exists (select from pg_roles where rolname=role_name and (rolsuper or rolbypassrls))
            or not has_table_privilege(role_name,tbl,'SELECT')
            or has_table_privilege(role_name,tbl,'INSERT,UPDATE,DELETE,TRUNCATE') then
            raise exception 'Incorrect price store access for %',role_name;
        end if;
    end loop;
    raise notice 'P4 verified: green bell peppers, store isolation and role privileges';
end $$;
rollback;
