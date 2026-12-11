"""The model fake of the offline tests: one gateway stand-in for every stage.

- ``ScriptedGateway``: a drop-in for ``graph.core.Gateway`` answering structured calls from hand-written tables keyed
  by prompt name and a semantic key (or handlers), with deterministic embeddings and call recording; a call nobody
  scripted fails (``assert_all_scripted``, the ``scripted_gateway`` fixture).
- ``ReplayGateway``: a ``ScriptedGateway`` that replays recorded answers of named roles by input hash
  (``input_hash``) from ``<directory>/<role>.json``; a call nobody recorded fails (``assert_all_recorded``);
  ``strict`` drops the default answers, so every structured call must be scripted or recorded.
- ``RecordingGateway``: wraps a real gateway and writes its answers as such recordings.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import re
import time
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar, Final, Self, TypeVar, get_args

import numpy as np
import pytest
from pydantic import BaseModel, SecretStr, ValidationError

from graph.core import ConfigurationError, LLMConfig, UsageSnapshot
from graph.core.config import CallClass
from graph.core.errors import LLMError, LLMErrorReason
from graph.core.llm import untrusted
from graph.core.llm.usage import UsageRecorder

# Configs

OFFLINE_EMBEDDING_DIM: Final = 16


def llm_config(**overrides: Any) -> LLMConfig:
    """An ``LLMConfig`` for offline tests; nothing is ever sent to its endpoint."""

    values: dict[str, Any] = {
        "endpoint": "http://llm.invalid/v1",
        "api_key": SecretStr("test-key-not-secret"),
        "main_model": "test-main",
        "small_model": "test-small",
        "embedding_model": "test-embedding",
        "embedding_dim": OFFLINE_EMBEDDING_DIM,
    }
    values.update(overrides)
    return LLMConfig(**values)


# ScriptedGateway

STRUCTURED_CLASSES: Final = ("extraction", "small", "judge")
EMBED_PROMPT: Final = "embed"
T = TypeVar("T", bound=BaseModel)


class UnscriptedRequestError(AssertionError):
    """The test did not script an answer for this request."""


class ScriptError(AssertionError):
    """A scripted answer is unusable (does not validate as the requested output type)."""


class NoAnswer:
    """Returned by a handler to pass the request on to the answer table and the fallback."""

    def __repr__(self) -> str:
        return "NO_ANSWER"


NO_ANSWER: Final = NoAnswer()


@dataclass(frozen=True)
class ScriptedRequest:
    """What a key function or handler sees of one ``structured`` call."""

    call_class: str
    model: str
    prompt: str
    messages: tuple[Mapping[str, Any], ...]
    output_type: type[BaseModel]

    def contents(self, role: str | None = None) -> list[str]:
        """The string contents of the messages (of one role), in order."""

        return [
            message["content"]
            for message in self.messages
            if isinstance(message.get("content"), str) and (role is None or message.get("role") == role)
        ]

    @property
    def text(self) -> str:
        """Every message content joined with blank lines."""

        return "\n\n".join(self.contents())

    @property
    def system(self) -> str:
        return "\n\n".join(self.contents("system"))

    @property
    def user(self) -> str:
        """The user messages joined with blank lines ("" when there is none): a node or edge call's
        unit message and the message after it read as one."""

        return "\n\n".join(self.contents("user"))

    def user_json(self) -> Any:
        """The user message parsed as JSON (for prompts whose payload is JSON)."""

        return json.loads(self.user)


@dataclass(frozen=True)
class RecordedCall:
    """One call the library made: ``texts`` for embeddings, ``messages``/``key`` for structured calls."""

    call_class: str
    prompt: str
    model: str
    messages: tuple[Mapping[str, Any], ...] = ()
    output_type: type[BaseModel] | None = None
    key: Hashable = None
    texts: tuple[str, ...] = ()


KeyFunction = Callable[[ScriptedRequest], Hashable]
Handler = Callable[[ScriptedRequest], Any]


def _default_key(_: ScriptedRequest) -> Hashable:
    return None


class ScriptedGateway:
    """Drop-in for ``graph.core.Gateway`` answering from hand-written data."""

    untrusted = staticmethod(untrusted)

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        answers: Mapping[str, Mapping[Hashable, Any]] | None = None,
        keys: Mapping[str, KeyFunction] | None = None,
        handlers: Mapping[str, Handler] | None = None,
        fallback: Handler | None = None,
        synonyms: Iterable[Iterable[str]] = (),
        rename: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config or llm_config()
        self._answers: dict[str, dict[Hashable, Any]] = {
            prompt: dict(table) for prompt, table in (answers or {}).items()
        }
        self._keys: dict[str, KeyFunction] = dict(keys or {})
        self._handlers: dict[str, Handler] = dict(handlers or {})
        self._fallback = fallback
        self._synonym_of: dict[str, str] = {}
        for group in synonyms:
            self.synonyms(*group)
        self._related: list[tuple[Callable[[str], bool], str, float]] = []
        self.rename: dict[str, str] = dict(rename or {})
        self.calls: list[RecordedCall] = []
        self.warm_ups: list[RecordedCall] = []
        self.unscripted: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.max_in_flight_by_class: dict[str, int] = {}
        self._in_flight_by_class: dict[str, int] = {}
        self._usage = UsageRecorder()
        self.closed = False

    # Scripting

    def answer(self, prompt: str, key: Hashable, value: Any) -> ScriptedGateway:
        """Answer requests of ``prompt`` whose key is ``key`` with ``value``."""

        self._answers.setdefault(prompt, {})[key] = value
        return self

    def key_by(self, prompt: str, key_function: KeyFunction) -> ScriptedGateway:
        """Key requests of ``prompt`` with ``key_function`` (semantic key, never the raw prompt text)."""

        self._keys[prompt] = key_function
        return self

    def handle(self, prompt: str, handler: Handler) -> ScriptedGateway:
        self._handlers[prompt] = handler
        return self

    def fallback(self, handler: Handler | None) -> ScriptedGateway:
        self._fallback = handler
        return self

    def synonyms(self, *texts: str) -> ScriptedGateway:
        """Give ``texts`` one shared embedding vector (that of the first text)."""

        if texts:
            canonical = self._synonym_of.get(texts[0], texts[0])
            for text in texts:
                self._synonym_of[text] = canonical
        return self

    def relate(
        self,
        anchor: str,
        cosine: float,
        *,
        texts: Iterable[str] = (),
        matching: Callable[[str], bool] | None = None,
    ) -> ScriptedGateway:
        """Give each of ``texts`` (and every embedded text ``matching`` accepts) a vector whose cosine to ``anchor``'s
        vector is ``cosine``.
        """

        if not -1.0 < cosine < 1.0:
            raise ScriptError(f"related cosine {cosine} must be inside (-1, 1)")
        exact = frozenset(texts)
        if exact:
            self._related.append((exact.__contains__, anchor, float(cosine)))
        if matching is not None:
            self._related.append((matching, anchor, float(cosine)))
        return self

    # Gateway surface

    @property
    def config(self) -> LLMConfig:
        return self._config

    def usage(self) -> UsageSnapshot:
        return self._usage.snapshot()

    async def aclose(self) -> None:
        self.closed = True

    async def structured(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[T],
        *,
        prompt: str,
    ) -> T:
        if call_class not in STRUCTURED_CLASSES:
            raise ConfigurationError("llm_call_class_invalid", call_class=str(call_class))
        request = ScriptedRequest(
            call_class=call_class,
            model=model or self._config.model_for(call_class),
            prompt=prompt,
            messages=tuple(copy.deepcopy(dict(message)) for message in messages),
            output_type=output_type,
        )
        key = self._keys.get(prompt, _default_key)(request)
        self.calls.append(
            RecordedCall(
                call_class=call_class,
                prompt=prompt,
                model=request.model,
                messages=request.messages,
                output_type=output_type,
                key=key,
            )
        )
        async with self._track(call_class, prompt) as outcome:
            answer = await self._resolve(request, key)
            result = self._coerce(answer, output_type, prompt, key)
            self._usage.tokens(
                call_class,
                prompt,
                _token_estimate(request.text),
                _token_estimate(result.model_dump_json()),
            )
            outcome["failed"] = False
            return result

    async def warm_up(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[BaseModel],
        *,
        prompt: str,
    ) -> None:
        """A prompt-cache warm-up: never scripted, recorded in ``warm_ups`` (not ``calls``) and in the
        usage under ``prompt`` (input tokens estimated, no output)."""

        if call_class not in STRUCTURED_CLASSES:
            raise ConfigurationError("llm_call_class_invalid", call_class=str(call_class))
        request = ScriptedRequest(
            call_class=call_class,
            model=model or self._config.model_for(call_class),
            prompt=prompt,
            messages=tuple(copy.deepcopy(dict(message)) for message in messages),
            output_type=output_type,
        )
        self.warm_ups.append(
            RecordedCall(
                call_class=call_class,
                prompt=prompt,
                model=request.model,
                messages=request.messages,
                output_type=output_type,
            )
        )
        async with self._track(call_class, prompt) as outcome:
            self._usage.tokens(call_class, prompt, _token_estimate(request.text), 0)
            outcome["failed"] = False

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = tuple(texts)
        self.calls.append(
            RecordedCall(
                call_class="embedding",
                prompt=EMBED_PROMPT,
                model=self._config.embedding_model,
                texts=items,
            )
        )
        async with self._track("embedding", EMBED_PROMPT) as outcome:
            vectors = [self.vector(text) for text in items]
            self._usage.tokens("embedding", EMBED_PROMPT, sum(_token_estimate(t) for t in items), 0)
            outcome["failed"] = False
            return vectors

    # Assertion helpers

    def vector(self, text: str) -> list[float]:
        """The deterministic unit vector of ``text`` (shared by its synonyms; at the declared cosines to
        the anchors it is related to, ``relate``)."""

        dimension = self._config.embedding_dim
        text = self._unrenamed(text)
        own = _unit_vector(self._synonym_of.get(text, text), dimension)
        anchors = tuple(
            (self._synonym_of.get(anchor, anchor), cosine)
            for accepts, anchor, cosine in self._related
            if anchor != text and accepts(text)
        )
        if not anchors:
            return list(own)
        return list(_related_vector(own, anchors, dimension))

    def calls_for(self, prompt: str | None = None, call_class: str | None = None) -> list[RecordedCall]:
        return [
            call
            for call in self.calls
            if (prompt is None or call.prompt == prompt) and (call_class is None or call.call_class == call_class)
        ]

    def keys_for(self, prompt: str) -> list[Hashable]:
        return [call.key for call in self.calls_for(prompt)]

    # Plumbing

    def _unrenamed(self, text: str) -> str:
        """``text`` with a leading renamed name (before ``": "``) put back to its original name."""

        if not self.rename:
            return text
        head, separator, rest = text.partition(": ")
        if not separator:
            return text
        original = {new: old for old, new in self.rename.items()}.get(head)
        return text if original is None else f"{original}{separator}{rest}"

    async def _resolve(self, request: ScriptedRequest, key: Hashable) -> Any:
        handler = self._handlers.get(request.prompt)
        if handler is not None:
            answer = await _call(handler, request)
            if answer is not NO_ANSWER:
                return answer
        table = self._answers.get(request.prompt, {})
        try:
            if key in table:
                return table[key]
        except TypeError as error:
            raise ScriptError(f"key of prompt {request.prompt!r} is not hashable: {key!r}") from error
        if self._fallback is not None:
            answer = await _call(self._fallback, request)
            if answer is not NO_ANSWER:
                return answer
        known = sorted(map(repr, table))
        message = (
            f"no scripted answer for prompt {request.prompt!r} ({request.call_class}) key {key!r}; "
            f"scripted keys: {known or 'none'}"
        )
        self.unscripted.append(message)
        raise UnscriptedRequestError(message)

    def _coerce(self, answer: Any, output_type: type[BaseModel], prompt: str, key: Hashable) -> BaseModel:
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, type) and issubclass(answer, BaseException):
            raise answer()
        if isinstance(answer, output_type) and not self.rename:
            return answer
        data = answer.model_dump(mode="json") if isinstance(answer, BaseModel) else answer
        data = _renamed(copy.deepcopy(data), self.rename)
        try:
            return output_type.model_validate(data)
        except ValidationError as error:
            raise ScriptError(
                f"scripted answer for prompt {prompt!r} key {key!r} is not a valid {output_type.__name__}: {error}"
            ) from None

    def _track(self, call_class: str, prompt: str) -> _CallTracker:
        return _CallTracker(self, call_class, prompt)


class _CallTracker:
    """In-flight counting and usage around one call."""

    def __init__(self, gateway: ScriptedGateway, call_class: str, prompt: str) -> None:
        self._gateway = gateway
        self._call_class = call_class
        self._prompt = prompt
        self._started = 0.0
        self._outcome: dict[str, bool] = {"failed": True}

    async def __aenter__(self) -> dict[str, bool]:
        gateway = self._gateway
        gateway.in_flight += 1
        gateway.max_in_flight = max(gateway.max_in_flight, gateway.in_flight)
        count = gateway._in_flight_by_class.get(self._call_class, 0) + 1
        gateway._in_flight_by_class[self._call_class] = count
        gateway.max_in_flight_by_class[self._call_class] = max(
            gateway.max_in_flight_by_class.get(self._call_class, 0), count
        )
        gateway._usage.request(self._call_class, self._prompt)
        self._started = time.monotonic()
        # Always yield to the loop once, so concurrent callers really overlap.
        await asyncio.sleep(0)
        return self._outcome

    async def __aexit__(self, *exc_info: Any) -> None:
        gateway = self._gateway
        gateway.in_flight -= 1
        gateway._in_flight_by_class[self._call_class] -= 1
        gateway._usage.call(
            self._call_class,
            self._prompt,
            duration_s=time.monotonic() - self._started,
            failed=self._outcome["failed"],
        )


async def _call(handler: Handler, request: ScriptedRequest) -> Any:
    answer = handler(request)
    if inspect.isawaitable(answer):
        answer = await answer
    return answer


def _renamed(value: Any, rename: Mapping[str, str]) -> Any:
    """``value`` with every string and mapping key exactly equal to a ``rename`` key replaced."""

    if not rename:
        return value
    if isinstance(value, str):
        return rename.get(value, value)
    if isinstance(value, Mapping):
        return {_renamed(k, rename): _renamed(v, rename) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_renamed(item, rename) for item in value]
    return value


def _token_estimate(text: str) -> int:
    return (len(text) + 3) // 4


@lru_cache(maxsize=4096)
def _unit_vector(text: str, dimension: int) -> tuple[float, ...]:
    seed = int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")
    vector = np.random.default_rng(seed).standard_normal(dimension)
    return tuple(float(x) for x in vector / np.linalg.norm(vector))


@lru_cache(maxsize=4096)
def _related_vector(
    own: tuple[float, ...], anchors: tuple[tuple[str, float], ...], dimension: int
) -> tuple[float, ...]:
    """``own`` turned towards ``anchors``: ``sum(c_i e_i) + sqrt(1 - sum(c_i^2)) w``, with ``e_i`` the
    anchors' vectors orthonormalised in order and ``w`` the part of ``own`` orthogonal to all of them."""

    weight = sum(cosine * cosine for _, cosine in anchors)
    if weight >= 1.0:
        raise ScriptError(f"related cosines {[cosine for _, cosine in anchors]} square-sum to {weight:.3f} >= 1")
    basis: list[np.ndarray] = []
    for anchor, _ in anchors:
        vector = np.asarray(_unit_vector(anchor, dimension))
        for done in basis:
            vector = vector - float(vector @ done) * done
        basis.append(vector / np.linalg.norm(vector))
    rest = np.asarray(own)
    for done in basis:
        rest = rest - float(rest @ done) * done
    rest = rest / np.linalg.norm(rest)
    result = sum(cosine * done for (_, cosine), done in zip(anchors, basis, strict=True)) + np.sqrt(1.0 - weight) * rest
    return tuple(float(x) for x in result / np.linalg.norm(result))


