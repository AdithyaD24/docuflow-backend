"""Error taxonomy for tasks (spec §8): transient errors retry with backoff; permanent fail fast."""


class TransientError(Exception):
    """Network blips, S3 5xx, DB failover, LLM 429/529 … safe to retry."""


class PermanentError(Exception):
    """Corrupt/encrypted PDF, missing object, invalid params … retrying cannot help."""
