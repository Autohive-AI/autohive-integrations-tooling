"""OpenAPI integration generation. No AI or network access is used."""

from .generator import GenerationError, generate

__all__ = ["GenerationError", "generate"]
