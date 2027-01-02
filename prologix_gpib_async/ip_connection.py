"""
This module provides the two classes AsyncIPConnection() and AsyncSharedIPConnection(). The shared
version uses a connection pool to reduce the number of individual connections made to the host. This
is useful for embedded devices, that can only manage a limited number of connections like the prologix adapters.
"""

from __future__ import annotations

import asyncio
import errno  # The error numbers can be found in /usr/include/asm-generic/errno.h
import logging
import socket
from asyncio import StreamWriter
from types import TracebackType
from typing import Any, Self, override


class NotConnectedError(ConnectionError):
    """
    Raised whenever the connection is not connected and there is a read or write attempt.
    """


class ConnectionLostError(ConnectionError):
    """
    Raised if the connection is terminated during a read or write.
    """


class NetworkError(ConnectionError):
    """
    Raised if the client is not reachable
    """


DEFAULT_WAIT_TIMEOUT = 1  # in seconds
DEFAULT_KEEPALIVE_IDLE = 10.0  # in seconds, the time without data, before the first keepalive probe is sent
DEFAULT_KEEPALIVE_INTERVAL = 5.0  # in seconds, the time between two unanswered keepalive probes
DEFAULT_KEEPALIVE_COUNT = 3  # The number of unanswered keepalive probes, after which the connection is dead


def enable_tcp_keepalive(sock: Any, idle: float, interval: float, count: int) -> bool:
    """
    Enable TCP keepalive on a socket, so that the operating system detects a host that vanished without closing the
    connection, e.g. after a power loss or if the cable was pulled. Without it, an idle connection looks healthy
    forever. The connection is declared dead after `idle` + `count` * `interval` seconds without an answer and the
    socket fails with ETIMEDOUT.

    Keepalive only probes an idle connection. If data was sent, but is not acknowledged, because the host vanished in
    the meantime, the operating system retransmits it instead, for about 15 minutes on Linux. TCP_USER_TIMEOUT limits
    the time data may remain unacknowledged to the same `idle` + `count` * `interval` seconds. On Linux, it also
    decides when keepalive gives up, once it is set, so both give up at the same time. It also applies to a host that
    accepts no more data, because it stopped reading.

    Parameters
    ----------
    sock: socket.socket or asyncio.trsock.TransportSocket
        The socket of the connection
    idle: float
        The time in seconds without data, before the first probe is sent
    interval: float
        The time in seconds between two unanswered probes
    count: int
        The number of unanswered probes, after which the connection is dead

    Returns
    -------
    bool
        True, if keepalive was enabled and the idle time, the interval, the count and the user timeout were all set.
        If False, the operating system does not detect a dead peer in time on its own, whether the connection is idle
        or not.
    """
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return False
    # macOS calls the idle time TCP_KEEPALIVE. The values are whole seconds, the user timeout is in milliseconds.
    idle_seconds, interval_seconds, count = max(1, round(idle)), max(1, round(interval)), max(1, count)
    options = (
        (getattr(socket, "TCP_KEEPIDLE", getattr(socket, "TCP_KEEPALIVE", None)), idle_seconds),
        (getattr(socket, "TCP_KEEPINTVL", None), interval_seconds),
        (getattr(socket, "TCP_KEEPCNT", None), count),
        # Only available on Linux. Without it, unacknowledged data is only detected by the probe of the application.
        (getattr(socket, "TCP_USER_TIMEOUT", None), (idle_seconds + interval_seconds * count) * 1000),
    )
    configured = True
    for option, value in options:
        try:
            if option is None:
                raise OSError("Not supported by the operating system")
            sock.setsockopt(socket.IPPROTO_TCP, option, value)
        except OSError:
            configured = False
    if not configured and hasattr(socket, "SIO_KEEPALIVE_VALS"):
        # Windows before Windows 10 version 1709 only sets the idle time and the interval, in milliseconds, with an
        # ioctl. The number of probes is fixed by the operating system, so it does not count as configured. The
        # TransportSocket of asyncio does not offer ioctl(), so it is called on a socket object, that shares the handle.
        raw_socket = socket.socket(fileno=sock.fileno())
        try:
            raw_socket.ioctl(  # type: ignore[attr-defined]  # Only available on Windows
                socket.SIO_KEEPALIVE_VALS, (1, round(idle * 1000), round(interval * 1000))
            )
        except OSError:
            pass
        finally:
            raw_socket.detach()  # Do not close the socket of the connection
    return configured


