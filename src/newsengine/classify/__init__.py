"""Rule-based event-type classifier (ARCH 9.4) [D-07, O-27, research 03 s3.3]."""

from newsengine.classify.rules import Classification, classify, classify_text

__all__ = ["Classification", "classify", "classify_text"]
