import logging
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid5

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from app.analytics import AnalyticsQueryCompiler, AnalyticsRepository
from app.application import ExpenseApplicationService
from app.clock import local_today
from app.config import Settings
from app.dashboard import DashboardRepository, dashboard_window
from app.db import user_transaction
from app.email_ingestion_repository import EmailIngestionRepository
from app.errors import (
    ConflictError,
    ExternalLookupError,
    InvalidUploadError,
    NotFoundError,
    PrincipalConfigurationError,
    StorageConfigurationError,
    StorageObjectNotFoundError,
    StorageOperationError,
    UploadRateLimitError,
    ValidationReferenceError,
)
from app.hosted_tracker import mint_tracker_launch
from app.models import (
    AdjustmentType,
    AliasResolveItem,
    AliasResolveResponse,
    AnalyticsQueryRequest,
    AnalyticsQueryResponse,
    OpenAIFileInput,
    TaxonomyBranch,
    TaxonomyManifest,
    TaxonomySearchResponse,
    TransactionListFilters,
    TransactionListResponse,
    TransactionType,
)
from app.nutrition_external_lookup import (
    get_open_food_facts_by_barcode,
    get_usda_food_detail,
    new_off_client,
    new_usda_client,
    search_open_food_facts,
    search_usda_foods,
)
from app.nutrition_repository import NutritionRepository
from app.plugin_models import (
    CheckEmailProcessedRequest,
    CheckEmailProcessedResponse,
    CheckEmailsProcessedRequest,
    CheckEmailsProcessedResponse,
    ClaimEmailForProcessingRequest,
    ClaimEmailForProcessingResponse,
    CoverageDeclaration,
    CoverageInput,
    DashboardPeriod,
    ExpenseCorrectionRequest,
    ExpenseDashboard,
    ExpenseDashboardRequest,
    ExpenseDraftInput,
    ExpenseDraftSaveRequest,
    ExpenseSnapshot,
    ExpenseTaxonomy,
    ExpenseValidationResult,
    ItemPriceHistory,
    ItemPriceHistoryRequest,
    MerchantBreakdownRequest,
    MerchantBreakdownResponse,
    MutationResult,
    NutritionQueueRequest,
    NutritionQueueResponse,
    NutritionResultInput,
    NutritionResultResponse,
    NutritionSummary,
    NutritionSummaryRequest,
    OpenFoodFactsSearchResponse,
    OperationResult,
    PersonalBasketIndex,
    PersonalBasketRequest,
    ReceiptDownloadPublic,
    ReceiptFileRequirements,
    RecordEmailProcessedRequest,
    SearchKnownItemsRequest,
    SearchKnownItemsResponse,
    SearchNutritionLookupsRequest,
    SearchNutritionLookupsResponse,
    SpendingReview,
    SpendingReviewInput,
    SpendingTransaction,
    UsdaFoodCandidate,
    UsdaFoodSearchResponse,
    WidgetView,
)
from app.principal import SingleUserPrincipalResolver
from app.product_review import (
    ProductReviewRepository,
    ReviewDecisionRequest,
    ReviewDecisionResult,
    ReviewPreview,
    ReviewPreviewRequest,
    ReviewReverseRequest,
)
from app.receipt_commit import ReceiptCommitSaga, deterministic_object_key
from app.receipt_details import MissingReceiptDetails, require_receipt_details
from app.receipt_downloads import RemoteReceiptDownloader
from app.receipt_extraction import ReceiptCommitRequest, ReceiptCommitResult
from app.receipt_files import ALLOWED_RECEIPT_TYPES, ReceiptFileService, ReceiptRepository
from app.receipt_learning import Choice, MemoryChange, candidates, change_memory, inspect_memory, scope
from app.receipt_learning import resolve as resolve_product
from app.receipt_normalization import normalize_receipt_savings
from app.receipt_recovery import CleanupAttempt, ReceiptRecoveryRepository
from app.receipt_workflows import (
    AttachmentProgress,
    BatchInput,
    BatchRecord,
    DocumentEventInput,
    ReceiptWorkflowRepository,
    VersionAttachInput,
    fingerprint,
)
from app.reconciliation import has_blocking_issues, item_gross_total
from app.repositories import TaxonomyRepository, TransactionRepository
from app.routine_receipt import RoutineReceipt
from app.spending import SpendingRepository
from app.storage_dependencies import get_object_storage, get_upload_rate_limiter

logger = logging.getLogger(__name__)

# ChatGPT treats UI resource URIs as cache keys. A schema prefix handles changes
# to resource semantics; the content digest prevents changed bundles from ever
# being published under a stale URI.
WIDGET_SCHEMA_VERSION = "v40"
WIDGET_BUILD_PATH = Path(__file__).resolve().parent.parent / "widget" / "dist" / "index.html"


def _widget_content_version(path: Path = WIDGET_BUILD_PATH) -> str:
    if not path.exists():
        return f"{WIDGET_SCHEMA_VERSION}-source"
    digest = sha256(path.read_bytes()).hexdigest()[:12]
    return f"{WIDGET_SCHEMA_VERSION}-{digest}"


WIDGET_VERSION = _widget_content_version()
WIDGET_URI = f"ui://holy-spend/app-{WIDGET_VERSION}.html"
WIDGET_MIME_TYPE = "text/html;profile=mcp-app"
EXPECTED_ERRORS = (
    ConflictError,
    ExternalLookupError,
    InvalidUploadError,
    NotFoundError,
    PrincipalConfigurationError,
    StorageConfigurationError,
    StorageObjectNotFoundError,
    StorageOperationError,
    UploadRateLimitError,
    ValidationReferenceError,
)


def _safe[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except EXPECTED_ERRORS as error:
        raise ValueError(str(error)) from None
    except Exception:
        logger.exception("Unexpected MCP tool failure")
        raise RuntimeError("The expense tracker could not complete that request") from None


def _hidden_result(
    structured: Any,
    message: str,
    hidden_meta: dict[str, Any],
) -> CallToolResult:
    structured_content = structured.model_dump(mode="json") if hasattr(structured, "model_dump") else structured
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structuredContent=structured_content,
        _meta=hidden_meta,
    )


def tracker_text(view: WidgetView) -> str:
    if view.route != "/overview":
        return f"Expense Tracker · {view.route.split('/')[1].capitalize()}"
    data = view.data.get("dashboard")
    if not data:
        return "Tracker overview unavailable. Please try again."
    dashboard = ExpenseDashboard.model_validate(data)
    amounts = [
        f"{total.currency} {total.current_amount:.2f}" for total in dashboard.totals
        if not total.buckets or any(bucket.current_count for bucket in total.buckets)
    ]
    window = dashboard.window
    spend = "Recorded confirmed spend: " + ", ".join(amounts) if amounts else "No confirmed spending recorded."
    return f"{window.current_start} to {window.current_end}\n{spend}\nNeeds review: {dashboard.needs_review_count}"


def _render_result(
    view: WidgetView,
) -> CallToolResult:
    return _hidden_result(
        view,
        tracker_text(view),
        {
            "ui": {"resourceUri": WIDGET_URI},
            "openai/outputTemplate": WIDGET_URI,
        },
    )


def _widget_html() -> str:
    if WIDGET_BUILD_PATH.exists():
        return WIDGET_BUILD_PATH.read_text(encoding="utf-8")
    return """<!doctype html>
<html><body><main>
<h1>Holy Spend widget is not built</h1>
<p>Run <code>npm install</code> and <code>npm run build</code> in <code>widget/</code>.</p>
</main></body></html>"""


def tool_scopes(name: str) -> set[str]:
    if name in {"get_expense_taxonomy", "search_taxonomy", "get_taxonomy_branch", "get_taxonomy_manifest"}:
        return {"taxonomy:read"}
    if name == "resolve_expense_aliases":
        return {"aliases:read"}
    if name in {"get_receipt_download_url", "get_receipt_document_timeline"}:
        return {"transactions:read", "receipt_files:read"}
    if name in {"capture_receipt", "create_receipt_draft_from_file", "attach_receipt_version_from_file",
                "delete_receipt_file", "delete_expense", "retry_receipt_cleanup"}:
        return {"transactions:write", "receipt_files:write"}
    if name in {"get_expense_dashboard", "get_expense_analytics", "get_item_price_history",
                "get_personal_basket_index", "get_merchant_breakdown", "get_nutrition_summary",
                "open_expense_tracker"}:
        return {"transactions:read", "analytics:read"}
    if name == "get_nutrition_queue":  # Synchronizes stored rows before returning them.
        return {"transactions:read", "transactions:write"}
    if name == "open_hosted_tracker":  # Mints a credential and removes expired sessions.
        return {"transactions:read", "analytics:read", "transactions:write"}
    if name in {
        "list_expenses", "get_expense", "get_spending_transactions", "list_spending_coverage",
        "get_product_review_queue", "list_product_corrections", "get_product_correction_history",
        "preview_product_correction", "search_known_items", "search_nutrition_lookups",
        "check_email_processed", "check_emails_processed", "nutrition_lookup_usda",
        "nutrition_lookup_usda_detail", "nutrition_lookup_off", "get_receipt_batch", "get_receipt_recovery_work",
    }:
        return {"transactions:read"}
    # Unlisted actions default to write access, including validation which persists issues.
    return {"transactions:write"}