class _AsyncIPConnectionPool:
    """
    An IP connection pool. This pool can be used to share connection between different device
    instances. This is important for small embedded devices, that do not have the resources to
    handle many connections.
    """

    _connections: dict[tuple[str, int], _AsyncPooledIPConnection] = {}

    @classmethod
    async def connect(  # pylint: disable=too-many-arguments  # The keepalive settings are keyword-only
        cls,
        hostname: str,
        port: int,
        timeout: float,
        client: AsyncSharedIPConnection,
        *,
        keepalive: tuple[float, float, int] = (
            DEFAULT_KEEPALIVE_IDLE,
            DEFAULT_KEEPALIVE_INTERVAL,
            DEFAULT_KEEPALIVE_COUNT,
        ),
    ) -> _AsyncPooledIPConnection:
        """
        Either returns a new connection or if the hostname/port combination is known, returns
        an existing connection.
        For example localhost and 127.0.0.1 will not be shared, because localhost might either map
        to ::1 or 127.0.0.1

        Parameters
        ----------
        hostname: str
            hostname of the connection
        port: int
            port of the connection
        timeout: float
            timeout of all operation in seconds.
        client: AsyncSharedIPConnection
            the shared ip connection
        keepalive: tuple of float, float and int
            The keepalive idle time, interval and count of a new connection, see `_AsyncIPConnection`
        """
        try:
            if (hostname, port) not in cls._connections:
                # Create a new connection
                idle, interval, count = keepalive
                cls._connections[(hostname, port)] = _AsyncPooledIPConnection(
                    hostname=hostname,
                    port=port,
                    timeout=timeout,
                    keepalive_idle=idle,
                    keepalive_interval=interval,
                    keepalive_count=count,
                )

            await cls._connections[(hostname, port)].connect_client(client)

            return cls._connections[(hostname, port)]
        except Exception:
            # If there is *any* error remove the connection from the pool,
            # unless other clients are still trying to connect
            if (hostname, port) in cls._connections and not cls._connections[(hostname, port)].has_clients:
                del cls._connections[(hostname, port)]
            # then pass on the error
            raise

    @classmethod
    async def disconnect(cls, hostname: str, port: int, client: AsyncSharedIPConnection) -> None:
        """
        Removes the client from the list of connected clients. This will disconnect
        the connection if it is the last client.

        Parameters
        ----------
        hostname: str
            hostname of the connection
        port: int
            port of the connection
        client: AsyncSharedIPConnection
            the shared ip connection
        """
        if (hostname, port) in cls._connections:
            await cls._connections[(hostname, port)].disconnect_client(client)

            # If there are no clients left, remove the connection from the pool
            if not cls._connections[(hostname, port)].has_clients:
                del cls._connections[(hostname, port)]


