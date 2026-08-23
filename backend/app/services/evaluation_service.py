"""
Evaluation service - deterministic answer scoring and candidate evaluation
"""

from dataclasses import dataclass
import asyncio
import json
import logging
import os
import re
import hashlib
from typing import Dict, List, Optional, Protocol
import httpx
from pydantic import BaseModel, Field, field_validator
import redis
from fastapi import BackgroundTasks
from rq import Queue
from sqlalchemy.orm import Session
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

from app.config import settings
from app.database import SessionLocal
from app.metrics import record_llm_fallback
from app.models import CandidateResponse, EvaluationRun, EvaluationScore, QuestionAnswer, InterviewQuestion, Interview, TeamMembership, Organization
from app.services.audit_service import create_audit_log
from app.services.pii_masking import mask_pii
from app.services import tracing as eval_tracing


STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has", "have", "how", "in", "is", "it", "of",
    "on", "or", "that", "the", "their", "this", "to", "up", "uses", "with", "you", "your",
}

# Provider endpoints are per-organization (UI-configured); only timeouts are fixed.
LOCAL_LLM_TIMEOUT_SECONDS = 5.0
CLOUD_LLM_TIMEOUT_SECONDS = 20.0
EVALUATION_SCHEMA_VERSION = "1"


@dataclass
class EvaluationResult:
    score: float
    feedback: str
    evidence: Dict[str, object]


class EvaluationProvider(Protocol):
    name: str
    version: str

    async def evaluate_answer(
        self,
        answer_text: str,
        expected_answer: str,
        rubric_criteria: Optional[List[Dict[str, object]]] = None,
        candidate_name: Optional[str] = None,
    ) -> EvaluationResult:
        ...


class BaselineEvaluationProvider:
    name = "deterministic_baseline"
    version = "1.0.0"

    async def evaluate_answer(self, answer_text: str, expected_answer: str, rubric_criteria: Optional[List[Dict[str, object]]] = None, candidate_name: Optional[str] = None) -> EvaluationResult:
        answer_tokens = normalize_tokens(answer_text)
        rubric_text = build_rubric_text(rubric_criteria or [])
        expected_tokens = normalize_tokens(" ".join([expected_answer or "", rubric_text]))

        if not answer_tokens:
            return EvaluationResult(
                score=0.0,
                feedback="No answer provided. Evidence: empty candidate response.",
                evidence={"matched_keywords": [], "missing_keywords": expected_tokens, "keyword_coverage": 0.0, "length_score": 0.0, "rubric_criteria": rubric_criteria or []},
            )

        if not expected_tokens:
            length_score = score_answer_length(answer_tokens, minimum_tokens=8)
            return EvaluationResult(
                score=round(length_score * 0.7, 1),
                feedback="No expected answer was configured; scored using answer completeness only.",
                evidence={"matched_keywords": [], "missing_keywords": [], "keyword_coverage": None, "length_score": round(length_score, 1), "rubric_criteria": rubric_criteria or []},
            )

        expected_set = set(expected_tokens)
        answer_set = set(answer_tokens)
        matched_keywords = sorted(expected_set.intersection(answer_set))
        missing_keywords = sorted(expected_set.difference(answer_set))
        keyword_coverage = len(matched_keywords) / len(expected_set)
        length_score = score_answer_length(answer_tokens, minimum_tokens=max(8, int(len(expected_tokens) * 0.75))) / 100
        final_score = round(((keyword_coverage * 0.8) + (length_score * 0.2)) * 100, 1)
        feedback = (
            f"{self.name} v{self.version}: matched {len(matched_keywords)} of {len(expected_set)} expected key concepts "
            f"({', '.join(matched_keywords) if matched_keywords else 'none'})."
        )
        if missing_keywords:
            feedback += f" Missing concepts: {', '.join(missing_keywords[:6])}."

        return EvaluationResult(
            score=min(100.0, max(0.0, final_score)),
            feedback=feedback,
            evidence={
                "provider": self.name,
                "provider_version": self.version,
                "matched_keywords": matched_keywords,
                "missing_keywords": missing_keywords,
                "keyword_coverage": round(keyword_coverage * 100, 1),
                "length_score": round(length_score * 100, 1),
                "rubric_criteria": rubric_criteria or [],
            },
        )


class LocalVLLMEvaluationProvider:
    name = "local_vllm"
    version = "1.0.0"

    def __init__(self, fallback_provider: EvaluationProvider, model: Optional[str] = None, base_url: Optional[str] = None):
        self.fallback_provider = fallback_provider
        self._model = model
        self._base_url = base_url

    @property
    def model(self) -> str:
        return self._model or ""

    @property
    def base_url(self) -> str:
        return self._base_url or ""

    async def evaluate_answer(self, answer_text: str, expected_answer: str, rubric_criteria: Optional[List[Dict[str, object]]] = None, candidate_name: Optional[str] = None) -> EvaluationResult:
        if not answer_text.strip():
            return await self.fallback_provider.evaluate_answer(answer_text, expected_answer, rubric_criteria, candidate_name)

        if not self.base_url:
            return await self._fallback(answer_text, expected_answer, rubric_criteria, "Local LLM endpoint is not configured")

        try:
            return await _request_evaluation(
                base_url=self.base_url,
                model=self.model,
                api_key=None,
                system_prompt=(
                    "/no_think You evaluate structured interview answers. Do not show reasoning. "
                    "Use the expected answer and rubric criteria as the scoring contract. "
                    "Return valid compact JSON only with keys: score, feedback_en, feedback_ar, "
                    "matched_criteria, missing_criteria, evidence. Score must be 0-100."
                ),
                answer_text=answer_text,
                expected_answer=expected_answer,
                rubric_criteria=rubric_criteria,
                candidate_name=candidate_name,
                timeout=LOCAL_LLM_TIMEOUT_SECONDS,
                provider_name=self.name,
                provider_version=self.version,
            )
        except Exception as exc:
            record_llm_fallback(self.name, self.fallback_provider.name)
            fallback = await self.fallback_provider.evaluate_answer(answer_text, expected_answer, rubric_criteria)
            fallback.evidence.update({
                "provider_fallback_from": self.name,
                "provider_fallback_reason": str(exc),
                "requested_model": self.model,
            })
            fallback.feedback = f"LLM evaluation unavailable; used deterministic fallback. {fallback.feedback}"
            return fallback

    async def _fallback(
        self,
        answer_text: str,
        expected_answer: str,
        rubric_criteria: Optional[List[Dict[str, object]]],
        reason: str,
    ) -> EvaluationResult:
        record_llm_fallback(self.name, self.fallback_provider.name)
        fallback = await self.fallback_provider.evaluate_answer(answer_text, expected_answer, rubric_criteria)
        fallback.evidence.update({
            "provider_fallback_from": self.name,
            "provider_fallback_reason": reason,
            "requested_model": self.model,
        })
        fallback.feedback = f"Local LLM evaluation unavailable; used fallback. {fallback.feedback}"
        return fallback


