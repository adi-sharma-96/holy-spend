-- Existing hosted readers only. Run with ON_ERROR_STOP in a single transaction.
do $$ begin
    if to_regclass('public.price_store_aliases') is not null then
        grant select on public.price_store_aliases to expense_tracker_reader;
    end if;
end $$;
-- Both lookups are owner-scoped by RLS. No receipt choices or review payloads.
grant select (user_id, raw_name_normalized, category_id, taxonomy_node_id, concept_id, variant_id)
    on public.user_product_aliases to expense_tracker_reader;
grant select (user_id, item_id, issue_key, evidence_revision, created_at, id, decision)
    on public.product_review_decisions to expense_tracker_reader;