def assert_all_scripted(*gateways: ScriptedGateway) -> None:
    """Fail the test when any gateway got a request nobody scripted (``unscripted`` not empty)."""

    problems = [message for gateway in gateways for message in gateway.unscripted]
    if problems:
        pytest.fail(
            "unscripted LLM requests (the library may have swallowed the error):\n"
            + "\n".join(f"- {message}" for message in problems),
            pytrace=False,
        )


@pytest.fixture
def scripted_gateway() -> Iterator[Callable[..., ScriptedGateway]]:
    """Factory ``scripted_gateway(config=None, **options) -> ScriptedGateway``."""

    made: list[ScriptedGateway] = []

    def factory(config: LLMConfig | None = None, **options: Any) -> ScriptedGateway:
        gateway = ScriptedGateway(config, **options)
        made.append(gateway)
        return gateway

    yield factory
    assert_all_scripted(*made)


# Replay by input hash


class UnrecordedCallError(AssertionError):
    """A call of a recorded role whose input hash has no recording."""


@dataclass(frozen=True)
class Recording:
    """One recorded call of a role: the answer (an output-model payload) or the failure to raise."""

    role: str
    input_hash: str
    note: str
    answer: Mapping[str, Any] | None = None
    error: LLMErrorReason | None = None


@dataclass(frozen=True)
class UnrecordedCall:
    """A call nobody recorded: what to add to ``<role>.json`` (``preview``: the start of the user text)."""

    role: str
    prompt: str
    input_hash: str
    output_type: str
    preview: str


