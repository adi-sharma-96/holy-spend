import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.config import Settings
from app.errors import ConflictError, ValidationReferenceError
from app.models import (
    ReceiptFileRecord,
    TransactionAdjustmentCreate,
    TransactionDetail,
    TransactionStatus,
    ValidationResponse,
    ValidationSeverity,
)
from app.plugin_models import (
    CatalogueEvidence,
    ExpenseCorrectionRequest,
    ExpenseDraftSaveRequest,
    ExpenseSnapshot,
    MutationResult,
    ReceiptSnapshot,
)
from app.promotions import bind, cents
from app.receipt_details import require_receipt_details
from app.receipt_files import ReceiptRepository
from app.receipt_learning import Choice, apply_products, digest, owner_lock, persist, prepare, preview, progress, record
from app.receipt_workflows import ReceiptWorkflowRepository, fingerprint
from app.reconciliation import ReconciliationService, has_blocking_issues, item_gross_total
from app.repeat_products import check_aliases
from app.repositories import TransactionRepository


class ExpenseApplicationService:
    """Shared transaction orchestration used by REST and MCP transports."""

    def __init__(self, conn: Any, user_id: UUID, settings: Settings) -> None:
        self.conn = conn
        self.user_id = user_id
        self.settings = settings
        self.transactions = TransactionRepository(conn, user_id)
        self.receipts = ReceiptRepository(conn, user_id)

    def catalogue_evidence(self, transaction: TransactionDetail) -> list[CatalogueEvidence]:
        """Read every line, including resolved, rejected and non-purchase rows."""
        rows = self.conn.execute(
            """select i.id, i.raw_name, i.brand, i.evidence_revision,
                      (select d.decision from product_review_decisions d
                       where d.user_id=i.user_id and d.item_id=i.id and d.issue_key='product_data'
                         and d.evidence_revision=i.evidence_revision
                       order by d.created_at desc, d.id desc limit 1) as review_decision
               from transaction_items i
               where i.user_id=%(owner)s and i.transaction_id=%(transaction)s order by i.id""",
            {"owner": self.user_id, "transaction": transaction.id},
        ).fetchall()
        if {r["id"]: r["evidence_revision"] for r in rows} != {
            i.id: i.evidence_revision for i in transaction.items
        }:
            raise ConflictError("Expense changed during evidence read. Reload the transaction.")
        check_aliases(self.conn, self.user_id, rows)
        return [CatalogueEvidence.model_validate(row) for row in rows]

    def get_expense(self, transaction_id: UUID) -> ExpenseSnapshot:
        transaction = self.transactions.get_transaction(transaction_id)
        receipt = self.receipts.get_receipt_for_transaction(transaction_id)
        receipt_snapshot = None
        if receipt is not None:
            files: list[ReceiptFileRecord] = [owned.public_record() for owned in self.receipts.list_files(receipt.id)]
            receipt_snapshot = ReceiptSnapshot(receipt=receipt, files=files)
        review = None
        if transaction.status == TransactionStatus.DRAFT:
            review = preview(self.conn, self.user_id, transaction)
        return ExpenseSnapshot(transaction=transaction, receipt=receipt_snapshot, product_review=review)

    def save_draft(self, request: ExpenseDraftSaveRequest) -> MutationResult:
        if request.draft.currency not in self.settings.supported_currencies:
            raise ValidationReferenceError(f"Unsupported currency: {request.draft.currency}")

        request_hash = self._request_hash(request)
        self.transactions.acquire_mutation_lock(request.client_request_id)
        previous = self.transactions.get_mutation_result(request.client_request_id)
        if previous is not None:
            if previous["request_hash"] != request_hash:
                raise ConflictError("client_request_id was already used for a different draft payload")
            return MutationResult(
                expense=self.get_expense(previous["transaction_id"]),
                idempotent_replay=True,
            )

        if request.draft.source_type != "manual" or request.draft.ingestion_method in ("receipt", "email"):
            require_receipt_details(request.draft)
        payload = request.draft.transaction_payload()
        if request.transaction_id is None:
            transaction = self.transactions.create_draft(payload)
        else:
            _status, actual_revision = self.transactions.lock_draft(request.transaction_id)
            if request.expected_revision is None:
                raise ConflictError("expected_revision is required when replacing an existing draft")
            if request.expected_revision != actual_revision:
                raise ConflictError("Draft changed since it was loaded; refresh it before applying further edits")
            transaction = self.transactions.replace_draft(request.transaction_id, payload)

        transaction = self._add_indexed_adjustments(transaction, request)
        self.transactions.record_mutation_result(
            request.client_request_id,
            request_hash,
            transaction.id,
        )
        return MutationResult(expense=self.get_expense(transaction.id))

    def validate(self, transaction_id: UUID) -> ValidationResponse:
        transaction = self.transactions.get_transaction(transaction_id)
        delta, issues = ReconciliationService(self.settings).validate(transaction)
        persisted = self.transactions.set_validation_result(transaction_id, delta, issues)
        reviewed = self.transactions.get_transaction(transaction_id)
        item_delta = (
            (reviewed.subtotal_amount - item_gross_total(reviewed)).quantize(Decimal("0.01"))
            if reviewed.subtotal_amount is not None and reviewed.items else None
        )
        warnings = [
            {"code": candidate.code, "metadata": candidate.metadata}
            for candidate in issues if candidate.severity == ValidationSeverity.WARNING
        ]
        return ValidationResponse(
            transaction_id=transaction_id,
            reconciliation_delta_amount=delta,
            item_subtotal_delta_amount=item_delta,
            reviewed_revision=reviewed.updated_at,
            warning_digest=fingerprint(warnings) if warnings else None,
            issues=persisted,
        )

    def correct_confirmed(self, request: ExpenseCorrectionRequest) -> MutationResult:
        """Replace a confirmed record atomically, preserving an audit snapshot."""
        if not request.explicit_approval:
            raise ConflictError("Explicit user approval is required before correcting a confirmed expense")
        if request.draft.currency not in self.settings.supported_currencies:
            raise ValidationReferenceError(f"Unsupported currency: {request.draft.currency}")

        request_hash = self._request_hash(request)
        self.transactions.acquire_mutation_lock(request.client_request_id)
        previous = self.transactions.get_mutation_result(request.client_request_id)
        if previous is not None:
            if previous["request_hash"] != request_hash:
                raise ConflictError("client_request_id was already used for a different correction")
            return MutationResult(
                expense=self.get_expense(previous["transaction_id"]),
                idempotent_replay=True,
            )

        status, actual_revision = self.transactions.lock_draft(request.transaction_id)
        if status.value != "confirmed":
            raise ConflictError("Only confirmed expenses can use the correction workflow")
        if request.expected_revision != actual_revision:
            raise ConflictError("Expense changed since it was loaded; refresh it before applying the correction")

        transaction = self.transactions.replace_confirmed(
            request.transaction_id,
            request.draft.transaction_payload(),
            request.correction_reason,
        )
        transaction = self._add_indexed_adjustments(
            transaction,
            request,
            correction_reason=request.correction_reason,
        )
        validation = self.validate(transaction.id)
        if has_blocking_issues(validation.issues):
            raise ConflictError("The correction has blocking validation issues and was not applied")
        self.transactions.record_mutation_result(
            request.client_request_id,
            request_hash,
            transaction.id,
        )
        return MutationResult(expense=self.get_expense(transaction.id))

    def save_review(self,tx:UUID,revision:datetime|None,token:str,choices:list[Choice])->ExpenseSnapshot:
        owner_lock(self.conn,self.user_id)
        status,current=self.transactions.lock_draft(tx)
        if status!=TransactionStatus.DRAFT or revision!=current:
            raise ConflictError("Draft changed")
        t=self.transactions.get_transaction(tx)
        context:dict[str,Any]={}
        review=preview(self.conn,self.user_id,t,lock=True,context=context)
        answers=prepare(t,review,context,choices)
        if token!=review["token"]:
            if answers and answers==review["answers"]:
                return self.get_expense(tx)
            raise ConflictError("Product review changed")
        persist(self.conn,self.user_id,tx,context,answers)
        return self.get_expense(tx)

    def confirm(
        self,
        transaction_id: UUID,
        explicit_approval: bool,
        expected_revision: datetime | None = None,
        acknowledged_warning_digest: str | None = None,
        review_token: str | None = None, choices: list[Choice] | None = None,
    ) -> TransactionDetail:
        if not explicit_approval:
            raise ConflictError("Explicit user approval is required before confirmation")
        return self._confirm(transaction_id, expected_revision, acknowledged_warning_digest, standing=False,
                             review_token=review_token, choices=choices)

    def confirm_routine_receipt(self, transaction_id: UUID, revision: datetime, token: str) -> TransactionDetail:
        return self._confirm(transaction_id, revision, None, standing=True, review_token=token)

    def _confirm(
        self, transaction_id: UUID, expected_revision: datetime | None,
        acknowledged_warning_digest: str | None, *, standing: bool,
        review_token: str | None = None, choices: list[Choice] | None = None,
    ) -> TransactionDetail:
        if review_token or standing or choices:
            owner_lock(self.conn,self.user_id)
        approval=digest([transaction_id,expected_revision,acknowledged_warning_digest,review_token,
                         [c.model_dump(mode="json") for c in choices or []]])
        status, revision = self.transactions.lock_draft(transaction_id)
        if status == TransactionStatus.CONFIRMED:
            if (review_token or choices) and (
                progress(self.conn,self.user_id,transaction_id).get("approval_hash")!=approval
            ):
                raise ConflictError("A different review was already confirmed")
            return self.transactions.get_transaction(transaction_id)
        if status != TransactionStatus.DRAFT or expected_revision is None or expected_revision != revision:
            raise ConflictError("Draft revision changed; validate and review the current draft before confirmation")
        transaction = self.transactions.get_transaction(transaction_id)
        delta, issues = ReconciliationService(self.settings).validate(transaction)
        if has_blocking_issues(issues):
            raise ConflictError("Blocking validation issues must be resolved before confirmation")
        warnings = [
            {"code": candidate.code, "metadata": candidate.metadata}
            for candidate in issues
            if candidate.severity == ValidationSeverity.WARNING
        ]
        if warnings and acknowledged_warning_digest != fingerprint(warnings):
            raise ConflictError("Warnings changed or were not acknowledged for this revision")
        if choices and not review_token:
            raise ConflictError("Review current products first")
        if not review_token and progress(self.conn, self.user_id, transaction_id).get("answers"):
            raise ConflictError("Include the reviewed product answers before approval")
        if review_token or standing:
            context:dict[str,Any]={}
            review = preview(self.conn, self.user_id, transaction, lock=True,context=context)
            if review["token"] != review_token or (standing and (choices or not review["clean"])):
                raise ConflictError("Product evidence changed. Review the draft again")
        if standing and (
            self.settings.routine_receipt_auto_confirm_owner != self.user_id
            or self.settings.owner_user_id != self.user_id
            or transaction.source_type != "receipt" or transaction.transaction_type != "expense"
            or transaction.adjustments or delta != 0 or warnings or transaction.total_amount <= 0
        ):
            raise ConflictError("Routine receipt authorization or validation changed")
        if review_token or standing:
            submitted = {str(choice.item_id) for choice in choices or []}
            if any(answer["item_id"] not in submitted for answer in review["answers"]):
                raise ConflictError("Include the reviewed product answers before approval")
            answers=prepare(transaction,review,context,choices or [])
            apply_products(self.conn,self.user_id,transaction,review,context,choices or [])
            persist(self.conn,self.user_id,transaction_id,context,answers,approval)
        self.transactions.set_validation_result(transaction_id, delta, issues)
        confirmed = self.transactions.confirm_transaction(transaction_id, standing=standing)
        if review_token or standing:
            # Classification approval bumps the item revision. Bind the observation to
            # that final revision in the same transaction as the expense.
            record(self.conn, self.user_id, confirmed, review, choices or [])
        ReceiptWorkflowRepository(self.conn, self.user_id).sync_confirmed(transaction_id)
        return confirmed

    def _add_indexed_adjustments(
        self,
        transaction: TransactionDetail,
        request: ExpenseDraftSaveRequest | ExpenseCorrectionRequest,
        *,
        correction_reason: str | None = None,
    ) -> TransactionDetail:
        for adjustment in request.draft.adjustments:
            item_id = None
            if adjustment.item_index is not None:
                try:
                    item_id = transaction.items[adjustment.item_index].id
                except IndexError as error:
                    raise ValidationReferenceError(
                        f"Adjustment item_index {adjustment.item_index} is outside the items list"
                    ) from error
            metadata = dict(adjustment.metadata)
            if adjustment.promotion:
                try:
                    metadata["price_promotion"] = {
                        **bind(adjustment.promotion, request.draft.items, transaction.items),
                        "credit_cents": cents(abs(adjustment.amount)),
                    }
                except ValueError as exc:
                    raise ValidationReferenceError(str(exc)) from exc
            self.transactions.add_adjustment(
                transaction.id,
                TransactionAdjustmentCreate(
                    item_id=item_id,
                    type=adjustment.type,
                    subtype=adjustment.subtype,
                    amount=adjustment.amount,
                    description=adjustment.description,
                    raw_label=adjustment.raw_label,
                    affects_total=adjustment.affects_total,
                    metadata=metadata,
                    correction_reason=correction_reason,
                ),
            )
        return self.transactions.get_transaction(transaction.id)

    @staticmethod
    def _request_hash(request: ExpenseDraftSaveRequest | ExpenseCorrectionRequest) -> str:
        canonical = request.model_dump(
            mode="json",
            exclude={"client_request_id"},
        )
        # Preserve pre-promotion request hashes for retries of saved receipts.
        for adjustment in canonical["draft"]["adjustments"]:
            if adjustment.get("promotion") is None:
                adjustment.pop("promotion", None)
        encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
