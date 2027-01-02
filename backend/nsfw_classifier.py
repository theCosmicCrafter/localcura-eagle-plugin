"""NSFW detection via a dedicated vision classifier.

Purpose-built classification (Falconsai/nsfw_image_detection, a ViT fine-tune)
rather than VLM prompting: fast (~50ms/image on GPU), deterministic, no
refusal behavior, and zero LLM token cost. Used as a tag-integrity backstop —
when the classifier fires confidently, the 'nsfw' tag is injected into the
result even if the VLM missed it, so downstream filtering rules stay reliable.
"""

import logging
import os

logger = logging.getLogger("localcura.nsfw")

_classifier = None
_failed = False

MODEL_ID = "Falconsai/nsfw_image_detection"


def get_threshold():
    try:
        return float(os.environ.get("COSMICTAGGER_NSFW_THRESHOLD", "0.7"))
    except ValueError:
        return 0.7


def _get_classifier():
    global _classifier, _failed
    if _classifier is not None or _failed:
        return _classifier
    try:
        from transformers import pipeline

        import torch

        device = 0 if torch.cuda.is_available() else -1
        _classifier = pipeline(
            "image-classification", model=MODEL_ID, device=device
        )
        logger.info("NSFW classifier loaded (%s, device=%s)", MODEL_ID, device)
    except Exception as exc:  # model download failure, missing deps, OOM...
        logger.warning("NSFW classifier unavailable: %s", exc)
        _failed = True
        _classifier = None
    return _classifier


def classify_image(pil_image):
    """Return {'is_nsfw': bool, 'score': float} or None if unavailable.

    score is the model's confidence for the 'nsfw' class specifically.
    """
    clf = _get_classifier()
    if clf is None:
        return None
    try:
        preds = clf(pil_image.convert("RGB"))
        nsfw_score = 0.0
        for p in preds:
            if p["label"].lower() == "nsfw":
                nsfw_score = float(p["score"])
                break
        return {
            "is_nsfw": nsfw_score >= get_threshold(),
            "score": nsfw_score,
        }
    except Exception as exc:
        logger.warning("NSFW classification failed: %s", exc)
        return None


def classify_frames(frames):
    """Aggregate over video frames: max score wins (one explicit frame is enough)."""
    best = None
    for frame in frames:
        r = classify_image(frame)
        if r is None:
            continue
        if best is None or r["score"] > best["score"]:
            best = r
    return best
