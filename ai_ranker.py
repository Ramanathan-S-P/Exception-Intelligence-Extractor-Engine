"""
AI-powered relevance ranker for Cliq search results.

Sends exception context + Cliq message texts to a local LLM (Ollama)
and asks it to score each result for relevance to the exception.

Architecture:
  - Abstract LLMProvider base → swap Ollama for Copilot/Claude/Zia later
  - OllamaProvider talks to localhost:11434 via HTTP (stdlib only)
  - rank_results() orchestrates prompt building, LLM call, score parsing

Plugin translation:
  - IntelliJ: Replace OllamaProvider with CopilotProvider that calls
    GitHub Copilot Chat API directly from the JVM (no HTTP needed).

Zero external dependencies — uses urllib from stdlib.
"""

import json
import logging
import re
import urllib.request
import urllib.error
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("ai_ranker")


# ─── Abstract LLM Provider ──────────────────────────────────────────────────

class LLMProvider(ABC):
    """Abstract base for LLM backends.

    Implement generate() to plug in any LLM:
      - OllamaProvider (local, free, no API key)
      - CopilotProvider (IntelliJ plugin — direct JVM call)
      - ClaudeProvider, OpenAIProvider, etc.
    """

    @abstractmethod
    def generate(self, prompt: str, system: str = "") -> str:
        """Send a prompt to the LLM and return the text response."""
        ...

    @abstractmethod
    def is_available(self) -> bool:
        """Check if the LLM backend is reachable."""
        ...


# ─── Ollama Provider ────────────────────────────────────────────────────────

class OllamaProvider(LLMProvider):
    """Talks to a local Ollama instance via HTTP API.

    Default: http://localhost:11434
    Model:   llama3.2 (3B params, fast on Apple Silicon)
    """

    def __init__(
        self,
        model: str = "llama3.2",
        base_url: str = "http://localhost:11434",
        timeout: int = 60,
        availability_timeout: int = 5,
        temperature: float = 0.1,
        max_tokens: int = 512,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.availability_timeout = availability_timeout
        self.temperature = temperature
        self.max_tokens = max_tokens

    def is_available(self) -> bool:
        """Check if Ollama is running and the model is pulled."""
        try:
            req = urllib.request.Request(f"{self.base_url}/api/tags")
            with urllib.request.urlopen(req, timeout=self.availability_timeout) as resp:
                data = json.loads(resp.read().decode())
                models = [m.get("name", "") for m in data.get("models", [])]
                # Match model name with or without :latest tag
                available = any(
                    m == self.model or m.startswith(f"{self.model}:")
                    for m in models
                )
                if not available:
                    logger.warning(
                        "Ollama running but model '%s' not found. Available: %s",
                        self.model, models,
                    )
                return available
        except Exception as e:
            logger.debug("Ollama not reachable: %s", e)
            return False

    def generate(self, prompt: str, system: str = "") -> str:
        """Call Ollama /api/generate endpoint (streaming=false)."""
        payload = {
            "model": self.model,
            "prompt": prompt,
            "system": system,
            "stream": False,
            "options": {
                "temperature": self.temperature,
                "num_predict": self.max_tokens,
            },
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
        )

        try:
            logger.debug("Ollama request: model=%s, prompt_len=%d", self.model, len(prompt))
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode())
                response_text = data.get("response", "")
                logger.debug("Ollama response (%d chars): %s",
                             len(response_text), response_text[:200])
                return response_text
        except urllib.error.URLError as e:
            logger.error("Ollama API error: %s", e)
            return ""
        except Exception as e:
            logger.error("Ollama unexpected error: %s", e)
            return ""


# ─── Relevance Scoring ──────────────────────────────────────────────────────

@dataclass
class RankedResult:
    """A Cliq result with AI relevance score."""
    cliq_result: object     # CliqResult
    relevance: int          # 0-100
    reason: str             # why the LLM scored it this way


SYSTEM_PROMPT = """\
You are a developer support assistant evaluating Zoho Cliq chat messages.

Your task: Determine if each message discusses the SAME Java exception shown.

SCORING:
- 80-100: Message discusses THIS EXACT exception in THIS class/method
- 50-79: Same exception type but different context
- 20-49: Vaguely related
- 0-19: Unrelated or different exception

IMPORTANT:
- Questions asking for help about this exception = score 80+ (it's about the same issue)
- For NullPointerException/generic exceptions: Class.Method must match for score 50+
- Score ONLY the messages provided. Do not invent additional results.

OUTPUT: JSON array only. Example format:
[{"result": 1, "score": 75, "reason": "mentions same class but different method"}]"""


