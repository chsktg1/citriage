"""Failure classification and signature normalization.

Deliberately deterministic and explainable: every classification carries
the rule that fired, so a human reviewer can see *why* the agent labelled
a failure flaky / real / infra before approving any action. An LLM could
sit behind this interface later; the checkpoint design does not change.
"""

from __future__ import annotations

import hashlib
import re

INFRA_PATTERNS = [
    (r"runner (?:lost|disconnected|has received a shutdown)", "runner lost"),
    (r"timed out|timeout (?:after|of) \d+", "job timeout"),
    (r"out of memory|oomkilled|exit code 137", "out of memory"),
    (r"no space left on device", "disk full"),
    (r"connection (?:reset|refused|timed out)|network is unreachable|dns", "network"),
    (r"service unavailable|502 bad gateway|503|429 too many", "upstream 5xx/429"),
]
DEPENDENCY_PATTERNS = [
    (r"could not resolve dependencies|failed to (?:download|fetch) (?:package|wheel|gem)",
     "dependency download"),
    (r"no matching distribution|version solving failed|lockfile.*out of date",
     "dependency resolution"),
    (r"npm err! code e(?:404|timeout|connreset)", "npm registry error"),
]
FLAKY_HINTS = [
    r"intermittent", r"flaky", r"race condition", r"eventually consistent",
    r"timing", r"retry \d+ of \d+ (?:passed|succeeded)",
]


def normalize(message: str) -> str:
    """Strip volatile parts so the same failure clusters across runs."""
    text = message.lower()
    text = re.sub(r"0x[0-9a-f]+", "0xADDR", text)              # addresses
    text = re.sub(r"\b[0-9a-f]{7,40}\b", "SHA", text)          # commit hashes
    text = re.sub(r"/(?:home|tmp|var|usr|opt)/\S+", "/PATH", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds|mb|gb|kb)\b", "N", text)
    text = re.sub(r"\b\d+\b", "N", text)                        # line numbers, ids
    text = re.sub(r"\s+", " ", text).strip()
    return text[:500]


def signature(test_name: str | None, message: str) -> str:
    raw = f"{test_name or ''}|{normalize(message)}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def classify(
    message: str,
    *,
    same_test_passed_on_same_commit: bool = False,
    prior_failures: int = 0,
    prior_passes: int = 0,
) -> tuple[str, float, str]:
    """Return (category, confidence, rule_that_fired).

    History beats text: a test that both passed and failed on the same
    commit is flaky by definition, whatever the message says.
    """
    text = message.lower()
    if same_test_passed_on_same_commit:
        return "flaky", 0.97, "same test passed and failed on same commit"
    for pattern, label in INFRA_PATTERNS:
        if re.search(pattern, text):
            return "infra", 0.9, f"infra pattern: {label}"
    for pattern, label in DEPENDENCY_PATTERNS:
        if re.search(pattern, text):
            return "dependency", 0.85, f"dependency pattern: {label}"
    # Intermittent history: fails sometimes, passes sometimes.
    if prior_failures >= 2 and prior_passes >= 2:
        rate = prior_failures / (prior_failures + prior_passes)
        if 0.1 <= rate <= 0.9:
            return "flaky", 0.8, f"intermittent history fail-rate {rate:.2f}"
    for pattern in FLAKY_HINTS:
        if re.search(pattern, text):
            return "flaky", 0.6, f"flaky hint in message: {pattern}"
    if re.search(r"assert|expected .* (?:to|but)|assertionerror", text):
        # Consistent assertion failure with no pass history = real bug.
        conf = 0.85 if prior_passes == 0 and prior_failures >= 1 else 0.7
        return "real", conf, "assertion failure, no flakiness evidence"
    return "unknown", 0.4, "no rule matched"
