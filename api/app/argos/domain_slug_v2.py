"""DNS-safe hostname labels for Argos V2.

Does not modify client_slug, databases or DNS.
"""

import hashlib
import re
import unicodedata


def normalize_domain_slug_v2(value: str) -> str:
    normalized = unicodedata.normalize(
        "NFKD", str(value or "")
    )

    normalized = "".join(
        character
        for character in normalized
        if not unicodedata.combining(character)
    ).lower()

    normalized = re.sub(
        r"[^a-z0-9]+", "-", normalized
    )

    normalized = re.sub(
        r"-+", "-", normalized
    ).strip("-")

    if not normalized:
        raise ValueError("V2_DOMAIN_SLUG_EMPTY")

    if len(normalized) > 63:
        suffix = hashlib.sha256(
            normalized.encode("utf-8")
        ).hexdigest()[:8]

        normalized = (
            normalized[:54].rstrip("-")
            + "-"
            + suffix
        )

    if not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
        normalized,
    ):
        raise ValueError("V2_DOMAIN_SLUG_INVALID")

    return normalized