class _AsyncIPConnection:  # pylint: disable=too-many-instance-attributes
    """
    A basic IP connection. It handles reading, writing, connecting and disconnecting an IP connection
    in Python AsyncIO.
    """

    @property
    def hostname(self) -> str | None:
        """
        Returns
        -------
        str
            hostname of the connection
        """
        return self.__host[0]

    @property
    def port(self) -> int:
        """
        Returns
        -------
        int
            port of the connection
        """
        return self.__host[1]

    @property
    def timeout(self) -> float:
        """
        Returns
        -------
        float
            timeout for async operations in seconds
        """
        return self.__timeout

    @property
    def is_connected(self) -> bool:
        """
        Returns
        -------
        bool
            True if the connection is current still active.
        """
        return self.__writer is not None and not self.__writer.is_closing()

    @property
    def keepalive(self) -> tuple[float, float, int]:
        """
        Returns
        -------
        tuple of float, float and int
            The keepalive idle time and interval in seconds and the number of probes
        """
        return self.__keepalive

    @property
    def keepalive_configured(self) -> bool:
        """
        Returns
        -------
        bool
            True, if the operating system detects a vanished host with TCP keepalive. If False, the host must be
            probed by the application.
        """
        return self.__keepalive_configured

    @property
    def last_activity(self) -> float:
        """
        Returns
        -------
        float
            The time of the event loop, when the connection was last used to read or write
        """
        return self.__last_activity

    def __init__(  # pylint: disable=too-many-arguments  # The keepalive settings are keyword-only
        self,
        hostname: str | None = None,
        port: int = 1234,
        timeout: float | None = None,
        *,
        keepalive_idle: float = DEFAULT_KEEPALIVE_IDLE,
        keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
        keepalive_count: int = DEFAULT_KEEPALIVE_COUNT,
    ) -> None:
        """
        Parameters
        ----------
        timeout: float, default=None
            timeout of all operation in seconds. Use DEFAULT_WAIT_TIMEOUT if None is set
        keepalive_idle: float, default=DEFAULT_KEEPALIVE_IDLE
            The time in seconds without data, before the host is probed. A host that vanished without closing the
            connection, e.g. after a power loss, is detected after `keepalive_idle` + `keepalive_interval` *
            `keepalive_count` seconds. The connection is then closed, and the next read or write fails. The same
            limit applies to data, that was written, but not acknowledged by the host.
        keepalive_interval: float, default=DEFAULT_KEEPALIVE_INTERVAL
            The time in seconds between two unanswered probes
        keepalive_count: int, default=DEFAULT_KEEPALIVE_COUNT
            The number of unanswered probes, after which the host is considered dead
        """
        self.__host = hostname, port
        self.__writer: asyncio.StreamWriter | None
        self.__reader: asyncio.StreamReader | None
        self.__writer, self.__reader = None, None
        self.__timeout = DEFAULT_WAIT_TIMEOUT if timeout is None else timeout
        self.__keepalive = keepalive_idle, keepalive_interval, keepalive_count
        self.__keepalive_configured = False
        self.__last_activity = 0.0

        self.__logger = logging.getLogger(__name__)
        self.__logger.setLevel(logging.WARNING)  # Only log really important messages
        self.__lock: asyncio.Lock | None = None

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.disconnect()

    @override
    def __str__(self) -> str:
        return f"AsyncIPConnection({self.hostname}:{self.port})"

    async def write(self, data: bytes) -> None:
        """
        Send data to the client and make sure the buffer is emptied.

        Parameters
        ----------
        data: bytes
            data to be sent to the host
        """
        if not self.is_connected:
            raise NotConnectedError("Prologix IP connection not connected")
        assert self.__writer is not None

        self.__logger.debug("Sending data: %s", data)
        try:
            self.__writer.write(data)
            await self.__writer.drain()
            self.__last_activity = asyncio.get_running_loop().time()
        except ConnectionResetError:
            self.__logger.error("Connection lost while sending data to host '%s:%d'.", *self.__host)
            await self.__disconnect_quietly("Exception during write error.")
            raise ConnectionLostError(
                f"Prologix IP connection error. Connection lost to host '{self.__host[0]}:{self.__host[1]}'."
            ) from None

    async def read(
        self, length: int | None = None, eol_character: bytes | None = None, timeout: float | None = None
    ) -> bytes:
        """
        Read either a fixed number of bytes or until the eol_character has been found. If length is
        set, we will read a fixed number of bytes.

        Parameters
        ----------
        length: int, default=None
            number of bytes to be read if not None
        eol_character: bytes, default=None
            eol character to terminate the read if length is None.
        timeout: float, default=None
            timeout of this read in seconds. Uses the connection timeout if None.

        Returns
        ----------
        bytes
            data to be received from the host
        """
        if not self.is_connected:
            raise NotConnectedError("Prologix IP connection not connected")
        assert self.__reader is not None
        assert self.__lock is not None
        timeout = self.__timeout if timeout is None else timeout

        async with self.__lock:
            if not self.is_connected:  # We need to check again, because the connection might have closed by now
                raise NotConnectedError("Prologix IP connection not connected")
            try:
                async with asyncio.timeout(timeout):
                    if length is not None:
                        data = await self.__reader.readexactly(length)
                    elif eol_character is not None:
                        data = await self.__reader.readuntil(eol_character)
                    else:
                        raise TypeError("Either specify the eol_character or the number of bytes to read.")

                self.__logger.debug("Data read: %s", data)
                self.__last_activity = asyncio.get_running_loop().time()
                return data
            except asyncio.IncompleteReadError as exc:
                if len(exc.partial) > 0:
                    self.__logger.warning("Incomplete read request from host (%s:%d). Check your data.", *self.__host)
                    return exc.partial
            except OSError as exc:
                if isinstance(exc, TimeoutError) and exc.errno is None:
                    # The timeout of this read. An ETIMEDOUT of the socket, raised if the TCP keepalive of the
                    # operating system declared the host dead, is a lost connection.
                    self.__logger.debug("Timeout (>%s s) while reading data.", timeout)
                    raise
            # The host has closed the connection or it is gone
            self.__logger.error("Connection error. The host (%s:%d) did not reply.", *self.__host)
            await self.__disconnect_quietly("Exception during read error.")
            raise ConnectionLostError(
                f"Prologix IP connection error. The host '{self.__host[0]}:{self.__host[1]}' did not reply"
            ) from None

    async def connect(self, hostname: str | None = None, port: int | None = None) -> None:
        """
        Connect to the host. If a connection is already established, connect() will return without
        delay.

        Parameters
        ----------
        hostname: str
            hostname to connect to
        port: int
            port to connect to
        """
        if not self.is_connected:
            # Use the default, if the hostname or port has not been set
            hostname, port = self.__host[0] if hostname is None else hostname, self.__host[1] if port is None else port
            self.__host = hostname, port  # save the new values
            try:
                async with asyncio.timeout(self.__timeout):
                    self.__reader, self.__writer = await asyncio.open_connection(host=hostname, port=port)
            except TimeoutError:
                # TimeoutError is a subclass of OSError, so it must be handled first
                raise NetworkError("Prologix IP connection error during connect: Timeout") from None
            except OSError as error:
                if error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
                    raise NetworkError(
                        f"Prologix IP connection error: Cannot connect to address '{hostname}:{port}'"
                    ) from None
                if error.errno == errno.ECONNREFUSED:
                    raise ConnectionRefusedError(
                        f"Prologix IP connection error: The host '{hostname}:{port}' refused to connect."
                    ) from None
                raise

            self.__lock = asyncio.Lock()
            self.__last_activity = asyncio.get_running_loop().time()
            # Detect a host, that vanished without closing the connection. Let the operating system do it, if it can.
            sock = self.__writer.get_extra_info("socket")
            self.__keepalive_configured = sock is not None and enable_tcp_keepalive(sock, *self.__keepalive)
            if not self.__keepalive_configured:
                self.__logger.info("TCP keepalive cannot be fully configured for host '%s:%d'.", *self.__host)
            self.__logger.info("Prologix IP connection (%s:%d) connected", *self.__host)

    async def __disconnect_quietly(self, message: str) -> None:
        """
        Disconnect after the connection was lost. This will call drain() again, and likely fail, but disconnect()
        should be the only place to remove the reader and writer.
        """
        try:
            await self.disconnect()
        except Exception:  # pylint: disable=broad-except
            # We could get back *anything*. So we catch everything and throw it away.
            # We are shutting down anyway.
            self.__logger.exception(message)

    async def disconnect(self) -> None:
        """
        Disconnect the IP connection and make sure all buffers are flushed.
        """
        if self.is_connected:
            assert self.__writer is not None
            try:
                await self.__flush(self.__writer)
            finally:
                # We guarantee, that the connection is removed
                self.__writer, self.__reader = None, None
                self.__lock = None
                self.__logger.info("Prologix IP connection closed")

    def _close(self) -> None:
        """
        Close the connection without waiting for it. Unlike `disconnect()`, this can be used while being cancelled.
        """
        assert self.__writer is not None
        self.__writer.close()

    @staticmethod
    async def __flush(writer: StreamWriter) -> None:
        # Flush data
        try:
            writer.write_eof()
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        except OSError as exc:
            if exc.errno == errno.ENOTCONN:
                pass  # Socket is no longer connected, so we can't send the EOF.
            else:
                raise


