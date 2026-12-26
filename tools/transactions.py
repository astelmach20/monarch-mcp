from datetime import date, timedelta

from tools.client import (
    MonarchError,
    drop_none,
    payload_error_fields,
    query,
    transaction_mutation_fields,
)
from tools.decorators import read_tool, write_tool


async def _uncategorized_category_id() -> str:
    query_text = """
    query Common_GetTransactionCreateDefaultCategory {
      categories {
        id
        systemCategory
        __typename
      }
    }
    """
    data = await query("Common_GetTransactionCreateDefaultCategory", query_text)
    for category in (data.get("data") or {}).get("categories") or []:
        if category.get("systemCategory") == "uncategorized":
            return category["id"]
    raise RuntimeError("Could not find Monarch uncategorized category")


def _transaction_filters(
    *,
    start_date: str | None,
    end_date: str | None,
    search: str | None = None,
    category_ids: list[str] | None = None,
    category_group_ids: list[str] | None = None,
    account_ids: list[str] | None = None,
    merchant_ids: list[str] | None = None,
    tag_ids: list[str] | None = None,
    min_amount: float | None = None,
    max_amount: float | None = None,
    include_hidden: bool = False,
    filters: dict | None = None,
) -> dict:
    """Build Monarch's TransactionFilterInput from tool arguments."""
    result = drop_none(
        {
            "startDate": start_date,
            "endDate": end_date,
            "search": search or None,
            "categories": category_ids or None,
            "categoryGroups": category_group_ids or None,
            "accounts": account_ids or None,
            "merchants": merchant_ids or None,
            "tags": tag_ids or None,
            "absAmountGte": min_amount,
            "absAmountLte": max_amount,
            "transactionVisibility": "all_transactions"
            if include_hidden
            else "non_hidden_transactions_only",
        }
    )
    result.update(filters or {})
    return result


@read_tool()
async def get_transactions(
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
    category_ids: list[str] | None = None,
    account_ids: list[str] | None = None,
    tag_ids: list[str] | None = None,
    limit: int = 50,
    offset: int = 0,
    category_group_ids: list[str] | None = None,
    merchant_ids: list[str] | None = None,
    min_amount: float | None = None,
    max_amount: float | None = None,
    include_hidden: bool = False,
    filters: dict | None = None,
) -> dict:
    """Search and list transactions with optional filters.

    Args:
        start_date: Start date (YYYY-MM-DD). Defaults to 30 days ago.
        end_date: End date (YYYY-MM-DD). Defaults to today.
        search: Search term for merchant name or description.
        category_ids: Filter by category IDs (use get_categories to find IDs).
        account_ids: Filter by account IDs (use get_accounts to find IDs).
        tag_ids: Filter by tag IDs.
        limit: Max results to return (default 50).
        offset: Offset for pagination.
        category_group_ids: Filter by category group IDs.
        merchant_ids: Filter by merchant IDs (use search_merchants to find IDs).
        min_amount: Smallest absolute amount, ignoring sign.
        max_amount: Largest absolute amount, ignoring sign.
        include_hidden: Also return transactions hidden from reports.
        filters: Extra TransactionFilterInput fields, applied last. Useful keys:
            isUncategorized, isUntagged, isPending, isSplit, hasNotes,
            hasAttachments, creditsOnly, debitsOnly, excludeCategories,
            excludeAccounts, and reviewStatusSet such as
            {"needsReviewUnassigned": true, "needsReviewAssigned": true}.
    """
    if not start_date:
        start_date = (date.today() - timedelta(days=30)).isoformat()
    if not end_date:
        end_date = date.today().isoformat()

    transaction_filters = _transaction_filters(
        start_date=start_date,
        end_date=end_date,
        search=search,
        category_ids=category_ids,
        category_group_ids=category_group_ids,
        account_ids=account_ids,
        merchant_ids=merchant_ids,
        tag_ids=tag_ids,
        min_amount=min_amount,
        max_amount=max_amount,
        include_hidden=include_hidden,
        filters=filters,
    )

    query_text = """
    query Web_GetTransactionsList($offset: Int, $limit: Int, $filters: TransactionFilterInput, $orderBy: TransactionOrdering) {
      allTransactions(filters: $filters) {
        totalCount
        results(offset: $offset, limit: $limit, orderBy: $orderBy) {
          id
          amount
          pending
          date
          hideFromReports
          notes
          isRecurring
          reviewStatus
          needsReview
          isSplitTransaction
          category {
            id name icon systemCategory
            group { id type __typename }
            __typename
          }
          merchant {
            name id transactionCount logoUrl
            recurringTransactionStream { frequency isActive __typename }
            __typename
          }
          tags { id name color order __typename }
          account { id displayName icon logoUrl __typename }
          __typename
        }
        __typename
      }
    }
    """
    return await query(
        "Web_GetTransactionsList",
        query_text,
        {
            "filters": transaction_filters,
            "limit": limit,
            "offset": offset,
            "orderBy": "date",
        },
    )


