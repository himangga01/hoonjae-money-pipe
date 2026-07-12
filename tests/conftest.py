"""Shared deterministic test configuration."""

import os

from hypothesis import settings

settings.register_profile(
    "ci",
    derandomize=True,
    max_examples=100,
    print_blob=True,
)

if profile := os.environ.get("HYPOTHESIS_PROFILE"):
    settings.load_profile(profile)