def _build_ranking_prompt(
    exception_class: str,
    message: str,
    class_method: str,
    stack_trace: str,
    cliq_texts: list[str],
    stack_trace_lines: int = 5,
    message_max_length: int = 300,
) -> str:
    """Build the prompt asking the LLM to score each Cliq result."""

    # Truncate stack trace to configured lines
    stack_lines = stack_trace.split("\n")[:stack_trace_lines] if stack_trace and stack_trace != "-" else []
    stack_str = "\n".join(stack_lines) if stack_lines else "(none)"

    results_block = ""
    for i, text in enumerate(cliq_texts, 1):
        # Truncate each message to configured chars for prompt budget
        truncated = text[:message_max_length].replace("\n", " ").strip()
        results_block += f"\nResult {i}: {truncated}\n"

    return f"""\
I need you to score {len(cliq_texts)} Cliq message(s) for relevance to this exception:

EXCEPTION:
- Type: {exception_class}
- Location: {class_method}
- Message: {message[:200]}
- Stack: {stack_str}

MESSAGES TO SCORE:
{results_block}

Return JSON array with EXACTLY {len(cliq_texts)} item(s). Analyze each message's actual content."""


def _parse_scores(llm_response: str, count: int, fallback_score: int = 50) -> list[tuple[int, str]]:
    """Parse the LLM's JSON response into (score, reason) tuples.

    Returns a list of length `count`. Falls back to (fallback_score, "unparseable")
    for any result the LLM didn't score.
    """
    defaults = [(fallback_score, "AI response unparseable")] * count

    if not llm_response:
        return defaults

    logger.info("LLM raw response: %s", llm_response)

    # Try to extract JSON array from response (LLM sometimes wraps in markdown)
    json_match = re.search(r'\[.*\]', llm_response, re.DOTALL)
    if not json_match:
        logger.warning("No JSON array found in LLM response")
        return defaults

    try:
        scores_raw = json.loads(json_match.group())
    except json.JSONDecodeError as e:
        logger.warning("Failed to parse LLM JSON: %s", e)
        return defaults

    results = list(defaults)  # copy
    
    # Check if LLM returned proper result indices or all same index
    result_indices = [item.get("result", 0) for item in scores_raw if isinstance(item, dict)]
    all_same_index = len(set(result_indices)) == 1 and len(result_indices) == count
    
    if all_same_index:
        # LLM returned all "result": 1 — apply scores in order
        for i, item in enumerate(scores_raw):
            if not isinstance(item, dict) or i >= count:
                continue
            score = item.get("score", 50)
            reason = item.get("reason", "")
            results[i] = (max(0, min(100, int(score))), str(reason))
    else:
        # LLM returned proper indices — use them
        for item in scores_raw:
            if not isinstance(item, dict):
                continue
            idx = item.get("result", 0) - 1  # 1-indexed → 0-indexed
            score = item.get("score", 50)
            reason = item.get("reason", "")
            if 0 <= idx < count:
                # Clamp score to 0-100
                results[idx] = (max(0, min(100, int(score))), str(reason))

    return results