@read_tool()
async def get_transaction(transaction_id: str) -> dict:
    """Get full details for a single transaction.

    Args:
        transaction_id: Transaction UUID from get_transactions.
    """
    query_text = """
    query Common_TransactionDetailQuery($id: UUID!) {
      getTransaction(id: $id) {
        id
        amount
        pending
        date
        hideFromReports
        hiddenByAccount
        notes
        isRecurring
        reviewStatus
        needsReview
        isSplitTransaction
        dataProviderDescription
        deletedAt
        deletedByType
        attachments { id filename originalAssetUrl __typename }
        category { id name icon systemCategory group { id type __typename } __typename }
        merchant { id name transactionCount logoUrl __typename }
        tags { id name color order __typename }
        account { id displayName icon logoUrl __typename }
        goal { id name __typename }
        savingsGoalEvent { id goal { id name __typename } __typename }
        ownedByUser { id displayName profilePictureUrl __typename }
        businessEntity { id name logoUrl color __typename }
        __typename
      }
    }
    """
    return await query("Common_TransactionDetailQuery", query_text, {"id": transaction_id})


@read_tool()
async def explain_transaction(transaction_id: str) -> dict:
    """Ask Monarch for its AI/category explanation for one transaction.

    Args:
        transaction_id: Transaction UUID from get_transactions.
    """
    query_text = """
    query Common_TransactionExplainQuery($id: UUID!) {
      explainTransaction(id: $id) {
        explanation
        __typename
      }
    }
    """
    return await query("Common_TransactionExplainQuery", query_text, {"id": transaction_id})


@read_tool()
async def get_transaction_split_details(transaction_id: str) -> dict:
    """Get the fields Monarch's split editor uses for one transaction.

    Args:
        transaction_id: Transaction UUID from get_transactions.
    """
    query_text = """
    query Common_TransactionSplitQuery($id: UUID!) {
      getTransaction(id: $id) {
        id
        amount
        reviewedAt
        needsReview
        reviewStatus
        hideFromReports
        dataProviderDescription
        notes
        category { id name icon group { type __typename } __typename }
        merchant { id name logoUrl __typename }
        needsReviewByUser { id name __typename }
        tags { id name color __typename }
        savingsGoalEvent { id goal { id __typename } account { id __typename } __typename }
        ownedByUser { id displayName profilePictureUrl __typename }
        businessEntity { id name logoUrl color __typename }
        splitTransactions {
          id
          amount
          notes
          date
          hideFromReports
          reviewStatus
          needsReview
          merchant { id name logoUrl __typename }
          category { id icon name __typename }
          goal { id name imageStorageProvider imageStorageProviderId __typename }
          savingsGoalEvent { id goal { id __typename } account { id __typename } __typename }
          needsReviewByUser { id name __typename }
          tags { id name color __typename }
          ownedByUser { id displayName profilePictureUrl __typename }
          businessEntity { id name logoUrl color __typename }
          businessEntityOverriddenAt
          __typename
        }
        __typename
      }
    }
    """
    return await query("Common_TransactionSplitQuery", query_text, {"id": transaction_id})