class CloudLLMEvaluationProvider:
    """OpenAI-compatible cloud LLM provider (used when local vLLM is unavailable)."""

    name = "cloud_llm"
    version = "1.0.0"

    SYSTEM_PROMPT = (
        "You evaluate structured interview answers. Do not show reasoning. "
        "Use the expected answer and rubric criteria as the scoring contract. "
        "Return valid compact JSON only with keys: score, feedback_en, feedback_ar, "
        "matched_criteria, missing_criteria, evidence. Score must be 0-100."
    )

    def __init__(self, fallback_provider: EvaluationProvider, model: Optional[str] = None, base_url: Optional[str] = None, api_key: Optional[str] = None):
        self.fallback_provider = fallback_provider
        self._model = model
        self._base_url = base_url
        self._api_key = api_key

    @property
    def model(self) -> str:
        return self._model or ""

    @property
    def base_url(self) -> str:
        return self._base_url or ""

    @property
    def api_key(self) -> str:
        return self._api_key or ""

    async def evaluate_answer(self, answer_text: str, expected_answer: str, rubric_criteria: Optional[List[Dict[str, object]]] = None, candidate_name: Optional[str] = None) -> EvaluationResult:
        if not answer_text.strip():
            return await self.fallback_provider.evaluate_answer(answer_text, expected_answer, rubric_criteria, candidate_name)

        if not self.api_key or not self.base_url:
            return await self._fallback(answer_text, expected_answer, rubric_criteria, "Cloud LLM endpoint or API key is not configured")

        try:
            return await _request_evaluation(
                base_url=self.base_url,
                model=self.model,
                api_key=self.api_key,
                system_prompt=self.SYSTEM_PROMPT,
                answer_text=answer_text,
                expected_answer=expected_answer,
                rubric_criteria=rubric_criteria,
                candidate_name=candidate_name,
                timeout=CLOUD_LLM_TIMEOUT_SECONDS,
                provider_name=self.name,
                provider_version=self.version,
            )
        except Exception as exc:
            return await self._fallback(answer_text, expected_answer, rubric_criteria, str(exc))

    async def _fallback(
        self,
        answer_text: str,
        expected_answer: str,
        rubric_criteria: Optional[List[Dict[str, object]]],
        reason: str,
    ) -> EvaluationResult:
        record_llm_fallback(self.name, self.fallback_provider.name)
        fallback = await self.fallback_provider.evaluate_answer(answer_text, expected_answer, rubric_criteria)
        fallback.evidence.update({
            "provider_fallback_from": self.name,
            "provider_fallback_reason": reason,
            "requested_model": self.model,
        })
        fallback.feedback = f"Cloud LLM evaluation unavailable; used fallback. {fallback.feedback}"
        return fallback


def normalize_tokens(text: str) -> List[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [token for token in tokens if token not in STOPWORDS and len(token) > 1]


def score_answer_length(answer_tokens: List[str], minimum_tokens: int) -> float:
    if minimum_tokens <= 0:
        return 100.0
    return min(100.0, (len(answer_tokens) / minimum_tokens) * 100)


def build_rubric_text(rubric_criteria: List[Dict[str, object]]) -> str:
    return " ".join(
        " ".join(str(criterion.get(key) or "") for key in ("name", "description"))
        for criterion in rubric_criteria
    )


def serialize_rubric_criteria(question: InterviewQuestion) -> List[Dict[str, object]]:
    return [
        {
            "name": criterion.name,
            "description": criterion.description,
            "weight": criterion.weight,
        }
        for criterion in sorted(question.rubric_criteria, key=lambda item: item.order_index or 0)
    ]


baseline_provider = BaselineEvaluationProvider()


def organization_llm_configured(org_config: dict) -> bool:
    """Whether the organization's provider settings describe a usable LLM endpoint."""
    provider = org_config.get("evaluation_provider")
    if not provider or provider == "deterministic_baseline":
        return False
    base_url = org_config.get("evaluation_base_url")
    model = org_config.get("evaluation_model")
    api_key = org_config.get("evaluation_api_key")
    local_ok = bool(base_url and model)
    cloud_ok = bool(base_url and model and api_key)
    if provider == "local_vllm":
        return local_ok
    if provider == "cloud_llm":
        return cloud_ok
    if provider == "hybrid":
        return local_ok or cloud_ok
    return False


def _build_provider(
    preference: str,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> EvaluationProvider:
    """Build a provider chain for an explicit preference using org-supplied values."""
    # Provider .name is "cloud_llm"; the historical env value is "cloud".
    if preference == "cloud_llm":
        preference = "cloud"
    if preference == "deterministic_baseline":
        return baseline_provider
    if preference == "cloud":
        return CloudLLMEvaluationProvider(baseline_provider, model=model, base_url=base_url, api_key=api_key)
    if preference == "hybrid":
        chain: EvaluationProvider = baseline_provider
        if base_url and api_key:
            chain = CloudLLMEvaluationProvider(chain, model=model, base_url=base_url, api_key=api_key)
        if base_url:
            chain = LocalVLLMEvaluationProvider(chain, model=model, base_url=base_url)
        return chain
    # local_vllm (default)
    return LocalVLLMEvaluationProvider(baseline_provider, model=model, base_url=base_url)


def _build_hybrid_provider() -> EvaluationProvider:
    """Chain: local vLLM -> cloud -> deterministic baseline."""
    return _build_provider("hybrid")


def get_organization_provider_config(db: Session, organization_id: Optional[int]) -> dict:
    """Resolve the evaluation provider settings for an organization, if any."""
    if db is None or organization_id is None:
        return {}
    org = db.query(Organization).filter(Organization.id == organization_id).first()
    if not org or not org.evaluation_provider:
        return {}
    return {
        "evaluation_provider": org.evaluation_provider,
        "evaluation_model": org.evaluation_model,
        "evaluation_base_url": org.evaluation_base_url,
        "evaluation_api_key": org.evaluation_api_key,
    }


def get_evaluation_provider(db: Session = None, organization_id: Optional[int] = None) -> EvaluationProvider:
    org_config = get_organization_provider_config(db, organization_id)
    if org_config:
        return _build_provider(
            org_config["evaluation_provider"],
            model=org_config.get("evaluation_model"),
            base_url=org_config.get("evaluation_base_url"),
            api_key=org_config.get("evaluation_api_key"),
        )
    return baseline_provider


def get_available_providers() -> List[Dict[str, object]]:
    """Providers an organization can select. All OpenAI-compatible endpoints are
    supported; availability depends only on the organization's own settings."""
    return [
        {"value": "local_vllm", "available": True},
        {"value": "cloud_llm", "available": True},
        {"value": "hybrid", "available": True},
    ]


def get_active_llm_model(db: Session = None, organization_id: Optional[int] = None) -> Optional[str]:
    """The primary LLM model configured for evaluation (local preferred)."""
    provider = get_evaluation_provider(db, organization_id)
    return getattr(provider, "model", None)


def get_active_llm_base_url(db: Session = None, organization_id: Optional[int] = None) -> Optional[str]:
    """The base URL of the primary configured LLM endpoint."""
    provider = get_evaluation_provider(db, organization_id)
    return getattr(provider, "base_url", None)


def get_emotion_provider_name() -> str:
    from app.services.emotion_service import get_emotion_provider
    return get_emotion_provider().name


def extract_llm_json(content: str) -> Dict[str, object]:
    cleaned = re.sub(r" thinking.*? response", "", content or "", flags=re.DOTALL).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("LLM response did not contain a JSON object")
    return json.loads(cleaned[start:end + 1])


def normalize_llm_score(raw_score: object) -> float:
    score = float(raw_score)
    if 0 <= score <= 10:
        score *= 10
    return min(100.0, max(0.0, round(score, 1)))


class EvaluationLLMResult(BaseModel):
    """Schema-enforced contract for the LLM evaluation output.

    `score` is normalized (0-10 scale x10) and clamped to 0-100. A missing or
    out-of-range score is invalid and triggers the repair retry path.
    """

    score: float = Field(ge=0, le=100)
    feedback_en: str = ""
    feedback_ar: str = ""
    matched_criteria: List[str] = Field(default_factory=list)
    missing_criteria: List[str] = Field(default_factory=list)
    evidence: str = ""

    @field_validator("score", mode="before")
    @classmethod
    def _normalize_score(cls, raw_score: object) -> float:
        return normalize_llm_score(raw_score)


def validate_evaluation_result(parsed: Dict[str, object]) -> EvaluationLLMResult:
    """Coerce a parsed LLM JSON object into the schema contract.

    Raises (ValueError / TypeError / pydantic.ValidationError) on malformed
    output so the caller can issue a repair retry instead of accepting junk.
    """
    return EvaluationLLMResult.model_validate(parsed)


def parse_llm_json(content: str) -> EvaluationLLMResult:
    """Validation layer: extract the JSON object from an LLM completion and
    validate it against the schema contract before downstream code sees it."""
    return validate_evaluation_result(extract_llm_json(content))


REPAIR_RETRY_INSTRUCTION = (
    "Your previous output was not valid JSON. Return ONLY a single compact JSON object "
    "with exactly these keys: score (number 0-100), feedback_en (string), feedback_ar (string), "
    "matched_criteria (array of strings), missing_criteria (array of strings), evidence (string)."
)


async def _post_chat(url: str, payload: Dict[str, object], headers: Dict[str, str], timeout: float) -> str:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"]


def _build_llm_messages(
    system_prompt: str,
    answer_text: str,
    expected_answer: str,
    rubric_criteria: Optional[List[Dict[str, object]]],
) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                f"Expected answer: {expected_answer}\n"
                f"Rubric criteria JSON: {json.dumps(rubric_criteria or [], ensure_ascii=False)}\n"
                f"Candidate answer: {answer_text}"
            ),
        },
    ]


