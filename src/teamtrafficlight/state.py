"""Teams runtime state and condition-to-color resolver.

This module implements the state model and resolver described in
``specs/001-teams-traffic-light/plan.md`` section 5. It is a pure,
side-effect-free layer that sits between the detector outputs (which the
orchestrator wires up in T012) and the LIFX output layer.

Public surface:

* :class:`TeamsState` -- the immutable snapshot of "what is Teams doing
  right now?", produced once per poll tick by the orchestrator.
* :class:`ResolvedColor` -- the resolver's return type. Carries the
  matched color, the matched condition name (if any), and a flag that
  tells the orchestrator whether the built-in blue fallback fired so it
  can emit a "no condition matched" log line.
* :data:`BUILTIN_UNKNOWN_COLOR` -- the safety-net color (``"blue"``) used
    when no user condition matches. ``spec.md`` section 7 row 11 is the
  user-visible version of the same rule; this constant is the fallback
  for configs that omit the catch-all row.
* :class:`ConditionResolver` -- ``resolve(state, conditions)`` walks the
  conditions list in file order, applying the "teams_running=False forces
  presence to Offline" override, and returns the first match (or the
  built-in fallback).

The resolver is intentionally trivial to unit-test: no I/O, no globals,
no logging from inside the function. The orchestrator is responsible for
emitting log lines based on :attr:`ResolvedColor.is_fallback`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Sequence

from .config import Condition

__all__ = [
    "TeamsState",
    "ResolvedColor",
    "BUILTIN_UNKNOWN_COLOR",
    "ConditionResolver",
]


#: Built-in safety-net color used when no user condition matches.
#:
#: ``spec.md`` section 7 row 11 defines ``unknown -> blue`` as the catch-all the
#: shipped default config supplies. This module-level constant is the
#: fallback for configs that don't include that row -- the resolver still
#: returns blue, but marks the result as ``is_fallback=True`` so the
#: orchestrator can log "no condition matched, using built-in blue".
BUILTIN_UNKNOWN_COLOR: Final[str] = "blue"


@dataclass(frozen=True)
class TeamsState:
    """Immutable snapshot of Teams' observable state at one poll tick.

    Built by the orchestrator from the log tailer, process detector, and
    camera detector outputs. Consumed by :meth:`ConditionResolver.resolve`.

    Attributes
    ----------
    presence:
        One of the 10 canonical Teams presence tokens (see
        :data:`teamtrafficlight.config.PRESENCE_TOKENS`), the literal
        ``"Unknown"`` when the log tailer could not determine presence,
        or ``"Offline"`` when the orchestrator already knows Teams is
        offline. The resolver additionally forces ``"Offline"`` whenever
        :attr:`teams_running` is ``False`` (see :meth:`ConditionResolver.resolve`).
    in_call:
        ``True`` while Teams is in a call or meeting.
    camera_on:
        ``True`` while Teams is actively using the camera. The
        orchestrator typically only reads this when :attr:`in_call` is
        ``True``; otherwise it is ``False``.
    teams_running:
        ``True`` when the Teams desktop process is running. Drives the
        "force presence to Offline" override in the resolver.
    """

    presence: str
    in_call: bool
    camera_on: bool
    teams_running: bool


@dataclass(frozen=True)
class ResolvedColor:
    """Outcome of :meth:`ConditionResolver.resolve`.

    Attributes
    ----------
    color:
        The matched condition's ``color`` value, passed through verbatim.
        Either a named color string (including the literal ``"off"``) or
        a ``(r, g, b)`` tuple. The resolver does not convert RGB to any
        other form -- the output layer (T010) owns that.
    matched_condition:
        The :attr:`teamtrafficlight.config.Condition.name` of the matched
        condition, or ``None`` when the built-in fallback fired.
    is_fallback:
        ``True`` if and only if no user condition matched and the
        resolver returned the built-in :data:`BUILTIN_UNKNOWN_COLOR`.
        The orchestrator uses this to emit a one-line warning so a
        misconfigured user config is visible without grepping the bulb
        commands.
    """

    color: str | tuple[int, int, int]
    matched_condition: str | None
    is_fallback: bool


class ConditionResolver:
    """Pure resolver: ``(TeamsState, [Condition]) -> ResolvedColor``.

    The class wrapper mirrors the name used in ``plan.md`` section 5
    ("``ConditionResolver.resolve(...)``"). The resolver carries no
    state; instances are trivially reusable and thread-safe. A single
    shared instance per process is fine, but constructing a new one per
    call is equally cheap.
    """

    def resolve(
        self,
        state: TeamsState,
        conditions: Sequence[Condition],
    ) -> ResolvedColor:
        """Return the first matching condition's color, or the built-in blue.

        Algorithm (plan.md section 5):

        1. If ``state.teams_running`` is ``False``, the effective
           presence used for matching is forced to ``"Offline"``. The
           input :class:`TeamsState` is never mutated -- it is frozen
           and treated as immutable input.
        2. Walk ``conditions`` in the order supplied (which is file
           order, preserved by :mod:`tomllib`). A condition matches
           when all three of (presence, in_call, camera) match
           according to :meth:`_matches`.
        3. Return the first matching condition's color wrapped in a
           :class:`ResolvedColor` with ``is_fallback=False``.
        4. If nothing matches, return ``ResolvedColor(BUILTIN_UNKNOWN_COLOR,
           None, True)``. This is the safety net for configs that omit
           the catch-all row from ``spec.md`` section 7.
        """
        effective_presence = "Offline" if not state.teams_running else state.presence

        for cond in conditions:
            if self._matches(effective_presence, state, cond):
                return ResolvedColor(
                    color=cond.color,
                    matched_condition=cond.name,
                    is_fallback=False,
                )

        return ResolvedColor(
            color=BUILTIN_UNKNOWN_COLOR,
            matched_condition=None,
            is_fallback=True,
        )

    @staticmethod
    def _matches(
        effective_presence: str,
        state: TeamsState,
        cond: Condition,
    ) -> bool:
        """Return ``True`` if ``cond`` matches ``state`` (with override applied).

        All three axes must match:

        * ``cond.presence`` is ``"*"`` (wildcard) OR equals
          ``effective_presence`` exactly.
        * ``cond.in_call`` is ``"any"``, OR ``"yes"`` with
          ``state.in_call is True``, OR ``"no"`` with
          ``state.in_call is False``.
        * ``cond.camera`` is ``"any"``, OR ``"on"`` with
          ``state.camera_on is True``, OR ``"off"`` with
          ``state.camera_on is False``.

        The config loader already restricts ``in_call`` and ``camera``
        to the documented vocabularies, so this helper does not need
        to defend against malformed values.
        """
        if cond.presence != "*" and cond.presence != effective_presence:
            return False

        if cond.in_call != "any":
            wants_in_call = cond.in_call == "yes"
            if state.in_call is not wants_in_call:
                return False

        if cond.camera != "any":
            wants_camera_on = cond.camera == "on"
            if state.camera_on is not wants_camera_on:
                return False

        return True