@write_tool(idempotent=True)
async def split_transaction(transaction_id: str, split_data: list[dict]) -> dict:
    """Create, update, or clear transaction splits.

    Args:
        transaction_id: Transaction UUID from get_transactions.
        split_data: List of Monarch split objects. Each split may include amount,
            categoryId, merchantName, notes, hideFromReports, reviewStatus, tags,
            needsReview, needsReviewByUserId, ownerUserId, businessEntityId, or id
            for existing split rows. Amounts must add up to the original
            transaction amount. Pass an empty list to remove all splits.
    """
    query_text = """
    mutation Common_SplitTransactionMutation($input: UpdateTransactionSplitMutationInput!) {
      updateTransactionSplit(input: $input) {
        errors {
          fieldErrors { field messages __typename }
          message
          code
          __typename
        }
        transaction {
          id
          hasSplitTransactions
          splitTransactions {
            id
            amount
            notes
            hideFromReports
            reviewStatus
            merchant { id name __typename }
            category { id icon name __typename }
            goal { id __typename }
            savingsGoalEvent { id goal { id __typename } account { id __typename } __typename }
            needsReviewByUser { id __typename }
            tags { id __typename }
            ownedByUser { id __typename }
            businessEntity { id name logoUrl color __typename }
            businessEntityOverriddenAt
            __typename
          }
          __typename
        }
        __typename
      }
    }
    """
    return await query(
        "Common_SplitTransactionMutation",
        query_text,
        {"input": {"transactionId": transaction_id, "splitData": split_data}},
    )


@write_tool(idempotent=True)
async def unsplit_transaction(transaction_id: str) -> dict:
    """Remove all splits from a transaction.

    Args:
        transaction_id: Transaction UUID from get_transactions.
    """
    return await split_transaction(transaction_id, [])


@write_tool(idempotent=True)
async def update_transaction(
    transaction_id: str,
    category_id: str | None = None,
    merchant_name: str | None = None,
    notes: str | None = None,
    transaction_date: str | None = None,
    amount: float | None = None,
    hide_from_reports: bool | None = None,
    review_status: str | None = None,
    tag_ids: list[str] | None = None,
    is_recurring: bool | None = None,
    raw_updates: dict | None = None,
) -> dict:
    """Update a transaction's categorization/details.

    Args:
        transaction_id: Transaction UUID from get_transactions.
        category_id: Category ID from get_categories. Sends Monarch's app-native
            `category` field.
        merchant_name: New merchant/display name.
        notes: Notes text. Use an empty string to clear notes.
        transaction_date: Transaction date as YYYY-MM-DD.
        amount: Transaction amount, using Monarch's sign convention.
        hide_from_reports: Whether to hide the transaction from reports.
        review_status: Monarch review status such as needs_review or approved.
        tag_ids: Replace tags with these tag IDs.
        is_recurring: Whether the transaction should be recurring.
        raw_updates: Extra app-native UpdateTransactionMutationInput fields.
    """
    input_data = drop_none(
        {
            "id": transaction_id,
            "category": category_id,
            "name": merchant_name,
            "notes": notes,
            "date": transaction_date,
            "amount": amount,
            "hideFromReports": hide_from_reports,
            "reviewStatus": review_status,
            "isRecurring": is_recurring,
        }
    )
    if raw_updates:
        input_data.update(raw_updates)

    query_text = f"""
    mutation Web_UpdateTransactionOverview($input: UpdateTransactionMutationInput!) {{
      updateTransaction(input: $input) {{
        {transaction_mutation_fields()}
      }}
    }}
    """
    result = await query("Web_UpdateTransactionOverview", query_text, {"input": input_data})
    if tag_ids is not None:
        payload = (result.get("data") or {}).get("updateTransaction") or {}
        if not payload.get("transaction") or payload.get("errors"):
            result["set_tags"] = {"error": "Skipped tags because the transaction update was not confirmed."}
        else:
            try:
                result["set_tags"] = await set_transaction_tags(transaction_id, tag_ids)
            except MonarchError:
                result["set_tags"] = {"error": "Tag update unconfirmed. Verify tags separately."}
    return result