async def _request_evaluation(
    *,
    base_url: str,
    model: str,
    api_key: Optional[str],
    system_prompt: str,
    answer_text: str,
    expected_answer: str,
    rubric_criteria: Optional[List[Dict[str, object]]],
    timeout: float,
    provider_name: str,
    provider_version: str,
    candidate_name: Optional[str] = None,
) -> EvaluationResult:
    """Call an OpenAI-compatible endpoint with schema-enforced structured output.

    Candidate PII is masked before payload construction (fail-closed: a masking
    error propagates so the caller falls back instead of sending unmasked PII).
    Degrades gracefully: if the endpoint rejects `response_format` (HTTP
    400/422) it retries without it; if the response fails schema validation it
    issues one repair retry. Unrecoverable failures propagate to the caller's
    fallback chain.
    """
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    masking_enabled = bool(settings.EVALUATION_PII_MASKING_ENABLED)
    masking_summary = None
    if masking_enabled:
        answer_text, masking_summary = mask_pii(answer_text, candidate_name)

    messages = _build_llm_messages(system_prompt, answer_text, expected_answer, rubric_criteria)
    base_payload: Dict[str, object] = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": settings.EVALUATION_MAX_TOKENS,
    }

    structured_used = False
    if settings.EVALUATION_STRUCTURED_OUTPUT_ENABLED:
        structured_payload = {**base_payload, "response_format": {"type": "json_object"}}
        try:
            completion = await _post_chat(url, structured_payload, headers, timeout)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 422):
                raise
            completion = await _post_chat(url, base_payload, headers, timeout)
        else:
            structured_used = True
    else:
        completion = await _post_chat(url, base_payload, headers, timeout)

    try:
        result = parse_llm_json(completion)
    except (ValueError, TypeError):
        repair_payload: Dict[str, object] = {
            **base_payload,
            "messages": messages + [{"role": "user", "content": REPAIR_RETRY_INSTRUCTION}],
        }
        if structured_used:
            repair_payload["response_format"] = {"type": "json_object"}
        completion = await _post_chat(url, repair_payload, headers, timeout)
        result = parse_llm_json(completion)

    return _evaluation_result_from_schema(
        result,
        provider_name=provider_name,
        provider_version=provider_version,
        model=model,
        structured_used=structured_used,
        rubric_criteria=rubric_criteria,
        masking_enabled=masking_enabled,
        masking_summary=masking_summary,
    )


def _evaluation_result_from_schema(
    result: EvaluationLLMResult,
    *,
    provider_name: str,
    provider_version: str,
    model: str,
    structured_used: bool,
    rubric_criteria: Optional[List[Dict[str, object]]],
    masking_enabled: bool,
    masking_summary=None,
) -> EvaluationResult:
    feedback_en = result.feedback_en or "No English feedback returned."
    feedback_ar = result.feedback_ar or "No Arabic feedback returned."
    masking = masking_summary.to_dict() if masking_summary else {"masked": False, "emails": 0, "phones": 0, "names": 0}
    masking["enabled"] = masking_enabled
    evidence = {
        "provider": provider_name,
        "provider_version": provider_version,
        "model": model,
        "prompt_version": settings.EVALUATION_PROMPT_VERSION,
        "matched_criteria": result.matched_criteria,
        "missing_criteria": result.missing_criteria,
        "evidence": result.evidence,
        "rubric_criteria": rubric_criteria or [],
        "structured_output": structured_used,
        "schema_version": EVALUATION_SCHEMA_VERSION,
        "pii_masking": masking,
        "data_left_host": provider_name == "cloud_llm",
    }
    return EvaluationResult(
        score=result.score,
        feedback=f"{provider_name} {model}: {feedback_en} Arabic feedback: {feedback_ar}",
        evidence=evidence,
    )


async def evaluate_answer_similarity(answer_text: str, expected_answer: str) -> tuple[float, str]:
    """Evaluate an answer using the configured local evaluation provider."""
    result = await get_evaluation_provider().evaluate_answer(answer_text, expected_answer)
    return result.score, result.feedback


async def calculate_emotion_score(emotion_timeline: str) -> float:
    """
    Calculate confidence score based on emotion timeline
    Returns a score between 0 and 100
    """
    if not emotion_timeline:
        return 50.0  # Default if no emotion data
    
    try:
        timeline = json.loads(emotion_timeline)
        
        positive_emotions = ["happy", "neutral", "surprise"]
        positive_count = 0
        total_count = len(timeline)
        
        for record in timeline:
            emotion = record.get("emotion", "").lower()
            if emotion in positive_emotions:
                positive_count += 1
        
        # Calculate confidence based on positive emotion ratio
        confidence = (positive_count / total_count) * 100 if total_count > 0 else 50.0
        return confidence
        
    except Exception as e:
        logger.warning("Error calculating emotion score: %s", e)
        return 50.0


