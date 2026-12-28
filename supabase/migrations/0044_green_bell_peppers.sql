-- Add a separate pepper leaf. Historical assignments require item-level review.
begin;

do $$
declare
    version_key constant uuid := 'c39450a8-ead7-53d3-821f-956df5f5eba5';
    pepper_id constant uuid := 'cc34ac9a-bdf8-59de-b1e1-ca261a954af0';
    nightshade_id constant uuid := '39bc80b0-9ac4-5b8d-b49f-936e5899dbbd';
begin
    update taxonomy_versions
    set content_hash = '8fb357da65055bdb5a8bacd23a668518f935693664283c4269383806da5fd2ac'
    where id = version_key and content_hash in (
        'b565cbb535079cbf157b8621195099ebd60f98f022f63bbe8f99340fa258dbd6',
        '8fb357da65055bdb5a8bacd23a668518f935693664283c4269383806da5fd2ac'
    );
    if not found then
        raise exception 'Unexpected taxonomy version. Check the installed catalog before upgrading.';
    end if;

    insert into taxonomy_nodes (id, version_id, stable_key, parent_id, level, name,
        description, sort_order, is_assignable, allowed_transaction_types, metadata)
    values (pepper_id, version_key, 'food_dining.groceries.produce.vegetables.nightshades.green_bell_peppers',
        nightshade_id, 6, 'Green Bell Peppers', 'Green Bell Peppers', 40, true,
        array['expense', 'refund']::transaction_type[], '{}'::jsonb)
    on conflict (version_id, stable_key) do nothing;

    insert into taxonomy_node_closure (version_id, ancestor_id, descendant_id, distance)
    select version_key, pepper_id, pepper_id, 0
    union all
    select version_key, ancestor_id, pepper_id, distance + 1
    from taxonomy_node_closure where version_id = version_key and descendant_id = nightshade_id
    on conflict do nothing;
    if (select count(*) from taxonomy_node_closure
        where version_id = version_key and descendant_id = pepper_id) <> 6 then
        raise exception 'Incomplete green bell pepper taxonomy path';
    end if;

    insert into taxonomy_synonyms (version_id, node_id, term, locale)
    values (version_key, pepper_id, 'green bell pepper', 'en')
    on conflict do nothing;
end $$;
commit;
