"""Settings of ``graph.gap``: ``GapSettings``, the run limits and their environment names.

docs/graph/gap/architecture.md "Settings" names the environment variables; the host maps them to ``GapSettings``
(``gap_settings_from_env`` does that mapping for it). The limits come from the rules file (``limits``); a project may
override some of them through ``GapSettings.limits``.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Final, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from graph.core.config import CALL_CLASSES, LLMConfig
from graph.core.errors import ConfigurationError
from graph.gap.errors import INVALID_GAP_SETTINGS
from graph.gap.names import InvestigatorName

OPTIONS_FLOOR: Final = 2
OPTIONS_CEILING: Final = 4

ENV_ENABLED: Final = "GAP_ENABLED"
ENV_AUTO_RUN_AFTER_BUILD: Final = "GAP_AUTO_RUN_AFTER_BUILD"
ENV_INVESTIGATOR: Final = "GAP_INVESTIGATOR"
ENV_AI_ANSWERS: Final = "GAP_AI_ANSWERS"
ENV_RULES_PATH: Final = "GAP_RULES_PATH"
ENV_KEEP_TRANSCRIPTS: Final = "GAP_KEEP_TRANSCRIPTS"
ENV_REFUTE: Final = "GAP_REFUTE"
ENV_PLACES: Final = "GAP_PLACES"
ENV_BATCH: Final = "GAP_BATCH"
HOST_PLACES: Final = True
"""``places`` for a host that reads its settings from the environment when ``GAP_PLACES`` is unset."""
ENV_INVESTIGATE_CONCURRENCY: Final = "GAP_INVESTIGATE_CONCURRENCY"
ENV_CALL_TIMEOUT_SECONDS: Final = "GAP_CALL_TIMEOUT_SECONDS"
ENV_NAMES: Final = (
    ENV_ENABLED,
    ENV_AUTO_RUN_AFTER_BUILD,
    ENV_INVESTIGATOR,
    ENV_AI_ANSWERS,
    ENV_RULES_PATH,
    ENV_KEEP_TRANSCRIPTS,
    ENV_REFUTE,
    ENV_PLACES,
    ENV_BATCH,
    ENV_INVESTIGATE_CONCURRENCY,
    ENV_CALL_TIMEOUT_SECONDS,
)
_TRUE: Final = frozenset({"1", "true", "yes", "on"})
_FALSE: Final = frozenset({"0", "false", "no", "off"})


class GapLimits(BaseModel):
    """The limits of a gap run (docs/graph/gap/detection.md "Limits"); every value positive."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    sites_update_run: int = Field(gt=0)
    sites_full_run: int = Field(gt=0)
    rounds_per_site: int = Field(gt=0)
    reads_per_round: int = Field(gt=0)
    context_tokens: int = Field(gt=0)
    pack_tokens: int = Field(gt=0)
    spec_tokens: int = Field(default=0, ge=0)
    """The whole specification goes in front of every site when it fits (steps.spec_text); 0 never."""
    convention_tokens: int = Field(default=0, ge=0)
    """Without the whole specification, the convention sections go in front of every site, at most this many tokens
    (steps.spec_text); 0 never."""
    ai_answers_per_run: int = Field(gt=0)
    ai_answers_max_node_share: float = Field(gt=0, le=1)
    options_min: int = Field(ge=OPTIONS_FLOOR)
    options_max: int = Field(le=OPTIONS_CEILING, gt=0)

    @model_validator(mode="after")
    def _options_order(self) -> Self:
        if self.options_min > self.options_max:
            raise ValueError("options_min must not exceed options_max")
        return self


LIMIT_NAMES: Final = frozenset(GapLimits.model_fields)


