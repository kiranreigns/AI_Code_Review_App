"""Store generated reviews so the same input never costs a second API call."""

import hashlib
from datetime import datetime
from typing import Optional

from db.models import Review


def compute_input_hash(model: str, template: str, commit_message: str, context: str, chunks: list[str]) -> str:
    """
    Hash everything that determines a review: the model, the prompt template,
    the commit message, the context and the diff chunks that are sent.
    """
    digest = hashlib.sha256()
    for part in (model, template, commit_message or "", context or "", *chunks):
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))  # length prefix avoids ambiguity
        digest.update(encoded)
    return digest.hexdigest()


def get_cached_review(session, file_commit_id: int, input_hash: str) -> Optional[Review]:
    """Return the stored review if it was made from exactly this input."""
    return (
        session.query(Review)
        .filter_by(file_commit_id=file_commit_id, input_hash=input_hash)
        .first()
    )


def save_review(session, file_commit_id: int, input_hash: str, model: str, text: str) -> Review:
    """Insert the review, or replace the stale one for this file change."""
    review = session.query(Review).filter_by(file_commit_id=file_commit_id).first()
    if review is None:
        review = Review(file_commit_id=file_commit_id)
        session.add(review)
    review.input_hash = input_hash
    review.model = model
    review.review_text = text
    review.created_at = datetime.now()
    session.commit()
    return review
