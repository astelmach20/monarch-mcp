from datetime import date

from tools.client import drop_none, payload_error_fields, query
from tools.decorators import read_tool, write_tool


@read_tool()
async def get_accounts() -> dict:
    """Get all financial accounts with balances, types, and connection status."""
    query_text = """
    query GetAccounts($filters: AccountFilters) {
      accountTypeSummaries(filters: $filters) {
        type { name display group }
        accounts {
          id displayName displayBalance signedBalance
          updatedAt displayLastUpdatedAt syncDisabled deactivatedAt
          isAsset isManual includeInNetWorth hideFromList
          hideTransactionsFromReports mask limit notes transactionsCount
          type { name display }
          subtype { display }
          institution { name status }
          credential { updateRequired disconnectedFromDataProviderAt }
        }
        isAsset totalDisplayBalance
      }
    }
    """
    return await query("GetAccounts", query_text, {"filters": {}})


@read_tool()
async def get_account_balances_summary() -> dict:
    """Get a quick summary of total assets, liabilities, and net worth."""
    data = await get_accounts()
    summaries = data.get("data", {}).get("accountTypeSummaries", [])
    assets = sum(s["totalDisplayBalance"] for s in summaries if s["isAsset"])
    liabilities = sum(s["totalDisplayBalance"] for s in summaries if not s["isAsset"])
    return {
        "net_worth": round(assets - liabilities, 2),
        "total_assets": round(assets, 2),
        "total_liabilities": round(liabilities, 2),
        "account_groups": [
            {
                "type": s["type"]["display"],
                "group": s["type"]["group"],
                "total": s["totalDisplayBalance"],
                "accounts": [
                    {"name": a["displayName"], "balance": a["displayBalance"]}
                    for a in s["accounts"]
                ],
            }
            for s in summaries
        ],
    }


@read_tool()
async def get_account_history(account_id: str) -> dict:
    """Get balance history snapshots for a specific account.

    Args:
        account_id: The account UUID from get_accounts.
    """
    query_text = """
    query GetAccountHistory($id: UUID!) {
      snapshots: snapshotsForAccount(accountId: $id) {
        date signedBalance
      }
      account(id: $id) {
        id displayName displayBalance
        type { display }
        subtype { display }
      }
    }
    """
    return await query("GetAccountHistory", query_text, {"id": account_id})


async def _update_account(input_data: dict) -> dict:
    query_text = f"""
    mutation Common_UpdateAccount($input: UpdateAccountMutationInput!) {{
      updateAccount(input: $input) {{
        account {{
          id displayName displayBalance deactivatedAt includeInNetWorth
          hideFromList hideInBudget hideTransactionsFromReports
          excludeFromDebtPaydown limit apr interestRate minimumPayment notes
          type {{ name display }}
          subtype {{ name display }}
        }}
        {payload_error_fields()}
      }}
    }}
    """
    return await query("Common_UpdateAccount", query_text, {"input": input_data})


@write_tool(idempotent=True)
async def update_account(
    account_id: str,
    name: str | None = None,
    balance: float | None = None,
    notes: str | None = None,
    include_in_net_worth: bool | None = None,
    hide_from_list: bool | None = None,
    hide_in_budget: bool | None = None,
    hide_transactions_from_reports: bool | None = None,
    exclude_from_debt_paydown: bool | None = None,
    credit_limit: float | None = None,
    apr: float | None = None,
    interest_rate: float | None = None,
    minimum_payment: float | None = None,
    account_type: str | None = None,
    subtype: str | None = None,
    raw_input: dict | None = None,
) -> dict:
    """Update an account's name, manual balance, visibility, or loan details.

    For a card or account that was replaced or closed, use close_account:
    excluding it from net worth also removes its past balances from history.

    Args:
        account_id: Account ID from get_accounts.
        name: New account name.
        balance: New balance, for manual accounts such as an HSA estimate.
        notes: Notes text. Use an empty string to clear notes.
        include_in_net_worth: Whether to count this account in net worth.
        hide_from_list: Hide from the accounts list.
        hide_in_budget: Hide this account's transactions from the budget.
        hide_transactions_from_reports: Hide its transactions from reports.
        exclude_from_debt_paydown: Leave this account out of debt paydown.
        credit_limit: Credit limit.
        apr: Annual percentage rate.
        interest_rate: Interest rate.
        minimum_payment: Minimum payment.
        account_type: Monarch account type name.
        subtype: Monarch account subtype name.
        raw_input: Extra app-native UpdateAccountMutationInput fields.
    """
    input_data = drop_none(
        {
            "name": name,
            "displayBalance": balance,
            "notes": notes,
            "includeInNetWorth": include_in_net_worth,
            "hideFromList": hide_from_list,
            "hideInBudget": hide_in_budget,
            "hideTransactionsFromReports": hide_transactions_from_reports,
            "excludeFromDebtPaydown": exclude_from_debt_paydown,
            "limit": credit_limit,
            "apr": apr,
            "interestRate": interest_rate,
            "minimumPayment": minimum_payment,
            "type": account_type,
            "subtype": subtype,
        }
    )
    input_data.update(raw_input or {})
    if not input_data:
        raise ValueError("Provide at least one field to update")
    return await _update_account({**input_data, "id": account_id})


