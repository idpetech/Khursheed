"""Ask CTOLens for stored spend and the latest CTO report.

The morning brief calls this. A disabled gateway, a missing token, or a
down service leaves the brief unchanged.
"""

from __future__ import annotations

import logging
import os

import requests

from enaam_mcp_client import EnaamMCPClient

logger = logging.getLogger(__name__)

_ASK = (
    "What should the CEO know about AWS, GitHub, and OpenAI spend, "
    "and what does the latest CTO report say?"
)


def ceo_section(manager=None) -> str:
    """Markdown section for the executive brief, or an empty string."""
    del manager
    base = os.environ.get("CTOLENS_COS_URL", "http://localhost:8520/api/cos").rstrip("/")
    client = EnaamMCPClient(
        base_url=base,
        timeout=20,
        auth_env="CTO_DASHBOARD_API_KEY",
        health_path="/health",
    )
    try:
        health = client.health()
    except requests.RequestException:
        logger.info("CTOLens spend gateway is not reachable")
        return ""
    if health.get("status") != "healthy" or not health.get("enabled"):
        return ""

    params = {"query": _ASK}
    workspace_id = os.environ.get("CTOLENS_WORKSPACE_ID", "").strip()
    if workspace_id:
        params["workspace_id"] = workspace_id
    try:
        body = client.request("ask", params)
    except requests.HTTPError as exc:
        return _workspace_prompt(exc)
    except requests.RequestException:
        logger.info("CTOLens spend request failed")
        return ""

    note = ""
    if isinstance(body, dict):
        result = body.get("result") if isinstance(body.get("result"), dict) else body
        note = str(result.get("ceo_note") or "").strip()
    if not note:
        return ""
    return "## CTOLens\n\n" + note + "\n"


def _workspace_prompt(exc: requests.HTTPError) -> str:
    response = exc.response
    if response is None or response.status_code != 400:
        logger.info("CTOLens spend request was refused")
        return ""
    try:
        body = response.json()
    except ValueError:
        return ""
    workspaces = body.get("workspaces") if isinstance(body, dict) else None
    if not workspaces:
        return ""
    names = ", ".join(str(item) for item in workspaces)
    return (
        "## CTOLens\n\n"
        f"Set CTOLENS_WORKSPACE_ID to one of: {names}.\n"
    )
