from __future__ import annotations

import pytest

from voicebridge.core.state_machine import (
    ALLOWED_TRANSITIONS,
    InvalidStateTransition,
    State,
    StateMachine,
)


def test_initial_state_is_starting() -> None:
    machine = StateMachine()
    assert machine.state is State.STARTING


def test_full_happy_path() -> None:
    machine = StateMachine()
    path = [
        State.IDLE,
        State.TARGET_DETECTED,
        State.WAITING_FOR_COMMAND,
        State.CONNECTING,
        State.ACTIVE,
        State.DISCONNECTING,
        State.IDLE,
        State.STOPPING,
    ]
    for target in path:
        previous = machine.transition(target)
        assert previous is not target
        assert machine.state is target


def test_stopping_is_terminal() -> None:
    machine = StateMachine()
    machine.transition(State.STOPPING)
    assert not machine.can_transition(State.IDLE)
    with pytest.raises(InvalidStateTransition, match="STOPPING -> IDLE"):
        machine.transition(State.IDLE)
    for terminal in (State.STARTING, State.IDLE, State.TARGET_DETECTED, State.WAITING_FOR_COMMAND):
        m = StateMachine(initial=terminal)
        assert m.can_transition(State.STOPPING)


def test_error_recovery_paths() -> None:
    machine = StateMachine(State.ERROR)
    assert machine.can_transition(State.WAITING_FOR_COMMAND)
    assert machine.can_transition(State.IDLE)
    assert machine.can_transition(State.STOPPING)
    machine.transition(State.WAITING_FOR_COMMAND)
    assert machine.state is State.WAITING_FOR_COMMAND

    connecting = StateMachine(State.CONNECTING)
    connecting.transition(State.DISCONNECTING)
    connecting.transition(State.ERROR)
    assert connecting.state is State.ERROR


def test_disconnecting_can_resolve_to_multiple_states() -> None:
    for target in (
        State.IDLE,
        State.TARGET_DETECTED,
        State.WAITING_FOR_COMMAND,
        State.ERROR,
        State.STOPPING,
    ):
        machine = StateMachine(State.DISCONNECTING)
        assert machine.can_transition(target)


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (State.STARTING, State.ACTIVE),
        (State.STARTING, State.CONNECTING),
        (State.IDLE, State.WAITING_FOR_COMMAND),
        (State.IDLE, State.CONNECTING),
        (State.IDLE, State.ACTIVE),
        (State.IDLE, State.ERROR),
        (State.TARGET_DETECTED, State.CONNECTING),
        (State.TARGET_DETECTED, State.ACTIVE),
        (State.WAITING_FOR_COMMAND, State.ACTIVE),
        (State.WAITING_FOR_COMMAND, State.DISCONNECTING),
        (State.WAITING_FOR_COMMAND, State.ERROR),
        (State.CONNECTING, State.IDLE),
        (State.CONNECTING, State.WAITING_FOR_COMMAND),
        (State.CONNECTING, State.TARGET_DETECTED),
        (State.ACTIVE, State.IDLE),
        (State.ACTIVE, State.CONNECTING),
        (State.ACTIVE, State.WAITING_FOR_COMMAND),
        (State.ACTIVE, State.ERROR),
        (State.DISCONNECTING, State.CONNECTING),
        (State.DISCONNECTING, State.ACTIVE),
        (State.ERROR, State.ACTIVE),
        (State.ERROR, State.CONNECTING),
        (State.ERROR, State.DISCONNECTING),
        (State.ERROR, State.TARGET_DETECTED),
    ],
)
def test_invalid_transitions_raise(start: State, target: State) -> None:
    machine = StateMachine(initial=start)
    assert not machine.can_transition(target)
    with pytest.raises(InvalidStateTransition):
        machine.transition(target)
    assert machine.state is start


def test_self_transition_is_invalid() -> None:
    for state in State:
        if state is State.STOPPING:
            continue
        machine = StateMachine(initial=state)
        assert not machine.can_transition(state)


def test_allowed_table_is_symmetric_with_definition() -> None:
    assert ALLOWED_TRANSITIONS[State.STOPPING] == frozenset()
    machine = StateMachine(State.CONNECTING, allowed={State.CONNECTING: {State.ACTIVE}})
    assert machine.can_transition(State.ACTIVE)
    assert not machine.can_transition(State.DISCONNECTING)