@write_tool(idempotent=True)
async def mark_transaction_reviewed(transaction_id: str, reviewed: bool = True) -> dict:
    """Mark a transaction reviewed or back to needs-review.

    Args:
        transaction_id: Transaction UUID from get_transactions.
        reviewed: True marks approved; False marks needs_review.
    """
    return await update_transaction(
        transaction_id=transaction_id,
        review_status="approved" if reviewed else "needs_review",
    )


@write_tool()
async def create_transaction(
    account_id: str,
    amount: float,
    transaction_date: str,
    merchant_name: str,
    category_id: str | None = None,
    notes: str | None = None,
    review_status: str | None = None,
    hide_from_reports: bool | None = None,
    should_update_balance: bool = True,
    tag_ids: list[str] | None = None,
    raw_input: dict | None = None,
) -> dict:
    """Create a manual transaction in Monarch.

    Args:
        account_id: Account ID from get_accounts.
        amount: Transaction amount, using Monarch's sign convention.
        transaction_date: Transaction date as YYYY-MM-DD.
        merchant_name: Merchant/display name.
        category_id: Category ID from get_categories.
        notes: Optional notes.
        review_status: Optional review status such as approved.
        hide_from_reports: Whether to hide from reports.
        should_update_balance: Whether to adjust the manual account balance.
        tag_ids: Optional tag IDs.
        raw_input: Extra app-native CreateTransactionMutationInput fields.
    """
    if category_id is None:
        category_id = await _uncategorized_category_id()

    input_data = drop_none(
        {
            "accountId": account_id,
            "amount": amount,
            "date": transaction_date,
            "merchantName": merchant_name,
            "categoryId": category_id,
            "notes": notes,
            "shouldUpdateBalance": should_update_balance,
        }
    )
    if raw_input:
        input_data.update(raw_input)

    query_text = """
    mutation Common_CreateTransactionMutation($input: CreateTransactionMutationInput!) {
      createTransaction(input: $input) {
        transaction { id __typename }
        errors {
          fieldErrors { field messages __typename }
          message
          code
          __typename
        }
        __typename
      }
    }
    """
    result = await query("Common_CreateTransactionMutation", query_text, {"input": input_data})
    create_payload = (result.get("data") or {}).get("createTransaction") or {}
    new_transaction_id = (create_payload.get("transaction") or {}).get("id")
    if not new_transaction_id:
        return result
    try:
        if hide_from_reports is not None or review_status is not None:
            result["update"] = await update_transaction(
                transaction_id=new_transaction_id,
                hide_from_reports=hide_from_reports,
                review_status=review_status,
            )
        if tag_ids is not None:
            result["set_tags"] = await set_transaction_tags(new_transaction_id, tag_ids)
    except MonarchError:
        result["followup_error"] = "Transaction created. Verify remaining updates separately. Do not repeat creation."
    return result


@write_tool(idempotent=True)
async def set_transaction_tags(transaction_id: str, tag_ids: list[str]) -> dict:
    """Replace a transaction's tags.

    Args:
        transaction_id: Transaction UUID from get_transactions.
        tag_ids: Tag IDs to set. Use an empty list to clear tags.
    """
    query_text = """
    mutation Web_SetTransactionTags($input: SetTransactionTagsInput!) {
      setTransactionTags(input: $input) {
        errors {
          fieldErrors { field messages __typename }
          message
          code
          __typename
        }
        transaction {
          id
          tags { id name color order __typename }
          __typename
        }
        __typename
      }
    }
    """
    return await query(
        "Web_SetTransactionTags",
        query_text,
        {"input": {"transactionId": transaction_id, "tagIds": tag_ids}},
    )