RoleFunction = Callable[[str], str | None]
NoteFunction = Callable[[str, Sequence[Mapping[str, Any]]], str]
_HASH: Final = re.compile(r"[0-9a-f]{64}")
_ERRORS: Final[frozenset[str]] = frozenset(get_args(LLMErrorReason))


def input_hash(role: str, messages: Sequence[Mapping[str, Any]]) -> str:
    """SHA-256 of the role and the messages (canonical JSON): the key a recording is looked up by."""

    payload = {"role": role, "messages": [dict(message) for message in messages]}
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _recording(role: str, item: Any, where: str) -> Recording:
    if not isinstance(item, dict) or set(item) - {"input_hash", "note", "answer", "error"}:
        raise ValueError(f"{where}: a call has the keys input_hash, note and one of answer or error")
    digest, note = item.get("input_hash"), item.get("note")
    if not isinstance(digest, str) or not _HASH.fullmatch(digest):
        raise ValueError(f"{where}: input_hash must be 64 lowercase hex digits")
    if not isinstance(note, str) or not note.strip():
        raise ValueError(f"{where}: {digest} needs a note saying which call it records")
    answer, error = item.get("answer"), item.get("error")
    if (answer is None) == (error is None):
        raise ValueError(f"{where}: {digest} needs exactly one of answer or error")
    if answer is not None and not isinstance(answer, dict):
        raise ValueError(f"{where}: {digest} answer must be an object")
    if error is not None and error not in _ERRORS:
        raise ValueError(f"{where}: {digest} error must be one of {sorted(_ERRORS)}")
    return Recording(role=role, input_hash=digest, note=note, answer=answer, error=error)


