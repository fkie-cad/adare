"""
VM detection and suggestion utilities.

This module provides functions for finding similar VMs, suggesting alternatives,
and providing context-aware VM recommendations.
"""

import difflib

# configure logging
import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass
class VMSuggestion:
    """Represents a VM suggestion with metadata."""

    name: str
    score: float
    scope: str
    os_type: str | None = None
    architecture: str | None = None
    description: str | None = None
    reason: str | None = None


def suggest_similar_vm_names(
    target_name: str, available_names: list[str], max_suggestions: int = 3, cutoff: float = 0.4
) -> list[VMSuggestion]:
    """
    Find VM names similar to the target using fuzzy matching.

    Args:
        target_name: The VM name that wasn't found
        available_names: List of available VM names
        max_suggestions: Maximum number of suggestions to return
        cutoff: Minimum similarity score (0.0 to 1.0)

    Returns:
        List of VMSuggestion objects sorted by similarity score
    """
    if not available_names:
        return []

    # Use difflib for fuzzy matching
    matches = difflib.get_close_matches(target_name, available_names, n=max_suggestions, cutoff=cutoff)

    suggestions = []
    for match in matches:
        # Calculate similarity score
        similarity = difflib.SequenceMatcher(None, target_name.lower(), match.lower()).ratio()
        suggestions.append(
            VMSuggestion(
                name=match,
                score=similarity,
                scope='unknown',  # Will be filled by caller with actual VM data
                reason=f"Similar to '{target_name}' (similarity: {similarity:.2f})",
            )
        )

    return suggestions