async def evaluate_candidate_response(response_id: int, db: Session, evaluation_run_id: Optional[int] = None):
    """
    Complete evaluation of a candidate's interview response
    """
    # Get response and answers
    response = db.query(CandidateResponse).filter(CandidateResponse.id == response_id).first()
    if not response:
        return
    
    answers = db.query(QuestionAnswer).filter(QuestionAnswer.response_id == response_id).all()
    
    if not answers:
        return

    interview = db.query(Interview).filter(Interview.id == response.interview_id).first()
    organization_id = interview.organization_id if interview else None
    provider = get_evaluation_provider(db, organization_id)
    if evaluation_run_id:
        evaluation_run = db.query(EvaluationRun).filter(EvaluationRun.id == evaluation_run_id).first()
        if not evaluation_run:
            return
        evaluation_run.status = "running"
        evaluation_run.started_at = evaluation_run.started_at or datetime.utcnow()
    else:
        if not organization_llm_configured(get_organization_provider_config(db, organization_id)):
            evaluation_run = create_evaluation_run(response_id, db, status="pending")
            db.commit()
            return
        evaluation_run = create_evaluation_run(response_id, db, status="running")

    trace = await eval_tracing.create_run_trace(
        evaluation_run_id=evaluation_run.id,
        provider=provider.name,
        model=getattr(provider, "model", None),
        prompt_version=settings.EVALUATION_PROMPT_VERSION,
        config_hash=get_evaluation_config_hash(provider) if organization_llm_configured(get_organization_provider_config(db, organization_id)) else None,
        organization_id=organization_id,
    )
    if trace is not None:
        evaluation_run.trace_id = getattr(trace, "id", None) or f"run-{evaluation_run.id}"
        db.flush()

    total_score = 0.0
    total_weight = 0.0

    emotion_samples_by_answer = {}

    try:
        # Analyze facial emotion from recorded videos. Runs as a parallel
        # pre-pass (bounded by asyncio.semaphore) so DeepFace latency does not
        # serialize the whole evaluation; results are keyed by answer id.
        emotion_results = {}
        video_answers = [a for a in answers if a.video_file_path]
        if video_answers:
            from app.services.emotion_service import get_emotion_provider, serialize_timeline
            emotion_provider = get_emotion_provider()
            concurrency = min(len(video_answers), 4) if settings.EMOTION_ANALYSIS_PARALLEL else 1
            semaphore = asyncio.Semaphore(concurrency)

            async def _analyze(answer: QuestionAnswer) -> None:
                async with semaphore:
                    emotion_result = await emotion_provider.analyze_video(answer.video_file_path)
                    if emotion_result and emotion_result.timeline:
                        emotion_results[answer.id] = (emotion_result, serialize_timeline(emotion_result.timeline))

            await asyncio.gather(*(_analyze(a) for a in video_answers))

        # Server-side environment quality (background/face/lighting) from the
        # recorded videos. Fills only unmeasured responses so client-submitted
        # values (and privacy-erasure nulls) are never overwritten.
        if video_answers and (
            response.background_quality_score is None
            or response.face_visibility_score is None
            or response.lighting_score is None
        ):
            from app.services.environment_service import analyze_response_environment, get_environment_provider

            env_result = await analyze_response_environment(
                get_environment_provider(), [a.video_file_path for a in video_answers]
            )
            if env_result is not None:
                response.background_quality_score = env_result.background_quality
                response.face_visibility_score = env_result.face_visibility
                response.lighting_score = env_result.lighting
                db.commit()
                db.refresh(response)

        # Server-side voice quality from the answer audio. Same rule as the
        # environment metrics: only fill unmeasured responses.
        media_paths = [
            a.video_file_path or a.audio_file_path
            for a in answers
            if a.video_file_path or a.audio_file_path
        ]
        if media_paths and response.voice_quality_score is None:
            from app.services.voice_service import analyze_response_voice, get_voice_provider

            voice_result = await analyze_response_voice(
                get_voice_provider(), media_paths
            )
            if voice_result is not None:
                response.voice_quality_score = voice_result.voice_quality
                db.commit()
                db.refresh(response)

        # Evaluate each answer
        cloud_contacted = False
        masking_totals = {"emails": 0, "phones": 0, "names": 0, "masked_answers": 0}
        for answer in answers:
            question = db.query(InterviewQuestion).filter(InterviewQuestion.id == answer.question_id).first()
            if not question:
                continue

            # Apply emotion analysis result (if any)
            emotion_result = emotion_results.get(answer.id)
            if emotion_result:
                result, timeline = emotion_result
                answer.emotion_during_answer = result.dominant_emotion
                emotion_samples_by_answer[answer.id] = timeline

            # Ensure a transcript exists for recorded answers so spoken responses
            # can be scored. Transcription runs inline (not background) to avoid
            # racing the background transcription job.
            answer_text = answer.answer_text or ""
            if not answer_text.strip() and (answer.audio_file_path or answer.video_file_path):
                from app.services.transcription_service import transcribe_answer
                try:
                    await transcribe_answer(answer.id, db)
                    db.refresh(answer)
                    answer_text = answer.transcript or ""
                except Exception as exc:
                    logger.warning("Transcription failed for answer %s: %s", answer.id, exc)

            # Score the answer
            if answer_text and question.expected_answer:
                result = await provider.evaluate_answer(
                    answer_text,
                    question.expected_answer,
                    serialize_rubric_criteria(question),
                    candidate_name=response.candidate_name,
                )
                answer.score = result.score
                answer.feedback = result.feedback
            else:
                result = EvaluationResult(
                    score=0.0,
                    feedback="No answer provided",
                    evidence={"provider": provider.name, "reason": "empty_answer"},
                )
                answer.score = 0.0
                answer.feedback = result.feedback

            evidence = result.evidence
            if evidence.get("provider") == "cloud_llm" or evidence.get("provider_fallback_from") == "cloud_llm":
                cloud_contacted = True
            masking = evidence.get("pii_masking") or {}
            if masking.get("masked"):
                masking_totals["masked_answers"] += 1
            masking_totals["emails"] += masking.get("emails", 0)
            masking_totals["phones"] += masking.get("phones", 0)
            masking_totals["names"] += masking.get("names", 0)

            await eval_tracing.add_answer_span(
                trace,
                question_answer_id=answer.id,
                question_text=question.question_text,
                expected_answer=question.expected_answer,
                answer_text=answer_text,
                candidate_name=response.candidate_name,
                rubric_criteria=serialize_rubric_criteria(question),
                result=result,
            )

            feedback_en, feedback_ar = build_feedback_fields(result.feedback)
            db.add(EvaluationScore(
                evaluation_run_id=evaluation_run.id,
                question_answer_id=answer.id,
                question_id=question.id,
                score=result.score,
                feedback_en=feedback_en,
                feedback_ar=feedback_ar,
                evidence_json=json.dumps(result.evidence, ensure_ascii=False),
            ))

            # Calculate emotion during this answer (legacy frontend-submitted timeline,
            # only when video-based facial analysis produced no result)
            if response.emotion_timeline and answer.id not in emotion_samples_by_answer:
                try:
                    timeline = json.loads(response.emotion_timeline)
                    if timeline:
                        # Get most common emotion during answer time
                        emotions = [r.get("emotion", "neutral") for r in timeline]
                        answer.emotion_during_answer = max(set(emotions), key=emotions.count)
                except Exception:
                    pass

            # Weighted score
            total_score += (answer.score or 0.0) * question.weight
            total_weight += question.weight
    except Exception as exc:
        evaluation_run.status = "failed"
        evaluation_run.error = str(exc)
        evaluation_run.completed_at = datetime.utcnow()
        db.commit()
        await eval_tracing.finalize_run_trace(trace, score=0.0, passed=False, error=str(exc))
        await eval_tracing.flush_traces()
        raise
    
    # Calculate total score
    if total_weight > 0:
        response.total_score = (total_score / total_weight)
    else:
        response.total_score = 0.0
    
    # Calculate emotion/confidence score
    if emotion_samples_by_answer:
        # Aggregate per-answer facial emotion samples into a response timeline
        all_samples = []
        for answer_id in sorted(emotion_samples_by_answer):
            all_samples.extend(emotion_samples_by_answer[answer_id])
        if all_samples:
            response.emotion_timeline = json.dumps(all_samples, ensure_ascii=False)
            from collections import Counter
            dominant = Counter(s.get("emotion", "neutral") for s in all_samples).most_common(1)
            if dominant:
                response.dominant_emotion = dominant[0][0]
            response.confidence_score = await calculate_emotion_score(response.emotion_timeline)
    elif response.emotion_timeline:
        response.confidence_score = await calculate_emotion_score(response.emotion_timeline)
    
    # Calculate overall quality score
    quality_scores = []
    if response.voice_quality_score is not None:
        quality_scores.append(response.voice_quality_score)
    if response.background_quality_score is not None:
        quality_scores.append(response.background_quality_score)
    if response.face_visibility_score is not None:
        quality_scores.append(response.face_visibility_score)
    if response.lighting_score is not None:
        quality_scores.append(response.lighting_score)

    # Blend quality + emotion confidence into the total score so captured
    # metrics actually influence the outcome (configurable weights).
    base_score = response.total_score or 0.0
    if quality_scores:
        quality_avg = sum(quality_scores) / len(quality_scores)
        base_score = base_score * (1 - settings.SCORING_QUALITY_WEIGHT) + quality_avg * settings.SCORING_QUALITY_WEIGHT
    if response.confidence_score is not None:
        base_score = base_score * (1 - settings.SCORING_EMOTION_WEIGHT) + response.confidence_score * settings.SCORING_EMOTION_WEIGHT
    response.total_score = base_score

    # Determine if passed
    pass_score = interview.pass_score if interview else 70.0
    response.passed = response.total_score >= pass_score if response.total_score else False
    evaluation_run.status = "completed"
    evaluation_run.data_left_host = cloud_contacted
    evaluation_run.raw_summary = json.dumps({
        "total_score": response.total_score,
        "passed": response.passed,
        "answer_count": len(answers),
    }, ensure_ascii=False)
    evaluation_run.completed_at = datetime.utcnow()

    # Audit trail: every completed run records PII masking + whether any payload
    # left the host, so compliance review can list every cloud-touched run.
    create_audit_log(
        db,
        actor=None,
        action="evaluation.masked",
        target_type="evaluation_run",
        target_id=evaluation_run.id,
        organization_id=organization_id,
        details={
            "data_left_host": cloud_contacted,
            "provider": provider.name,
            "trace_id": evaluation_run.trace_id,
            **masking_totals,
        },
    )

    db.commit()

    await eval_tracing.finalize_run_trace(
        trace,
        score=response.total_score or 0.0,
        passed=bool(response.passed),
        error=None,
    )
    await eval_tracing.flush_traces()
    
    # Notify the interview employer + organization members that evaluation
    # finished and a score is available.
    from app.services.notification_service import create_notification_for_members
    if interview:
        recipient_ids = {interview.employer_id}
        if interview.organization_id:
            member_ids = (
                db.query(TeamMembership.user_id)
                .filter(TeamMembership.organization_id == interview.organization_id)
                .all()
            )
            recipient_ids.update(row[0] for row in member_ids)
        recipient_ids.discard(None)
        try:
            create_notification_for_members(
                db,
                list(recipient_ids),
                "Evaluation completed",
                f"{response.candidate_name}'s interview for \"{interview.title}\" scored {round(response.total_score or 0.0, 1)}%.",
                notification_type="evaluation_completed",
                link=f"/interviews/{interview.id}",
            )
        except Exception as exc:
            logger.warning("Evaluation notification failed for response %s: %s", response.id, exc)
    
    # Send completion email
    if response.candidate_email:
        from app.services.email_service import send_completion_email
        interview_title = interview.title if interview else "Interview"
        results_link = ""
        if response.invitation_id:
            from app.models import Invitation
            invitation = db.query(Invitation).filter(Invitation.id == response.invitation_id).first()
            if invitation and invitation.unique_token:
                results_link = f"{settings.FRONTEND_URL}/results/{invitation.unique_token}"
        try:
            await send_completion_email(
                to_email=response.candidate_email,
                candidate_name=response.candidate_name,
                interview_title=interview_title,
                score=response.total_score or 0.0,
                passed=response.passed or False,
                results_link=results_link,
            )
        except Exception as exc:
            logger.warning("Completion email failed: %s", exc)

    # Fire webhooks
    try:
        from app.services.webhook_service import fire_event, build_event_payload
        org_id = interview.organization_id if interview else None
        payload = build_event_payload(
            "evaluation.completed",
            evaluation_run.id,
            "evaluation_run",
            {
                "response_id": response.id,
                "interview_id": response.interview_id,
                "total_score": response.total_score,
                "passed": response.passed,
            },
        )
        await fire_event("evaluation.completed", payload, org_id)
    except Exception as exc:
        logger.warning("Webhook fire failed: %s", exc)

    # Push the completion live: evaluation runs in the RQ worker process, so this
    # publishes to Redis; the API process forwards it to WebSocket clients.
    from app.services.events import emit_data_change
    emit_data_change("evaluation", {
        "evaluation_run_id": evaluation_run.id,
        "response_id": response.id,
        "interview_id": response.interview_id,
        "passed": response.passed,
        "total_score": response.total_score,
    })


