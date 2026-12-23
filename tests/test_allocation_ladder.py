"""Falling through a ladder of accelerators, and waiting for one to become free."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from colabctl.allocation import allocate_first
from colabctl.errors import (
    AcceleratorUnavailableError,
    CapacityUnavailableError,
    TooManyAssignmentsError,
)
from colabctl.models import Accelerator, MachineShape, RuntimeSpec, SessionInfo
from colabctl.sdk.client import ColabClient, build_specs
from conftest import FakeTransport

A100, L4, T4 = Accelerator.A100, Accelerator.L4, Accelerator.T4


class Stock(FakeTransport):
    """``answer(accelerator, seconds elapsed)`` returns an error to refuse with, or None."""

    def __init__(self, answer: Callable[[Accelerator, float], Exception | None]) -> None:
        super().__init__()
        self.answer = answer
        self.now = 0.0
        self.asked: list[Accelerator] = []
        self.pauses: list[float] = []

    async def allocate(self, spec: RuntimeSpec) -> SessionInfo:
        self.asked.append(spec.accelerator)
        refusal = self.answer(spec.accelerator, self.now)
        if refusal is not None:
            raise refusal
        return await super().allocate(spec)

    async def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds

    async def get(self, *ladder: Accelerator, wait: float | None = None) -> SessionInfo:
        self.said: list[str] = []
        return await allocate_first(
            self,
            build_specs(list(ladder)),
            wait=wait,
            on_progress=self.said.append,
            sleep=self.sleep,
            clock=lambda: self.now,
            jitter=lambda: 1.0,
        )


def _busy(acc: Accelerator) -> CapacityUnavailableError:
    return CapacityUnavailableError(f"no {acc.value}")


async def test_out_of_stock_moves_down_the_ladder() -> None:
    stock = Stock(lambda acc, t: _busy(acc) if acc is not T4 else None)
    assert (await stock.get(A100, L4, T4)).accelerator is T4
    assert stock.asked == [A100, L4, T4]
    assert len(stock.said) == 2


async def test_waits_until_something_is_free() -> None:
    stock = Stock(lambda acc, t: None if acc is A100 and t > 200 else _busy(acc))
    assert (await stock.get(A100, L4, wait=1800)).accelerator is A100
    assert stock.pauses == [30, 45, 67.5, 101.25]  # patient, growing pauses


async def test_gives_up_when_the_time_is_over() -> None:
    stock = Stock(lambda acc, t: _busy(acc))
    with pytest.raises(CapacityUnavailableError, match=r"A100 or L4.*after waiting 10 min"):
        await stock.get(A100, L4, wait=600)
    assert stock.now == 600  # used all of it, and no more
    assert max(stock.pauses) <= 120


async def test_does_not_wait_for_hardware_the_account_cannot_have() -> None:
    stock = Stock(lambda acc, t: AcceleratorUnavailableError("not on this plan"))
    with pytest.raises(AcceleratorUnavailableError):
        await stock.get(A100, L4, wait=1800)
    assert stock.pauses == []


async def test_ineligible_hardware_is_asked_for_only_once() -> None:
    def answer(acc: Accelerator, t: float) -> Exception | None:
        if acc is A100:
            return AcceleratorUnavailableError("not on this plan")
        return None if t > 50 else _busy(acc)

    stock = Stock(answer)
    assert (await stock.get(A100, L4, wait=1800)).accelerator is L4
    assert stock.asked.count(A100) == 1


async def test_a_session_limit_ends_it_at_once() -> None:
    stock = Stock(lambda acc, t: TooManyAssignmentsError("limit"))
    with pytest.raises(TooManyAssignmentsError):
        await stock.get(A100, T4, wait=1800)
    assert stock.asked == [A100]


async def test_a_single_choice_keeps_the_original_message() -> None:
    stock = Stock(lambda acc, t: _busy(acc))
    with pytest.raises(CapacityUnavailableError, match=r"^no A100$"):
        await stock.get(A100)


def test_high_memory_applies_only_where_colab_offers_it() -> None:
    said: list[str] = []
    specs = build_specs([A100, L4, T4], high_mem=True, say=said.append)
    assert [s.machine_shape for s in specs] == [
        MachineShape.HIGH_RAM,
        MachineShape.STANDARD,
        MachineShape.HIGH_RAM,
    ]
    assert len(said) == 1 and "L4" in said[0]


async def test_cpu_is_an_accelerator_choice() -> None:
    session = await ColabClient(transport=FakeTransport()).allocate(gpu="cpu")
    assert session.info is not None and session.info.accelerator is Accelerator.NONE
