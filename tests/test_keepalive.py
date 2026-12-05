"""
Tests of the detection of an adapter, that vanished without closing the connection. The operating system does it with
TCP keepalive. If it does not support it, the connection probes the adapter itself.
"""

import asyncio
import errno
import socket
from typing import Any

import pytest

from prologix_gpib_async import AsyncPrologixGpibEthernetController, AsyncPrologixGpibEthernetDevice
from prologix_gpib_async.ip_connection import (
    DEFAULT_KEEPALIVE_COUNT,
    DEFAULT_KEEPALIVE_IDLE,
    DEFAULT_KEEPALIVE_INTERVAL,
    AsyncSharedIPConnection,
    ConnectionLostError,
    NotConnectedError,
    _AsyncIPConnection,
    _AsyncIPConnectionPool,
    _AsyncPooledIPConnection,
    enable_tcp_keepalive,
)

from .fake_prologix import FakePrologix, run

HOST = "127.0.0.1"
VERSION = b"Prologix GPIB-ETHERNET Version 1.6.6.0\r\n"


def pooled(port: int) -> _AsyncPooledIPConnection:
    """The connection shared by the clients of the adapter"""
    return _AsyncIPConnectionPool._connections[(HOST, port)]  # pylint: disable=protected-access


def probe_of(port: int) -> asyncio.Task[None] | None:
    """The task, that probes the adapter"""
    probe: asyncio.Task[None] | None = getattr(pooled(port), "_AsyncPooledIPConnection__probe")
    return probe


def options_of(port: int) -> tuple[int, int, int, int, int]:
    """The keepalive options of the socket of the connection to the adapter"""
    writer: asyncio.StreamWriter = getattr(pooled(port), "_AsyncIPConnection__writer")
    sock = writer.get_extra_info("socket")
    return (
        sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE),
        sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE),
        sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL),
        sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT),
        sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT),
    )


def controller(port: int, **settings: Any) -> AsyncPrologixGpibEthernetController:
    """A GPIB controller with short timeouts"""
    return AsyncPrologixGpibEthernetController(HOST, port=port, pad=22, timeout=0.5, ethernet_timeout=0.5, **settings)


async def until(condition: Any) -> None:
    """Wait until a condition is met, that is fulfilled by a task in the background."""
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.001)


@pytest.fixture(name="unsupported")
def unsupported_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """An operating system, that cannot set the timings of TCP keepalive."""
    for name in (
        "TCP_KEEPIDLE",
        "TCP_KEEPALIVE",
        "TCP_KEEPINTVL",
        "TCP_KEEPCNT",
        "TCP_USER_TIMEOUT",
        "SIO_KEEPALIVE_VALS",
    ):
        monkeypatch.delattr(socket, name, raising=False)


class FakeSocket:  # pylint: disable=too-few-public-methods
    """Records the options, that are set."""

    def __init__(self, failing: tuple[int, ...] = ()) -> None:
        self.options: dict[tuple[int, int], int] = {}
        self.failing = failing

    def setsockopt(self, level: int, option: int, value: int) -> None:
        """Set an option, or fail, if it is not supported"""
        if option in self.failing:
            raise OSError(errno.ENOPROTOOPT, "Protocol not available")
        self.options[level, option] = value


# ----------------------------------------------------------------------------------------------------------------------
# TCP keepalive of the operating system
# ----------------------------------------------------------------------------------------------------------------------
@pytest.mark.skipif(not hasattr(socket, "TCP_KEEPIDLE"), reason="Linux only")
def test_keepalive_is_enabled_on_the_socket() -> None:
    """The options are set on the socket of the connection. Without other settings, the defaults are used."""

    async def main(**settings: Any) -> tuple[tuple[int, int, int, int, int], bool]:
        async with FakePrologix() as adapter:
            async with controller(adapter.port, **settings):
                return options_of(adapter.port), pooled(adapter.port).keepalive_configured

    assert (DEFAULT_KEEPALIVE_IDLE, DEFAULT_KEEPALIVE_INTERVAL, DEFAULT_KEEPALIVE_COUNT) == (10, 5, 3)
    assert run(main()) == ((1, 10, 5, 3, 25000), True)
    assert run(main(keepalive_idle=30, keepalive_interval=2.4, keepalive_count=7)) == ((1, 30, 2, 7, 44000), True)


