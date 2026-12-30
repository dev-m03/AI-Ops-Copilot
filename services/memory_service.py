"""
Validated incident memory storage (for future RAG similarity search).

Only human-confirmed incidents should be passed to store_memory().
Raw AI outputs are never written here automatically.
"""
from db.client import supabase


def store_memory(
    project_id: str,
    incident_id: str,
    content: str,
    embedding: list[float] | None = None,
):
    """Persist a human-confirmed incident entry into incident_memory."""
    record: dict = {
        "project_id": project_id,
        "incident_id": incident_id,
        "content": content,
    }
    if embedding is not None:
        record["embedding"] = embedding

    return supabase.table("incident_memory").insert(record).execute()
