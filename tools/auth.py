from tools.client import MonarchError, login_with_stored_credentials
from tools.decorators import write_tool


@write_tool()
async def login(email: str, password: str) -> dict:
    """Login to Monarch Money, save credentials, and refresh the auth token.

    Args:
        email: Your Monarch Money email.
        password: Your Monarch Money password.
    """
    try:
        await login_with_stored_credentials(credentials=(email, password))
        return {"success": True, "message": "Logged in. Credentials saved locally."}
    except MonarchError as exc:
        return {"success": False, "error": str(exc)}
