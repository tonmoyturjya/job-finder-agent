"""All AI calls go through `structured()`: validated Pydantic output from one of two engines.

- ollama (free): a model running on your own computer through Ollama (ollama.com). Default when no Claude key is set.
- claude (paid): the Claude API, used when ANTHROPIC_API_KEY is set. Higher quality.

JOBAGENT_ENGINE=ollama|claude forces one. Photos and scanned PDFs are turned into text with free on-device OCR
(RapidOCR) before they reach a local model."""
from __future__ import annotations

import base64
import io
import os
from functools import lru_cache
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from jobagent import config

T = TypeVar("T", bound=BaseModel)
FALLBACK = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
OLLAMA_URL = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not OLLAMA_URL.startswith("http"):
    OLLAMA_URL = "http://" + OLLAMA_URL
PREFERRED_LOCAL = ("qwen2.5:14b", "qwen2.5:7b", "llama3.1:8b", "qwen3:8b", "gemma3:12b", "qwen2.5:3b", "llama3.2:3b")


class LLMError(RuntimeError):
    pass


# ---------------- engine choice ----------------
def ollama_models() -> list[str]:
    try:
        r = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=2)
        return [m["name"] for m in r.json().get("models", [])]
    except (httpx.HTTPError, ValueError):
        return []


def local_model() -> str:
    chosen = os.getenv("JOBAGENT_LOCAL_MODEL", "")
    models = ollama_models()
    if chosen:
        return chosen
    for m in PREFERRED_LOCAL:
        if m in models:
            return m
    small = [m for m in models if not any(x in m for x in ("120b", "70b", "embed"))]
    return small[0] if small else ""


def engine() -> str:
    """'claude', 'ollama' or '' (nothing available)."""
    forced = os.getenv("JOBAGENT_ENGINE", "").lower()
    if forced == "claude":
        return "claude" if config.has_api_key() else ""
    if forced == "ollama":
        return "ollama" if local_model() else ""
    if config.has_api_key():
        return "claude"
    return "ollama" if local_model() else ""


def engine_label() -> str:
    e = engine()
    return {"claude": f"Claude ({config.MODEL})", "ollama": f"Free local AI ({local_model()})"}.get(e, "")


def available() -> bool:
    return bool(engine())


# ---------------- Claude ----------------
@lru_cache(maxsize=1)
def client():
    import anthropic
    if not config.has_api_key():
        raise LLMError("ANTHROPIC_API_KEY is not set.")
    return anthropic.Anthropic()


def _claude(schema: type[T], system: str, user, effort: str, max_tokens: int) -> T:
    import anthropic
    try:
        resp = client().beta.messages.parse(
            model=config.MODEL, max_tokens=max_tokens, system=system,
            messages=[{"role": "user", "content": user}], output_format=schema,
            output_config={"effort": effort}, **FALLBACK)
    except anthropic.AuthenticationError as exc:
        raise LLMError("The Claude API key was rejected. Check it and save it again.") from exc
    except anthropic.RateLimitError as exc:
        raise LLMError("Claude API rate limit hit; wait a minute and retry.") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError("Could not reach the Claude API (network).") from exc
    except anthropic.BadRequestError as exc:
        raise LLMError(f"Claude couldn't process this input: {getattr(exc, 'message', exc)}") from exc
    if resp.stop_reason == "refusal":
        raise LLMError("Claude declined this request.")
    if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
        raise LLMError(f"No structured output (stop_reason={resp.stop_reason}).")
    return resp.parsed_output


# ---------------- free: OCR + Ollama ----------------
@lru_cache(maxsize=1)
def _ocr():
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR()


def ocr_image(data: bytes) -> str:
    """Free on-device OCR: image bytes -> text, lines in reading order."""
    import numpy as np
    from PIL import Image
    img = Image.open(io.BytesIO(data)).convert("RGB")
    if max(img.size) > 2200:
        img.thumbnail((2200, 2200))
    result, _ = _ocr()(np.array(img)[:, :, ::-1])
    if not result:
        return ""
    # group boxes into lines by vertical position, then left-to-right
    boxes = sorted(((min(p[1] for p in b), min(p[0] for p in b), max(p[1] for p in b) - min(p[1] for p in b), t)
                    for b, t, _ in result))
    lines, current, top = [], [], None
    for y, x, h, t in boxes:
        if top is not None and y - top > max(h * 0.6, 8):
            lines.append(" ".join(w for _, w in sorted(current)))
            current = []
        if not current:
            top = y
        current.append((x, t))
    if current:
        lines.append(" ".join(w for _, w in sorted(current)))
    return "\n".join(lines)


def ocr_pdf(data: bytes, max_pages: int = 6) -> str:
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(data)
    pages = []
    for i in range(min(len(pdf), max_pages)):
        buf = io.BytesIO()
        pdf[i].render(scale=2).to_pil().save(buf, "PNG")
        pages.append(ocr_image(buf.getvalue()))
    return "\n\n".join(pages)


def to_text(user) -> str:
    """Flatten Claude-style content blocks (text / image / document) into plain text, using OCR for images."""
    if isinstance(user, str):
        return user
    parts = []
    for block in user:
        kind = block.get("type")
        if kind == "text":
            parts.append(block["text"])
        elif kind in ("image", "document"):
            data = base64.b64decode(block["source"]["data"])
            text = ocr_pdf(data) if kind == "document" else ocr_image(data)
            if not text.strip():
                raise LLMError("No readable text found in that file. Try a sharper, well-lit photo or a PDF.")
            parts.append(f"<cv>\n{text}\n</cv>")
    return "\n\n".join(parts)


def _ollama(schema: type[T], system: str, user, effort: str, max_tokens: int) -> T:
    model = local_model()
    prompt = to_text(user)
    body = {"model": model, "stream": False, "format": schema.model_json_schema(),
            "messages": [{"role": "system", "content": system + "\nReply with JSON only, matching the given schema."},
                         {"role": "user", "content": prompt}],
            "options": {"temperature": 0, "num_ctx": 16384, "num_predict": min(max_tokens, 8192)}}
    last = None
    for _ in range(2):  # small models occasionally emit invalid JSON: retry once
        try:
            r = httpx.post(f"{OLLAMA_URL}/api/chat", json=body, timeout=600)
        except httpx.HTTPError as exc:
            raise LLMError("Couldn't reach Ollama. Open the Ollama app (or run `ollama serve`) and try again.") from exc
        if r.status_code != 200:
            raise LLMError(f"Ollama error: {r.text[:200]}")
        content = r.json().get("message", {}).get("content", "")
        try:
            return schema.model_validate_json(content)
        except ValidationError as exc:
            last = exc
    raise LLMError(f"The local model returned an unusable answer ({str(last).splitlines()[0]}). Try again, or use a larger model.")


def structured(schema: type[T], system: str, user: str | list, effort: str = "medium", max_tokens: int = 16000) -> T:
    e = engine()
    if e == "claude":
        return _claude(schema, system, user, effort, max_tokens)
    if e == "ollama":
        return _ollama(schema, system, user, effort, max_tokens)
    raise LLMError("No AI engine available. Install the free Ollama app (ollama.com) and run "
                   "`ollama pull qwen2.5:7b`, or add a Claude API key.")