def create_evaluation_run(response_id: int, db: Session, status: str = "queued") -> EvaluationRun:
    response = db.query(CandidateResponse).filter(CandidateResponse.id == response_id).first()
    organization_id = None
    if response and response.interview_id:
        interview = db.query(Interview).filter(Interview.id == response.interview_id).first()
        organization_id = interview.organization_id if interview else None

    org_config = get_organization_provider_config(db, organization_id)
    configured = organization_llm_configured(org_config)
    provider = get_evaluation_provider(db, organization_id)
    run_status = status if configured else "pending"
    evaluation_run = EvaluationRun(
        response_id=response_id,
        provider=provider.name,
        provider_version=getattr(provider, "version", None),
        model_name=getattr(provider, "model", None) if configured else None,
        config_hash=get_evaluation_config_hash(provider) if configured else None,
        status=run_status,
        started_at=datetime.utcnow(),
    )
    if not configured:
        evaluation_run.raw_summary = json.dumps({"held": True, "reason": "LLM provider not configured"})
    db.add(evaluation_run)
    db.flush()
    return evaluation_run


async def evaluate_candidate_response_background(response_id: int, evaluation_run_id: int) -> None:
    db = SessionLocal()
    try:
        evaluation_run = db.query(EvaluationRun).filter(EvaluationRun.id == evaluation_run_id).first()
        if evaluation_run:
            evaluation_run.status = "running"
            db.commit()
        await evaluate_candidate_response(response_id, db, evaluation_run_id=evaluation_run_id)
    finally:
        db.close()


def run_evaluation_job(response_id: int, evaluation_run_id: int) -> None:
    asyncio.run(evaluate_candidate_response_background(response_id, evaluation_run_id))


def enqueue_evaluation_run(response_id: int, evaluation_run_id: int, background_tasks: BackgroundTasks) -> str:
    db = SessionLocal()
    try:
        evaluation_run = db.query(EvaluationRun).filter(EvaluationRun.id == evaluation_run_id).first()
        if not evaluation_run or evaluation_run.status != "queued":
            return "held"
    finally:
        db.close()

    if settings.EVALUATION_QUEUE_BACKEND == "rq":
        redis_connection = redis.from_url(settings.REDIS_URL)
        queue = Queue(settings.EVALUATION_QUEUE_NAME, connection=redis_connection)
        queue.enqueue(run_evaluation_job, response_id, evaluation_run_id, job_timeout=600)
        return "rq"

    background_tasks.add_task(evaluate_candidate_response_background, response_id, evaluation_run_id)
    return "background"


def requeue_stale_evaluations(db: Session, background_tasks: Optional[BackgroundTasks] = None) -> int:
    """Re-enqueue evaluation runs stuck in 'queued'/'running' whose queue jobs were lost.

    Covers job loss after a Redis restart: DB rows remain queued/running while no
    job exists in the queue. Runs newer than EVALUATION_REQUEUE_STALE_MINUTES are
    skipped so in-flight work is not double-dispatched. Only meaningful with the
    RQ backend; background-task dispatch is request-scoped and needs no recovery.

    Returns the number of runs re-enqueued."""
    if settings.EVALUATION_QUEUE_BACKEND != "rq":
        return 0

    cutoff = datetime.utcnow() - timedelta(minutes=settings.EVALUATION_REQUEUE_STALE_MINUTES)
    stale = (
        db.query(EvaluationRun)
        .filter(
            EvaluationRun.status.in_(["queued", "running"]),
            EvaluationRun.started_at.isnot(None),
            EvaluationRun.started_at <= cutoff,
        )
        .all()
    )
    if not stale:
        return 0

    for run in stale:
        run.status = "queued"
    db.commit()

    requeued = 0
    for run in stale:
        try:
            if enqueue_evaluation_run(run.response_id, run.id, background_tasks) == "rq":
                requeued += 1
        except Exception as e:
            logger.error("Requeue failed for evaluation run %s: %s", run.id, e)
    return requeued


async def redispatch_pending_evaluations(db: Session, organization_id: Optional[int], background_tasks: BackgroundTasks) -> int:
    """Re-dispatch held evaluation runs once the org's LLM is configured and reachable.

    Returns the number of runs dispatched."""
    org_config = get_organization_provider_config(db, organization_id)
    if not organization_llm_configured(org_config):
        return 0
    provider = _build_provider(
        org_config["evaluation_provider"],
        model=org_config.get("evaluation_model"),
        base_url=org_config.get("evaluation_base_url"),
        api_key=org_config.get("evaluation_api_key"),
    )
    base_url = getattr(provider, "base_url", None)
    if not base_url:
        return 0
    reachable, _ = await _probe_endpoint(
        base_url, min(LOCAL_LLM_TIMEOUT_SECONDS if provider.name == "local_vllm" else CLOUD_LLM_TIMEOUT_SECONDS, 2.0)
    )
    if not reachable:
        return 0

    pending = (
        db.query(EvaluationRun)
        .join(CandidateResponse, EvaluationRun.response_id == CandidateResponse.id)
        .join(Interview, CandidateResponse.interview_id == Interview.id)
        .filter(Interview.organization_id == organization_id, EvaluationRun.status == "pending")
        .all()
    )
    for run in pending:
        run.provider = provider.name
        run.provider_version = getattr(provider, "version", None)
        run.model_name = getattr(provider, "model", None)
        run.config_hash = get_evaluation_config_hash(provider)
        run.status = "queued"
        run.raw_summary = None
        db.flush()
    # Commit before enqueueing: enqueue_evaluation_run verifies the run's
    # status in a separate session and skips runs whose "queued" status is
    # not yet visible there.
    db.commit()

    dispatched = 0
    for run in pending:
        try:
            if enqueue_evaluation_run(run.response_id, run.id, background_tasks) != "held":
                dispatched += 1
        except Exception as e:
            logger.error("Redispatch enqueue failed for evaluation run %s: %s", run.id, e)
    return dispatched