@pytest.mark.skipif(not hasattr(socket, "TCP_KEEPIDLE"), reason="Linux only")
def test_the_adapter_is_not_probed_if_the_operating_system_supports_keepalive() -> None:
    """The operating system takes care of the connection, so no commands are sent."""

    async def main() -> tuple[list[bytes], asyncio.Task[None] | None]:
        async with FakePrologix({b"++ver": VERSION}) as adapter:
            async with controller(adapter.port, keepalive_idle=0.01):
                await asyncio.sleep(0.1)
                return adapter.lines, probe_of(adapter.port)

    lines, probe = run(main())
    assert b"++ver" not in lines
    assert probe is None


def test_keepalive_on_linux(monkeypatch: pytest.MonkeyPatch, unsupported: None) -> None:
    """The operating system takes whole seconds. They are at least one second."""
    del unsupported
    monkeypatch.setattr(socket, "TCP_KEEPIDLE", 4, raising=False)
    monkeypatch.setattr(socket, "TCP_KEEPINTVL", 5, raising=False)
    monkeypatch.setattr(socket, "TCP_KEEPCNT", 6, raising=False)
    monkeypatch.setattr(socket, "TCP_USER_TIMEOUT", 18, raising=False)
    sock = FakeSocket()
    assert enable_tcp_keepalive(sock, 0.2, 1.6, 0)
    assert sock.options == {
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE): 1,
        (socket.IPPROTO_TCP, 4): 1,
        (socket.IPPROTO_TCP, 5): 2,
        (socket.IPPROTO_TCP, 6): 1,
        # The data may stay unacknowledged as long as keepalive waits, in milliseconds of the rounded values
        (socket.IPPROTO_TCP, 18): 3000,
    }


def test_keepalive_on_macos(monkeypatch: pytest.MonkeyPatch, unsupported: None) -> None:
    """
    macOS calls the idle time TCP_KEEPALIVE. It has no TCP_USER_TIMEOUT, so data, that is not acknowledged, would be
    retransmitted for minutes. The probe of the application must detect it, so keepalive does not count as configured.
    """
    del unsupported
    monkeypatch.setattr(socket, "TCP_KEEPALIVE", 0x10, raising=False)
    monkeypatch.setattr(socket, "TCP_KEEPINTVL", 0x101, raising=False)
    monkeypatch.setattr(socket, "TCP_KEEPCNT", 0x102, raising=False)
    sock = FakeSocket()
    assert not enable_tcp_keepalive(sock, 10, 5, 3)
    assert sock.options == {
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE): 1,
        (socket.IPPROTO_TCP, 0x10): 10,
        (socket.IPPROTO_TCP, 0x101): 5,
        (socket.IPPROTO_TCP, 0x102): 3,
    }


def test_keepalive_cannot_be_enabled() -> None:
    """Nothing else is tried, if the socket does not support keepalive at all."""
    sock = FakeSocket(failing=(socket.SO_KEEPALIVE,))
    assert not enable_tcp_keepalive(sock, 10, 5, 3)
    assert not sock.options


def test_an_option_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The keepalive is enabled, but the operating system does not detect a dead peer in time."""
    monkeypatch.setattr(socket, "TCP_KEEPCNT", 0x102, raising=False)
    monkeypatch.delattr(socket, "SIO_KEEPALIVE_VALS", raising=False)
    sock = FakeSocket(failing=(0x102,))
    assert not enable_tcp_keepalive(sock, 10, 5, 3)
    assert sock.options[socket.SOL_SOCKET, socket.SO_KEEPALIVE] == 1


@pytest.mark.parametrize("error", [None, OSError(errno.EINVAL, "Invalid argument")])
def test_keepalive_on_old_windows(monkeypatch: pytest.MonkeyPatch, unsupported: None, error: OSError | None) -> None:
    """
    Windows before Windows 10 version 1709 sets the idle time and the interval in milliseconds with an ioctl. The number
    of probes cannot be set, so the connection probes the host as well. The socket of the connection is not closed.
    """
    del unsupported
    calls: list[tuple[int, Any]] = []
    detached: list[bool] = []
    real_detach = socket.socket.detach

    def ioctl(_sock: socket.socket, control: int, values: Any) -> None:
        calls.append((control, values))
        if error is not None:
            raise error

    def detach(sock: socket.socket) -> int:
        detached.append(True)
        return real_detach(sock)

    monkeypatch.setattr(socket, "SIO_KEEPALIVE_VALS", 0x98000004, raising=False)
    monkeypatch.setattr(socket.socket, "ioctl", ioctl, raising=False)
    monkeypatch.setattr(socket.socket, "detach", detach)
    with socket.socket() as sock:
        assert not enable_tcp_keepalive(sock, 10, 5.5, 3)
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
    assert calls == [(0x98000004, (1, 10000, 5500))]
    assert detached == [True]


def test_a_connection_without_a_socket_is_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transport, that does not expose its socket, cannot be configured."""
    get_extra_info = asyncio.StreamWriter.get_extra_info

    def without_socket(writer: asyncio.StreamWriter, name: str, default: Any = None) -> Any:
        return None if name == "socket" else get_extra_info(writer, name, default)

    monkeypatch.setattr(asyncio.StreamWriter, "get_extra_info", without_socket)

    async def main() -> bool:
        async with FakePrologix() as adapter:
            async with _AsyncIPConnection(HOST, adapter.port) as connection:
                return connection.keepalive_configured

    assert run(main()) is False


