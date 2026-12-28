from __future__ import annotations

from collections.abc import Collection, Mapping
from enum import StrEnum


class State(StrEnum):
    STARTING = "STARTING"
    IDLE = "IDLE"
    TARGET_DETECTED = "TARGET_DETECTED"
    WAITING_FOR_COMMAND = "WAITING_FOR_COMMAND"
    CONNECTING = "CONNECTING"
    ACTIVE = "ACTIVE"
    DISCONNECTING = "DISCONNECTING"
    ERROR = "ERROR"
    STOPPING = "STOPPING"


ALLOWED_TRANSITIONS: Mapping[State, frozenset[State]] = {
    State.STARTING: frozenset({State.IDLE, State.ERROR, State.STOPPING}),
    State.IDLE: frozenset({State.TARGET_DETECTED, State.STOPPING}),
    State.TARGET_DETECTED: frozenset({State.WAITING_FOR_COMMAND, State.IDLE, State.STOPPING}),
    State.WAITING_FOR_COMMAND: frozenset(
        {State.CONNECTING, State.TARGET_DETECTED, State.IDLE, State.STOPPING}
    ),
    State.CONNECTING: frozenset({State.ACTIVE, State.DISCONNECTING, State.STOPPING}),
    State.ACTIVE: frozenset({State.DISCONNECTING, State.STOPPING}),
    State.DISCONNECTING: frozenset(
        {State.IDLE, State.TARGET_DETECTED, State.WAITING_FOR_COMMAND, State.ERROR, State.STOPPING}
    ),
    State.ERROR: frozenset({State.WAITING_FOR_COMMAND, State.IDLE, State.STOPPING}),
    State.STOPPING: frozenset(),
}


class InvalidStateTransition(Exception):
    def __init__(self, current: State, target: State) -> None:
        self.current = current
        self.target = target
        super().__init__(f"Transition {current.value} -> {target.value} is not allowed")


class StateMachine:
    """Deterministic state machine; callers are responsible for serializing transitions."""

    def __init__(
        self,
        initial: State = State.STARTING,
        allowed: Mapping[State, Collection[State]] | None = None,
    ) -> None:
        self._state = initial
        source = ALLOWED_TRANSITIONS if allowed is None else allowed
        self._allowed = {state: frozenset(targets) for state, targets in source.items()}

    @property
    def state(self) -> State:
        return self._state

    def can_transition(self, target: State) -> bool:
        return target in self._allowed.get(self._state, frozenset())

    def transition(self, target: State, reason: str = "") -> State:
        """Move to ``target`` and return the previous state. Raises InvalidStateTransition."""
        if not self.can_transition(target):
            raise InvalidStateTransition(self._state, target)
        previous = self._state
        self._state = target
        return previous