class _AsyncPooledIPConnection(_AsyncIPConnection):
    """
    A pooled IP connection. It keeps track of the number connected clients. It will also make sure,
    that only the first client may connect to a host and the last client may disconnect.
    """

    @property
    def has_clients(self) -> bool:
        """
        Returns
        -------
        bool
            True, if the connections has clients
        """
        return bool(self.__clients)

    @property
    def meta(self) -> dict[str, Any]:
        """
        A pooled connection can store shared metadata like the underlying hardware configuration state.
        Returns
        -------
        dict
            The dictionary with the metadata of the connection.
        """
        return self.__meta

    def __init__(self, hostname: str, port: int, timeout: float | None = None, **keepalive: Any) -> None:
        """
        Parameters
        ----------
        timeout: float, default=None
            timeout of all operation in seconds. Use DEFAULT_WAIT_TIMEOUT if None is set
        keepalive:
            The keepalive settings `keepalive_idle`, `keepalive_interval` and `keepalive_count` of
            `_AsyncIPConnection`
        """
        super().__init__(hostname=hostname, port=port, timeout=timeout, **keepalive)
        self.__clients: set[AsyncSharedIPConnection] = set()
        self.__meta: dict[str, Any] = {}
        self.__lock: asyncio.Lock = asyncio.Lock()
        self.__probe: asyncio.Task[None] | None = None
        self.__reply_pending = False  # True, if the connection was closed to discard the reply to an aborted command
        self.__logger = logging.getLogger(__name__)

    def __may_probe(self) -> bool:
        """
        The adapter only sends data, when it is asked to, if it is the controller of the bus (++mode 1) and does not
        address the instrument to talk after each write (++auto 0). Otherwise, the answer of an instrument or the data
        of the bus controller may arrive at any time, and the probe could swallow it. The state is stored in the
        metadata by `AsyncPrologixGpibController`, together with the lock, that it holds for every command.
        """
        device_mode = self.__meta.get("device_mode")
        return (
            "lock" in self.__meta
            and getattr(device_mode, "value", None) == 1  # DeviceMode.CONTROLLER
            and self.__meta.get("read_after_write") is False
        )

    async def __probe_loop(self) -> None:
        """
        The fallback for operating systems, that do not support TCP keepalive with custom timings or TCP_USER_TIMEOUT:
        Ask the adapter for its version, if the connection was idle for the keepalive idle time. This also covers a
        write, that was never acknowledged, because the probe follows the last write once the lock is free. The version
        is answered by the adapter itself, it does not use the GPIB bus or change the state of the adapter. If the
        answer does not arrive within `keepalive_interval` * `keepalive_count`, the adapter is gone and the connection
        is closed. The probe holds the lock of the adapter, so it never interleaves with the commands of the GPIB
        devices.
        """
        idle, interval, count = self.keepalive
        loop = asyncio.get_running_loop()
        while self.is_connected:
            idle_for = loop.time() - self.last_activity
            if idle_for < idle:
                await asyncio.sleep(idle - idle_for)
                continue
            if not self.__may_probe():
                await asyncio.sleep(idle)  # The state of the adapter might change
                continue
            async with self.__meta["lock"]:
                # Check again, someone might have used the connection, while we were waiting for the lock
                if not self.is_connected or loop.time() - self.last_activity < idle or not self.__may_probe():
                    continue
                self.__logger.debug("Probing the idle host '%s:%d'", self.hostname, self.port)
                try:
                    # Use the plain read, because a dead connection must stay closed, when the probe times out
                    await self.write(b"++ver\n")
                    await super().read(eol_character=b"\n", timeout=interval * count)
                except TimeoutError:
                    self.__logger.error(
                        "The host '%s:%d' did not answer the probe. Closing the connection.", self.hostname, self.port
                    )
                    await self.disconnect()
                    return
                except ConnectionError:
                    return  # The connection was closed and the error was raised by read() or write() already

    def __discard_reply(self) -> None:
        """
        Close the connection after a command was aborted. Its reply may still arrive and a reply does not tell which
        command it belongs to, so the next client would mistake it for its own. The next write connects again.
        """
        if self.is_connected:  # A connection, that was lost in the meantime, stays closed
            self._close()
            self.__reply_pending = True
            self.__clear_state()  # Makes the next client send its configuration again

    def __clear_state(self) -> None:
        """
        Forget the cached hardware state, but keep the lock, because other clients might be waiting on it.
        """
        lock = self.__meta.get("lock")
        self.__meta.clear()
        if lock is not None:
            self.__meta["lock"] = lock

    async def __open(self) -> None:
        """
        Connect to the host, if not connected, and start the probe if needed. This function needs a lock on self.__lock.
        """
        was_connected = self.is_connected
        await super().connect()  # The `connect()` call is free, if the connection is already connected
        self.__reply_pending = False
        if not self.keepalive_configured and (self.__probe is None or self.__probe.done()):
            self.__probe = asyncio.create_task(self.__probe_loop())
        if not was_connected:
            # This is a new connection or a reconnect after the connection was lost, possibly because the adapter
            # rebooted. The cached hardware state can no longer be trusted.
            self.__clear_state()

    @override
    async def write(self, data: bytes) -> None:
        """
        Send data to the client and make sure the buffer is emptied. Connects again, if the connection was closed to
        discard the reply to an aborted command.

        Parameters
        ----------
        data: bytes
            data to be sent to the host
        """
        if self.__reply_pending:
            async with self.__lock:
                await self.__open()
        try:
            await super().write(data)
        except asyncio.CancelledError:
            self.__discard_reply()
            raise

    @override
    async def read(
        self, length: int | None = None, eol_character: bytes | None = None, timeout: float | None = None
    ) -> bytes:
        """
        Read from the host, see `_AsyncIPConnection.read()`. If the read times out or is cancelled, the connection is
        closed to discard the late reply.

        Parameters
        ----------
        length: int, default=None
            number of bytes to be read if not None
        eol_character: bytes, default=None
            eol character to terminate the read if length is None.
        timeout: float, default=None
            timeout of this read in seconds. Uses the connection timeout if None.

        Returns
        ----------
        bytes
            data to be received from the host
        """
        try:
            return await super().read(length, eol_character, timeout)
        except (TimeoutError, asyncio.CancelledError):
            self.__discard_reply()
            raise

    @override
    async def disconnect(self) -> None:
        """
        Stop the probe, then disconnect the IP connection and make sure all buffers are flushed.
        """
        probe, self.__probe = self.__probe, None
        if probe is not None and probe is not asyncio.current_task():
            probe.cancel()
            try:
                await probe
            except asyncio.CancelledError:
                pass
        await super().disconnect()

    async def connect_client(self, client: AsyncSharedIPConnection) -> None:
        """
        Connect to the host. This function can be called multiple times by the client. It
        will return immediately if already connected and if no one is holding the lock.

        Parameters
        ----------
        client: AsyncSharedIPConnection
            the shared ip connection
        """
        # First add the client to the set of clients, so the connection will not be released, while we wait for
        # the release of the lock
        self.__clients.add(client)

        # Lock the connection and connect, this will return immediately, if we are connected and
        # no one is holding the lock.
        # We need the lock, because someone might be in the process of connecting or disconnecting
        # at the same time. In this case, we will either wait for the connection or reconnect
        # afterwards.
        try:
            async with self.__lock:
                # Add the client again, because the lock might have been due to a pending disconnect, which would remove
                # us from the set
                self.__clients.add(client)
                await self.__open()
        except Exception:
            # If there is *any* error, remove the client from the list of connected clients
            self.__clients.discard(client)
            # then pass on the error
            raise

    async def disconnect_client(self, client: AsyncSharedIPConnection) -> None:
        """
        Either removes the client from the user list or disconnect the connection if the client is
        the last user.

        Parameters
        ----------
        client: AsyncSharedIPConnection
            the shared ip connection
        """
        # Return immediately if this client is not registered
        if client in self.__clients:
            try:
                # If we are the last client connected, lock the connection and terminate it
                # Double-checked locking is OK in asyncio, don't use it in threaded applications
                if len(self.__clients) == 1:
                    # Lock the connection
                    async with self.__lock:
                        if len(self.__clients) == 1:
                            await self.disconnect()
            finally:
                # Always remove the client, no matter what happened
                # Discard the client as it *might* not be in the set if there was an error during connect
                self.__clients.discard(client)


