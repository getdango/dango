"""dango/oauth/exchange_error.py

What a failed OAuth token exchange may print or log: the HTTP status code and the provider's own error.

The text of a requests error can hold the request URL. Facebook's exchanges are GETs, so that URL
carries the app secret and tokens as query values. The raw response body may also hold other
fields. Neither is used: only the provider's error code and message, with known secrets masked.
Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Iterable

import requests


def _provider_message(response: requests.Response) -> str:
    """The provider's error code and message from a JSON error body, or "" when there is none.

    Facebook sends ``{"error": {"message": ...}}``; Google sends ``{"error": <code>,
    "error_description": <message>}``.
    """
    try:
        body = response.json()
    except ValueError:  # not JSON
        return ""
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    parts: list[str] = []
    if isinstance(error, dict):
        if isinstance(error.get("message"), str):
            parts.append(error["message"])
    elif isinstance(error, str):
        parts.append(error)
        if isinstance(body.get("error_description"), str):
            parts.append(body["error_description"])
    return " ".join(" ".join(parts).split())


def response_error_text(response: requests.Response, secrets: Iterable[str] = ()) -> str:
    """``HTTP <status>: <provider's error>`` for a failed response; any of *secrets* is masked."""
    message = _provider_message(response)
    for secret in secrets:
        if secret:
            message = message.replace(secret, "****")
    status = f"HTTP {response.status_code}"
    return f"{status}: {message}" if message else status


def exchange_error(
    error: requests.exceptions.RequestException, provider: str, secrets: Iterable[str] = ()
) -> str:
    """``HTTP <status>: <provider's error>``, or "could not reach <provider> (<type>)".

    The error's own text is never used: it can hold the request URL.
    """
    response = error.response
    if response is None:
        return f"could not reach {provider} ({type(error).__name__})"
    return response_error_text(response, secrets)