def read_recordings(directory: Path, roles: Iterable[str]) -> dict[str, dict[str, Recording]]:
    """Every role's recordings by input hash, from ``<directory>/<role>.json`` (a missing file is no recording)."""

    loaded: dict[str, dict[str, Recording]] = {}
    for role in roles:
        path = directory / f"{role}.json"
        table: dict[str, Recording] = {}
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("role") != role or not isinstance(data.get("calls"), list):
                raise ValueError(f"{path.name}: expected {{'role': {role!r}, 'calls': [...]}}")
            for item in data["calls"]:
                recording = _recording(role, item, path.name)
                if recording.input_hash in table:
                    raise ValueError(f"{path.name}: {recording.input_hash} is recorded twice")
                table[recording.input_hash] = recording
        loaded[role] = table
    return loaded


class ReplayGateway(ScriptedGateway):
    """A ``ScriptedGateway`` that replays the calls of recorded roles from recordings by input hash.

    ``role_of`` names the role of a prompt (None: not recorded, scripted as usual). A structured call of a role is
    answered by its recording (or raises the recorded ``LLMError``); with no recording it gets the ``defaults`` answer
    of its prompt, else it is listed in ``unrecorded`` and raises ``UnrecordedCallError``. ``strict`` drops the
    ``defaults``: then every structured call must be scripted or recorded (embeddings stay deterministic).
    ``fail_roles`` makes every call of those roles raise ``LLMError("exhausted")`` (a gateway that fails every call).
    Handlers and answers scripted on the base class take precedence.
    """

    what: ClassVar[str] = "recorded gateway"

    def __init__(
        self,
        recordings: Mapping[str, Mapping[str, Recording]] | None,
        *,
        roles: Iterable[str],
        role_of: RoleFunction,
        directory: Path,
        config: LLMConfig | None = None,
        fail_roles: Collection[str] = (),
        defaults: Mapping[str, Mapping[str, Any]] | None = None,
        strict: bool = False,
    ) -> None:
        super().__init__(config, fallback=self._replay)
        self.roles = tuple(roles)
        self.role_of = role_of
        self.directory = directory
        source = read_recordings(directory, self.roles) if recordings is None else recordings
        self.recordings: dict[str, dict[str, Recording]] = {role: dict(source.get(role, {})) for role in self.roles}
        self.fail_roles = frozenset(fail_roles)
        self.defaults: dict[str, Mapping[str, Any]] = {} if strict else dict(defaults or {})
        self.unrecorded: list[UnrecordedCall] = []
        self.replayed: list[Recording] = []

    def record(
        self,
        role: str,
        digest: str,
        answer: Mapping[str, Any] | None = None,
        *,
        error: LLMErrorReason | None = None,
        note: str = "recorded in the test",
    ) -> Self:
        """Add a recording in memory (same checks as a recordings file)."""

        item = {"input_hash": digest, "note": note, "answer": answer, "error": error}
        recording = _recording(role, {key: value for key, value in item.items() if value is not None}, "record")
        self.recordings[role][digest] = recording
        return self

    def calls_of(self, role: str) -> list[RecordedCall]:
        """The structured calls the library made under ``role``, in order."""

        return [call for call in self.calls if self.role_of(call.prompt) == role]

    def _replay(self, request: ScriptedRequest) -> Any:
        role = self.role_of(request.prompt)
        if role is None:
            return NO_ANSWER
        if role in self.fail_roles:
            raise LLMError("exhausted", prompt=request.prompt)
        digest = input_hash(role, request.messages)
        recording = self.recordings[role].get(digest)
        if recording is None and request.prompt in self.defaults:
            return dict(self.defaults[request.prompt])
        if recording is None:
            self.unrecorded.append(
                UnrecordedCall(
                    role=role,
                    prompt=request.prompt,
                    input_hash=digest,
                    output_type=request.output_type.__name__,
                    preview=request.user[:160],
                )
            )
            raise UnrecordedCallError(
                f"no recording of {role} (prompt {request.prompt!r}, {request.output_type.__name__}) for input hash "
                f"{digest}; add it to {self.directory.name}/{role}.json"
            )
        self.replayed.append(recording)
        if recording.error is not None:
            raise LLMError(recording.error, prompt=request.prompt)
        return dict(recording.answer or {})


