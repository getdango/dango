"""dango/oauth/exchange_error.py

What a failed token exchange may print: the HTTP status code and the provider's own error message.

The text of a requests error holds the request URL. Facebook's token exchange is a GET, so that
URL carries the app secret and the short-lived token as query values. None of that text is used.
Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Iterable

import requests


def facebook_exchange_error(
    error: requests.exceptions.RequestException, secrets: Iterable[str] = ()
) -> str:
    """``HTTP <status>: <Facebook's error message>``, or the error type when there is no response.

    Any of *secrets* that appears in Facebook's message is masked.
    """
    response = error.response
    if response is None:
        return f"could not reach Facebook ({type(error).__name__})"
    message = ""
    try:
        body = response.json()
        detail = body.get("error") if isinstance(body, dict) else None
        if isinstance(detail, dict) and isinstance(detail.get("message"), str):
            message = " ".join(detail["message"].split())
    except ValueError:  # not JSON
        message = ""
    for secret in secrets:
        if secret:
            message = message.replace(secret, "****")
    status = f"HTTP {response.status_code}"
    return f"{status}: {message}" if message else status
