"""Random sequences of operations, checked against a simple model."""

import asyncio
from collections import defaultdict
from collections.abc import Coroutine
from typing import Any
from uuid import UUID

import psycopg
import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    consumes,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)

from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.platform.aio import new_event_loop
from ad_sales.platform.config import Settings
from tests.integration.world import World

CAPACITY = 60
BREAKS = st.lists(st.integers(0, 2), min_size=1, max_size=3)


class BookingMachine(RuleBasedStateMachine):
    app_settings: Settings
    owner: psycopg.Connection

    held = Bundle("held")
    booked = Bundle("booked")

    def __init__(self) -> None:
        super().__init__()
        self.runner = asyncio.Runner(loop_factory=new_event_loop)
        self.owner.execute("TRUNCATE stations, product_categories, advertisers CASCADE")
        self.owner.execute("TRUNCATE api_clients CASCADE")
        self.world = World(self.app_settings, self.owner)
        # Break -> live spots as (advertiser, spot id).
        self.live: dict[int, list[tuple[str, UUID]]] = defaultdict(list)

    @initialize()
    def set_up(self) -> None:
        self.breaks = [self.world.new_break(CAPACITY) for _ in range(3)]
        # Two competitors, and one advertiser in another category.
        self.lines = {
            "Ace": self.world.new_line("Ace", "cars"),
            "Best": self.world.new_line("Best", "cars"),
            "Law": self.world.new_line("Law", "law"),
        }

    def run_async[T](self, coroutine: Coroutine[Any, Any, T]) -> T:
        return self.runner.run(coroutine)

    def attempt[T](self, coroutine: Coroutine[Any, Any, T]) -> T | Code:
        try:
            return self.run_async(coroutine)
        except BookingError as exc:
            return exc.code

    def expected_refusal(self, who: str, breaks: list[int]) -> set[Code]:
        reasons = set()
        rival = {"Ace": "Best", "Best": "Ace"}.get(who)
        for index in breaks:
            if (len(self.live[index]) + breaks.count(index)) * 30 > CAPACITY:
                reasons.add(Code.BREAK_FULL)
            if any(owner == rival for owner, _ in self.live[index]):
                reasons.add(Code.SEPARATION_CONFLICT)
        return reasons

    @rule(target=held, who=st.sampled_from(["Ace", "Best", "Law"]), breaks=BREAKS)
    def hold(self, who: str, breaks: list[int]) -> Any:
        allowed = self.expected_refusal(who, breaks)
        ids = [self.breaks[i] for i in breaks]
        result = self.attempt(self.world.hold(self.lines[who], *ids))
        if isinstance(result, Code):
            assert result in allowed
            return None
        assert not allowed
        for spot in result.spots:
            self.live[self.breaks.index(spot.break_id)].append((who, spot.id))
        return result

    def forget(self, hold: Any) -> None:
        gone = {s.id for s in hold.spots}
        for index in self.live:
            self.live[index] = [s for s in self.live[index] if s[1] not in gone]

    @rule(target=booked, hold=consumes(held))
    def confirm(self, hold: Any) -> Any:
        if hold is None:
            return None
        result = self.attempt(
            self.world.booking.confirm_hold(self.world.caller, hold.id)
        )
        assert not isinstance(result, Code)
        return result

    @rule(hold=consumes(held))
    def release(self, hold: Any) -> None:
        if hold is not None:
            self.run_async(self.world.booking.release_hold(self.world.caller, hold.id))
            self.forget(hold)

    @rule(hold=consumes(held), sweep=st.booleans())
    def expire(self, hold: Any, sweep: bool) -> None:
        if hold is None:
            return
        self.world.expire(hold.id)
        if sweep:
            self.run_async(self.world.sweep())
        code = self.attempt(self.world.booking.confirm_hold(self.world.caller, hold.id))
        assert code == Code.HOLD_EXPIRED
        # Without a sweep the seconds are still counted, but no booking sees
        # them: it reclaims them first. So the model forgets them either way.
        self.forget(hold)

    @rule(hold=consumes(booked))
    def cancel(self, hold: Any) -> None:
        if hold is not None:
            for spot in hold.spots:
                self.run_async(
                    self.world.booking.cancel_spot(self.world.caller, spot.id)
                )
            self.forget(hold)

    @invariant()
    def database_agrees(self) -> None:
        self.run_async(self.world.assert_invariants())
        live = self.world.sql(
            "SELECT id FROM spots WHERE status = 'confirmed'"
            " OR (status = 'held' AND hold_expires_at > now())"
        )
        assert set(live) == {spot for spots in self.live.values() for _, spot in spots}

    def teardown(self) -> None:
        self.run_async(self.world.engine.dispose())
        self.runner.close()


def test_random_operations(
    settings_for_machine: Settings, owner: psycopg.Connection
) -> None:
    machine = type(
        "Machine",
        (BookingMachine,),
        {"app_settings": settings_for_machine, "owner": owner},
    )
    run_state_machine_as_test(
        machine,
        settings=settings(
            max_examples=25,
            stateful_step_count=25,
            deadline=None,
            suppress_health_check=list(HealthCheck),
        ),
    )


@pytest.fixture
def settings_for_machine(request: pytest.FixtureRequest) -> Settings:
    return request.getfixturevalue("settings")
