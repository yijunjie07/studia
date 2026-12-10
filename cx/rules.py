"""Read-only task card classification.  Unknown types are deliberately not guessable."""

KINDS = {"video": "video", "audio": "video", "document": "document", "workid": "work"}
SKIPPED = {"live", "vote", "questionnaire", "read", "book", "insertdocument"}
KNOWN = frozenset(KINDS) | SKIPPED


def card_state(card):
    """Cards without a visible job are attachments, not tasks waiting to be learned."""
    if card.get("job") is False:
        return "excluded"
    kind = KINDS.get(card.get("type"), "unknown")
    if card.get("type") in SKIPPED:
        return "skipped"
    if kind == "unknown":
        return "unknown"
    if card.get("isPassed") is True:
        return "done"
    return "queued"