class ReconcileSettings(BaseModel):
    """The thresholds of reconcile (docs/graph/gap/reconcile.md "The four questions"), tuned on the shop corpus's
    re-uploads: ``anchor_similarity`` for a reworded anchor line under the same heading, ``section_similarity`` for a
    section whose heading changed, ``judge_min_confidence`` below which a same-meaning verdict counts as different."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    anchor_similarity: float = Field(default=0.7, gt=0, le=1)
    section_similarity: float = Field(default=0.6, gt=0, le=1)
    judge_min_confidence: float = Field(default=0.7, ge=0, le=1)


class GapSettings(BaseModel):
    """What the host decides for gap runs (docs/graph/gap/api.md "Models").

    ``limits`` overrides single limits of the rules file by name; ``ignore_cache`` makes a ``full`` run investigate
    every site again (investigation.md "Verdict cache"); ``reconcile`` holds the thresholds of reconcile
    (reconcile.md). ``investigate_concurrency`` is how many sites are investigated at once (their checks and writes
    stay in site order); ``keep_transcripts`` keeps each site's conversation on its run artifact, for evaluation;
    ``refute`` asks every new gap's separate answered-elsewhere check (investigation.md "Checks"; off: the
    investigator's own ``pointer`` stands for it); ``places`` investigates each section once with its seeds as hints,
    its answer's other gaps (``more``) recorded as the next investigations (detection.md "Places"); ``batch``
    investigates related sites in one call per partition, with a batched verification (investigation.md "Batched
    investigation");
    ``call_timeout_s`` caps the timeout of one HTTP attempt of a gap run's chat calls (``gap_llm_config``): a hung
    attempt is retried sooner instead of waiting out the build's longer budget.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = True
    rules_path: Path | None = None
    investigator: InvestigatorName = "loop"
    auto_run_after_build: bool = True
    ai_answers: bool = True
    limits: Mapping[str, int | float] = Field(default_factory=lambda: MappingProxyType({}))
    ignore_cache: bool = False
    investigate_concurrency: int = Field(default=8, ge=1, le=32)
    keep_transcripts: bool = False
    refute: bool = False
    places: bool = False
    batch: bool = False
    call_timeout_s: float = Field(default=90.0, gt=0, le=600)
    reconcile: ReconcileSettings = Field(default_factory=ReconcileSettings)

    @field_validator("limits")
    @classmethod
    def _known_limits(cls, value: Mapping[str, int | float]) -> Mapping[str, int | float]:
        unknown = sorted(set(value) - LIMIT_NAMES)
        if unknown:
            raise ValueError(f"unknown limits: {', '.join(unknown)}")
        return MappingProxyType(dict(value))

    def effective_limits(self, base: GapLimits) -> GapLimits:
        """``base`` (the rules' limits) with this project's overrides; ``ConfigurationError`` when they break a
        limit's range."""

        overrides = dict(self.limits)
        if not overrides:
            return base
        try:
            return GapLimits.model_validate({**base.model_dump(), **overrides})
        except ValidationError as error:
            raise ConfigurationError(INVALID_GAP_SETTINGS, problems=error.error_count()) from error


def gap_settings_from_env(variables: Mapping[str, str]) -> GapSettings:
    """``GapSettings`` from the ``GAP_*`` variables of ``variables`` (architecture.md "Settings"); an unset or empty
    variable keeps the default. Raises ``ConfigurationError("invalid_gap_settings")`` naming the variable."""

    # A host reviews section by section unless GAP_PLACES=false (detection.md "Places"); the library default stays
    # off so callers that build GapSettings themselves keep the node-grouped sites.
    values: dict[str, object] = {"places": HOST_PLACES}
    for name, key in (
        (ENV_ENABLED, "enabled"),
        (ENV_AUTO_RUN_AFTER_BUILD, "auto_run_after_build"),
        (ENV_AI_ANSWERS, "ai_answers"),
        (ENV_KEEP_TRANSCRIPTS, "keep_transcripts"),
        (ENV_REFUTE, "refute"),
        (ENV_PLACES, "places"),
        (ENV_BATCH, "batch"),
    ):
        raw = _raw(variables, name)
        if raw is not None:
            values[key] = _boolean(name, raw)
    investigator = _raw(variables, ENV_INVESTIGATOR)
    if investigator is not None:
        values["investigator"] = investigator
    concurrency = _raw(variables, ENV_INVESTIGATE_CONCURRENCY)
    if concurrency is not None:
        values["investigate_concurrency"] = concurrency
    timeout = _raw(variables, ENV_CALL_TIMEOUT_SECONDS)
    if timeout is not None:
        values["call_timeout_s"] = timeout
    rules_path = _raw(variables, ENV_RULES_PATH)
    if rules_path is not None:
        values["rules_path"] = Path(rules_path)
    try:
        return GapSettings.model_validate(values)
    except ValidationError as error:
        field = str(error.errors()[0]["loc"][0])
        variable = ENV_CALL_TIMEOUT_SECONDS if field == "call_timeout_s" else f"GAP_{field.upper()}"
        raise ConfigurationError(INVALID_GAP_SETTINGS, variable=variable) from error


def _raw(variables: Mapping[str, str], name: str) -> str | None:
    value = variables.get(name, "").strip()
    return value or None


def _boolean(name: str, raw: str) -> bool:
    lowered = raw.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ConfigurationError(INVALID_GAP_SETTINGS, variable=name)


def gap_llm_config(llm: LLMConfig, settings: GapSettings) -> LLMConfig:
    """``llm`` for a gap run: the per-attempt timeout of every chat call class capped at ``settings.call_timeout_s``
    (attempts unchanged; embeddings keep their budget)."""

    budgets = {
        call_class: (
            budget
            if call_class == "embedding" or budget.timeout_s <= settings.call_timeout_s
            else budget.model_copy(update={"timeout_s": settings.call_timeout_s})
        )
        for call_class, budget in ((name, llm.budget(name)) for name in CALL_CLASSES)
    }
    return llm.model_copy(update={"budgets": budgets})
