"""Flipcheck unified API, durable Postgres workflow, spend guard, reaper, and worker."""

from __future__ import annotations

__all__ = ["create_app"]


def create_app(*args, **kwargs):
    from flipcheck_api.app import create_app as _create_app

    return _create_app(*args, **kwargs)
