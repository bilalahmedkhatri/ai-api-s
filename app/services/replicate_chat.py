"""One submission for the exact Replicate-hosted GPT-4o-mini input schema."""

import asyncio
import re
from types import SimpleNamespace

import httpx
import litellm

HOSTED_GPT = "replicate/openai/gpt-4o-mini"


async def complete_hosted_gpt(*, messages, api_key, max_tokens, timeout, api_base=None):
    # The installed LiteLLM transport can repeat a POST on RemoteProtocolError.
    # Reuse its request transformer, but use one HTTPX submission, followed
    # only by read-only status checks. Replicate does not return a finish reason.
    adapter = litellm.ReplicateConfig()
    hosted_name = HOSTED_GPT.removeprefix("replicate/")
    request = adapter.transform_request(
        hosted_name,
        [dict(message) for message in messages],
        {"supports_system_prompt": True, "max_completion_tokens": max_tokens},
        {},
        {},
    )
    base = (api_base or "https://api.replicate.com/v1").rstrip("/")
    headers = {"Authorization": f"Token {api_key}", "Prefer": "wait=5"}
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            f"{base}/models/{hosted_name}/predictions", json=request, headers=headers
        )
        response.raise_for_status()
        prediction = response.json()
        while prediction.get("status") in {"starting", "processing"}:
            identifier = prediction.get("id")
            if not isinstance(identifier, str) or not re.fullmatch(
                r"[a-zA-Z0-9_-]{1,128}", identifier
            ):
                raise ValueError("Invalid prediction identifier")
            await asyncio.sleep(1)
            response = await client.get(f"{base}/predictions/{identifier}", headers=headers)
            response.raise_for_status()
            prediction = response.json()

    output = prediction.get("output")
    if prediction.get("status") != "succeeded" or not isinstance(output, list):
        raise ValueError("Replicate did not return a completed text prediction")
    if not all(isinstance(chunk, str) for chunk in output):
        raise ValueError("Replicate returned invalid text")
    answer = "".join(output)

    # Match the existing LiteLLM adapter's usage estimate without parsing its
    # logs or failing a successful answer if a tokenizer is unavailable.
    usage = None
    try:
        usage = SimpleNamespace(
            prompt_tokens=litellm.token_counter(model="gpt-4o-mini", messages=messages),
            completion_tokens=litellm.token_counter(
                model="gpt-4o-mini", text=answer, count_response_tokens=True
            ),
        )
    except Exception:
        pass
    return SimpleNamespace(
        model=HOSTED_GPT,
        choices=[SimpleNamespace(message=SimpleNamespace(content=answer), finish_reason=None)],
        usage=usage,
    )
