-- Reporting leaves only. No purchase, alias or identity changes.
begin;
do $$
declare
    v constant uuid := 'c39450a8-ead7-53d3-821f-956df5f5eba5';
    n record;
begin
    update taxonomy_versions set content_hash = '01645e78454d1fef8bf46bcc06c1e22f5d5c89288ab1fb97d113533bcc07b46a'
    where id = v and content_hash in (
        '8fb357da65055bdb5a8bacd23a668518f935693664283c4269383806da5fd2ac',
        '01645e78454d1fef8bf46bcc06c1e22f5d5c89288ab1fb97d113533bcc07b46a'
    );
    if not found then
        raise exception 'Unexpected taxonomy version';
    end if;
    for n in select * from (values
        ('c4450805-329c-5a89-b335-395786f0a8e4', 'food_dining.groceries.produce.fruit.tropical.amla', '726804fa-8774-545e-8281-e31dc1ac4bff', 'Indian Gooseberries', 6, 140, array['amla']::text[]),
        ('180f7b00-7b59-525e-aa58-4903ebcf975b', 'food_dining.groceries.produce.vegetables.roots_tubers.eddoes', '01812e3a-bcb1-543a-abe0-5d292c91ec45', 'Eddoes', 6, 60, array['eddo']::text[]),
        ('634be843-ffd7-52b5-b4b7-652398eca1b7', 'food_dining.groceries.produce.vegetables.nightshades.thai_chilies', '39bc80b0-9ac4-5b8d-b49f-936e5899dbbd', 'Thai Chili Peppers', 6, 50, array['thai chillies']::text[]),
        ('f9804030-c7c7-5f5b-8360-fe90c59bf2ed', 'food_dining.groceries.produce.vegetables.nightshades.hungarian_hot_peppers', '39bc80b0-9ac4-5b8d-b49f-936e5899dbbd', 'Hungarian Hot Peppers', 6, 60, array[]::text[]),
        ('45071ed0-ab7a-516d-86ee-a5863381a918', 'food_dining.groceries.produce.vegetables.nightshades.cubanelle_peppers', '39bc80b0-9ac4-5b8d-b49f-936e5899dbbd', 'Cubanelle Peppers', 6, 70, array[]::text[]),
        ('c553342a-13f6-58b0-a1bc-cf55bca9d72e', 'food_dining.groceries.produce.vegetables.nightshades.red_bell_peppers', '39bc80b0-9ac4-5b8d-b49f-936e5899dbbd', 'Red Bell Peppers', 6, 80, array[]::text[]),
        ('b54fead7-f5eb-59c7-a140-d4e8feb0c3e2', 'food_dining.groceries.produce.vegetables.nightshades.orange_bell_peppers', '39bc80b0-9ac4-5b8d-b49f-936e5899dbbd', 'Orange Bell Peppers', 6, 90, array[]::text[]),
        ('2cccb776-4c07-5f05-9208-77e5ba1767aa', 'food_dining.groceries.produce.vegetables.baby_corn', '43f4fea3-9737-5e0d-8447-a95981ca139e', 'Baby Corn', 5, 110, array[]::text[]),
        ('2aa029fb-4370-5e74-8864-c960d4e9725b', 'food_dining.groceries.produce.herbs_aromatics.curry_leaves', '071e8b0a-febb-5066-a4c3-ca7ab457cfb6', 'Fresh Curry Leaves', 5, 70, array[]::text[]),
        ('131e4c82-e2d3-59ce-bcc2-bc2e6611e090', 'food_dining.groceries.produce.herbs_aromatics.fenugreek_leaves', '071e8b0a-febb-5066-a4c3-ca7ab457cfb6', 'Fresh Fenugreek Leaves', 5, 80, array['fresh methi']::text[]),
        ('6508983c-fe80-590f-b940-89f157500767', 'food_dining.groceries.grains_pasta.flour.rice_flour', '76fc65b5-0dc8-5318-b6c8-46c29dbc1f1e', 'Rice Flour', 5, 80, array[]::text[]),
        ('39052458-6a8c-5d28-89ac-0b1b22dcba50', 'food_dining.groceries.grains_pasta.tapioca_pearls', '06b879c7-90a2-52c3-9494-520bcf50012b', 'Tapioca Pearls', 4, 80, array['sabudana']::text[]),
        ('2aee3b4c-f15a-537f-bf77-de10a7392078', 'food_dining.groceries.pantry_cooking.sauces_condiments.salsa', 'd3902769-69b7-5cdb-998a-f5b7079871d3', 'Salsa', 5, 80, array[]::text[]),
        ('60fac934-e35f-513f-bdef-a906db0c927b', 'food_dining.groceries.pantry_cooking.sauces_condiments.pickles', 'd3902769-69b7-5cdb-998a-f5b7079871d3', 'Pickles', 5, 90, array[]::text[]),
        ('34c5bfa7-e3ac-5fe3-8cb6-6e54b714c608', 'food_dining.groceries.pantry_cooking.sauces_condiments.pickled_peppers', 'd3902769-69b7-5cdb-998a-f5b7079871d3', 'Pickled Peppers', 5, 100, array[]::text[]),
        ('35db865d-9488-5034-a675-d4031e872785', 'food_dining.groceries.pantry_cooking.sauces_condiments.tamarind', 'd3902769-69b7-5cdb-998a-f5b7079871d3', 'Tamarind', 5, 110, array[]::text[]),
        ('53ba8368-fe58-5950-a0e2-5f531b630bec', 'food_dining.groceries.pantry_cooking.cooking_coconut_milk', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Cooking Coconut Milk', 4, 100, array[]::text[]),
        ('2d5ddb09-7c4c-585f-b4c7-ddfca65b9304', 'food_dining.groceries.pantry_cooking.garam_masala', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Garam Masala', 4, 110, array[]::text[]),
        ('336d64ba-50a6-5906-8b50-ea3c4659a22a', 'food_dining.groceries.pantry_cooking.mustard_seeds', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Mustard Seeds', 4, 120, array[]::text[]),
        ('d569fc7b-de00-5c66-b65f-94cad9d7600c', 'food_dining.groceries.pantry_cooking.fenugreek_seeds', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Fenugreek Seeds', 4, 130, array[]::text[]),
        ('39016c88-b5c4-5b51-a054-71541d960e38', 'food_dining.groceries.pantry_cooking.black_pepper', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Black Pepper', 4, 140, array[]::text[]),
        ('67556a79-4278-52c4-8007-49d4d7d7d282', 'food_dining.groceries.pantry_cooking.table_salt', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Table Salt', 4, 150, array[]::text[]),
        ('8a792ae7-1128-51a6-b7a5-bbb31e9b2f41', 'food_dining.groceries.pantry_cooking.chilli_powder', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Chilli Powder', 4, 160, array[]::text[]),
        ('f50295f8-8571-5a8a-8f7c-b02539242be4', 'food_dining.groceries.pantry_cooking.dried_chillies', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Whole Dried Chillies', 4, 170, array[]::text[]),
        ('468c6415-be67-5741-873e-c2d4730c341c', 'food_dining.groceries.pantry_cooking.seasoning_blends', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Seasoning Blends', 4, 180, array[]::text[]),
        ('7e271e8e-c7f7-5596-b278-73c7fe02c315', 'food_dining.groceries.pantry_cooking.dried_fenugreek', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Dried Fenugreek Leaves', 4, 190, array['kasuri methi']::text[]),
        ('f6799cc3-62d8-5ab9-b1af-bf1ca719e886', 'food_dining.groceries.pantry_cooking.chipotle_adobo', '2e29d74c-a22c-52d2-b0c3-6d57fe9db8ef', 'Chipotle Peppers in Adobo', 4, 200, array[]::text[]),
        ('dc516114-e414-5d99-b6b1-79c801c253c6', 'food_dining.groceries.snacks_confectionery.dark_chocolate', '845529e2-c530-5ac8-a007-9646ab3e4c28', 'Dark Chocolate', 4, 90, array[]::text[]),
        ('9cac984c-c0dd-57aa-894d-2b9e003c122d', 'food_dining.groceries.snacks_confectionery.chocolate_wafers', '845529e2-c530-5ac8-a007-9646ab3e4c28', 'Chocolate Wafers', 4, 100, array[]::text[]),
        ('65403bf7-076a-5ae8-8eeb-882b0bb937e6', 'food_dining.groceries.snacks_confectionery.sandwich_cookies', '845529e2-c530-5ac8-a007-9646ab3e4c28', 'Sandwich Cookies', 4, 110, array[]::text[]),
        ('a64b4428-6d89-5d7b-a8d3-8ac3786712c1', 'food_dining.groceries.snacks_confectionery.chocolate_cookies', '845529e2-c530-5ac8-a007-9646ab3e4c28', 'Chocolate Cookies', 4, 120, array[]::text[])
    ) as additions(node, key, parent, label, depth, position, terms)
    loop
        insert into taxonomy_nodes (id, version_id, stable_key, parent_id, level, name,
            description, sort_order, is_assignable, allowed_transaction_types, metadata)
        values (n.node::uuid, v, n.key, n.parent::uuid, n.depth, n.label, n.label,
            n.position, true, array['expense','refund']::transaction_type[], '{}'::jsonb)
        on conflict (version_id, stable_key) do nothing;
        if not exists (select 1 from taxonomy_nodes where version_id = v and id = n.node::uuid
            and stable_key = n.key and parent_id = n.parent::uuid and level = n.depth
            and name = n.label and is_assignable) then
            raise exception 'Conflicting taxonomy node %', n.key;
        end if;
        insert into taxonomy_node_closure (version_id, ancestor_id, descendant_id, distance)
        select v, n.node::uuid, n.node::uuid, 0
        union all
        select v, ancestor_id, n.node::uuid, distance + 1
        from taxonomy_node_closure where version_id = v and descendant_id = n.parent::uuid
        on conflict do nothing;
        if (select count(*) from taxonomy_node_closure
            where version_id = v and descendant_id = n.node::uuid) <> n.depth then
            raise exception 'Incomplete taxonomy path %', n.key;
        end if;
        insert into taxonomy_synonyms (version_id, node_id, term, locale)
        select v, n.node::uuid, term, 'en' from unnest(n.terms) as t(term)
        on conflict do nothing;
    end loop;
end $$;
commit;