@write_tool(idempotent=True)
async def close_account(account_id: str, closed_on: str | None = None) -> dict:
    """Close an account from a date, keeping its history and transactions.

    Its balance becomes $0 and it stops updating. Undo with reopen_account.

    Args:
        account_id: Account ID from get_accounts.
        closed_on: Closing date (YYYY-MM-DD). Defaults to today.
    """
    return await _update_account(
        {"id": account_id, "deactivatedAt": closed_on or date.today().isoformat()}
    )


@write_tool(idempotent=True)
async def reopen_account(account_id: str) -> dict:
    """Reopen an account closed with close_account.

    Args:
        account_id: Account ID from get_accounts.
    """
    return await _update_account({"id": account_id, "deactivatedAt": None})


@write_tool(idempotent=True)
async def refresh_accounts(account_id: str | None = None) -> dict:
    """Ask Monarch to sync fresh balances and transactions from the banks.

    A sync takes a few minutes. Refreshing every account returns
    `forceRefreshOperationId`; pass it to get_refresh_status.

    Args:
        account_id: Refresh only this account. Defaults to every account.
    """
    if account_id:
        query_text = f"""
        mutation Common_ForceRefreshAccountMutation($input: ForceRefreshAccountInput!) {{
          forceRefreshAccount(input: $input) {{ success {payload_error_fields()} }}
        }}
        """
        return await query(
            "Common_ForceRefreshAccountMutation",
            query_text,
            {"input": {"accountId": account_id}},
        )
    query_text = f"""
    mutation Common_ForceRefreshAccountsMutation($input: ForceRefreshAllAccountsInput) {{
      forceRefreshAllAccounts(input: $input) {{
        success
        forceRefreshOperationId
        {payload_error_fields()}
      }}
    }}
    """
    return await query("Common_ForceRefreshAccountsMutation", query_text, {"input": {}})


@read_tool()
async def get_refresh_status(operation_id: str) -> dict:
    """Check a refresh of every account, including any per-account errors.

    Args:
        operation_id: `forceRefreshOperationId` from refresh_accounts.
    """
    query_text = """
    query Common_ForceRefreshOperationQuery($id: ID!) {
      forceRefreshOperation(id: $id) {
        id state completedAccountCount totalAccountCount
        accounts {
          accountId state newTransactionCount updatedTransactionCount
          startedAt completedAt timedOut errorMessage
        }
      }
    }
    """
    return await query("Common_ForceRefreshOperationQuery", query_text, {"id": operation_id})


@write_tool(destructive=True, idempotent=True)
async def update_account_balance_history(account_id: str, balances: list[dict]) -> dict:
    """Correct an account's past daily balances. There is no undo.

    Read the current values with get_account_history first.

    Args:
        account_id: Account ID from get_accounts.
        balances: Corrected points, such as
            [{"date": "2026-12-01", "signedBalance": -120.5}]. Money owed is
            negative.
    """
    query_text = f"""
    mutation Common_UpdateAccountBalanceHistory($input: UpdateAccountBalanceHistoryInput!) {{
      updateAccountBalanceHistory(input: $input) {{
        account {{ id currentBalance displayBalance displayLastUpdatedAt }}
        {payload_error_fields()}
      }}
    }}
    """
    return await query(
        "Common_UpdateAccountBalanceHistory",
        query_text,
        {"input": {"accountId": account_id, "balances": balances}},
    )
