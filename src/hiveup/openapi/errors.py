"""Errors raised before an integration can be generated."""


class GenerationError(ValueError):
    """The source cannot be converted without losing required behavior."""


def require(condition, message):
    if not condition:
        raise GenerationError(message)
