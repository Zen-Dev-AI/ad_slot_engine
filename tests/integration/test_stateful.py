"""Random sequences of operations, checked against a simple model."""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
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
    multiple,
    precondition,
    rule,
    run_state_machine_as_test,
)

from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import HoldView, SpotView
from ad_sales.platform.aio import new_event_loop
from ad_sales.platform.config import Settings
from tests.integration.world import World

CAPACITY = 60
WHO = st.sampled_from(["Ace", "Best", "Law"])
BREAKS = st.lists(st.integers(0, 2), min_size=1, max_size=3)


RIVALS = {"Ace": "Best", "Best": "Ace"}
RATES = {"Ace": 100, "Best": 200, "Law": 150}


@dataclass
class Live:
    who: str
    index: int  # of the break
    confirmed: bool = False


class BookingMachine(RuleBasedStateMachine):
    app_settings: Settings
    owner: psycopg.Connection

    held = Bundle("held")
    booked = Bundle("booked")
    offers = Bundle("offers")

    def __init__(self) -> None:
        super().__init__()
        self.runner = asyncio.Runner(loop_factory=new_event_loop)
        self.owner.execute("TRUNCATE stations, product_categories, advertisers CASCADE")
        self.owner.execute("TRUNCATE api_clients CASCADE")
        self.world = World(self.app_settings, self.owner)
        self.live: dict[UUID, Live] = {}
        self.bumped: dict[UUID, str] = {}  # preempted spots without an open offer

    @initialize()
    def set_up(self) -> None:
        self.breaks = [self.world.new_break(CAPACITY) for _ in range(3)]
        # Two competitors, and one advertiser in another category.
        self.lines = {
            "Ace": self.world.new_line("Ace", "cars", rate=RATES["Ace"]),
            "Best": self.world.new_line("Best", "cars", rate=RATES["Best"]),
            "Law": self.world.new_line("Law", "law", rate=RATES["Law"]),
        }

    def run_async[T](self, coroutine: Coroutine[Any, Any, T]) -> T:
        return self.runner.run(coroutine)

    def attempt[T](self, coroutine: Coroutine[Any, Any, T]) -> T | Code:
        try:
            return self.run_async(coroutine)
        except BookingError as exc:
            return exc.code

    def spots_in(self, index: int) -> list[Live]:
        return [s for s in self.live.values() if s.index == index]

    def expected_refusal(self, who: str, breaks: list[int]) -> set[Code]:
        reasons = set()
        for index in breaks:
            here = self.spots_in(index)
            if (len(here) + breaks.count(index)) * 30 > CAPACITY:
                reasons.add(Code.BREAK_FULL)
            if any(s.who == RIVALS.get(who) for s in here):
                reasons.add(Code.SEPARATION_CONFLICT)
        return reasons

    def add(self, who: str, spots: list[SpotView], *, confirmed: bool = False) -> None:
        for spot in spots:
            index = self.breaks.index(spot.break_id)
            self.live[spot.id] = Live(who, index, confirmed)

    def forget(self, hold: HoldView) -> None:
        for spot in hold.spots:
            self.live.pop(spot.id, None)

    @rule(target=held, who=WHO, breaks=BREAKS)
    def hold(self, who: str, breaks: list[int]) -> Any:
        allowed = self.expected_refusal(who, breaks)
        ids = [self.breaks[i] for i in breaks]
        result = self.attempt(self.world.hold(self.lines[who], *ids))
        if isinstance(result, Code):
            assert result in allowed
            return multiple()
        assert not allowed
        self.add(who, result.spots)
        return result

    @rule(target=booked, hold=consumes(held))
    def confirm(self, hold: Any) -> Any:
        self.run_async(self.world.booking.confirm_hold(self.world.caller, hold.id))
        for spot in hold.spots:
            self.live[spot.id].confirmed = True
        return hold

    @rule(hold=consumes(held))
    def release(self, hold: Any) -> None:
        self.run_async(self.world.booking.release_hold(self.world.caller, hold.id))
        self.forget(hold)

    @rule(hold=consumes(held), sweep=st.booleans())
    def expire(self, hold: Any, sweep: bool) -> None:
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
        for spot in hold.spots:
            result = self.attempt(
                self.world.booking.cancel_spot(self.world.caller, spot.id)
            )
            # It may have been bumped since.
            assert (result == Code.INVALID_STATE) == (spot.id not in self.live)
        self.forget(hold)

    def can_win(self, who: str, index: int) -> bool:
        here = self.spots_in(index)
        weaker = [s for s in here if s.confirmed and RATES[s.who] < RATES[who]]
        rivals = [s for s in here if s.who == RIVALS.get(who)]
        return (
            all(r in weaker for r in rivals)
            and (len(here) - len(weaker) + 1) * 30 <= CAPACITY
        )

    @rule(who=WHO, breaks=st.sets(st.integers(0, 2), min_size=1))
    def preempt(self, who: str, breaks: set[int]) -> None:
        possible = all(self.can_win(who, i) for i in breaks)
        ids = [self.breaks[i] for i in breaks]
        result = self.attempt(self.world.preempt(self.lines[who], *ids))
        if isinstance(result, Code):
            assert result == Code.PREEMPTION_NOT_POSSIBLE
            assert not possible
            return
        assert possible
        for spot in result.preempted:
            victim = self.live.pop(spot.id)
            assert victim.confirmed
            assert RATES[victim.who] < RATES[who]
            self.bumped[spot.id] = victim.who
        self.add(who, result.spots, confirmed=True)

    @precondition(lambda self: self.bumped)
    @rule(target=offers, data=st.data(), index=st.integers(0, 2))
    def offer(self, data: st.DataObject, index: int) -> Any:
        spot = data.draw(st.sampled_from(list(self.bumped)))
        who = self.bumped[spot]
        allowed = self.expected_refusal(who, [index])
        result = self.attempt(self.world.offer(spot, self.breaks[index]))
        if isinstance(result, Code):
            assert result in allowed
            return multiple()
        assert not allowed
        del self.bumped[spot]
        self.add(who, result.hold.spots)
        return result

    @rule(offer=consumes(offers))
    def accept(self, offer: Any) -> None:
        self.run_async(self.world.booking.accept_offer(self.world.caller, offer.id))
        for spot in offer.hold.spots:
            self.live[spot.id].confirmed = True

    @rule(offer=consumes(offers), late=st.booleans())
    def reject(self, offer: Any, late: bool) -> None:
        if late:
            self.world.expire(offer.hold.id)
        result = self.attempt(
            self.world.booking.reject_offer(self.world.caller, offer.id)
        )
        assert (result == Code.HOLD_EXPIRED) == late
        if late:  # its offer closes with the hold, once something frees it
            self.run_async(self.world.sweep())
        who = self.live[offer.hold.spots[0].id].who
        self.forget(offer.hold)
        self.bumped[offer.preempted_spot_id] = who

    @invariant()
    def database_agrees(self) -> None:
        self.run_async(self.world.assert_invariants())
        rows = self.world.sql(
            "SELECT id, status = 'confirmed' FROM spots WHERE status = 'confirmed'"
            " OR (status = 'held' AND hold_expires_at > now())"
        )
        assert dict(rows) == {i: s.confirmed for i, s in self.live.items()}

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
            stateful_step_count=30,
            deadline=None,
            suppress_health_check=list(HealthCheck),
        ),
    )


@pytest.fixture
def settings_for_machine(request: pytest.FixtureRequest) -> Settings:
    return request.getfixturevalue("settings")