def get_evaluation_config_hash(provider: EvaluationProvider) -> str:
    payload = {
        "provider": provider.name,
        "provider_version": getattr(provider, "version", None),
        "prompt_version": settings.EVALUATION_PROMPT_VERSION,
        "model": getattr(provider, "model", None),
        "base_url": getattr(provider, "base_url", None),
        "api_key_set": bool(getattr(provider, "api_key", None)),
        "structured_output": settings.EVALUATION_STRUCTURED_OUTPUT_ENABLED,
        "pii_masking": settings.EVALUATION_PII_MASKING_ENABLED,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def extract_feedback(feedback: str, language: str) -> str:
    if language == "ar" and "Arabic feedback:" in feedback:
        return feedback.split("Arabic feedback:", 1)[1].strip()
    if language == "en" and "Arabic feedback:" in feedback:
        return feedback.split("Arabic feedback:", 1)[0].strip()
    return feedback


ARABIC_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")


def looks_like_arabic(text: Optional[str]) -> bool:
    """Whether text is predominantly Arabic script.

    Guards against models returning English (or barely-prefixed English like
    'الandidate ...') in the Arabic feedback field."""
    if not text:
        return False
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    arabic_letters = sum(1 for ch in letters if ARABIC_SCRIPT_RE.match(ch))
    return arabic_letters / len(letters) >= 0.25


def build_feedback_fields(feedback: str) -> "tuple[Optional[str], Optional[str]]":
    """Split raw provider feedback into validated (english, arabic) fields.

    The Arabic field is nulled when it is missing, identical to the English
    text (legacy fallback of extract_feedback), or not actually Arabic — so
    the UI never renders English content inside an RTL box."""
    feedback_en = extract_feedback(feedback, "en").strip() or None
    feedback_ar = extract_feedback(feedback, "ar").strip()
    if not feedback_ar or feedback_ar == extract_feedback(feedback, "en").strip() or not looks_like_arabic(feedback_ar):
        feedback_ar = None
    return feedback_en, feedback_ar


def generate_candidate_report(response_id: int, db: Session, include_internal: bool = True) -> Dict:
    """Generate detailed report for a candidate.

    include_internal=False is used for the candidate (employee) view and
    restricts the report to Candidate Information, Environment Quality,
    Overall Score, and Emotion & Confidence Analysis only.
    """
    response = db.query(CandidateResponse).filter(CandidateResponse.id == response_id).first()
    if not response:
        return {}
    
    interview = db.query(Interview).filter(Interview.id == response.interview_id).first()
    answers = db.query(QuestionAnswer).filter(QuestionAnswer.response_id == response_id).all()
    evaluation_run = (
        db.query(EvaluationRun)
        .filter(EvaluationRun.response_id == response_id, EvaluationRun.status == "completed")
        .order_by(EvaluationRun.completed_at.desc(), EvaluationRun.id.desc())
        .first()
    )
    scores_by_answer_id = {}
    if evaluation_run:
        scores = db.query(EvaluationScore).filter(EvaluationScore.evaluation_run_id == evaluation_run.id).all()
        scores_by_answer_id = {score.question_answer_id: score for score in scores}
    
    answer_details = []
    for answer in answers:
        question = db.query(InterviewQuestion).filter(InterviewQuestion.id == answer.question_id).first()
        evaluation_score = scores_by_answer_id.get(answer.id)
        answer_details.append({
            "question_id": answer.question_id,
            "question": question.question_text if question else "Unknown",
            "expected_answer": question.expected_answer if question else "",
            "answer_text": answer.answer_text,
            "transcript": answer.transcript,
            "score": answer.score,
            "feedback": answer.feedback,
            "feedback_en": evaluation_score.feedback_en if evaluation_score else None,
            "feedback_ar": evaluation_score.feedback_ar if evaluation_score else None,
            "evidence": parse_evidence_json(evaluation_score.evidence_json) if evaluation_score else None,
            "emotion": answer.emotion_during_answer,
            "video_file_path": answer.video_file_path,
            "audio_file_path": answer.audio_file_path
        })

    integrity_summary = build_integrity_summary(response, db)
    
    public_report = {
        "response_id": response.id,
        "candidate_name": response.candidate_name,
        "candidate_email": response.candidate_email,
        "interview_title": interview.title if interview else "Unknown",
        "total_score": response.total_score or 0.0,
        "passed": response.passed or False,
        "voice_quality": response.voice_quality_score,
        "background_quality": response.background_quality_score,
        "face_visibility": response.face_visibility_score,
        "lighting": response.lighting_score,
        "dominant_emotion": response.dominant_emotion,
        "confidence_score": response.confidence_score,
        "started_at": response.started_at,
        "completed_at": response.completed_at,
        "generated_at": datetime.utcnow(),
    }

    if not include_internal:
        return public_report

    disclosure_text = (
        "This report was generated with AI-assisted evaluation. "
        "Scores and feedback are subject to human review. "
        "Final hiring decisions are made by human reviewers."
    )

    return {
        **public_report,
        "reviewer_decision": response.reviewer_decision.value if response.reviewer_decision else "pending",
        "ai_disclosure": disclosure_text,
        "answers": answer_details,
        "integrity": integrity_summary,
        "feedback": build_report_feedback(response),
        "started_at": response.started_at,
        "completed_at": response.completed_at,
        "evaluation_provider": evaluation_run.provider if evaluation_run else None,
        "evaluation_model": evaluation_run.model_name if evaluation_run else None,
        "evaluation_status": evaluation_run.status if evaluation_run else None,
        "evaluation_completed_at": evaluation_run.completed_at if evaluation_run else None,
    }


def parse_evidence_json(evidence_json: str) -> Dict[str, object]:
    if not evidence_json:
        return {}
    try:
        return json.loads(evidence_json)
    except json.JSONDecodeError:
        return {"raw": evidence_json}


def build_integrity_summary(response: CandidateResponse, db: Session) -> Dict[str, object]:
    """Aggregate integrity events for a response into a reviewer-facing summary."""
    from app.models import IntegrityEvent

    events = (
        db.query(IntegrityEvent)
        .filter(IntegrityEvent.response_id == response.id)
        .order_by(IntegrityEvent.created_at.asc(), IntegrityEvent.id.asc())
        .all()
    )
    counts: Dict[str, int] = {}
    for event in events:
        counts[event.event_type] = counts.get(event.event_type, 0) + 1

    severity_types = {"copy", "cut", "paste", "context_menu", "timer_expired"}
    violation_types = {
        "tab_hidden", "window_blur", "fullscreen_exit", "page_exit",
        "copy", "cut", "paste", "context_menu", "timer_expired",
    }
    return {
        "total_events": len(events),
        "severity_count": sum(count for t, count in counts.items() if t in severity_types),
        "violation_count": sum(count for t, count in counts.items() if t in violation_types),
        "breakdown": counts,
        "events": [
            {
                "id": event.id,
                "event_type": event.event_type,
                "details": event.details,
                "created_at": event.created_at.isoformat() if event.created_at else None,
            }
            for event in events
        ],
    }


def build_report_feedback(response: CandidateResponse) -> str:
    if response.passed:
        return "Candidate passed the interview based on the configured pass score."
    return "Candidate did not meet the configured pass score."


def generate_employer_report(interview_id: int, db: Session) -> Dict:
    """Generate ranked report of all candidates for an employer"""
    interview = db.query(Interview).filter(Interview.id == interview_id).first()
    if not interview:
        return {}
    
    responses = (
        db.query(CandidateResponse)
        .filter(
            CandidateResponse.interview_id == interview_id,
            CandidateResponse.status == "completed"
        )
        .order_by(CandidateResponse.total_score.desc())
        .all()
    )
    
    candidates = []
    for response in responses:
        evaluation_run = (
            db.query(EvaluationRun)
            .filter(EvaluationRun.response_id == response.id, EvaluationRun.status == "completed")
            .order_by(EvaluationRun.completed_at.desc(), EvaluationRun.id.desc())
            .first()
        )
        candidates.append({
            "response_id": response.id,
            "rank": len(candidates) + 1,
            "name": response.candidate_name,
            "email": response.candidate_email,
            "total_score": response.total_score or 0.0,
            "passed": response.passed or False,
            "confidence_score": response.confidence_score or 50.0,
            "voice_quality": response.voice_quality_score or 0.0,
            "face_visibility": response.face_visibility_score or 0.0,
            "dominant_emotion": response.dominant_emotion or "neutral",
            "reviewer_decision": response.reviewer_decision.value if response.reviewer_decision else "pending",
            "completed_at": response.completed_at,
            "evaluation_provider": evaluation_run.provider if evaluation_run else None,
            "evaluation_model": evaluation_run.model_name if evaluation_run else None,
            "evaluation_status": evaluation_run.status if evaluation_run else None,
            "evaluation_completed_at": evaluation_run.completed_at if evaluation_run else None,
        })
    
    # Calculate statistics
    total_candidates = len(responses)
    avg_score = sum(r.total_score or 0.0 for r in responses) / total_candidates if total_candidates > 0 else 0.0
    pass_count = sum(1 for r in responses if r.passed)
    pass_rate = (pass_count / total_candidates * 100) if total_candidates > 0 else 0.0
    
    return {
        "interview_id": interview_id,
        "interview_title": interview.title,
        "total_candidates": total_candidates,
        "average_score": avg_score,
        "pass_rate": pass_rate,
        "pass_score": interview.pass_score,
        "candidates": candidates,
        "generated_at": datetime.utcnow()
    }


def generate_candidate_evaluation_audit(response_id: int, db: Session) -> List[Dict]:
    runs = (
        db.query(EvaluationRun)
        .filter(EvaluationRun.response_id == response_id)
        .order_by(EvaluationRun.started_at.desc(), EvaluationRun.id.desc())
        .all()
    )

    audit_runs = []
    for run in runs:
        scores = (
            db.query(EvaluationScore)
            .filter(EvaluationScore.evaluation_run_id == run.id)
            .order_by(EvaluationScore.id.asc())
            .all()
        )
        audit_runs.append({
            "id": run.id,
            "response_id": run.response_id,
            "provider": run.provider,
            "provider_version": run.provider_version,
            "model_name": run.model_name,
            "config_hash": run.config_hash,
            "status": run.status,
            "raw_summary": parse_evidence_json(run.raw_summary),
            "error": run.error,
            "data_left_host": run.data_left_host,
            "trace_id": run.trace_id,
            "trace_url": (
                f"{settings.LANGFUSE_PUBLIC_URL.rstrip('/')}/trace/{run.trace_id}" if run.trace_id else None
            ),
            "started_at": run.started_at,
            "completed_at": run.completed_at,
            "scores": [
                {
                    "id": score.id,
                    "question_answer_id": score.question_answer_id,
                    "question_id": score.question_id,
                    "question": score.question.question_text if score.question else None,
                    "score": score.score,
                    "feedback_en": score.feedback_en,
                    "feedback_ar": score.feedback_ar,
                    "evidence": parse_evidence_json(score.evidence_json),
                    "created_at": score.created_at,
                }
                for score in scores
            ],
        })

    return audit_runs


def generate_interview_evaluation_analytics(interview_id: int, db: Session) -> Dict[str, object]:
    responses = (
        db.query(CandidateResponse)
        .filter(CandidateResponse.interview_id == interview_id, CandidateResponse.status == "completed")
        .all()
    )
    response_ids = [response.id for response in responses]
    runs = db.query(EvaluationRun).filter(EvaluationRun.response_id.in_(response_ids)).all() if response_ids else []

    provider_counts = {}
    fallback_count = 0
    for run in runs:
        provider_counts[run.provider] = provider_counts.get(run.provider, 0) + 1

    latest_scores = []
    for response in responses:
        latest_run = (
            db.query(EvaluationRun)
            .filter(EvaluationRun.response_id == response.id, EvaluationRun.status == "completed")
            .order_by(EvaluationRun.completed_at.desc(), EvaluationRun.id.desc())
            .first()
        )
        if latest_run and latest_run.raw_summary:
            summary = parse_evidence_json(latest_run.raw_summary)
            if summary.get("total_score") is not None:
                latest_scores.append(float(summary["total_score"]))
        latest_scores.extend([] if latest_run else [])

        if latest_run:
            scores = db.query(EvaluationScore).filter(EvaluationScore.evaluation_run_id == latest_run.id).all()
            for score in scores:
                evidence = parse_evidence_json(score.evidence_json)
                if evidence.get("provider_fallback_from"):
                    fallback_count += 1

    return {
        "interview_id": interview_id,
        "completed_responses": len(responses),
        "total_evaluation_runs": len(runs),
        "queued_runs": sum(1 for run in runs if run.status == "queued"),
        "running_runs": sum(1 for run in runs if run.status == "running"),
        "pending_runs": sum(1 for run in runs if run.status == "pending"),
        "completed_runs": sum(1 for run in runs if run.status == "completed"),
        "failed_runs": sum(1 for run in runs if run.status == "failed"),
        "average_latest_score": sum(latest_scores) / len(latest_scores) if latest_scores else 0.0,
        "fallback_count": fallback_count,
        "provider_counts": provider_counts,
        "generated_at": datetime.utcnow(),
    }


def generate_candidate_profile(candidate_email: str, db: Session) -> Dict[str, object]:
    """Candidate database / CRM profile: all history across interviews."""
    from app.models import Interview

    responses = (
        db.query(CandidateResponse)
        .filter(CandidateResponse.candidate_email == candidate_email)
        .order_by(CandidateResponse.created_at.desc())
        .all()
    )

    history = []
    passed_count = 0
    for response in responses:
        interview = db.query(Interview).filter(Interview.id == response.interview_id).first()
        history.append({
            "response_id": response.id,
            "interview_id": response.interview_id,
            "interview_title": interview.title if interview else "Unknown",
            "status": response.status,
            "total_score": response.total_score,
            "passed": response.passed,
            "reviewer_decision": response.reviewer_decision.value if response.reviewer_decision else "pending",
            "dominant_emotion": response.dominant_emotion,
            "completed_at": response.completed_at,
            "created_at": response.created_at,
        })
        if response.passed:
            passed_count += 1

    completed = [h for h in history if h["status"] == "completed"]
    scores = [h["total_score"] for h in completed if h["total_score"] is not None]
    candidate_name = next((r.candidate_name for r in responses if r.candidate_email == candidate_email), None)

    return {
        "candidate_email": candidate_email,
        "candidate_name": candidate_name,
        "total_responses": len(history),
        "completed_responses": len(completed),
        "passed_count": passed_count,
        "average_score": sum(scores) / len(scores) if scores else None,
        "best_score": max(scores) if scores else None,
        "history": history,
        "generated_at": datetime.utcnow(),
    }


def generate_interview_question_analytics(interview_id: int, db: Session) -> Dict[str, object]:
    """Per-question analytics: difficulty and discrimination."""
    from app.models import CandidateResponse, QuestionAnswer, InterviewQuestion

    questions = (
        db.query(InterviewQuestion)
        .filter(InterviewQuestion.interview_id == interview_id)
        .order_by(InterviewQuestion.order_index, InterviewQuestion.id)
        .all()
    )
    responses = (
        db.query(CandidateResponse)
        .filter(CandidateResponse.interview_id == interview_id, CandidateResponse.status == "completed")
        .all()
    )
    response_ids = [response.id for response in responses]

    questions_analysis = []
    for question in questions:
        answers = (
            db.query(QuestionAnswer)
            .filter(
                QuestionAnswer.question_id == question.id,
                QuestionAnswer.response_id.in_(response_ids),
            )
            .all()
        ) if response_ids else []

        scores = [a.score for a in answers if a.score is not None]
        avg = sum(scores) / len(scores) if scores else None

        # Discrimination: correlation between this question's score and the
        # candidate's overall total score (point-biserial style).
        discrimination = None
        if len(scores) >= 2:
            total_by_response = {r.id: (r.total_score or 0.0) for r in responses}
            q_scores = []
            t_scores = []
            for a in answers:
                if a.score is not None and a.response_id in total_by_response:
                    q_scores.append(a.score)
                    t_scores.append(total_by_response[a.response_id])
            if q_scores and len(set(t_scores)) > 1:
                q_mean = sum(q_scores) / len(q_scores)
                t_mean = sum(t_scores) / len(t_scores)
                num = sum((q - q_mean) * (t - t_mean) for q, t in zip(q_scores, t_scores))
                denom = (sum((q - q_mean) ** 2 for q in q_scores) ** 0.5) * (sum((t - t_mean) ** 2 for t in t_scores) ** 0.5)
                if denom:
                    discrimination = round(num / denom, 3)

        questions_analysis.append({
            "question_id": question.id,
            "question": question.question_text,
            "expected_answer": question.expected_answer,
            "response_count": len(answers),
            "average_score": round(avg, 2) if avg is not None else None,
            "min_score": min(scores) if scores else None,
            "max_score": max(scores) if scores else None,
            "difficulty": "easy" if (avg is not None and avg >= 75) else "medium" if (avg is not None and avg >= 50) else "hard" if avg is not None else "unknown",
            "discrimination": discrimination,
        })

    return {
        "interview_id": interview_id,
        "question_count": len(questions),
        "response_count": len(responses),
        "questions": questions_analysis,
        "generated_at": datetime.utcnow(),
    }


def detect_answer_plagiarism(interview_id: int, db: Session, threshold: float = 0.8) -> Dict[str, object]:
    """Compare candidate answers against each other per question to detect
    near-duplicate submissions (cheating)."""
    from app.models import CandidateResponse, QuestionAnswer, InterviewQuestion

    questions = (
        db.query(InterviewQuestion)
        .filter(InterviewQuestion.interview_id == interview_id)
        .all()
    )
    responses = (
        db.query(CandidateResponse)
        .filter(CandidateResponse.interview_id == interview_id, CandidateResponse.status == "completed")
        .all()
    )
    response_ids = [response.id for response in responses]

    flags = []
    for question in questions:
        answers = (
            db.query(QuestionAnswer)
            .filter(
                QuestionAnswer.question_id == question.id,
                QuestionAnswer.response_id.in_(response_ids),
            )
            .all()
        ) if response_ids else []

        text_by_response = {}
        for a in answers:
            text = (a.answer_text or a.transcript or "").strip()
            if text:
                text_by_response[a.response_id] = (a.id, text)

        items = list(text_by_response.items())
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                r1, (a1_id, t1) = items[i]
                r2, (a2_id, t2) = items[j]
                similarity = text_similarity(t1, t2)
                if similarity >= threshold:
                    name1 = next((r.candidate_name for r in responses if r.id == r1), str(r1))
                    name2 = next((r.candidate_name for r in responses if r.id == r2), str(r2))
                    flags.append({
                        "question_id": question.id,
                        "question": question.question_text,
                        "response_a_id": r1,
                        "response_a_name": name1,
                        "response_b_id": r2,
                        "response_b_name": name2,
                        "similarity": round(similarity, 3),
                    })

    return {
        "interview_id": interview_id,
        "threshold": threshold,
        "flagged_pairs": flags,
        "flag_count": len(flags),
        "generated_at": datetime.utcnow(),
    }


def text_similarity(text_a: str, text_b: str) -> float:
    """Jaccard-style similarity over normalized tokens."""
    set_a = set(normalize_tokens(text_a))
    set_b = set(normalize_tokens(text_b))
    if not set_a and not set_b:
        return 1.0 if text_a == text_b else 0.0
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


async def _probe_endpoint(base_url: str, timeout: float, headers: Optional[dict] = None) -> tuple[bool, Optional[str]]:
    """Return (reachable, error) for an OpenAI-compatible /models endpoint."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            url = f"{base_url.rstrip('/')}/models"
            if headers:
                response = await client.get(url, headers=headers)
            else:
                response = await client.get(url)
            response.raise_for_status()
        return True, None
    except Exception as exc:
        return False, str(exc)


async def get_evaluation_health(db: Session = None, organization_id: Optional[int] = None) -> Dict[str, object]:
    provider = get_evaluation_provider(db, organization_id)
    org_config = get_organization_provider_config(db, organization_id)
    configured = organization_llm_configured(org_config)
    health = {
        "provider": provider.name,
        "provider_version": getattr(provider, "version", None),
        "prompt_version": settings.EVALUATION_PROMPT_VERSION,
        "config_hash": get_evaluation_config_hash(provider) if configured else None,
        "model_name": getattr(provider, "model", None) if configured else None,
        "base_url": getattr(provider, "base_url", None) if configured else None,
        "organization_provider": org_config.get("evaluation_provider"),
        "configured": configured,
        "healthy": False,
        "status": "not_configured",
        "fallback_provider": getattr(getattr(provider, "fallback_provider", None), "name", None),
        "last_error": None,
        "checked_at": datetime.utcnow(),
    }

    if not configured or provider.name == "deterministic_baseline":
        return health

    headers = None
    if provider.name == "cloud_llm":
        headers = {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else None
    reachable, error = await _probe_endpoint(
        provider.base_url,
        min(CLOUD_LLM_TIMEOUT_SECONDS if provider.name == "cloud_llm" else LOCAL_LLM_TIMEOUT_SECONDS, 2.0),
        headers=headers,
    )
    if reachable:
        health["healthy"] = True
        health["status"] = "available"
    else:
        health["status"] = "llm_unavailable_using_fallback"
        health["last_error"] = error or "LLM endpoint unreachable"

    return health


def get_ai_disclosure() -> Dict[str, object]:
    provider = get_evaluation_provider()
    from app.services.transcription_service import get_transcription_provider as get_trans_provider
    trans_provider = get_trans_provider()

    return {
        "evaluation": {
            "provider": provider.name,
            "provider_version": getattr(provider, "version", None),
            "purpose": "Automated scoring of candidate answers against rubric criteria and expected answers.",
            "model": get_active_llm_model() or "deterministic (no ML model)",
            "human_review_available": True,
            "human_review_description": "Employers can override AI scores, set reviewer decisions (shortlist/reject/hire), and add manual scorecards per candidate.",
        },
        "transcription": {
            "provider": trans_provider.name,
            "provider_version": getattr(trans_provider, "version", None),
            "purpose": "Conversion of recorded audio responses to text for evaluation and review.",
            "model": "faster-whisper (multilingual, Arabic + English)" if trans_provider.name == "whisper" else "simulated (fake provider)",
        },
        "emotion_analysis": {
            "enabled": get_emotion_provider_name() != "disabled",
            "provider": get_emotion_provider_name(),
            "purpose": "Facial expression analysis of recorded interview video using DeepFace (open source). Emotion confidence may contribute a small configurable weight to the overall score.",
            "scoring_impact": "weighted" if settings.SCORING_EMOTION_WEIGHT > 0 else "none",
            "weight": settings.SCORING_EMOTION_WEIGHT,
        },
        "quality_analysis": {
            "enabled": True,
            "purpose": "Voice, background, face visibility, and lighting metrics from client-side device checks.",
            "scoring_impact": "weighted" if settings.SCORING_QUALITY_WEIGHT > 0 else "none",
            "weight": settings.SCORING_QUALITY_WEIGHT,
        },
        "disclosure": (
            "SRIS uses automated evaluation tools to assist employers in reviewing candidate responses. "
            "All AI-generated scores and feedback are subject to human review. "
            "Final hiring decisions are made by human reviewers. "
            "Emotion confidence and device-quality metrics may contribute a small, configurable "
            "weight to the overall score; these weights are disclosed to candidates and employers."

        ),
        "last_updated": datetime.utcnow(),
    }