def test_a_connection_timed_out_by_the_operating_system_is_lost() -> None:
    """
    TCP keepalive fails the socket with ETIMEDOUT. asyncio passes the error to the reader. It is not a timeout of the
    read, the connection is lost, as if the adapter had closed it.
    """

    async def main() -> bool:
        async with FakePrologix() as adapter:
            connection = _AsyncIPConnection(HOST, adapter.port)
            await connection.connect()
            reader: asyncio.StreamReader = getattr(connection, "_AsyncIPConnection__reader")
            reader.set_exception(TimeoutError(errno.ETIMEDOUT, "Connection timed out"))
            with pytest.raises(ConnectionLostError, match="did not reply"):
                await connection.read(eol_character=b"\n")
            return connection.is_connected

    assert run(main()) is False


# ----------------------------------------------------------------------------------------------------------------------
# The connection probes the adapter, if the operating system cannot
# ----------------------------------------------------------------------------------------------------------------------
def test_an_idle_adapter_is_probed(unsupported: None) -> None:
    """
    The adapter is asked for its version, which it answers itself without using the GPIB bus. The connection stays
    open and the controller keeps working.
    """
    del unsupported

    async def main() -> tuple[list[bytes], str, bool]:
        async with FakePrologix({b"++ver": VERSION}) as adapter:
            async with controller(adapter.port, keepalive_idle=0.01) as gpib:
                await until(lambda: adapter.lines.count(b"++ver") >= 3)
                return adapter.lines, await gpib.version(), pooled(adapter.port).keepalive_configured

    lines, version, configured = run(main())
    assert not configured
    # Only the commands to configure the adapter are sent before the probes
    assert all(line == b"++ver" for line in lines[lines.index(b"++ver") :])
    assert version == VERSION[:-2].decode()


def test_an_adapter_that_is_used_is_not_probed(unsupported: None) -> None:
    """The adapter is only probed, once it is quiet."""
    del unsupported

    async def main() -> list[bytes]:
        async with FakePrologix({b"++ver": VERSION, b"++srq": b"0\r\n"}) as adapter:
            async with controller(adapter.port, keepalive_idle=0.2) as gpib:
                for _ in range(20):
                    await gpib.test_srq()
                    await asyncio.sleep(0.02)
                assert b"++ver" not in adapter.lines
                await until(lambda: b"++ver" in adapter.lines)
                return adapter.lines

    lines = run(main())
    assert lines.count(b"++srq") == 20


def test_the_probe_waits_for_the_lock(unsupported: None) -> None:
    """
    The probe never interleaves with the commands of a GPIB device. If the adapter was used while the probe waited for
    the lock, it is not probed.
    """
    del unsupported

    async def main() -> list[bytes]:
        async with FakePrologix({b"++ver": VERSION}) as adapter:
            async with controller(adapter.port, keepalive_idle=0.1) as gpib:
                connection = pooled(adapter.port)
                async with connection.meta["lock"]:
                    await asyncio.sleep(0.15)  # The probe is waiting for the lock now
                    await connection.write(b"++ifc\n")  # Someone else used the adapter
                    await asyncio.sleep(0.05)
                    assert b"++ver" not in adapter.lines
                await asyncio.sleep(0.05)
                assert b"++ver" not in adapter.lines  # The adapter was used 0.05 s ago
                async with connection.meta["lock"]:
                    await asyncio.sleep(0.15)  # The adapter is idle and the probe is waiting for the lock
                await until(lambda: b"++ver" in adapter.lines)
                await gpib.disconnect()
                return adapter.lines

    lines = run(main())
    assert lines.index(b"++ifc") < lines.index(b"++ver")