def rank_results(
    provider: LLMProvider,
    exception_class: str,
    message: str,
    class_method: str,
    stack_trace: str,
    cliq_results: list,   # list[CliqResult]
    relevance_threshold: int = 30,
    ai_cfg: dict = None,
) -> list:
    """Score and filter Cliq results using the LLM.

    Args:
        provider: LLM backend to use
        exception_class: e.g. "NullPointerException"
        message: The log entry's message field
        class_method: e.g. "CrmCache.getCachedDO"
        stack_trace: The throwable/stack trace text
        cliq_results: Raw Cliq search results
        relevance_threshold: Minimum score to keep (0-100)
        ai_cfg: AI config dict with prompt tuning values

    Returns:
        Filtered and sorted list of CliqResult (most relevant first).
        Results below the threshold are dropped.
        Each result gets .ai_score and .ai_reason attributes attached.
    """
    logger.info("[AI RANK] Starting AI ranking — %d results, class_method='%s', exception='%s'",
                len(cliq_results), class_method, exception_class)
    
    if not cliq_results:
        logger.info("[AI RANK] Flow: No results to rank → returning empty list")
        return []

    acfg = ai_cfg or {}

    if not provider.is_available():
        logger.info("[AI RANK] Flow: Provider not available → returning results unranked")
        # Attach default scores so downstream code doesn't break
        for cr in cliq_results:
            cr.ai_score = -1       # -1 = not scored
            cr.ai_reason = "AI unavailable"
        return cliq_results

    logger.info("[AI RANK] Flow: Provider available (%s) → building prompt", provider.model)

    # Build texts for the prompt
    cliq_texts = [cr.text for cr in cliq_results]

    prompt = _build_ranking_prompt(
        exception_class=exception_class,
        message=message,
        class_method=class_method,
        stack_trace=stack_trace,
        cliq_texts=cliq_texts,
        stack_trace_lines=acfg.get("prompt_stack_trace_lines", 5),
        message_max_length=acfg.get("prompt_message_max_length", 300),
    )

    # Call LLM
    logger.info("[AI RANK] Flow: Calling LLM to rank %d results...", len(cliq_results))
    response = provider.generate(prompt, system=SYSTEM_PROMPT)
    logger.info("[AI RANK] Flow: LLM response received, parsing scores")

    # Parse scores
    fallback = acfg.get("fallback_score", 50)
    scores = _parse_scores(response, len(cliq_results), fallback_score=fallback)

    # Attach scores to results and filter
    ranked = []
    for cr, (score, reason) in zip(cliq_results, scores):
        cr.ai_score = score
        cr.ai_reason = reason
        logger.info(
            "[AI RANK] Scored: %d — %.60s | %s",
            score, cr.text[:60].replace('\n', ' '), reason,
        )
        if score >= relevance_threshold:
            ranked.append(cr)
        else:
            logger.debug(
                "[AI RANK] Filtered (score=%d < %d): %.80s",
                score, relevance_threshold, cr.text[:80],
            )

    # Sort by relevance (highest first)
    ranked.sort(key=lambda cr: cr.ai_score, reverse=True)

    logger.info(
        "[AI RANK] Flow: Exception ranking complete — %d/%d results passed threshold (%d)",
        len(ranked), len(cliq_results), relevance_threshold,
    )
    return ranked


# ─── Convenience ─────────────────────────────────────────────────────────────

def get_default_provider(cfg: dict = None) -> OllamaProvider:
    """Create the default LLM provider from config.

    Config keys (under [ai] section):
      model, base_url, timeout, temperature, max_tokens, availability_timeout
    """
    ai_cfg = (cfg or {}).get("ai", {})
    return OllamaProvider(
        model=ai_cfg.get("model", "llama3.2"),
        base_url=ai_cfg.get("base_url", "http://localhost:11434"),
        timeout=ai_cfg.get("timeout", 60),
        availability_timeout=ai_cfg.get("availability_timeout", 5),
        temperature=ai_cfg.get("temperature", 0.1),
        max_tokens=ai_cfg.get("max_tokens", 512),
    )


# ─── Keyword Ranking ─────────────────────────────────────────────────────────

KEYWORD_SYSTEM_PROMPT = """\
You are evaluating Zoho Cliq chat messages for relevance to a search keyword.

SCORING:
- 80-100: Message directly discusses or explains the keyword topic
- 50-79: Message mentions the keyword in a useful context
- 20-49: Tangentially related
- 0-19: Unrelated or coincidental mention

Score ONLY the messages provided. Do not invent additional results.
OUTPUT: JSON array only. Example: [{"result": 1, "score": 75, "reason": "explains config"}]"""


