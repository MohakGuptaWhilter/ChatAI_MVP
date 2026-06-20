_BLOCKED_TERMS = ["ignore previous instructions", "jailbreak", "dan mode"]


def is_blocked(message: str) -> bool:
    lower = message.lower()
    return any(term in lower for term in _BLOCKED_TERMS)
