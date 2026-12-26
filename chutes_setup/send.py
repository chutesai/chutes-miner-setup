"""Send the text to Chutes' website, after the owner's yes.

One request with the text that is on the screen, and nothing else: no login, no cookie, no second try. The
answer is a code by which Chutes finds the text again.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.request

from chutes_setup import VERSION

SECONDS = 15
REFERENCE = re.compile(r"[A-Z0-9-]{4,20}")


class NotSent(Exception):
    """Why, in a few words for the owner."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_answer):  # noqa: ANN002, ANN201
        return None  # the text goes to the address in site.json and nowhere else


def send(url: str, text: str) -> str:
    """Returns the code."""
    request = urllib.request.Request(
        url,
        data=json.dumps({"report": text}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": f"chutes-setup/{VERSION}"},
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=SECONDS) as answer:
            said = json.loads(answer.read(4096))
        reference = said["reference"]
        if not REFERENCE.fullmatch(reference):
            raise ValueError
    except urllib.error.HTTPError as error:
        busy = error.code in {429, 503}
        raise NotSent("the website is busy" if busy else f"answer {error.code}") from None
    except (OSError, http.client.HTTPException):  # nobody there, or no proper HTTP
        raise NotSent("no answer from the website") from None
    except (ValueError, KeyError, TypeError):
        raise NotSent("an answer that this version doesn't know") from None
    return reference