@write_tool(destructive=True)
async def delete_transaction(transaction_id: str) -> dict:
    """Delete one transaction.

    Args:
        transaction_id: Transaction UUID from get_transactions.
    """
    query_text = """
    mutation Common_DeleteTransactionMutation($input: DeleteTransactionMutationInput!) {
      deleteTransaction(input: $input) {
        deleted
        errors {
          fieldErrors { field messages __typename }
          message
          code
          __typename
        }
        __typename
      }
    }
    """
    return await query("Common_DeleteTransactionMutation", query_text, {"input": {"transactionId": transaction_id}})


@write_tool(destructive=True)
async def bulk_delete_transactions(
    transaction_ids: list[str],
    excluded_transaction_ids: list[str] | None = None,
    all_selected: bool = False,
    expected_affected_transaction_count: int | None = None,
    filters: dict | None = None,
) -> dict:
    """Bulk-delete selected transactions. This is destructive.

    Args:
        transaction_ids: Transaction UUIDs to delete when all_selected is false.
        excluded_transaction_ids: Excluded UUIDs when all_selected is true.
        all_selected: Whether the filter result set is selected.
        expected_affected_transaction_count: Expected affected count. Defaults to
            len(transaction_ids).
        filters: App-native TransactionFilterInput for all-selected deletes.
    """
    query_text = """
    mutation Common_BulkDeleteTransactionsMutation(
      $selectedTransactionIds: [ID!]
      $excludedTransactionIds: [ID!]
      $allSelected: Boolean!
      $expectedAffectedTransactionCount: Int!
      $filters: TransactionFilterInput
    ) {
      bulkDeleteTransactions(
        input: {
          selectedTransactionIds: $selectedTransactionIds
          excludedTransactionIds: $excludedTransactionIds
          isAllSelected: $allSelected
          expectedAffectedTransactionCount: $expectedAffectedTransactionCount
          filters: $filters
        }
      ) {
        success
        affectedCount
        errors { message __typename }
        __typename
      }
    }
    """
    return await query(
        "Common_BulkDeleteTransactionsMutation",
        query_text,
        {
            "selectedTransactionIds": transaction_ids,
            "excludedTransactionIds": excluded_transaction_ids or [],
            "allSelected": all_selected,
            "expectedAffectedTransactionCount": expected_affected_transaction_count
            if expected_affected_transaction_count is not None
            else len(transaction_ids),
            "filters": filters or {},
        },
    )


@write_tool()
async def start_transactions_download(filters: dict, order_by: str | None = "date") -> dict:
    """Start a Monarch CSV transaction export session.

    Args:
        filters: App-native TransactionFilterInput.
        order_by: Optional orderBy value.
    """
    query_text = """
    mutation Web_DownloadTransactions($filters: TransactionFilterInput!, $orderBy: String) {
      startDownloadTransactionsSession(filters: $filters, orderBy: $orderBy) {
        sessionKey
        status
        __typename
      }
    }
    """
    return await query("Web_DownloadTransactions", query_text, {"filters": filters, "orderBy": order_by})


@read_tool()
async def get_transactions_download_session(session_key: str) -> dict:
    """Check a Monarch transaction export session.

    Args:
        session_key: Session key from start_transactions_download.
    """
    query_text = """
    query Web_GetDownloadTransactionsSession($sessionKey: String!) {
      downloadTransactionsSession(sessionKey: $sessionKey) {
        sessionKey
        status
        errorMessage
        url
        __typename
      }
    }
    """
    return await query("Web_GetDownloadTransactionsSession", query_text, {"sessionKey": session_key})