def assert_all_recorded(*gateways: ReplayGateway) -> None:
    """Fail the test when any gateway got a call nobody recorded (also when the library swallowed the error)."""

    missing = [call for gateway in gateways for call in gateway.unrecorded]
    if missing:
        what = " and ".join(sorted({gateway.what for gateway in gateways}))
        pytest.fail(
            f"unrecorded {what} calls:\n"
            + "\n".join(f"- {call.role} {call.input_hash} ({call.output_type}): {call.preview!r}" for call in missing),
            pytrace=False,
        )


# Recording a real gateway


class RecordingGateway:
    """Wraps a real gateway and keeps the answer (or ``LLMError``) of every structured call of a recorded role by input
    hash; ``write`` adds them to the recordings files ``ReplayGateway`` replays. Every other call of the model port
    is passed on as is."""

    def __init__(self, gateway: Any, *, role_of: RoleFunction, note: NoteFunction | None = None) -> None:
        self._gateway = gateway
        self._role_of = role_of
        self._note = note or (lambda prompt, _messages: f"recorded call of {prompt}")
        self.recorded: dict[str, dict[str, Recording]] = {}

    @property
    def config(self) -> LLMConfig:
        return self._gateway.config

    def untrusted(self, label: str, text: str) -> str:
        return self._gateway.untrusted(label, text)

    def usage(self) -> UsageSnapshot:
        return self._gateway.usage()

    async def aclose(self) -> None:
        await self._gateway.aclose()

    async def warm_up(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[BaseModel],
        *,
        prompt: str,
    ) -> None:
        await self._gateway.warm_up(call_class, model, messages, output_type, prompt=prompt)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._gateway.embed(texts)

    async def structured(
        self,
        call_class: CallClass,
        model: str | None,
        messages: Sequence[Mapping[str, Any]],
        output_type: type[T],
        *,
        prompt: str,
    ) -> T:
        role = self._role_of(prompt)
        if role is None:
            return await self._gateway.structured(call_class, model, messages, output_type, prompt=prompt)
        digest, note = input_hash(role, messages), self._note(prompt, messages)
        try:
            result: T = await self._gateway.structured(call_class, model, messages, output_type, prompt=prompt)
        except LLMError as error:
            self._keep(Recording(role=role, input_hash=digest, note=note, error=error.reason))
            raise
        self._keep(Recording(role=role, input_hash=digest, note=note, answer=result.model_dump(mode="json")))
        return result

    def _keep(self, recording: Recording) -> None:
        self.recorded.setdefault(recording.role, {}).setdefault(recording.input_hash, recording)

    def write(self, directory: Path) -> list[Path]:
        """Append the new recordings to ``<directory>/<role>.json`` (a recorded input hash keeps its first recording)
        and return the files written; the files stay in the format ``read_recordings`` reads."""

        written: list[Path] = []
        for role, table in self.recorded.items():
            path = directory / f"{role}.json"
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"role": role, "calls": []}
            known = {item["input_hash"] for item in data["calls"]}
            for digest, recording in table.items():
                if digest not in known:
                    outcome = {"answer": recording.answer} if recording.error is None else {"error": recording.error}
                    data["calls"].append({"input_hash": digest, "note": recording.note, **outcome})
            path.write_text(recordings_text(data), encoding="utf-8")
            written.append(path)
        read_recordings(directory, self.recorded)
        return written


def recordings_text(data: Mapping[str, Any]) -> str:
    """A recordings file's text: two-space indented JSON and a final newline."""

    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"
