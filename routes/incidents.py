"""Incident listing and human-confirmation routes."""
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from db.auth import get_current_user
from db.client import supabase
from services.memory_service import store_memory

router = APIRouter(prefix="/incidents", tags=["incidents"])
logger = logging.getLogger(__name__)

_FALLBACK_ROOT_CAUSE = "Unable to determine root cause reliably"


class ConfirmIncidentRequest(BaseModel):
    """Optional human-supplied overrides when confirming an incident."""
    root_cause: str | None = None
    notes: str | None = None
    embedding: list[float] | None = None


@router.get("")
def list_incidents(user_id: str = Depends(get_current_user)):
    """
    Return only incidents belonging to the current user.
    """

    # 1️⃣ Fetch user projects
    projects_res = (
        supabase
        .table("projects")
        .select("id")
        .eq("user_id", user_id)
        .execute()
    )

    project_ids = [p["id"] for p in projects_res.data]

    if not project_ids:
        return []

    # 2️⃣ Fetch incidents for those projects only
    incidents_res = (
        supabase
        .table("incidents")
        .select("*")
        .in_("project_id", project_ids)
        .order("created_at", desc=True)
        .execute()
    )

    return incidents_res.data


@router.post("/{incident_id}/confirm")
def confirm_incident(
    incident_id: str,
    payload: ConfirmIncidentRequest | None = None,
    user_id: str = Depends(get_current_user),
):
    """
    Human-in-the-loop confirmation gate for incident_memory (RAG).

    Writes an entry to incident_memory ONLY after an authenticated project
    owner explicitly confirms the root cause. Fallback/unreliable analyses
    cannot be confirmed without a human-provided root_cause.

    Returns 404 (not 403) when the incident does not exist or belongs to
    another user (IDOR prevention).
    """
    body = payload or ConfirmIncidentRequest()

    # 1️⃣ Fetch incident
    incident_res = (
        supabase
        .table("incidents")
        .select("*")
        .eq("id", incident_id)
        .single()
        .execute()
    )
    if not incident_res.data:
        raise HTTPException(status_code=404, detail="Incident not found")

    incident = incident_res.data

    # 2️⃣ Ownership check — 404 prevents leaking other users' incidents
    project_res = (
        supabase
        .table("projects")
        .select("id")
        .eq("id", incident["project_id"])
        .eq("user_id", user_id)
        .single()
        .execute()
    )
    if not project_res.data:
        raise HTTPException(status_code=404, detail="Incident not found")

    # 3️⃣ Resolve confirmed root cause (human override wins over latest AI analysis)
    confirmed_root_cause = (body.root_cause or "").strip()
    if not confirmed_root_cause:
        analysis_res = (
            supabase
            .table("incident_analysis")
            .select("root_cause, confidence, needs_human")
            .eq("incident_id", incident_id)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if not analysis_res.data:
            raise HTTPException(
                status_code=400,
                detail="No analysis found to confirm; provide root_cause explicitly",
            )

        latest = analysis_res.data[0]
        is_fallback = (
            latest.get("root_cause") == _FALLBACK_ROOT_CAUSE
            or (latest.get("needs_human") is True and (latest.get("confidence") or 0.0) == 0.0)
        )
        if is_fallback:
            raise HTTPException(
                status_code=400,
                detail="Fallback analysis cannot be confirmed without a human-provided root_cause",
            )

        confirmed_root_cause = (latest.get("root_cause") or "").strip()
        if not confirmed_root_cause:
            raise HTTPException(
                status_code=400,
                detail="Analysis root_cause is empty; provide root_cause explicitly",
            )

    # 4️⃣ Store validated entry in incident_memory
    parts = [
        f"Service: {incident.get('service', '')}",
        f"Summary: {incident.get('summary', '')}",
        f"Confirmed Root Cause: {confirmed_root_cause}",
    ]
    if body.notes and body.notes.strip():
        parts.append(f"Notes: {body.notes.strip()}")
    content = "\n".join(parts)

    try:
        store_memory(
            project_id=incident["project_id"],
            incident_id=incident_id,
            content=content,
            embedding=body.embedding,
        )
    except Exception:
        logger.exception(
            "Failed to store confirmed incident memory",
            extra={"context": {"incident_id": incident_id, "project_id": incident["project_id"]}},
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to store confirmed incident memory",
        ) from None

    return {
        "incident_id": incident_id,
        "project_id": incident["project_id"],
        "confirmed": True,
        "root_cause": confirmed_root_cause,
        "content": content,
    }
