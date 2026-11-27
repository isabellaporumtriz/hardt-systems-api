"""ARGOS V2 — Pure domain allocation planner.

This module performs planning only.
It does not reserve domains or perform external operations.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

CAPACITY_PER_ROOT = 10

_LABEL = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


class DomainPoolV2Error(ValueError):
    pass


@dataclass(frozen=True)
class DomainPlan:
    root_domain: str
    hostname: str
    slot: int
    capacity: int = CAPACITY_PER_ROOT


def normalize_hostname(value: str) -> str:
    hostname = str(value or "").strip().lower().rstrip(".")

    if (
        not hostname
        or len(hostname) > 253
        or "://" in hostname
        or "/" in hostname
    ):
        raise DomainPoolV2Error("INVALID_HOSTNAME")

    labels = hostname.split(".")

    if len(labels) < 2 or any(
        not _LABEL.fullmatch(label) for label in labels
    ):
        raise DomainPoolV2Error("INVALID_HOSTNAME")

    return hostname


def normalize_slug(value: str) -> str:
    slug = str(value or "").strip().lower()

    if not _LABEL.fullmatch(slug):
        raise DomainPoolV2Error("INVALID_SLUG")

    return slug


def plan_subdomain(
    *,
    roots: list[str],
    occupied_hostnames: set[str],
    slug: str,
    pending_hostnames: set[str] | None = None,
) -> DomainPlan:
    """Return a candidate, without making a reservation."""

    slug = normalize_slug(slug)

    occupied = {
        normalize_hostname(value)
        for value in occupied_hostnames
    }

    pending = {
        normalize_hostname(value)
        for value in (pending_hostnames or set())
    }

    used = occupied | pending

    for raw_root in roots:
        root = normalize_hostname(raw_root)

        members = {
            hostname
            for hostname in used
            if hostname.endswith("." + root)
            and hostname != root
        }

        if len(members) >= CAPACITY_PER_ROOT:
            continue

        hostname = f"{slug}.{root}"

        if hostname in used:
            continue

        return DomainPlan(
            root_domain=root,
            hostname=hostname,
            slot=len(members) + 1,
        )

    raise DomainPoolV2Error("DOMAIN_POOL_EXHAUSTED")
