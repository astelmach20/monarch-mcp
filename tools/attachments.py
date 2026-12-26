import json
from pathlib import Path

import httpx

from tools.client import MonarchError, query
from tools.decorators import read_tool, write_tool


async def _presigned_post(transaction_id: str, extension: str) -> dict:
    query_text = """
    mutation Common_GetTransactionAttachmentUploadPresignedPost(
      $input: GetTransactionAttachmentUploadPresignedPostInput!
    ) {
      getTransactionAttachmentUploadPresignedPost(input: $input) {
        presignedPost { url fields storageProviderId }
        errors { message }
      }
    }
    """
    result = await query(
        "Common_GetTransactionAttachmentUploadPresignedPost",
        query_text,
        {"input": {"transactionId": transaction_id, "extension": extension}},
    )
    payload = (result.get("data") or {}).get("getTransactionAttachmentUploadPresignedPost") or {}
    if not payload.get("presignedPost"):
        raise MonarchError(f"Monarch did not return upload details: {payload.get('errors')}")
    return payload["presignedPost"]


async def _create_attachment(attachment: dict) -> dict:
    query_text = """
    mutation Common_CreateTransactionAttachment($input: CreateTransactionAttachmentInput!) {
      createTransactionAttachment(input: $input) {
        attachment { id extension sizeBytes filename originalAssetUrl }
        errors { message }
      }
    }
    """
    return await query("Common_CreateTransactionAttachment", query_text, {"input": attachment})


@read_tool()
async def get_transaction_attachment(attachment_id: str) -> dict:
    """Get a transaction attachment's download URL.

    Args:
        attachment_id: Attachment UUID from get_transaction.
    """
    query_text = """
    query Mobile_GetAttachmentDetails($attachmentId: UUID!) {
      transactionAttachment(id: $attachmentId) {
        id
        originalAssetUrl
        __typename
      }
    }
    """
    return await query("Mobile_GetAttachmentDetails", query_text, {"attachmentId": attachment_id})


@write_tool(timeout=120)
async def upload_transaction_attachment(
    transaction_id: str,
    file_path: str,
    filename: str | None = None,
    content_type: str | None = None,
) -> dict:
    """Upload a file and attach it to a transaction.

    Args:
        transaction_id: Transaction UUID from get_transactions.
        file_path: Path of the file on the machine running this server.
        filename: Optional display filename, including its extension. Defaults
            to the local basename.
        content_type: Optional MIME type for the upload request.
    """
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Attachment file not found: {path}")
    display_name = Path(filename or path.name)
    extension = (display_name.suffix or path.suffix)[1:].lower()
    if not extension:
        raise ValueError("The attachment needs a file extension")

    post = await _presigned_post(transaction_id, extension)
    fields = json.loads(post["fields"]) if isinstance(post["fields"], str) else post["fields"]
    content = path.read_bytes()
    async with httpx.AsyncClient() as client:
        response = await client.post(
            post["url"],
            data=fields,
            files={"file": (display_name.name, content, content_type or "application/octet-stream")},
            timeout=110,
        )
    if response.is_error:
        raise MonarchError(f"Attachment upload failed (HTTP {response.status_code})")

    return await _create_attachment(
        {
            "transactionId": transaction_id,
            "storageProvider": "s3",
            "storageProviderId": post["storageProviderId"],
            "filename": display_name.stem,
            "extension": extension,
            "sizeBytes": len(content),
        }
    )


@write_tool(destructive=True)
async def delete_transaction_attachment(attachment_id: str) -> dict:
    """Delete a transaction attachment.

    Args:
        attachment_id: Attachment UUID from get_transaction.
    """
    query_text = """
    mutation Web_TransactionDrawerDeleteAttachment($id: UUID!) {
      deleteTransactionAttachment(id: $id) {
        deleted
        __typename
      }
    }
    """
    return await query("Web_TransactionDrawerDeleteAttachment", query_text, {"id": attachment_id})
