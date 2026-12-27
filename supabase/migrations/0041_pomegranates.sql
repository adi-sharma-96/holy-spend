-- Add a separate fruit leaf. Historical assignments require item-level review.
begin;

do $$
declare
    version_key constant uuid := 'c39450a8-ead7-53d3-821f-956df5f5eba5';
    fruit_id constant uuid := 'ef4d153c-5c4d-55f1-884f-4b7c9d856b1c';
    tropical_id constant uuid := '726804fa-8774-545e-8281-e31dc1ac4bff';
begin
    update taxonomy_versions
    set content_hash = 'b565cbb535079cbf157b8621195099ebd60f98f022f63bbe8f99340fa258dbd6'
    where id = version_key and content_hash in (
        '3dba3f1083b8bd3b3490864582a1f6cb4b7356a2dfe2bde264fc9679e9875642',
        'b565cbb535079cbf157b8621195099ebd60f98f022f63bbe8f99340fa258dbd6'
    );
    if not found then
        raise exception 'Unexpected taxonomy version. Check the installed catalog before upgrading.';
    end if;

    insert into taxonomy_nodes (id, version_id, stable_key, parent_id, level, name,
        description, sort_order, is_assignable, allowed_transaction_types, metadata)
    values (fruit_id, version_key, 'food_dining.groceries.produce.fruit.tropical.pomegranates',
        tropical_id, 6, 'Pomegranates', 'Pomegranates', 130, true,
        array['expense', 'refund']::transaction_type[], '{}'::jsonb)
    on conflict (version_id, stable_key) do nothing;

    insert into taxonomy_node_closure (version_id, ancestor_id, descendant_id, distance)
    select version_key, fruit_id, fruit_id, 0
    union all
    select version_key, ancestor_id, fruit_id, distance + 1
    from taxonomy_node_closure where version_id = version_key and descendant_id = tropical_id
    on conflict do nothing;
    if (select count(*) from taxonomy_node_closure
        where version_id = version_key and descendant_id = fruit_id) <> 6 then
        raise exception 'Incomplete pomegranate taxonomy path';
    end if;

    insert into taxonomy_synonyms (version_id, node_id, term, locale)
    values (version_key, fruit_id, 'pomegranate', 'en'), (version_key, fruit_id, 'anar', 'en')
    on conflict do nothing;
end $$;
commit;
