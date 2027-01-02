"""Tests for instruments sharing an adapter, if a command is aborted before its reply has arrived."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, override

import pytest

from prologix_gpib_async import AsyncPrologixGpibEthernetController, NotConnectedError, RqsMask
from prologix_gpib_async.ip_connection import _AsyncIPConnectionPool

from .fake_prologix import FakePrologix, run


class TwoInstruments(FakePrologix):
    """
    An adapter with two instruments. They reply with their address, but the first reply of address 1 is late.
    """

    delay = 0.4

    @override
    async def reply_to(self, line: bytes, writer: asyncio.StreamWriter) -> None:
        if line == b"++read eoi":
            address = next(entry for entry in reversed(self.lines) if entry.startswith(b"++addr"))
            if address == b"++addr 1":
                delay, self.delay = self.delay, 0
                await asyncio.sleep(delay)
            writer.write(address.removeprefix(b"++addr ") + b"\n")
        else:
            await super().reply_to(line, writer)


def _instrument(adapter: FakePrologix, pad: int) -> AsyncPrologixGpibEthernetController:
    """A read times out after 0.2 seconds"""
    return AsyncPrologixGpibEthernetController(
        "127.0.0.1", pad=pad, port=adapter.port, timeout=0.1, wait_delay=0.1, ethernet_timeout=0.1
    )


async def _cancelled_read(slow: AsyncPrologixGpibEthernetController) -> None:
    task = asyncio.create_task(slow.read())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _timed_out_read(slow: AsyncPrologixGpibEthernetController) -> None:
    with pytest.raises(TimeoutError):
        await slow.read()


@pytest.mark.parametrize("abort", [_cancelled_read, _timed_out_read])
def test_a_late_reply_is_not_read_by_another_instrument(
    abort: Callable[[AsyncPrologixGpibEthernetController], Coroutine[Any, Any, None]],
) -> None:
    """The instruments do not need to connect again, and the slow one can be read later on."""

    async def main() -> tuple[list[bytes], int]:
        async with TwoInstruments() as adapter:
            async with _instrument(adapter, pad=1) as slow, _instrument(adapter, pad=2) as fast:
                await abort(slow)
                replies = [await fast.read()]
                await asyncio.sleep(0.4)  # The late reply would have arrived by now
                replies.append(await fast.read())
                replies.append(await slow.read())
            return replies, adapter.connections

    assert run(main()) == ([b"2\n", b"2\n", b"1\n"], 2)


def test_an_instrument_waiting_for_the_adapter_gets_its_own_reply() -> None:
    """The second instrument is already waiting for its turn, when the read of the first one is cancelled."""

    async def main() -> bytes:
        async with TwoInstruments() as adapter:
            async with _instrument(adapter, pad=1) as slow, _instrument(adapter, pad=2) as fast:
                slow_read = asyncio.create_task(slow.read())
                await asyncio.sleep(0.05)
                fast_read = asyncio.create_task(fast.read())
                await asyncio.sleep(0.05)
                slow_read.cancel()
                return await fast_read

    assert run(main()) == b"2\n"


def test_the_configuration_is_sent_again_after_an_aborted_command() -> None:
    """A timed out wait() is aborted while polling the adapter. The next command needs no connect()."""

    async def main() -> list[bytes]:
        async with FakePrologix({b"++ver": b"Prologix\r\n"}) as adapter:  # Never answers ++srq
            async with _instrument(adapter, pad=5) as gpib:
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.1):
                        await gpib.wait(RqsMask.RQS.value)
                adapter.lines.clear()
                await gpib.write(b"*RST")
                assert await gpib.version() == "Prologix"
                return list(adapter.lines)

    lines = run(main())
    assert lines[0] == b"++savecfg 0"
    assert b"++addr 5" in lines
    assert lines[-2:] == [b"*RST", b"++ver"]


def test_a_write_cancelled_while_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    """The command may already be on its way to the adapter, so its reply must be discarded as well."""

    async def main() -> tuple[bytes, int]:
        async with TwoInstruments() as adapter:
            async with _instrument(adapter, pad=1) as slow, _instrument(adapter, pad=2) as fast:
                await slow.write(b"*RST")  # Select the instrument, so that the read sends a single command
                with monkeypatch.context() as patch:
                    patch.setattr(asyncio.StreamWriter, "drain", lambda _: asyncio.sleep(10))
                    await _cancelled_read(slow)
                return await fast.read(), adapter.connections

    assert run(main()) == (b"2\n", 2)


def test_the_adapter_is_gone_after_an_aborted_command() -> None:
    """If connecting again fails, the command fails with a ConnectionError, and later ones try it again."""

    async def main() -> None:
        adapter = FakePrologix()
        async with adapter:
            gpib = _instrument(adapter, pad=5)
            await gpib.connect()
            await _cancelled_read(gpib)
        for _ in range(2):
            with pytest.raises(ConnectionError):
                await gpib.write(b"*RST")
        await gpib.disconnect()
        assert not _AsyncIPConnectionPool._connections  # pylint: disable=protected-access

    run(main())


def test_a_lost_connection_stays_closed_if_the_read_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The clients must connect again after the host closed the connection."""

    async def main() -> None:
        async with FakePrologix() as adapter:
            async with _instrument(adapter, pad=5) as gpib:
                await gpib.write(b"*RST")
                task = asyncio.create_task(gpib.read())
                await asyncio.sleep(0.1)
                # Cancel the read, while it is closing the connection
                with monkeypatch.context() as patch:
                    patch.setattr(asyncio.StreamWriter, "drain", lambda _: asyncio.sleep(10))
                    adapter.drop_connections()
                    await asyncio.sleep(0.1)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                with pytest.raises(NotConnectedError):
                    await gpib.write(b"*RST")

    run(main())
