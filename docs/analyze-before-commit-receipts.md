# Analyze before commit

The extraction engine is ChatGPT. The app never performs OCR.

1. The user attaches a receipt to the chat.
2. ChatGPT extracts merchant, date, currency, total, items, and adjustments.
3. For a single original purchase use `capture_receipt` once. Use
   `create_receipt_draft_from_file` for draft-only, uncertain, batch or
   adjusted documents. Without a native file parameter use `save_expense_draft`
   and disclose that the original could not be stored.
4. The backend downloads and verifies the file, normalizes reconciliation, locks
   the owner/file-hash identity, and atomically commits the populated draft and
   private original.
5. The data-only tool returns the expense and validation projection in chat
   without mounting an app.
6. If the user explicitly asks for interactive review, ChatGPT calls
   `open_expense_tracker` with `/expenses/{transaction_id}/review`.
7. Confirm only after approval of this draft. Pass `validation.transaction_id`
   and `validation.reviewed_revision` as `expected_revision` to `confirm_expense`
   with `explicit_approval` true. Resolve blocking issues first. Only pass
   `validation.warning_digest` as `acknowledged_warning_digest` after reviewing
   and accepting the warnings. Exact retries return current state.

## Choosing a reporting category

Use the most specific supported category. Keep the receipt wording, variety,
pack, channel and unit evidence separate. A reporting category alone cannot
establish a repeat product. Keep cooking coconut milk separate from drinks,
fresh herbs separate from seeds and dried spices, and whole chillies separate
from powders. Preserve uncertain pepper colours and mixed fruit blends for
review. Never resolve a conflict by price, brand alone or an omitted modifier.

## Routine example

After extraction, submit this synthetic example to `capture_receipt` using
the host's real file reference in place of the placeholders.

```json
{
  "file": {"download_url": "<host URL>", "file_id": "<file ID>"},
  "receipt": {
    "merchant_name_raw": "Example Market", "transaction_date": "2026-07-01",
    "currency": "CAD", "total_amount": "10.00",
    "items": [{"raw_name": "APPLES", "product_type": "Apples", "line_total_amount": "10.00"}]
  }
}
```

Printed rates are reconciled against measured amounts or package counts
using compatible units. Conflicts require explicit warning review even if
the receipt total balances. Preserve raw labels, normalized names, quantities, package details, printed
bases and field provenance when available. Leave missing evidence unknown.
Use the detailed draft workflow for sourced adjustments and refunds. Never
add a balancing discount or count payment credits as purchases.

## Owner consent and rollback

Leave `ROUTINE_RECEIPT_AUTO_CONFIRM_OWNER` unset by default. Only the owner
should set it to their exact `OWNER_USER_ID` in trusted private MCP server
configuration, then restart all private workers. Remove it and restart all
workers to revoke. Run the authenticated gateway and keep the upstream
private. The gateway strips caller identity headers and supplies the verified
owner and token scopes. Upgrade the gateway first. Capture needs transaction
and receipt-file write access. Older gateways cannot activate the opt-in.

Only fresh, balanced, warning-free routine purchases qualify. Automatic
approval leaves suggested classifications unreviewed and learns no aliases.
The confirmed audit event records the approval source. Uploads, prompts,
merchant matches and prior approvals cannot enable this option. Replay never
promotes a draft. A possible duplicate needs review. For a verified distinct
purchase use the draft workflow and, for a matching provider order, its
registered batch attachment and separate-purchase decision. For a revised
order attach a document version. No database migration is needed. To roll
back, revoke first, restore the previous private server and gateway and
refresh connector discovery. Previously confirmed purchases remain recorded.

## MCP discovery and callers

Use one authenticated `/mcp` connection per host for routine capture, batches,
document recovery, email processing, nutrition, analytics and the widget.
Existing `?profile=chat`, `?profile=text` and `?profile=full` URLs list the same
tools. Refresh cached discovery after upgrading. Every client now receives
the full catalog, including any enabled optional features. Each call still
requires its own permissions.

The host needs a mailbox integration to read messages. Holy Spend tracks
message IDs, claims and processing outcomes. If a host lacks native file
input, use the extracted draft path above. Text-only clients can request
the overview summary without rendering the widget.

Queue synchronization requires both
`transactions:read` and `transactions:write`. Hosted launch requires write access in addition
to `transactions:read` and `analytics:read` because it stores credentials.
The overview itself keeps its read permissions.

- Routine chat uses `capture_receipt`, `create_receipt_draft_from_file`,
  `save_expense_draft`, `validate_expense`, `confirm_expense`,
  `correct_confirmed_expense`, `search_taxonomy`, `list_expenses`,
  `get_expense`, `search_known_items`, `get_item_price_history`,
  `get_expense_analytics`, `get_nutrition_summary`, `open_expense_tracker`
  and optionally `open_hosted_tracker`.
- The widget also calls `get_expense_dashboard`, `get_personal_basket_index`,
  `get_merchant_breakdown`, `get_expense_taxonomy`, `delete_expense`,
  `get_receipt_download_url` and `delete_receipt_file`. The product panel uses
  all six product review tools below. The batch panel uses `get_receipt_batch`
  and `record_receipt_progress`. Overview text uses
  the embedded dashboard. Needs review includes confirmed unclassified entries.
- Taxonomy clients use `get_taxonomy_manifest`, `get_taxonomy_branch` and
  `resolve_expense_aliases`. Spending review uses `get_spending_transactions`,
  `list_spending_coverage`, `declare_spending_coverage`, `remove_spending_coverage`
  and `review_spending_classification`.
- Product review uses `get_product_review_queue`, `list_product_corrections`,
  `get_product_correction_history`, `preview_product_correction`,
  `decide_product_review` and `reverse_product_correction`.
- Automation uses `get_nutrition_queue`, `save_nutrition_result`,
  `search_nutrition_lookups`, `nutrition_lookup_usda`, `nutrition_lookup_usda_detail`,
  `nutrition_lookup_off`, `check_email_processed`, `check_emails_processed`,
  `claim_email_for_processing` and `record_email_processed`.
- Batch clients use `start_receipt_batch`, `get_receipt_batch`, `record_receipt_progress`
  and `confirm_receipt_batch_attachment`. Keep returned IDs internally and retry
  only failed attachments. Document and recovery tools are `record_receipt_document_event`,
  `get_receipt_document_timeline`, `attach_receipt_version_from_file`,
  `get_receipt_recovery_work` and `retry_receipt_cleanup`.

Run `python scripts/inspect_mcp_surface.py <trusted endpoint>` with
`MCP_INSPECT_TOKEN` set privately to compare paginated inventories. Byte
counts use compact UTF-8 JSON arrays of descriptors and input schemas.

There is no empty receipt envelope, preparation token, temporary staging
directory, browser upload, follow-up chat message, status tool, or duplicate
editor render.
