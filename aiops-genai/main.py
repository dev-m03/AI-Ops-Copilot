"""
AI Ops GenAI Microservice.

Accepts an incident_id and context string, calls Gemini with a structured
JSON prompt, and returns a typed RCA analysis result.

Request shape  : { "incident_id": str, "context": str }
Response shape : { "root_cause": str, "confidence": float,
                   "severity": "low"|"medium"|"high",
                   "suggested_fixes": list[str], "needs_human": bool }
"""

import json
import os
from typing import Literal

from dotenv import load_dotenv
from fastapi import FastAPI
from google import genai
from google.genai import types
from pydantic import BaseModel, Field, ValidationError

load_dotenv()

# Per-model request timeout in milliseconds (3 models × 10s ≤ rca_service timeout=35s)
MODEL_TIMEOUT_MS = int(os.getenv("GENAI_MODEL_TIMEOUT_MS", "10000"))

client = genai.Client(
    api_key=os.getenv("AI_PROVIDER_KEY"),
    http_options=types.HttpOptions(timeout=MODEL_TIMEOUT_MS),
)

app = FastAPI(title="AI Ops GenAI Service")

# ---------------------------------------------------------------------------
# Shared contract models
# ---------------------------------------------------------------------------

class AnalyzeRequest(BaseModel):
    """What the main API sends us."""
    incident_id: str
    context: str


class AnalyzeResponse(BaseModel):
    """Structured RCA result — must match what rca_service.py expects to persist."""
    root_cause: str
    confidence: float = Field(ge=0.0, le=1.0)
    severity: Literal["low", "medium", "high"]
    suggested_fixes: list[str]
    needs_human: bool


# ---------------------------------------------------------------------------
# Safe fallback (returned when Gemini is unavailable or returns bad JSON)
# ---------------------------------------------------------------------------

def _fallback(incident_id: str) -> AnalyzeResponse:
    return AnalyzeResponse(
        root_cause="Unable to determine root cause reliably",
        confidence=0.0,
        severity="medium",
        suggested_fixes=["Review logs manually"],
        needs_human=True,
    )


# ---------------------------------------------------------------------------
# Prompt template — asks Gemini for strict JSON matching AnalyzeResponse
# ---------------------------------------------------------------------------

PROMPT_TEMPLATE = """
You are an AI Ops assistant performing root cause analysis.

Analyze the following incident context and respond with **only** a JSON object
— no markdown fences, no explanation — in this exact shape:

{{
  "root_cause": "<concise one-sentence root cause>",
  "confidence": <float 0.0-1.0>,
  "severity": "<low|medium|high>",
  "suggested_fixes": ["<fix 1>", "<fix 2>"],
  "needs_human": <true|false>
}}

Incident context:
{context}
""".strip()


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

_RETRYABLE_ERROR_MARKERS = (
    "503",
    "504",
    "429",
    "404",
    "unavailable",
    "not_found",
    "resource_exhausted",
    "deadline_exceeded",
    "timeout",
    "timed out",
)


@app.post("/analyze", response_model=AnalyzeResponse)
def analyze(request: AnalyzeRequest) -> AnalyzeResponse:
    """
    Analyze an incident and return a structured RCA result.
    Tries 3 models in order on timeouts, 429s/transient errors, or bad output;
    falls back safely if all fail.
    """
    prompt = PROMPT_TEMPLATE.format(context=request.context)

    models_to_try = [
        "gemini-flash-lite-latest",
        "gemini-flash-latest",
        "gemini-pro-latest",
    ]

    for model_name in models_to_try:
        print(f"[genai] trying model={model_name} for incident={request.incident_id}", flush=True)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
            )

            raw_text = (response.text or "").strip()
            if not raw_text:
                print(f"[genai] {model_name} returned empty output — trying next model", flush=True)
                continue

            print(f"[genai] {model_name} responded: {raw_text[:300]}", flush=True)

            # Strip accidental markdown code fences if Gemini adds them
            if raw_text.startswith("```"):
                lines = raw_text.splitlines()
                raw_text = "\n".join(
                    line for line in lines
                    if not line.startswith("```")
                ).strip()

            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                print(f"[genai] {model_name} returned non-object JSON — trying next model", flush=True)
                continue

            return AnalyzeResponse(**parsed)

        except (json.JSONDecodeError, ValidationError, KeyError, TypeError) as e:
            print(f"[genai] {model_name} bad output ({type(e).__name__}: {e}) — trying next model", flush=True)
            continue

        except TimeoutError as e:
            print(f"[genai] {model_name} timed out ({type(e).__name__}: {e}) — trying next model", flush=True)
            continue

        except Exception as e:
            err = str(e)
            print(f"[genai] {model_name} failed: {type(e).__name__}: {err[:200]}", flush=True)
            if any(marker in err.lower() for marker in _RETRYABLE_ERROR_MARKERS):
                continue
            return _fallback(request.incident_id)

    print("[genai] all models failed — returning fallback", flush=True)
    return _fallback(request.incident_id)