@write_tool()
async def move_transactions(raw_input: dict) -> dict:
    """Move transactions using Monarch's app-native input.

    Args:
        raw_input: MoveTransactionsInput.
    """
    query_text = """
    mutation Web_MoveTransactions($input: MoveTransactionsInput!) {
      moveTransactions(input: $input) {
        numTransactionsMoved
        errors { message __typename }
        __typename
      }
    }
    """
    return await query("Web_MoveTransactions", query_text, {"input": raw_input})


@write_tool(idempotent=True)
async def bulk_update_transactions(
    transaction_ids: list[str],
    updates: dict | None = None,
    category_id: str | None = None,
    merchant_name: str | None = None,
    notes: str | None = None,
    transaction_date: str | None = None,
    hide_from_reports: bool | None = None,
    review_status: str | None = None,
    tag_ids: list[str] | None = None,
) -> dict:
    """Bulk-update selected transactions.

    The result includes `changeBatchId`; pass it to undo_bulk_update to undo.

    Args:
        transaction_ids: Transaction UUIDs from get_transactions.
        updates: App-native TransactionUpdateParams. Merged after convenience args.
        category_id: Category ID from get_categories.
        merchant_name: New merchant/display name.
        notes: Notes text. Use an empty string to clear notes.
        transaction_date: Transaction date as YYYY-MM-DD.
        hide_from_reports: Whether to hide from reports.
        review_status: Monarch review status such as needs_review or approved.
        tag_ids: Replace tags with these tag IDs.
    """
    update_data = drop_none(
        {
            "categoryId": category_id,
            "merchantName": merchant_name,
            "notes": notes,
            "date": transaction_date,
            "hide": hide_from_reports,
            "reviewStatus": review_status,
            "tags": tag_ids,
        }
    )
    if updates:
        update_data.update(updates)

    query_text = """
    mutation Common_BulkUpdateTransactionsMutation(
      $selectedTransactionIds: [ID!]
      $excludedTransactionIds: [ID!]
      $allSelected: Boolean!
      $expectedAffectedTransactionCount: Int!
      $updates: TransactionUpdateParams!
      $filters: TransactionFilterInput
      $recordChangeBatch: Boolean
    ) {
      bulkUpdateTransactions(
        selectedTransactionIds: $selectedTransactionIds
        excludedTransactionIds: $excludedTransactionIds
        updates: $updates
        allSelected: $allSelected
        expectedAffectedTransactionCount: $expectedAffectedTransactionCount
        filters: $filters
        recordChangeBatch: $recordChangeBatch
      ) {
        success
        affectedCount
        changeBatchId
        errors { message __typename }
        __typename
      }
    }
    """
    return await query(
        "Common_BulkUpdateTransactionsMutation",
        query_text,
        {
            "selectedTransactionIds": transaction_ids,
            "excludedTransactionIds": [],
            "allSelected": False,
            "expectedAffectedTransactionCount": len(transaction_ids),
            "updates": update_data,
            "filters": {},
            "recordChangeBatch": True,
        },
    )


@write_tool()
async def undo_bulk_update(change_batch_id: str) -> dict:
    """Undo one bulk_update_transactions call.

    Transactions edited again after the bulk update may be skipped; check
    `skippedTransactionCount`.

    Args:
        change_batch_id: `changeBatchId` returned by bulk_update_transactions.
    """
    query_text = f"""
    mutation Common_RevertTransactionChangeBatch($input: RevertTransactionChangeBatchInput!) {{
      revertTransactionChangeBatch(input: $input) {{
        success
        transactionCount
        revertedTransactionCount
        skippedTransactionCount
        pendingTransactionCount
        {payload_error_fields()}
      }}
    }}
    """
    return await query(
        "Common_RevertTransactionChangeBatch",
        query_text,
        {"input": {"batchId": change_batch_id}},
    )