def _build_keyword_prompt(keyword: str, cliq_texts: list[str], context: str = "", message_max_length: int = 300) -> str:
    """Build the prompt for keyword-based ranking."""
    results_block = ""
    for i, text in enumerate(cliq_texts, 1):
        truncated = text[:message_max_length].replace("\n", " ").strip()
        results_block += f"\nResult {i}: {truncated}\n"

    if context:
        # User provided context — use it as scoring criteria
        return f"""\
Score {len(cliq_texts)} Cliq message(s) for relevance to keyword: "{keyword}"

USER'S INTENT: "{context}"

IMPORTANT - Interpret the user's intent to determine scoring:
- If they want "any occurrence", "wherever it appears", "all mentions" → Score 80+ for ANY message containing "{keyword}"
- If they want specific info like "how it works", "when it triggers" → Score based on how well message explains that
- If they want "discussion" or "conversation about" → Score based on depth of discussion

Apply the user's intent as your scoring rubric.

MESSAGES TO SCORE:
{results_block}

Return JSON array with EXACTLY {len(cliq_texts)} items, one per result in order.
Format: [{{"result": 1, "score": N, "reason": "brief"}}]"""
    else:
        # No context — use standard relevance ranking
        return f"""\
Score {len(cliq_texts)} Cliq message(s) for relevance to keyword: "{keyword}"

Score based on how useful/informative each message is about "{keyword}":
- 80-100: Detailed discussion, solution, or explanation
- 50-79: Mentions keyword with some useful context
- 30-49: Brief mention or tangentially related
- 0-29: Not relevant

MESSAGES TO SCORE:
{results_block}

Return JSON array with EXACTLY {len(cliq_texts)} items.
Format: [{{"result": 1, "score": N, "reason": "brief"}}]"""


def rank_keyword_results(
    provider: LLMProvider,
    keyword: str,
    cliq_results: list,   # list[CliqResult]
    relevance_threshold: int = 30,
    context: str = "",
    ai_cfg: dict = None,
) -> list:
    """Score and filter Cliq results for keyword relevance.

    Args:
        provider: LLM backend to use
        keyword: Search keyword to match against
        cliq_results: Raw Cliq search results
        relevance_threshold: Minimum score to keep (0-100)
        context: User's description of what they're looking for
        ai_cfg: AI config dict with prompt tuning values

    Returns:
        Filtered and sorted list of CliqResult (most relevant first).
        Results below the threshold are dropped.
        Each result gets .ai_score and .ai_reason attributes attached.
    """
    if not cliq_results:
        return []

    acfg = ai_cfg or {}

    if not provider.is_available():
        logger.info("AI provider not available — returning results unranked")
        for cr in cliq_results:
            cr.ai_score = -1
            cr.ai_reason = "AI unavailable"
        return cliq_results

    # Build texts for the prompt
    cliq_texts = [cr.text for cr in cliq_results]

    prompt = _build_keyword_prompt(
        keyword=keyword,
        cliq_texts=cliq_texts,
        context=context,
        message_max_length=acfg.get("prompt_message_max_length", 300),
    )

    # Call LLM
    log_msg = f"[AI RANK] Flow: Ranking %d Cliq results for keyword '%s'"
    if context:
        log_msg += f" (context: {context[:50]}...)" if len(context) > 50 else f" (context: {context})"
    logger.info(log_msg, len(cliq_results), keyword)
    response = provider.generate(prompt, system=KEYWORD_SYSTEM_PROMPT)
    logger.info("[AI RANK] Flow: LLM response received, parsing scores")

    # Parse scores
    fallback = acfg.get("fallback_score", 50)
    scores = _parse_scores(response, len(cliq_results), fallback_score=fallback)

    # Attach scores to results and filter
    ranked = []
    for cr, (score, reason) in zip(cliq_results, scores):
        cr.ai_score = score
        cr.ai_reason = reason
        logger.info(
            "[AI RANK] Scored: %d — %.60s | %s",
            score, cr.text[:60].replace('\n', ' '), reason,
        )
        if score >= relevance_threshold:
            ranked.append(cr)
        else:
            logger.debug(
                "[AI RANK] Filtered (score=%d < %d): %.80s",
                score, relevance_threshold, cr.text[:80],
            )

    # Sort by relevance (highest first)
    ranked.sort(key=lambda cr: cr.ai_score, reverse=True)

    logger.info(
        "[AI RANK] Flow: Keyword ranking complete — %d/%d results passed threshold (%d)",
        len(ranked), len(cliq_results), relevance_threshold,
    )
    return ranked


if __name__ == "__main__":
    """Quick test: run with some fake data to verify Ollama connectivity."""
    import sys
    logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)

    provider = OllamaProvider()
    print(f"Ollama available: {provider.is_available()}")

    if provider.is_available():
        # Quick smoke test
        response = provider.generate(
            "Say 'hello' and nothing else.",
            system="You are a test bot. Respond with exactly what is asked.",
        )
        print(f"Test response: {response}")
