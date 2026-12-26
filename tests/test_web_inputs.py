import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from tools.accounts import reopen_account, update_account
from tools.attachments import upload_transaction_attachment
from tools.planning import get_cash_flow
from tools.transactions import (
    bulk_update_transactions,
    get_spending_report,
    get_transactions,
    update_transaction,
)


class WebInputTests(unittest.IsolatedAsyncioTestCase):
    def mock_query(self, module: str, *responses: dict) -> AsyncMock:
        mock = AsyncMock(side_effect=[{"data": data} for data in responses])
        self.enterContext(patch(f"tools.{module}.query", new=mock))
        return mock

    async def test_reopen_sends_an_explicit_null(self) -> None:
        query = self.mock_query("accounts", {})
        await reopen_account("a")
        self.assertEqual(
            query.call_args.args[2], {"input": {"id": "a", "deactivatedAt": None}}
        )

    async def test_update_account_refuses_an_empty_update(self) -> None:
        query = self.mock_query("accounts")
        with self.assertRaises(ValueError):
            await update_account("a")
        query.assert_not_called()

    async def test_renames_and_hides_use_monarchs_keys(self) -> None:
        query = self.mock_query("transactions", {}, {})
        await update_transaction("t", merchant_name="Shop")
        self.assertEqual(query.call_args.args[2]["input"], {"id": "t", "name": "Shop"})
        await bulk_update_transactions(["t"], hide_from_reports=True)
        self.assertEqual(query.call_args.args[2]["updates"], {"hide": True})
        self.assertIs(query.call_args.args[2]["recordChangeBatch"], True)

    async def test_transaction_filters(self) -> None:
        query = self.mock_query("transactions", {})
        await get_transactions(
            "2026-01-01", "2026-01-31", min_amount=0, filters={"isUncategorized": True}
        )
        self.assertEqual(
            query.call_args.args[2]["filters"],
            {
                "startDate": "2026-01-01",
                "endDate": "2026-01-31",
                "absAmountGte": 0,
                "transactionVisibility": "non_hidden_transactions_only",
                "isUncategorized": True,
            },
        )

    async def test_spending_report_flattens_rows_and_keeps_totals(self) -> None:
        rows = [
            {"groupBy": {"date": None, "merchant": {"name": name}}, "summary": {"sum": -1}}
            for name in ("A", "B")
        ]
        self.mock_query(
            "transactions", {"reports": rows, "aggregates": [{"summary": {"sum": -2}}]}
        )
        report = await get_spending_report("2026-01-01", group_by="merchant", limit=1)
        self.assertEqual(report["totals"], {"sum": -2})
        self.assertEqual(report["row_count"], 2)
        self.assertEqual(report["rows"], [{"merchant": {"name": "A"}, "sum": -1}])

    async def test_cash_flow_reads_every_page(self) -> None:
        row = {"amount": -1, "category": {"name": "Food", "icon": "", "group": {"type": "expense"}}}
        page = {"allTransactions": {"totalCount": 2, "results": [row]}}
        self.mock_query("planning", page, page)
        self.assertEqual((await get_cash_flow("2026-08"))["expenses"], 2)

    async def test_upload_posts_signed_fields_then_links_the_file(self) -> None:
        post = {"url": "https://s3.test/", "fields": '{"key": "k"}', "storageProviderId": "sid"}
        query = self.mock_query(
            "attachments",
            {"getTransactionAttachmentUploadPresignedPost": {"presignedPost": post}},
            {"createTransactionAttachment": {"attachment": {"id": "1"}}},
        )
        upload = AsyncMock(return_value=httpx.Response(204))
        with tempfile.TemporaryDirectory() as folder, patch.object(httpx.AsyncClient, "post", upload):
            path = Path(folder) / "receipt.PDF"
            path.write_bytes(b"1234")
            await upload_transaction_attachment("t", str(path))
        self.assertEqual(upload.call_args.args, ("https://s3.test/",))
        self.assertEqual(upload.call_args.kwargs["data"], {"key": "k"})
        self.assertEqual(
            query.call_args.args[2]["input"],
            {
                "transactionId": "t",
                "storageProvider": "s3",
                "storageProviderId": "sid",
                "filename": "receipt",
                "extension": "pdf",
                "sizeBytes": 4,
            },
        )


if __name__ == "__main__":
    unittest.main()