_REPORT_ENTITIES = {
    "category": "category { id name icon group { id name type } }",
    "category_group": "categoryGroup { id name type }",
    "merchant": "merchant { id name }",
    "owner": "owner { id name }",
}


@read_tool()
async def get_spending_report(
    start_date: str,
    end_date: str | None = None,
    group_by: str | None = "category",
    timeframe: str | None = None,
    sort_by: str | None = None,
    limit: int = 100,
    search: str | None = None,
    category_ids: list[str] | None = None,
    category_group_ids: list[str] | None = None,
    account_ids: list[str] | None = None,
    merchant_ids: list[str] | None = None,
    tag_ids: list[str] | None = None,
    include_hidden: bool = False,
    filters: dict | None = None,
) -> dict:
    """Get income and spending totals for any date range, calculated by Monarch.

    Prefer this to adding up get_transactions pages. Expenses are negative and
    income is positive. Transfers count in `sum` but not in the other totals.

    Args:
        start_date: Start date (YYYY-MM-DD).
        end_date: End date (YYYY-MM-DD). Defaults to today.
        group_by: category, category_group, merchant, owner, or null for none.
        timeframe: Also split by day, week, month, quarter, or year.
        sort_by: sum, sum_income, sum_expense, count, avg, first, or last.
            Defaults to Monarch's own order.
        limit: Max rows to return (default 100). Totals always cover every row.
        search: Search term for merchant name or description.
        category_ids: Filter by category IDs.
        category_group_ids: Filter by category group IDs.
        account_ids: Filter by account IDs.
        merchant_ids: Filter by merchant IDs.
        tag_ids: Filter by tag IDs.
        include_hidden: Also count transactions hidden from reports.
        filters: Extra TransactionFilterInput fields, applied last.
    """
    if group_by is not None and group_by not in _REPORT_ENTITIES:
        raise ValueError(f"group_by must be one of {sorted(_REPORT_ENTITIES)}")
    if group_by is None and timeframe is None:
        raise ValueError("Provide group_by, timeframe, or both")
    report_filters = _transaction_filters(
        start_date=start_date,
        end_date=end_date or date.today().isoformat(),
        search=search,
        category_ids=category_ids,
        category_group_ids=category_group_ids,
        account_ids=account_ids,
        merchant_ids=merchant_ids,
        tag_ids=tag_ids,
        include_hidden=include_hidden,
        filters=filters,
    )
    summary = "summary { sum sumIncome sumExpense savings savingsRate count avg first last }"
    query_text = f"""
    query Common_GetReportsData(
      $filters: TransactionFilterInput!
      $groupBy: [ReportsGroupByEntity!]
      $groupByTimeframe: ReportsGroupByTimeframe
      $sortBy: ReportsSortBy
    ) {{
      reports(
        groupBy: $groupBy
        groupByTimeframe: $groupByTimeframe
        filters: $filters
        sortBy: $sortBy
        fillEmptyValues: false
      ) {{
        groupBy {{ date {_REPORT_ENTITIES.get(group_by or "", "")} }}
        {summary}
      }}
      aggregates(filters: $filters, fillEmptyValues: false) {{ {summary} }}
    }}
    """
    result = await query(
        "Common_GetReportsData",
        query_text,
        {
            "filters": report_filters,
            "groupBy": [group_by] if group_by else None,
            "groupByTimeframe": timeframe,
            "sortBy": sort_by,
        },
    )
    data = result.get("data") or {}
    if result.get("errors") or data.get("reports") is None:
        return result
    rows = [drop_none(row["groupBy"]) | row["summary"] for row in data["reports"]]
    aggregates = data.get("aggregates") or []
    return {
        "start_date": report_filters.get("startDate"),
        "end_date": report_filters.get("endDate"),
        "totals": aggregates[0]["summary"] if aggregates else None,
        "row_count": len(rows),
        "rows": rows[: max(1, limit)],
    }
