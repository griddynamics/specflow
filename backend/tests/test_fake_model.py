"""The model fake's replay, strict mode and recorder (fake_model), with a stub in place of a real gateway."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from fake_model import (
    RecordingGateway,
    ReplayGateway,
    UnrecordedCallError,
    UnscriptedRequestError,
    assert_all_recorded,
    input_hash,
    read_recordings,
    recordings_text,
)
from gap_acceptance_support import RECORDINGS_DIR, RecordedGapGateway
from graph.core.errors import LLMError
from graph.gap.prompts import REFUTE_PROMPT

MESSAGES = [{"role": "system", "content": "Judge the pair."}, {"role": "user", "content": "<data>a, b</data>"}]
OTHER = [{"role": "user", "content": "<data>c</data>"}]


class Verdict(BaseModel):
    same: bool


def role_of(prompt: str) -> str | None:
    return prompt.partition(".")[0] if prompt.startswith(("judge", "relevance")) else None


def replay(directory: Path, *, strict: bool = False) -> ReplayGateway:
    return ReplayGateway(
        None,
        roles=("judge", "relevance"),
        role_of=role_of,
        directory=directory,
        defaults={"relevance": {"same": False}},
        strict=strict,
    )


class StubGateway:
    """Stands in for a real gateway: answers from a table by user text, fails where the table says so."""

    def __init__(self, answers: Mapping[str, Any]) -> None:
        self.answers = answers
        self.config = "stub-config"
        self.calls: list[tuple[str, str | None, str]] = []

    async def structured(
        self,
        call_class: str,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: Any,
        *,
        prompt: str,
    ) -> Any:
        self.calls.append((call_class, model, prompt))
        answer = self.answers[messages[-1]["content"]]
        if isinstance(answer, LLMError):
            raise answer
        return output_type.model_validate(answer)


async def _ask(gateway: Any, prompt: str, messages: Any = MESSAGES) -> Verdict:
    result: Verdict = await gateway.structured("judge", None, messages, Verdict, prompt=prompt)
    return result


async def test_an_unrecorded_call_gets_its_prompts_default_answer_unless_strict(tmp_path: Path) -> None:
    assert await _ask(replay(tmp_path), "relevance") == Verdict(same=False)

    strict = replay(tmp_path, strict=True)
    with pytest.raises(UnrecordedCallError, match=input_hash("relevance", MESSAGES)):
        await _ask(strict, "relevance")
    with pytest.raises(UnscriptedRequestError):
        await _ask(strict, "plan.describe")
    with pytest.raises(pytest.fail.Exception, match="unrecorded recorded gateway calls"):
        assert_all_recorded(strict)


async def test_the_strict_gap_gateway_fails_an_unrecorded_answered_elsewhere_check() -> None:
    gateway = RecordedGapGateway({}, strict=True)

    with pytest.raises(UnrecordedCallError):
        await _ask(gateway, REFUTE_PROMPT)
    with pytest.raises(pytest.fail.Exception, match="unrecorded gap gateway calls"):
        assert_all_recorded(gateway)


async def test_the_recorder_writes_what_the_replay_answers(tmp_path: Path) -> None:
    stub = StubGateway({"<data>a, b</data>": {"same": True}, "<data>c</data>": LLMError("refused")})
    recorder = RecordingGateway(stub, role_of=role_of, note=lambda prompt, _messages: f"{prompt} in the test")

    assert await _ask(recorder, "judge.pairs") == Verdict(same=True)
    with pytest.raises(LLMError):
        await _ask(recorder, "judge", OTHER)
    assert await _ask(RecordingGateway(StubGateway({"<data>a, b</data>": {"same": False}}), role_of=role_of), "x")
    assert recorder.config == "stub-config"
    assert recorder.write(tmp_path) == [tmp_path / "judge.json"]

    data = json.loads((tmp_path / "judge.json").read_text(encoding="utf-8"))
    assert data == {
        "role": "judge",
        "calls": [
            {"input_hash": input_hash("judge", MESSAGES), "note": "judge.pairs in the test", "answer": {"same": True}},
            {"input_hash": input_hash("judge", OTHER), "note": "judge in the test", "error": "refused"},
        ],
    }
    gateway = replay(tmp_path, strict=True)
    assert await _ask(gateway, "judge.pairs") == Verdict(same=True)
    with pytest.raises(LLMError) as raised:
        await _ask(gateway, "judge", OTHER)
    assert raised.value.reason == "refused"
    assert_all_recorded(gateway)


async def test_the_recorder_keeps_existing_recordings_and_records_an_input_once(tmp_path: Path) -> None:
    existing = {"input_hash": "0" * 64, "note": "earlier", "answer": {"same": False}}
    (tmp_path / "judge.json").write_text(recordings_text({"role": "judge", "calls": [existing]}), encoding="utf-8")
    stub = StubGateway({"<data>a, b</data>": {"same": True}})
    recorder = RecordingGateway(stub, role_of=role_of)

    await _ask(recorder, "judge")
    await _ask(recorder, "judge")
    recorder.write(tmp_path)
    recorder.write(tmp_path)

    calls = read_recordings(tmp_path, ["judge"])["judge"]
    assert list(calls) == ["0" * 64, input_hash("judge", MESSAGES)]
    assert calls[input_hash("judge", MESSAGES)].note == "recorded call of judge"
    assert stub.calls == [("judge", None, "judge")] * 2


@pytest.mark.parametrize("path", sorted(RECORDINGS_DIR.glob("*.json")), ids=lambda path: path.name)
def test_the_shipped_recordings_are_in_the_format_the_recorder_writes(path: Path) -> None:
    text = path.read_text(encoding="utf-8")

    assert recordings_text(json.loads(text)) == text