@pytest.mark.parametrize("setting", ["read after write", "device mode", "no controller"])
def test_the_adapter_is_not_probed_if_it_might_send_data_on_its_own(unsupported: None, setting: str) -> None:
    """
    If the adapter addresses the instrument to talk after each write, or if it is a device on the bus, data might
    arrive at any time. The probe could swallow it, so the adapter is not probed. Neither is it probed, if no controller
    manages the state of the adapter.
    """
    del unsupported

    async def main() -> list[bytes]:
        async with FakePrologix({b"++ver": VERSION}) as adapter:
            if setting == "device mode":
                async with AsyncPrologixGpibEthernetDevice(HOST, pad=22, port=adapter.port, keepalive_idle=0.01):
                    await asyncio.sleep(0.1)
            elif setting == "no controller":
                async with AsyncSharedIPConnection(HOST, adapter.port, keepalive_idle=0.01):
                    await asyncio.sleep(0.1)
            else:
                async with controller(adapter.port, keepalive_idle=0.01) as gpib:
                    await gpib.set_read_after_write(True)
                    await asyncio.sleep(0.1)
                    assert b"++ver" not in adapter.lines
                    await gpib.set_read_after_write(False)  # The state is checked again
                    await until(lambda: b"++ver" in adapter.lines)
                    adapter.lines.clear()
            return adapter.lines

    assert b"++ver" not in run(main())


def test_a_dead_adapter_is_detected_by_the_probe(unsupported: None, caplog: pytest.LogCaptureFixture) -> None:
    """
    The adapter does not answer the probe within `keepalive_interval` * `keepalive_count`. The connection is closed,
    the next command fails, and the controller can connect again.
    """
    del unsupported

    async def main() -> bool:
        async with FakePrologix({b"++ver": None}) as adapter:  # It does not answer, like an adapter that is gone
            gpib = controller(adapter.port, keepalive_idle=0.05, keepalive_interval=0.01, keepalive_count=3)
            async with gpib:
                await until(lambda: not pooled(adapter.port).is_connected)
                with pytest.raises(NotConnectedError):
                    await gpib.write(b"*IDN?")
                probe = probe_of(adapter.port)
                assert probe is None or probe.done()
                await gpib.connect()
                return pooled(adapter.port).is_connected

    assert run(main()) is True
    assert "did not answer the probe" in caplog.text


def test_the_probe_stops_if_the_adapter_closes_the_connection(unsupported: None) -> None:
    """The probe is answered by closing the connection. The read has closed the connection already."""
    del unsupported

    async def main() -> asyncio.Task[None] | None:
        async with FakePrologix() as adapter:
            async with controller(adapter.port, keepalive_idle=0.05) as gpib:
                probe = probe_of(adapter.port)
                await until(lambda: b"++ver" in adapter.lines)
                adapter.drop_connections()
                assert probe is not None
                await asyncio.wait_for(probe, 1)
                assert not pooled(adapter.port).is_connected
                await gpib.connect()
                return probe

    probe = run(main())
    assert probe is not None and not probe.cancelled()


def test_the_probe_ends_with_the_connection(unsupported: None) -> None:
    """The socket failed, while the probe was waiting. It is not probed any more."""
    del unsupported

    async def main() -> list[bytes]:
        async with FakePrologix({b"++ver": VERSION}) as adapter:
            async with controller(adapter.port, keepalive_idle=0.1):
                probe = probe_of(adapter.port)
                writer: asyncio.StreamWriter = getattr(pooled(adapter.port), "_AsyncIPConnection__writer")
                writer.transport.abort()
                assert probe is not None
                await asyncio.wait_for(probe, 1)
                return adapter.lines

    assert b"++ver" not in run(main())


def test_the_probe_is_cancelled_when_disconnecting(unsupported: None) -> None:
    """No task is left behind."""
    del unsupported

    async def main() -> asyncio.Task[None] | None:
        async with FakePrologix() as adapter:
            async with controller(adapter.port) as gpib:
                probe = probe_of(adapter.port)
                await gpib.disconnect()
                return probe

    probe = run(main())
    assert probe is not None and probe.cancelled()