class AsyncSharedIPConnection:
    """
    A connection from the _AsyncIPConnectionPool(). Use of a connection pool is mandatory, since the devices only have
    a single socket.
    """

    @property
    def hostname(self) -> str:
        """
        Returns
        -------
        str
            hostname of the connection
        """
        return self.__hostname

    @property
    def meta(self) -> dict[str, Any]:
        """
        Returns
        -------
        dict
            connection metadata. This can be used to store state of the underlying hardware. Always lock the connection
            before changing metadata.
        """
        if self.__conn is None:
            raise NotConnectedError("Prologix IP connection not connected")
        return self.__conn.meta

    @property
    def port(self) -> int:
        """
        Returns
        -------
        int
            port of the connection
        """
        return self.__port

    @property
    def timeout(self) -> float:
        """
        Returns
        -------
        float
            timeout for async operations in seconds
        """
        return self.__timeout

    def __init__(  # pylint: disable=too-many-arguments  # The keepalive settings are keyword-only
        self,
        hostname: str,
        port: int = 1234,
        timeout: float | None = None,
        *,
        keepalive_idle: float = DEFAULT_KEEPALIVE_IDLE,
        keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
        keepalive_count: int = DEFAULT_KEEPALIVE_COUNT,
    ) -> None:
        """
        Parameters
        ----------
        hostname: str
            hostname of the connection
        port: int, default=1234
            port of the connection
        timeout: float, default=None
            timeout of all operation in seconds. Use DEFAULT_WAIT_TIMEOUT if None is set
        keepalive_idle: float, default=DEFAULT_KEEPALIVE_IDLE
            The time in seconds without data, before the host is probed. A host that vanished without closing the
            connection, e.g. after a power loss, is detected after `keepalive_idle` + `keepalive_interval` *
            `keepalive_count` seconds. The same limit applies to data, that was written, but not acknowledged by the
            host. The settings of the first client of a host are used for the shared connection.
        keepalive_interval: float, default=DEFAULT_KEEPALIVE_INTERVAL
            The time in seconds between two unanswered probes
        keepalive_count: int, default=DEFAULT_KEEPALIVE_COUNT
            The number of unanswered probes, after which the host is considered dead
        """
        self.__timeout = DEFAULT_WAIT_TIMEOUT if timeout is None else timeout
        self.__hostname = hostname
        self.__port = port
        self.__keepalive = keepalive_idle, keepalive_interval, keepalive_count
        self.__conn: _AsyncPooledIPConnection | None = None

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.disconnect()

    @override
    def __str__(self) -> str:
        return f"AsyncSharedIPConnection({self.hostname}:{self.port})"

    async def connect(self) -> None:
        """
        Get a connection from the connection pool.
        """
        self.__conn = await _AsyncIPConnectionPool.connect(
            hostname=self.__hostname, port=self.__port, timeout=self.__timeout, client=self, keepalive=self.__keepalive
        )

    async def disconnect(self) -> None:
        """
        Return the connection to the connection pool.
        """
        try:
            if self.__conn is not None:
                await _AsyncIPConnectionPool.disconnect(hostname=self.__hostname, port=self.__port, client=self)
        finally:
            self.__conn = None

    async def write(self, data: bytes) -> None:
        """
        Writes to the underlying connection.

        Parameters
        ----------
        data: bytes
            data to be sent to the host

        Raises
        ----------
        NotConnectedError
            if the connection is no longer connected
        """
        if self.__conn is None:
            raise NotConnectedError("Prologix IP connection not connected")
        await self.__conn.write(data)

    async def read(self, length: int | None = None, eol_character: bytes | None = None) -> bytes:
        """
        Reads from the underlying connection. Throws a NotConnectedError() if the connection is not
        connected.

        Parameters
        ----------
        length: int, default=None
            number of bytes to be read if not None
        eol_character: bytes, default=None
            eol character to terminate the read if length is None. If None, the default SEPARATOR is used.

        Returns
        ----------
        bytes
            data to be received from the host

        Raises
        ----------
        NotConnectedError
            if the connection is no longer connected
        """
        if self.__conn is None:
            raise NotConnectedError("Prologix IP connection not connected")
        # The pooled connection was created with the timeout of its first client, so pass our own
        return await self.__conn.read(length, eol_character, timeout=self.__timeout)