class SpendMCP(FastMCP[None]):
    owner: UUID | None = None

    def authenticated_owner(self, owner: UUID) -> bool:
        try:
            request = self.get_context().request_context.request
        except ValueError:
            return False
        return request is not None and request.headers.get("x-spend-owner") == str(owner)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        try:
            request = self.get_context().request_context.request
        except ValueError:
            request = None
        if request and "x-spend-owner" in request.headers:
            if request.headers["x-spend-owner"] != str(self.owner):
                raise ValueError("Wrong MCP owner")
            scopes = set(request.headers.get("x-spend-scopes", "").split())
            if "*" not in scopes:
                required = tool_scopes(name)
                if not required.issubset(scopes):
                    raise ValueError("Missing MCP permissions")
        return await super().call_tool(name, arguments)


def create_mcp_server(settings: Settings) -> FastMCP[None]:
    resolver = SingleUserPrincipalResolver(settings)
    usda_client = new_usda_client(settings.nutrition_lookup_timeout_seconds)
    off_client = new_off_client(settings.nutrition_lookup_timeout_seconds)
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(settings.allowed_mcp_hosts()),
        allowed_origins=list(settings.allowed_mcp_origins()),
    )
    server = SpendMCP(
        "Holy Spend",
        instructions=(
            "Read the file visually. Recheck merchant, date, currency, charged lines and total, then ask once "
            "for all unresolved essentials. Never invent discounts. For an additional discount or coupon, use "
            "promotion.scope product (item, multi-buy or brand), basket (general coupon), or fee only with "
            "specific terms. Include promotion.evidence and every eligible zero-based purchase index in "
            "promotion.eligible ([] for fees). Use actual capped savings, never a guessed percentage. "
            "Do not reapply net savings or count payments as discounts. Ask once about unclear scope, "
            "otherwise omit promotion. Preserve raw text, delivered variants, "
            "brand, package sizes/counts, quantities, printed bases and field_provenance when available. "
            "Leave unknown enrichment blank. Never present inference as owner confirmation. "
            "Use capture_receipt once for one clear original purchase. No taxonomy or validation call needed. "
            "If file input is unsupported, never invent a URL. For optional unknown classifications in a "
            "receipt draft use unclassified.needs_review. Use observed_receipt for printed details and "
            "user_confirmed only for owner answers. Do not guess measurements or identities. "
            "For draft-only requests, adjustments, uncertain totals or multiple documents use "
            "create_receipt_draft_from_file and the full workflow. Without file support use save_expense_draft "
            "and disclose that the original was not stored. Never repeat download URLs. "
            "Report persisted status. Confirm a draft only with explicit approval for its reviewed_revision "
            "and acknowledged warnings. Keep wallet events separate. For batches register attachments via "
            "start_receipt_batch and mark each extracting via record_receipt_progress before saving its draft. "
            "Resume with get_receipt_batch, retry only incomplete files. Never ask for IDs. "
            "Summarize date, merchant, total, matched count. Ask once across all drafts about exceptions only. "
            "Offer Other or Unknown per line. Never treat payment approval as permission to remember. "
            "Email imports stay drafts until reviewed. Never use a product answer to approve a purchase. "
            "For inbox imports, check_emails_processed before claiming each new message with "
            "claim_email_for_processing. Record outcomes with record_email_processed. "
            "Use get_nutrition_summary for reports and get_nutrition_queue for enrichment. "
            "Use open_expense_tracker for tracker requests, default overview. Keep currencies separate. "
            "Display unit prices to two decimals, using <0.01 for positive sub-cent rates. "
            "Keep full precision for calculations and receipt inputs."
        ),
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=transport_security,
    )

    server.owner = settings.owner_user_id

    def resource_meta(description: str) -> dict[str, Any]:
        return {
            "ui": {
                "prefersBorder": False,
                "csp": {
                    "connectDomains": list(settings.widget_connect_domains()),
                    "resourceDomains": list(settings.widget_resource_domains()),
                },
            },
            "openai/widgetDescription": description,
            "openai/widgetPrefersBorder": False,
            "openai/widgetCSP": {
                "connect_domains": list(settings.widget_connect_domains()),
                "resource_domains": list(settings.widget_resource_domains()),
            },
        }

    @server.resource(
        WIDGET_URI,
        name="holy-spend-app",
        title="Holy Spend",
        description="Versioned mobile-first expense tracker, editor, history, and price browser.",
        mime_type=WIDGET_MIME_TYPE,
        meta=resource_meta(
            "A mobile-first expense tracker with swipeable inline highlights and focused fullscreen "
            "screens for Overview, Activity, Price Watch, and receipt/manual review."
        ),
    )
    def app_resource() -> str:
        return _widget_html()

    @server.tool(
        title="Get expense taxonomy",
        description=(
            "Use this when you need the allowed categories and themes before classifying receipt or manual items."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_expense_taxonomy() -> ExpenseTaxonomy:
        def action() -> ExpenseTaxonomy:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                repository = TaxonomyRepository(conn)
                manifest = repository.manifest()
                return ExpenseTaxonomy(
                    version=manifest.version,
                    roots=manifest.roots,
                    assignable_nodes=manifest.assignable_nodes,
                    facets=manifest.facets,
                    categories=repository.list_categories(),
                    themes=repository.list_themes(),
                    adjustment_types=list(AdjustmentType),
                    supported_currencies=list(settings.supported_currencies),
                    receipt_files=ReceiptFileRequirements(
                        allowed_mime_types=sorted(set(ALLOWED_RECEIPT_TYPES.values())),
                        max_file_bytes=settings.max_receipt_file_bytes,
                    ),
                )

        return _safe(action)

    @server.tool(
        title="Get taxonomy manifest",
        description=(
            "Use this when you need the active Taxonomy v2 version, six reporting levels, root domains, "
            "assignable leaves, and orthogonal facets for initialization or a complete taxonomy refresh."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_taxonomy_manifest(
        transaction_type: TransactionType | None = None,
    ) -> TaxonomyManifest:
        def action() -> TaxonomyManifest:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return TaxonomyRepository(conn).manifest(
                    transaction_type=transaction_type.value if transaction_type is not None else None
                )

        return _safe(action)

    @server.tool(
        title="Get taxonomy branch",
        description=(
            "Use this when a broad domain has been identified and you need one Taxonomy v2 node, "
            "all descendants, and their complete reporting paths."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_taxonomy_branch(stable_key: str) -> TaxonomyBranch:
        def action() -> TaxonomyBranch:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return TaxonomyRepository(conn).branch(stable_key)

        return _safe(action)

    @server.tool(
        title="Search taxonomy",
        description=(
            "Use this when an expense line is ambiguous: search assignable Taxonomy v2 leaves by "
            "stable key, display name, and synonyms instead of guessing a key."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def search_taxonomy(query: str, limit: int = 20) -> TaxonomySearchResponse:
        def action() -> TaxonomySearchResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return TaxonomyRepository(conn).search(query, limit=max(1, min(limit, 50)))

        return _safe(action)

    @server.tool(
        title="Resolve expense aliases",
        description=(
            "Use this when extracted merchant or item names may match the owner's previously confirmed classifications."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def resolve_expense_aliases(
        items: list[AliasResolveItem],
        merchant_normalized: str | None = None,
    ) -> AliasResolveResponse:
        def action() -> AliasResolveResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                resolutions = TransactionRepository(conn, principal.user_id).resolve_aliases(
                    merchant_normalized,
                    items,
                )
                return AliasResolveResponse(resolutions=resolutions)

        return _safe(action)

    @server.tool(
        title="List expenses",
        description=(
            "Use this when you need paginated expense history filtered by status, date, merchant, category, source, "
            "transaction type, or currency."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def list_expenses(filters: TransactionListFilters | None = None) -> TransactionListResponse:
        def action() -> TransactionListResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return TransactionRepository(conn, principal.user_id).list_transactions(
                    filters or TransactionListFilters()
                )

        return _safe(action)

    @server.tool(
        title="Get expense",
        description=(
            "Use this when you need one complete expense draft or confirmed record, including receipt metadata."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_expense(transaction_id: UUID, include_catalogue_evidence: bool = False) -> ExpenseSnapshot:
        def action() -> ExpenseSnapshot:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                service = ExpenseApplicationService(conn, principal.user_id, settings)
                snapshot = service.get_expense(transaction_id)
                if snapshot.transaction.status == "confirmed":
                    snapshot.product_review = inspect_memory(conn, principal.user_id, snapshot.transaction)
                if include_catalogue_evidence:
                    snapshot.catalogue_evidence = service.catalogue_evidence(snapshot.transaction)
                return snapshot

        return _safe(action)

    @server.tool(
        title="Get expense analytics",
        description=(
            "Use this when you need confirmed-only spending totals, counts, quantities, averages, discounts, taxes, "
            "fees, or refunds. Monetary results stay in their recorded currencies. For a period-change percentage, "
            "use the coverage decision returned by get_expense_dashboard."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_expense_analytics(query: AnalyticsQueryRequest) -> AnalyticsQueryResponse:
        def action() -> AnalyticsQueryResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                compiler = AnalyticsQueryCompiler(today=lambda: local_today(settings))
                return AnalyticsRepository(conn, principal.user_id, compiler).query(query)

        return _safe(action)

    @server.tool(
        title="Get expense dashboard",
        description=(
            "Use this when you need the owner's focused spending overview, including period comparisons, "
            "categories, review queue, recent transactions, and trustworthy unit-price changes. Use the server's "
            "comparison labels and delta_percent only when present. Never derive a percent from recorded amounts "
            "or compare the raw monthly bars. Use get_spending_transactions to inspect included transactions. "
            "Deals show a drop from the previous purchase to the latest. Quote dates and units. "
            "A historical low is not a current store offer."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_expense_dashboard(
        request: ExpenseDashboardRequest | None = None,
    ) -> ExpenseDashboard:
        def action() -> ExpenseDashboard:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return DashboardRepository(
                    conn,
                    principal.user_id,
                    today=lambda: local_today(settings),
                    fallback_currency=settings.supported_currencies[0],
                ).get_dashboard(request or ExpenseDashboardRequest())

        return _safe(action)

    @server.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
    ))
    def get_spending_transactions(
        currency: str,
        period: DashboardPeriod = DashboardPeriod.MONTH,
        window: Literal["current", "previous"] = "current",
        limit: int = 50,
        offset: int = 0,
    ) -> list[SpendingTransaction]:
        """Use this when inspecting spending rows and recurrence evidence before classification review."""
        def action() -> list[SpendingTransaction]:
            if not 1 <= limit <= 100 or offset < 0 or currency not in settings.supported_currencies:
                raise ValueError("Use a supported currency, limit 1–100, and a non-negative offset")
            principal = resolver.resolve()
            dates = dashboard_window(period, local_today(settings))
            start, end = (
                (dates.current_start, dates.current_end) if window == "current"
                else (dates.previous_start, dates.previous_end)
            )
            with user_transaction(principal.user_id) as conn:
                return SpendingRepository(conn, principal.user_id).transactions(start, end, currency, limit, offset)

        return _safe(action)

    @server.tool(annotations=ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False,
    ))
    def list_spending_coverage() -> list[CoverageDeclaration]:
        """Use this when inspecting declared tracking, complete imports and gaps in the ledger."""
        def action() -> list[CoverageDeclaration]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return SpendingRepository(conn, principal.user_id).declarations()

        return _safe(action)

    @server.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False,
    ))
    def declare_spending_coverage(request: CoverageInput, explicit_approval: Literal[True]) -> CoverageDeclaration:
        """Use this when the owner explicitly attests ledger-wide coverage. Never infer it from receipts."""
        def action() -> CoverageDeclaration:
            if request.currency not in settings.supported_currencies or not explicit_approval:
                raise ValueError("Owner approval and a supported currency are required")
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return SpendingRepository(conn, principal.user_id).declare(request)

        return _safe(action)

    @server.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False,
    ))
    def remove_spending_coverage(declaration_id: UUID, explicit_approval: Literal[True]) -> OperationResult:
        """Use this when the owner explicitly approves removal of an incorrect coverage declaration."""
        def action() -> OperationResult:
            if not explicit_approval:
                raise ValueError("Owner approval is required")
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                SpendingRepository(conn, principal.user_id).remove_declaration(declaration_id)
            return OperationResult(message="Coverage declaration removed")

        return _safe(action)

    @server.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False,
    ))
    def review_spending_classification(request: SpendingReviewInput) -> SpendingReview:
        """Use this when recording an owner-approved classification on an inspected revision."""
        def action() -> SpendingReview:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return SpendingRepository(conn, principal.user_id).classify(request)

        return _safe(action)

    @server.tool(
        title="Get item price history",
        description=(
            "Use this when you need comparable confirmed purchase prices for one product identity; results stay "
            "separated by currency and normalized mass, volume, or count unit."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_item_price_history(request: ItemPriceHistoryRequest) -> ItemPriceHistory:
        def action() -> ItemPriceHistory:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return DashboardRepository(conn, principal.user_id).get_item_price_history(request)

        return _safe(action)

    @server.tool(
        title="Get product review queue",
        description=(
            "Use this when the owner wants to review uncertain product matches or measurements. "
            "Returns owner-scoped evidence issues, source text, reasons and priority."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def get_product_review_queue(limit: int = 50, include_suppressed: bool = False) -> list[dict[str, Any]]:
        def action() -> list[dict[str, Any]]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ProductReviewRepository(conn, principal.user_id).queue(
                    limit=max(1, min(limit, 100)), include_suppressed=include_suppressed
                )

        return _safe(action)

    @server.tool(
        title="List product corrections",
        description=(
            "Use this when the owner wants to reopen correction history after leaving the review screen. "
            "Lists current owner items with correction events, including resolved items."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def list_product_corrections(limit: int = 50) -> list[dict[str, Any]]:
        def action() -> list[dict[str, Any]]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ProductReviewRepository(conn, principal.user_id).recent_corrections(limit=limit)

        return _safe(action)

    @server.tool(
        title="Get product correction history",
        description=(
            "Use this when inspecting a reviewed item's correction history. "
            "Returns owner-scoped events and reversal state."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def get_product_correction_history(item_id: UUID) -> list[dict[str, Any]]:
        def action() -> list[dict[str, Any]]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ProductReviewRepository(conn, principal.user_id).history(item_id)

        return _safe(action)

    @server.tool(
        title="Preview product correction",
        description=(
            "Use this when preparing a product correction before confirmation. "
            "Shows exact owner-scoped records, revisions and before/after values."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def preview_product_correction(request: ReviewPreviewRequest) -> ReviewPreview:
        def action() -> ReviewPreview:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ProductReviewRepository(conn, principal.user_id).preview(request)

        return _safe(action)

    @server.tool(
        title="Decide product review",
        description=(
            "Use this when the owner has inspected the evidence and preview. "
            "Confirm, reject or defer a revision. Forget or restore only an explicitly selected store event."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    def decide_product_review(request: ReviewDecisionRequest | MemoryChange) -> ReviewDecisionResult:
        def action() -> ReviewDecisionResult:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                if isinstance(request, MemoryChange):
                    replay = change_memory(conn, principal.user_id, request)
                    return ReviewDecisionResult(operation_id=request.operation_id, decision=request.decision,
                                                affected_count=1, idempotent_replay=replay)
                return ProductReviewRepository(conn, principal.user_id).decide(request)

        return _safe(action)

    @server.tool(
        title="Reverse product correction",
        description=(
            "Use this when the owner wants to undo a correction. "
            "Reversal succeeds only while the reviewed item remains unchanged."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    def reverse_product_correction(request: ReviewReverseRequest) -> ReviewDecisionResult:
        def action() -> ReviewDecisionResult:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ProductReviewRepository(conn, principal.user_id).reverse(request)

        return _safe(action)

    @server.tool(
        title="Search known items",
        description=(
            "Use this when looking up previous purchases by name or brand. A similar name alone does not "
            "establish identity. Routine capture needs no preliminary lookup."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def search_known_items(request: SearchKnownItemsRequest) -> SearchKnownItemsResponse:
        def action() -> SearchKnownItemsResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                result = DashboardRepository(conn, principal.user_id).search_known_items(request)
                if request.merchant_name_raw:
                    history = candidates(conn, principal.user_id, scope(request.model_dump()))
                    result.product_review = resolve_product({"id": "query", "raw_name": request.query}, history)
                return result

        return _safe(action)

    @server.tool(
        title="Get personal basket index",
        description=(
            "Use this when comparing personal unit prices over 180 days. For My Inflation use "
            "mode=my_inflation (same retailer and channel). For What I Paid use mode=what_i_paid "
            "(across stores, including switches and promotions). If ambiguous explain both and default "
            "to my_inflation. Give summary, coverage and confidence. Never report savings or annual rates. "
            "Omitted mode retains the legacy blended index."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_personal_basket_index(request: PersonalBasketRequest) -> PersonalBasketIndex:
        def action() -> PersonalBasketIndex:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return DashboardRepository(conn, principal.user_id).get_personal_basket(request)

        return _safe(action)

    @server.tool(
        title="Get merchant breakdown",
        description=(
            "Use this when the owner wants to know which merchants they spent at, ranked by spend, with the same "
            "period-over-period comparison as the categories view. Rows only include merchants with spend in the "
            "current period; a merchant with no current-period visits is omitted rather than shown at zero."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_merchant_breakdown(request: MerchantBreakdownRequest) -> MerchantBreakdownResponse:
        def action() -> MerchantBreakdownResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return DashboardRepository(
                    conn,
                    principal.user_id,
                    today=lambda: local_today(settings),
                ).get_merchant_breakdown(request)

        return _safe(action)

    @server.tool(
        title="Get nutrition queue",
        description=(
            "Use this when running the scheduled nutrition lookup task. Queues any newly confirmed grocery items "
            "not already tracked, then returns a small batch of pending items awaiting a nutrition lookup. For "
            "each item, search nutrition_lookup_usda and nutrition_lookup_off first - they return structured, "
            "pre-normalized data through this server directly rather than scraped web pages, and reject "
            "internally-impossible source data automatically; fall back to general web search only for a "
            "product neither one covers. Call save_nutrition_result for each item returned before requesting "
            "another batch."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def get_nutrition_queue(request: NutritionQueueRequest | None = None) -> NutritionQueueResponse:
        def action() -> NutritionQueueResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return NutritionRepository(conn, principal.user_id).get_queue(
                    (request or NutritionQueueRequest()).limit
                )

        return _safe(action)

    @server.tool(
        title="Save nutrition result",
        description=(
            "Use this when running the scheduled nutrition lookup task, once for each item returned by "
            "get_nutrition_queue, after searching for its nutrition facts - or to correct an item that's already "
            "matched but wrong or thin (e.g. only a source-stated grade with no real macros behind it); look it "
            "up first with search_nutrition_lookups to get its id, since already-matched items never appear in "
            "get_nutrition_queue again. To enable protein cost, record protein_label from the original source basis "
            "with its source_ref. Only set product_identity_key for a verified label for that exact product. "
            "item_id must be copied exactly from the id field of a real "
            "get_nutrition_queue or search_nutrition_lookups result - never invent, guess, or reuse an id from a "
            "different run or a different item; if you're not looking at a real id from one of those two tools, "
            "call one of them again rather than fabricating one. "
            "Only report a matched result grounded "
            "in an actual source you found; report nutriments only for values that source actually gave, never a "
            "recalled or estimated number - this applies to every nutrient field (energy, protein, fat, saturated "
            "and trans fat, carbohydrates, sugars, added sugars, fiber, sodium, cholesterol, potassium, calcium, "
            "iron) without exception, and added_sugars_g is a different number from sugars_g, not a duplicate of "
            "it - only report it when the source states it separately. When the source shows an explicit "
            'serving-based breakdown (e.g. "2 tbsp (30 mL)", "1 slice (28g)"), report serving_label using the '
            "source's own wording alongside serving_size_g - never invent one for a source that only gives "
            "per-100g values. Report nutriscore_grade only when the "
            "source itself states it (e.g. an Open Food Facts page showing a Nutri-Score badge); the app computes "
            "its own deterministic grade from macros server-side and prefers that when it can, so a source-stated "
            "grade is used only as a fallback. nova_group is the one field where estimation is allowed: if the "
            "source states a NOVA group, report it with nova_group_estimated=false; if no source states one but "
            "you can model it yourself from the product's ingredient list (additives, degree of industrial "
            "processing), report your best estimate with nova_group_estimated=true so the app can label it as "
            "estimated rather than sourced. When no trustworthy source was found for the product at all, report "
            "a no-match instead of a low-confidence guess."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def save_nutrition_result(payload: NutritionResultInput) -> NutritionResultResponse:
        def action() -> NutritionResultResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return NutritionRepository(conn, principal.user_id).save_result(payload)

        return _safe(action)

    @server.tool(
        title="Search nutrition lookups",
        description=(
            "Use this when you need to find an existing nutrition_lookups row regardless of status - most "
            "importantly to correct an already-matched item, since get_nutrition_queue only ever returns "
            "pending or no_match rows and an item that's already matched (even with wrong, thin, or missing "
            "data) never appears there again. Does a real substring search on product name and brand and returns "
            "each match's id, status, current source/grade, and attempts, so you can review what's actually "
            "stored before deciding whether it needs fixing with save_nutrition_result."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def search_nutrition_lookups(request: SearchNutritionLookupsRequest) -> SearchNutritionLookupsResponse:
        def action() -> SearchNutritionLookupsResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return NutritionRepository(conn, principal.user_id).search_lookups(request)

        return _safe(action)

    @server.tool(
        title="Check email processed",
        description=(
            "Use this when running the scheduled email-receipt-ingestion task to check a single email, mainly for "
            "correcting or re-checking one message on its own - for the normal top-of-loop pass over an inbox "
            "listing, call check_emails_processed with every message id from that listing in one batch instead, "
            "it's the same check without one round-trip per email. Pass Gmail's own message id (not the subject, "
            "not a derived key). Returns whether this email has already been looked at in a prior run, and if so, "
            "what happened to it (drafted/flagged/not_a_receipt, plus the transaction_id if one was created). If "
            "processed is true, skip this email entirely - do not re-read it, re-classify it, or call "
            "save_expense_draft again for it."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def check_email_processed(request: CheckEmailProcessedRequest) -> CheckEmailProcessedResponse:
        def action() -> CheckEmailProcessedResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return EmailIngestionRepository(conn, principal.user_id).check_processed(request)

        return _safe(action)

    @server.tool(
        title="Check emails processed (batch)",
        description=(
            "Use this when running the scheduled email-receipt-ingestion task, once per run, right after listing "
            "the forwarding inbox - pass every email's Gmail message id from that listing (up to 25) in one call "
            "instead of calling check_email_processed once per email. Returns one result per id, same shape as "
            "check_email_processed, in the same order as the ids you passed in. Only read/classify/draft the ids "
            "that come back with processed: false - anything already processed should be skipped entirely, same "
            "rule as the single-email version."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def check_emails_processed(request: CheckEmailsProcessedRequest) -> CheckEmailsProcessedResponse:
        def action() -> CheckEmailsProcessedResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return EmailIngestionRepository(conn, principal.user_id).check_processed_batch(request)

        return _safe(action)

    @server.tool(
        title="Claim email for processing",
        description=(
            "Use this when running the scheduled email-receipt-ingestion task, once per email, immediately before "
            "doing any real work on an email that check_email_processed/check_emails_processed reported as "
            "processed: false - this is what actually prevents two overlapping runs (or a retry after a crash) "
            "from both drafting a transaction for the same email. Returns claimed: true if you now own this "
            "message_id and should proceed to read/classify/draft it, then call record_email_processed when done. "
            "Returns claimed: false if another attempt already holds it (a finished result, or a claim from "
            "within the last hour) - skip this email entirely for this run, do not process it. A claim you took "
            "but never finalized with record_email_processed expires after an hour and becomes claimable again."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    def claim_email_for_processing(
        request: ClaimEmailForProcessingRequest,
    ) -> ClaimEmailForProcessingResponse:
        def action() -> ClaimEmailForProcessingResponse:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return EmailIngestionRepository(conn, principal.user_id).claim_for_processing(request)

        return _safe(action)

    @server.tool(
        title="Record email processed",
        description=(
            "Use this when running the scheduled email-receipt-ingestion task, once per email, immediately after "
            "reaching a real terminal outcome for it - never after a tool call genuinely errors, since an "
            "unrecorded email is retried next run and a wrongly-recorded one never will be. status is 'drafted' when "
            "save_expense_draft succeeded for this email (pass its transaction_id), 'flagged' when it's a real "
            "receipt that needed itemization the email couldn't provide (pass a short note explaining why - no "
            "items shown, a truncated item list, etc), or 'not_a_receipt' when the email wasn't a purchase "
            "confirmation at all. Calling this twice for the same message_id overwrites the prior record rather "
            "than erroring, so a retried call after an uncertain prior attempt is always safe."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def record_email_processed(request: RecordEmailProcessedRequest) -> OperationResult:
        def action() -> OperationResult:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return EmailIngestionRepository(conn, principal.user_id).record_processed(request)

        return _safe(action)

    @server.tool(
        title="Get nutrition summary",
        description=(
            "Use this when the owner wants to see how healthy their grocery basket is: a spend-weighted "
            "Nutri-Score-style grade, a grade distribution, processing-level signals, and category-grouped "
            "Protein cost uses eligible purchased quantities, with separate exact and generic results. "
            "Use the included coverage and exclusion reasons. Use the product review workflow on the purchase "
            "item or search_nutrition_lookups for a missing or stale source label. "
            "Items with full nutrition facts. Only matched items (status='matched') affect the grade; items "
            "still queued for lookup (status='pending') or that a lookup already tried and couldn't match "
            "(status='no_match') are listed too but don't affect the grade."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def get_nutrition_summary(request: NutritionSummaryRequest) -> NutritionSummary:
        def action() -> NutritionSummary:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return NutritionRepository(conn, principal.user_id).get_summary(
                    request, today=lambda: local_today(settings)
                )

        return _safe(action)

    @server.tool(
        title="Search USDA FoodData Central",
        description=(
            "Use this when running the scheduled nutrition lookup task, to search USDA FoodData Central for candidate "
            "matches for a grocery item. Returns several ranked candidates, not a single answer - you must still "
            "evaluate them for plausibility (a generic aggregated entry, an unusually high or low value for the "
            "food type, a mismatched description) before trusting one, exactly as you would a web search result. "
            "Nutrients are already normalized to this app's per-100g units (kcal, g, mg); no conversion needed. "
            "A candidate whose reported macros are internally impossible (e.g. sugars exceeding carbohydrates) "
            "has nutrients_per_100g set to null with data_quality_warning explaining why - don't use that "
            "candidate's numbers. Pass data_types to narrow noisy results, e.g. ['Foundation', 'SR Legacy'] for "
            "a generic whole food or ['Branded'] for a specific packaged product. This tool only searches; call "
            "save_nutrition_result yourself once you've picked a value you trust."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    def nutrition_lookup_usda(
        query: str,
        page_size: int = 10,
        data_types: list[str] | None = None,
    ) -> UsdaFoodSearchResponse:
        def action() -> UsdaFoodSearchResponse:
            return search_usda_foods(
                usda_client,
                settings.usda_fdc_api_key.get_secret_value(),
                query,
                page_size=page_size,
                data_types=data_types,
            )

        return _safe(action)

    @server.tool(
        title="Get USDA FoodData Central detail",
        description=(
            "Use this when nutrition_lookup_usda already found a candidate's fdcId but its abbreviated nutrient "
            "list is missing something you need - fetches that one food's fuller nutrient panel. Same per-100g "
            "normalization and data_quality_warning behavior as nutrition_lookup_usda."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    def nutrition_lookup_usda_detail(fdc_id: int) -> UsdaFoodCandidate:
        def action() -> UsdaFoodCandidate:
            return get_usda_food_detail(usda_client, settings.usda_fdc_api_key.get_secret_value(), fdc_id)

        return _safe(action)

    @server.tool(
        title="Search Open Food Facts",
        description=(
            "Use this when running the scheduled nutrition lookup task, to look up a product on Open Food Facts, "
            "either by barcode (most precise, when a UPC/EAN is already known, e.g. from your own automation "
            "notes) or by free-text query - provide exactly one of the two. Pass brand to narrow a query search "
            "to a specific manufacturer (e.g. brand='Natrel' with query='partly skimmed milk') when the plain "
            "product name alone returns too much noise. Returns candidates with nutrients "
            "normalized to this app's per-100g units. Open Food Facts is community-edited, so still "
            "sanity-check nutriscore_grade, nova_group, and nutrition_data_per yourself (a source stating "
            "'100ml' or an implausible serving_size is a real signal, not noise to ignore) before trusting a "
            "match. A candidate whose reported macros are internally impossible has nutrients_per_100g set to "
            "null with data_quality_warning explaining why - don't use that candidate's numbers."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
    )
    def nutrition_lookup_off(
        query: str | None = None,
        barcode: str | None = None,
        page_size: int = 10,
        brand: str | None = None,
    ) -> OpenFoodFactsSearchResponse:
        def action() -> OpenFoodFactsSearchResponse:
            if (query is None) == (barcode is None):
                raise ExternalLookupError("Provide exactly one of query or barcode")
            if barcode is not None:
                return get_open_food_facts_by_barcode(off_client, barcode)
            assert query is not None
            return search_open_food_facts(off_client, query, page_size=page_size, brand=brand)

        return _safe(action)

    @server.tool(
        title="Start receipt batch",
        description=(
            "Use this when starting up to 20 receipt attachments with existing authorization. "
            "Resume with get_receipt_batch."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    def start_receipt_batch(payload: BatchInput) -> BatchRecord:
        def action() -> BatchRecord:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ReceiptWorkflowRepository(conn, principal.user_id).start(payload)

        return _safe(action)

    @server.tool(
        title="Get receipt batch",
        description=(
            "Use this when reading persisted attachment progress, links, failures and unresolved questions "
            "after interruption or in a new chat."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def get_receipt_batch(batch_id: UUID) -> BatchRecord:
        def action() -> BatchRecord:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                batch = ReceiptWorkflowRepository(conn, principal.user_id).get(batch_id)
                service = ExpenseApplicationService(conn, principal.user_id, settings)
                for tx_id in dict.fromkeys(a.transaction_id for a in batch.attachments if a.transaction_id):
                    snapshot = service.get_expense(tx_id)
                    if snapshot.product_review:
                        tx = snapshot.transaction
                        batch.product_reviews.append({
                            "transaction_id": tx.id, "merchant": tx.merchant_name_raw,
                            "date": tx.transaction_date, "currency": tx.currency, "total": tx.total_amount,
                            "revision": tx.updated_at, **snapshot.product_review,
                        })
                return batch

        return _safe(action)

    @server.tool(
        title="Confirm authorized batch attachment",
        description=(
            "Use this when confirming the exact reviewed draft revision and this batch already carries "
            "the user's add-and-confirm authorization."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    def confirm_receipt_batch_attachment(
        batch_id: UUID,
        attachment_id: UUID,
        expected_revision: datetime,
        acknowledged_warning_digest: str | None = None,
        review_token: str | None = None,
        choices: list[Choice] | None = None,
    ) -> ExpenseSnapshot:
        def action() -> ExpenseSnapshot:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                workflow = ReceiptWorkflowRepository(conn, principal.user_id)
                transaction_id = workflow.authorized_transaction(batch_id, attachment_id)
                service = ExpenseApplicationService(conn, principal.user_id, settings)
                service.confirm(transaction_id, True, expected_revision, acknowledged_warning_digest,
                                review_token, choices)
                return service.get_expense(transaction_id)

        return _safe(action)

    @server.tool(
        title="Record receipt progress",
        description=("Use this when persisting extraction, clarification, or safe retry and terminal failure."),
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    def record_receipt_progress(payload: AttachmentProgress) -> BatchRecord:
        def action() -> BatchRecord:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ReceiptWorkflowRepository(conn, principal.user_id).progress(payload)

        return _safe(action)

    @server.tool(
        title="Record receipt document event",
        description=(
            "Use this when recording sourced order, refund or wallet evidence on a reviewed confirmed "
            "purchase without adding another purchase."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    )
    def record_receipt_document_event(payload: DocumentEventInput) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ReceiptWorkflowRepository(conn, principal.user_id).record_event(payload)

        return _safe(action)

    @server.tool(
        title="Get receipt document timeline",
        description=(
            "Use this when reading originals, chronological revisions, adjustments and wallet events for one purchase."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def get_receipt_document_timeline(transaction_id: UUID) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ReceiptWorkflowRepository(conn, principal.user_id).timeline(transaction_id)

        return _safe(action)

    @server.tool(
        title="Get receipt recovery work",
        description="Use this when listing unresolved storage cleanup without object keys or signed URLs.",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def get_receipt_recovery_work() -> list[dict[str, Any]]:
        def action() -> list[dict[str, Any]]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ReceiptRecoveryRepository(conn, principal.user_id).list_unresolved()

        return _safe(action)

    @server.tool(
        title="Retry receipt cleanup",
        description="Use this when resolving one staged upload by retaining an adopted original or removing an orphan.",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    def retry_receipt_cleanup(job_id: UUID) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ReceiptRecoveryRepository(conn, principal.user_id).recover(job_id, get_object_storage())

        return _safe(action)

    @server.tool(
        title="Attach receipt version",
        description=(
            "Use this when storing a revised or adjustment original on an approved confirmed purchase. "
            "Financial changes still require the audited correction workflow."
        ),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
        meta={"openai/fileParams": ["file"]},
    )
    def attach_receipt_version_from_file(file: OpenAIFileInput, payload: VersionAttachInput) -> ReceiptCommitResult:
        def action() -> ReceiptCommitResult:
            principal = resolver.resolve()
            downloaded = RemoteReceiptDownloader(settings).download(file)
            saga: ReceiptCommitSaga | None = None
            recovery_attempt: CleanupAttempt | None = None
            with user_transaction(principal.user_id) as conn:
                receipt = ReceiptRepository(conn, principal.user_id).get_receipt_for_transaction(payload.transaction_id)
                if receipt is None:
                    raise ConflictError("Purchase has no receipt record")
                object_key = deterministic_object_key(
                    principal.user_id,
                    receipt.id,
                    payload.operation_id,
                    downloaded.sha256,
                    Path(downloaded.filename).suffix.lower(),
                )
                recovery_attempt = ReceiptRecoveryRepository(conn, principal.user_id).stage(
                    settings.storage_bucket, object_key, downloaded.sha256
                )
            try:
                with user_transaction(principal.user_id) as conn:
                    saga = ReceiptCommitSaga(
                        conn,
                        principal.user_id,
                        settings,
                        get_object_storage(),
                        get_upload_rate_limiter(),
                        recovery_attempt=recovery_attempt,
                        require_staged_upload=True,
                    )
                    result = saga.attach_version(payload, downloaded)
                    if payload.batch_id is not None or payload.attachment_id is not None:
                        ReceiptWorkflowRepository(conn, principal.user_id).record_version_attachment(
                            payload,
                            UUID(result.receipt_file_id),
                            downloaded.sha256,
                        )
                saga.compensation_object = None
                if recovery_attempt is not None:
                    with user_transaction(principal.user_id) as conn:
                        ReceiptRecoveryRepository(conn, principal.user_id).recover(
                            recovery_attempt.job_id, get_object_storage(),
                            finished_attempt_id=recovery_attempt.attempt_id,
                        )
                return result
            except Exception:
                if recovery_attempt is not None:
                    with user_transaction(principal.user_id) as conn:
                        ReceiptRecoveryRepository(conn, principal.user_id).recover(
                            recovery_attempt.job_id, get_object_storage(),
                            finished_attempt_id=recovery_attempt.attempt_id,
                        )
                raise

        return _safe(action)

    @server.tool(
        title="Capture a routine receipt",
        description=(
            "Use this when saving one clear original purchase. Submit file and facts once. "
            "Ask once across drafts for unresolved products. Use draft_only when requested. "
            "Return a draft unless existing consent permits a clean confirmation. "
            "For uncertain, revised, refund, batch or draft-only requests use create_receipt_draft_from_file."
        ),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
        meta={"openai/fileParams": ["file"]},
    )
    def capture_receipt(file: OpenAIFileInput, receipt: RoutineReceipt) -> ReceiptCommitResult:
        return save_file(file, receipt.draft(), routine=True, draft_only=receipt.draft_only)

    @server.tool(
        title="Create receipt draft from file",
        description=(
            "Use this when a draft-only or batch workflow needs a receipt file and extracted "
            "expense candidate. In one retry-safe operation this verifies the file, normalizes informational savings, "
            "reconciles the draft, and stores the original privately. This data-only tool never opens UI. If the user "
            "explicitly asked to review or edit interactively, call open_expense_tracker afterward with the returned "
            "transaction review route. Never confirm here."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
        meta={
            "openai/fileParams": ["file"],
            "openai/toolInvocation/invoking": "Saving receipt draft",
            "openai/toolInvocation/invoked": "Receipt draft saved",
        },
    )
    def create_receipt_draft_from_file(
        file: OpenAIFileInput,
        draft: ExpenseDraftInput,
        batch_id: UUID | None = None,
        attachment_id: UUID | None = None,
        operation_id: str | None = None,
        allow_distinct_purchase: bool = False,
        distinct_decision_source: str | None = None,
    ) -> ReceiptCommitResult:
        return save_file(file, draft, batch_id, attachment_id, operation_id,
                         allow_distinct_purchase, distinct_decision_source)

    def save_file(
        file: OpenAIFileInput, draft: ExpenseDraftInput, batch_id: UUID | None = None,
        attachment_id: UUID | None = None, operation_id: str | None = None,
        allow_distinct_purchase: bool = False, distinct_decision_source: str | None = None,
        *, routine: bool = False, draft_only: bool = False,
    ) -> ReceiptCommitResult:
        def action() -> CallToolResult:
            principal = resolver.resolve()
            try:
                downloaded = RemoteReceiptDownloader(settings).download(file)
            except Exception:
                if batch_id is not None and attachment_id is not None:
                    with user_transaction(principal.user_id) as conn:
                        ReceiptWorkflowRepository(conn, principal.user_id).progress(
                            AttachmentProgress(
                                batch_id=batch_id,
                                attachment_id=attachment_id,
                                status="retryable_failure",
                                retry_reason="download_failed",
                            )
                        )
                raise
            normalized_draft = normalize_receipt_savings(draft)
            request = ReceiptCommitRequest(
                file_sha256=downloaded.sha256,
                draft=normalized_draft,
                client_request_id=operation_id or f"sha256:{downloaded.sha256}",
            )
            if batch_id is not None or attachment_id is not None:
                if batch_id is None or attachment_id is None or operation_id is None:
                    raise ConflictError("Batch, attachment and operation IDs must be supplied together")
                with user_transaction(principal.user_id) as conn:
                    prior = ReceiptWorkflowRepository(conn, principal.user_id).lock_attachment(
                        batch_id, attachment_id
                    )
                    if prior["operation_id"] != operation_id:
                        raise ConflictError("Operation ID does not match registered attachment")
                    if prior["status"] in {"confirmed", "exact_duplicate"}:
                        if (prior["payload_fingerprint"] != request.payload_hash()
                                or prior["content_sha256"] != downloaded.sha256
                                or prior["transaction_id"] is None or prior["receipt_file_id"] is None):
                            raise ConflictError("Completed attachment has different bytes or intent")
                        replay_saga = ReceiptCommitSaga(
                            conn, principal.user_id, settings,
                            get_object_storage(), get_upload_rate_limiter(),
                        )
                        replay = ReceiptCommitResult(
                            expense=replay_saga.application.get_expense(prior["transaction_id"]),
                            receipt_file_id=str(prior["receipt_file_id"]),
                            validation=replay_saga._validation_result(prior["transaction_id"], persist=False),
                            idempotent_replay=True, exact_file_duplicate=True,
                        )
                        return CallToolResult(
                            content=[TextContent(type="text", text="Attachment already completed.")],
                            structuredContent=replay.model_dump(mode="json"),
                        )
                    if prior["status"] not in {"extracting", "draft_saved", "possible_duplicate"}:
                        raise ConflictError("Mark the attachment extracting before processing it")
            saga: ReceiptCommitSaga | None = None
            recovery_attempt: CleanupAttempt | None = None
            try:
                with user_transaction(principal.user_id) as conn:
                    workflow = ReceiptWorkflowRepository(conn, principal.user_id)
                    order_key = (
                        normalized_draft.receipt.receipt_number if normalized_draft.receipt is not None else None
                    )
                    existing_hash = ReceiptRepository(conn, principal.user_id).get_commit_result_by_hash(
                        downloaded.sha256
                    )
                    if existing_hash is None:
                        require_receipt_details(normalized_draft)
                    candidate = (
                        workflow.find_order_candidate(
                            normalized_draft.provider_key,
                            order_key,
                            normalized_draft.currency,
                            normalized_draft.transaction_date,
                            downloaded.sha256,
                        )
                        if existing_hash is None
                        else None
                    )
                    if candidate is not None and not allow_distinct_purchase:
                        if batch_id is None or attachment_id is None or operation_id is None:
                            raise ConflictError(
                                f"Possible existing order {candidate}; review before creating another purchase"
                            )
                        batch = workflow.record_candidate(
                            batch_id,
                            attachment_id,
                            operation_id=operation_id,
                            payload_fingerprint=request.payload_hash(),
                            content_sha256=downloaded.sha256,
                            provider_key=normalized_draft.provider_key or "",
                            order_key=order_key or "",
                            candidate_id=candidate,
                        )
                        return CallToolResult(
                            content=[
                                TextContent(
                                    type="text",
                                    text=(
                                        "Possible existing order. Review the linked transaction and decide whether "
                                        "this is a revised document or a separate purchase."
                                    ),
                                )
                            ],
                            structuredContent=batch.model_dump(mode="json"),
                        )
                    if allow_distinct_purchase:
                        if not distinct_decision_source or len(distinct_decision_source.strip()) < 3:
                            raise ConflictError("Record the user's separate-purchase decision source")
                        if batch_id is None or attachment_id is None:
                            raise ConflictError("Separate-purchase decision must reference a batch attachment")
                        previous = workflow.lock_attachment(batch_id, attachment_id)
                        if (
                            previous["status"] != "possible_duplicate"
                            or previous["payload_fingerprint"] != request.payload_hash()
                            or previous["content_sha256"] != downloaded.sha256
                        ):
                            raise ConflictError("Review the current possible duplicate before proceeding")
                    transaction_id = uuid5(principal.user_id, f"receipt-file:{downloaded.sha256}")
                    receipt_id = uuid5(transaction_id, "receipt")
                    object_key = deterministic_object_key(
                        principal.user_id,
                        receipt_id,
                        request.client_request_id,
                        downloaded.sha256,
                        Path(downloaded.filename).suffix.lower(),
                    )
                    # Separate commit: cleanup intent survives failure of the
                    # purchase transaction or a process exit during upload.
                    with user_transaction(principal.user_id) as ledger_conn:
                        recovery_attempt = ReceiptRecoveryRepository(ledger_conn, principal.user_id).stage(
                            settings.storage_bucket, object_key, downloaded.sha256
                        )
                    saga = ReceiptCommitSaga(
                        conn,
                        principal.user_id,
                        settings,
                        get_object_storage(),
                        get_upload_rate_limiter(),
                        recovery_attempt=recovery_attempt,
                        require_staged_upload=True,
                    )
                    if routine:
                        workflow.check_routine_duplicate(normalized_draft, downloaded.sha256)
                    result = saga.commit(request, downloaded, routine=routine)
                    ReceiptWorkflowRepository(conn, principal.user_id).record_version(
                        result.expense.transaction.id,
                        UUID(result.receipt_file_id),
                        kind="original",
                        occurred_at=datetime.combine(
                            normalized_draft.transaction_date, datetime.min.time(), tzinfo=UTC
                        ),
                    )
                    tx_id = result.expense.transaction.id
                    refreshed_validation = saga._validation_result(tx_id, persist=not result.idempotent_replay)
                    revision = refreshed_validation.reviewed_revision
                    review = saga.application.get_expense(tx_id).product_review if routine else None
                    if (
                        routine and not draft_only and review and review["clean"]
                        and not result.idempotent_replay and not result.exact_file_duplicate
                        and revision is not None and settings.routine_receipt_auto_confirm_owner == principal.user_id
                        and server.authenticated_owner(principal.user_id)
                        and refreshed_validation.confirmation_eligible and not refreshed_validation.warning_digest
                        and refreshed_validation.reconciliation_delta_amount == 0
                        and refreshed_validation.item_subtotal_delta_amount in (None, 0)
                        and not draft.adjustments and not draft.discount_amount and not draft.tip_amount
                        and not draft.rounding_amount and all(
                            item.line_total_amount >= 0 and not item.line_discount_amount
                            and (item.line_subtotal_amount is None or item.line_total_amount == (
                                item.line_subtotal_amount + (item.line_tax_amount or 0) + (item.line_fee_amount or 0)
                            ))
                            for item in draft.items
                        )
                    ):
                        saga.application.confirm_routine_receipt(tx_id, revision, review["token"])
                        refreshed_validation = saga._validation_result(tx_id, persist=False)
                    result = result.model_copy(
                        update={
                            "expense": saga.application.get_expense(result.expense.transaction.id),
                            "validation": refreshed_validation,
                        }
                    )
                    if batch_id is not None or attachment_id is not None:
                        if batch_id is None or attachment_id is None or operation_id is None:
                            raise ConflictError("Batch, attachment and operation IDs must be supplied together")
                        workflow.record_draft(
                            batch_id,
                            attachment_id,
                            operation_id=operation_id,
                            payload_fingerprint=request.payload_hash(),
                            content_sha256=downloaded.sha256,
                            transaction_id=result.expense.transaction.id,
                            receipt_file_id=UUID(result.receipt_file_id),
                            duplicate=result.exact_file_duplicate,
                            issues=[issue.model_dump(mode="json") for issue in result.validation.issues],
                            provider_key=normalized_draft.provider_key,
                            order_key=order_key,
                            distinct_decision_source=distinct_decision_source,
                        )
                saga.compensation_object = None
                if recovery_attempt is not None:
                    with user_transaction(principal.user_id) as conn:
                        ReceiptRecoveryRepository(conn, principal.user_id).recover(
                            recovery_attempt.job_id, get_object_storage(),
                            finished_attempt_id=recovery_attempt.attempt_id,
                        )
            except Exception as error:
                if recovery_attempt is not None:
                    try:
                        with user_transaction(principal.user_id) as conn:
                            ReceiptRecoveryRepository(conn, principal.user_id).recover(
                                recovery_attempt.job_id, get_object_storage(),
                                finished_attempt_id=recovery_attempt.attempt_id,
                            )
                    except Exception:
                        logger.exception("Receipt recovery attempt failed")
                if batch_id is not None and attachment_id is not None:
                    try:
                        with user_transaction(principal.user_id) as conn:
                            ReceiptWorkflowRepository(conn, principal.user_id).progress(
                                AttachmentProgress(
                                    batch_id=batch_id,
                                    attachment_id=attachment_id,
                                    status=("clarification_needed" if isinstance(error, MissingReceiptDetails)
                                            else "retryable_failure"),
                                    retry_reason=None if isinstance(error, MissingReceiptDetails) else "commit_failed",
                                    questions=error.problems[:20] if isinstance(error, MissingReceiptDetails) else [],
                                )
                            )
                    except ConflictError:
                        pass
                raise

            tx = result.expense.transaction
            next_step = ""
            if tx.status == "draft":
                if not result.validation.confirmation_eligible:
                    next_step = " Resolve blocking issues."
                elif result.validation.warning_digest:
                    next_step = " Review warnings before approving this revision."
                else:
                    next_step = " Approve this revision to confirm."
            duplicate_message = (
                f"{tx.merchant_name_raw or tx.merchant_name_normalized} · {tx.transaction_date} · "
                f"{tx.currency} {tx.total_amount:.2f} · {tx.status.value}.{next_step}"
            )
            return CallToolResult(
                content=[TextContent(type="text", text=duplicate_message)],
                structuredContent=result.model_dump(mode="json"),
            )

        return cast(ReceiptCommitResult, _safe(action))

    @server.tool(
        title="Save expense draft",
        description=(
            "Use this when a new or edited receipt/manual expense must be saved atomically before validation; supply "
            "a stable client_request_id and the latest revision for edits."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def save_expense_draft(payload: ExpenseDraftSaveRequest) -> MutationResult:
        def action() -> MutationResult:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ExpenseApplicationService(conn, principal.user_id, settings).save_draft(payload)

        return _safe(action)

    @server.tool(
        title="Correct confirmed expense",
        description=(
            "Use this when the user explicitly approves a complete correction to an already confirmed "
            "expense. The correction is revision-checked, revalidated atomically, and audited with its reason."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def correct_confirmed_expense(payload: ExpenseCorrectionRequest) -> MutationResult:
        def action() -> MutationResult:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                return ExpenseApplicationService(
                    conn,
                    principal.user_id,
                    settings,
                ).correct_confirmed(payload)

        return _safe(action)

    @server.tool(
        title="Validate expense",
        description=(
            "Use this when a saved draft needs reconciliation and blocking/warning issues persisted before "
            "confirmation."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def validate_expense(transaction_id: UUID) -> ExpenseValidationResult:
        def action() -> ExpenseValidationResult:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                service = ExpenseApplicationService(conn, principal.user_id, settings)
                validation = service.validate(transaction_id)
                transaction = service.transactions.get_transaction(transaction_id)
                computed_items = item_gross_total(transaction).quantize(Decimal("0.01")) if transaction.items else None
                item_delta = (
                    (transaction.subtotal_amount - computed_items).quantize(Decimal("0.01"))
                    if transaction.subtotal_amount is not None and computed_items is not None
                    else None
                )
                warnings = [
                    {"code": issue.code, "metadata": issue.metadata}
                    for issue in validation.issues
                    if issue.severity.value == "warning"
                ]
                computed_total = (
                    transaction.total_amount - validation.reconciliation_delta_amount
                    if validation.reconciliation_delta_amount is not None
                    else None
                )
                return ExpenseValidationResult(
                    transaction_id=transaction_id,
                    reconciliation_delta_amount=validation.reconciliation_delta_amount,
                    computed_total_amount=computed_total,
                    item_subtotal_delta_amount=item_delta,
                    printed_subtotal_amount=transaction.subtotal_amount,
                    computed_item_subtotal_amount=computed_items,
                    reviewed_revision=transaction.updated_at,
                    warning_digest=fingerprint(warnings) if warnings else None,
                    issues=validation.issues,
                    confirmation_eligible=not has_blocking_issues(validation.issues),
                )

        return _safe(action)

    @server.tool(
        title="Confirm expense",
        description=(
            "Use this when validation has no blocking issues and the user explicitly approved converting the draft "
            "into a confirmed expense. Group unresolved product questions across receipts once, show the affected "
            "lines, Other (edit) and Unknown. Send the current product_review token as review_token. "
            "For a new spelling use catalogue anchor_id and anchor_revision or an owner-supplied new_product. "
            "Save the current complete answer list with explicit_approval=false to resume later without learning. "
            "Return the answers with approval. Remember only on separate explicit request."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    def confirm_expense(
        transaction_id: UUID,
        explicit_approval: bool,
        expected_revision: datetime | None = None,
        acknowledged_warning_digest: str | None = None,
        review_token: str | None = None,
        choices: list[Choice] | None = None,
    ) -> ExpenseSnapshot:
        def action() -> ExpenseSnapshot:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                service = ExpenseApplicationService(conn, principal.user_id, settings)
                if not explicit_approval and review_token and choices is not None:
                    return service.save_review(transaction_id,expected_revision,review_token,choices)
                service.confirm(transaction_id, explicit_approval, expected_revision, acknowledged_warning_digest,
                                review_token, choices)
                return service.get_expense(transaction_id)

        return _safe(action)

    @server.tool(
        title="Delete expense",
        description=(
            "Use this when the user explicitly requests permanent deletion of an expense and any private receipt files."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    def delete_expense(transaction_id: UUID, explicit_confirmation: bool) -> OperationResult:
        def action() -> OperationResult:
            if not explicit_confirmation:
                raise ConflictError("Explicit user confirmation is required before deletion")
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                service = ReceiptFileService(
                    ReceiptRepository(conn, principal.user_id),
                    get_object_storage(),
                    get_upload_rate_limiter(),
                    settings,
                )
                deleted = service.delete_transaction(transaction_id)
            if not deleted:
                return OperationResult(
                    ok=False,
                    message=(
                        "Deletion is pending because private Storage cleanup failed. "
                        "The expense remains visible and a retryable cleanup job was recorded."
                    ),
                )
            return OperationResult(message="Expense and owned receipt files were deleted")

        return _safe(action)

    @server.tool(
        title="Get receipt download URL",
        description=(
            "Use this when an uploaded receipt needs a short-lived private download URL; the URL is returned only as "
            "hidden tool metadata."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    def get_receipt_download_url(receipt_id: UUID, file_id: UUID) -> ReceiptDownloadPublic:
        def action() -> CallToolResult:
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                service = ReceiptFileService(
                    ReceiptRepository(conn, principal.user_id),
                    get_object_storage(),
                    get_upload_rate_limiter(),
                    settings,
                )
                target = service.create_download_url(receipt_id, file_id)
                public = ReceiptDownloadPublic(file_id=target.file_id, expires_at=target.expires_at)
                return _hidden_result(
                    public,
                    "Created a short-lived private receipt download URL.",
                    {"dailyExpenseTracker": {"downloadUrl": target.download_url}},
                )

        return cast(ReceiptDownloadPublic, _safe(action))

    @server.tool(
        title="Delete receipt file",
        description="Use this when the user explicitly requests deletion of one private receipt file.",
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    def delete_receipt_file(
        receipt_id: UUID,
        file_id: UUID,
        explicit_confirmation: bool,
    ) -> OperationResult:
        def action() -> OperationResult:
            if not explicit_confirmation:
                raise ConflictError("Explicit user confirmation is required before file deletion")
            principal = resolver.resolve()
            with user_transaction(principal.user_id) as conn:
                service = ReceiptFileService(
                    ReceiptRepository(conn, principal.user_id),
                    get_object_storage(),
                    get_upload_rate_limiter(),
                    settings,
                )
                deleted = service.delete_file(receipt_id, file_id)
            if not deleted:
                return OperationResult(
                    ok=False,
                    message=(
                        "Deletion is pending because private Storage cleanup failed. "
                        "The file remains visible and a retryable cleanup job was recorded."
                    ),
                )
            return OperationResult(message="Receipt file was deleted")

        return _safe(action)

    def render_meta(invoking: str, invoked: str) -> dict[str, Any]:
        return {
            "ui": {"resourceUri": WIDGET_URI},
            "openai/outputTemplate": WIDGET_URI,
            "openai/toolInvocation/invoking": invoking,
            "openai/toolInvocation/invoked": invoked,
        }

    def resolve_app_route(route: str | None, transaction_id: UUID | None) -> tuple[str, UUID | None]:
        if transaction_id is not None:
            return route or f"/expenses/{transaction_id}", transaction_id
        resolved = route or "/overview"
        if resolved in {"/overview", "/transactions", "/prices", "/expenses/new"}:
            return resolved, None
        parts = resolved.strip("/").split("/")
        if len(parts) in {2, 3} and parts[0] == "expenses":
            try:
                resolved_id = UUID(parts[1])
            except ValueError as error:
                raise InvalidUploadError("Expense route contains an invalid transaction ID") from error
            if len(parts) == 3 and parts[2] != "review":
                raise InvalidUploadError("Unsupported expense route")
            return resolved, resolved_id
        raise InvalidUploadError("Unsupported tracker route")

    @server.tool(
        title="Open expense tracker",
        description=(
            "Use this when the user explicitly wants to open, review, edit, or browse the interactive expense "
            "tracker, manual entry, analytics, or a saved transaction. For receipt review, pass "
            "/expenses/{transaction_id}/review. Omit route and transactionId to open Overview. This is the only "
            "render tool."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        meta=render_meta("Opening expense tracker", "Expense tracker ready"),
    )
    def open_expense_tracker(
        route: str | None = None,
        transactionId: UUID | None = None,
    ) -> WidgetView:
        def action() -> CallToolResult:
            resolved_route, resolved_id = resolve_app_route(route, transactionId)
            expense = None
            data: dict[str, Any] = {}
            if resolved_id is not None:
                principal = resolver.resolve()
                with user_transaction(principal.user_id) as conn:
                    expense = ExpenseApplicationService(
                        conn,
                        principal.user_id,
                        settings,
                    ).get_expense(resolved_id)
            elif resolved_route in {"/overview", "/transactions", "/prices"}:
                try:
                    dashboard = get_expense_dashboard(ExpenseDashboardRequest())
                    data["dashboard"] = dashboard.model_dump(mode="json")
                except (RuntimeError, ValueError):
                    data["dashboard_error"] = "Overview unavailable"
            return _render_result(
                WidgetView(
                    route=resolved_route,
                    title="Expense Tracker",
                    expense=expense,
                    stateVersion=expense.revision if expense is not None else None,
                    data=data,
                )
            )

        return cast(WidgetView, _safe(action))

    if settings.hosted_tracker_origin is not None:
        @server.tool(
            title="Open tracker in browser",
            description=(
                "Use this when the owner explicitly asks for the hosted tracker, including when this host "
                "cannot display the widget. Return the Open tracker link verbatim. It opens a read-only HTTPS "
                "tracker, works once, and expires in two minutes. Ask the owner to request a fresh link if it expires."
            ),
            annotations=ToolAnnotations(
                readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False,
            ),
        )
        def open_hosted_tracker(explicit_approval: Literal[True]) -> CallToolResult:
            def action() -> CallToolResult:
                if not explicit_approval:
                    raise ValueError("Owner approval is required")
                principal = resolver.resolve()
                url = mint_tracker_launch(principal.user_id, settings)
                return CallToolResult(content=[TextContent(
                    type="text",
                    text=f"[Open tracker]({url}) · Read-only access. This link expires in two minutes.",
                )])

            return _safe(action)

    return server
