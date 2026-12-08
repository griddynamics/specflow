"""The model provider of the OpenAI Agents plugin: one that never calls out.

No role has an LLM gateway for Temporal model activities any more (the summariser that used one is gone), so the
plugin's default provider, which would demand ``OPENAI_API_KEY`` and could reach OpenAI, is replaced by one that
always refuses with a non-retryable ``ConfigurationError``.
"""

from __future__ import annotations

from typing import Final, override

from agents import Model, ModelProvider
from temporalio.exceptions import ApplicationError

CONFIGURATION_ERROR_TYPE: Final = "ConfigurationError"


class UnconfiguredModelProvider(ModelProvider):
    """Never calls out and always refuses."""

    @override
    def get_model(self, model_name: str | None) -> Model:
        del model_name
        raise ApplicationError(
            "No model is configured on this worker",
            type=CONFIGURATION_ERROR_TYPE,
            non_retryable=True,
        )
