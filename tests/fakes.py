from __future__ import annotations

import asyncio
import contextlib
import heapq
import re
import selectors
import socket
import socketserver
import struct
import threading
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from http.server import ThreadingHTTPServer

from avr_control.drivers.eiscp import packet
from avr_control.drivers.receiver_session import _await_with_timeout


class FastSleepClock:
    """Virtual clock whose sleep() advances time immediately."""

    def __init__(self, start: float = 0.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        if delay > 0:
            self.sleeps.append(delay)
            self.now += delay
        await asyncio.sleep(0)

    async def wait_for(self, awaitable, timeout: float | None):
        if timeout is None:
            return await awaitable
        try:
            return await _await_with_timeout(awaitable, timeout)
        except asyncio.TimeoutError:
            self.now += max(0.0, timeout)
            raise


class ManualAsyncClock:
    """Deterministic virtual clock for asyncio sleep and wait_for in tests."""

    def __init__(self, start: float = 0.0):
        self.now = start
        self._waiters: list[tuple[float, float, int, asyncio.Future]] = []
        self._seq = 0
        self._changed = asyncio.Event()

    def __call__(self) -> float:
        return self.now

    def _register(self, delay: float) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (self.now + delay, delay, self._seq, fut))
        self._changed.set()
        return fut

    async def wait_until_waiting(
        self,
        *,
        count: int = 1,
        max_delay: float | None = None,
        timeout: float = 5.0,
    ) -> None:
        """Wait until at least `count` active timers (optionally <= max_delay) exist."""

        def matching() -> int:
            return sum(
                1
                for _wake, delay, _seq, fut in self._waiters
                if not fut.done() and (max_delay is None or delay <= max_delay)
            )

        deadline = asyncio.get_running_loop().time() + timeout
        while matching() < count:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"Timed out waiting for {count} timer(s) (max_delay={max_delay})"
                )
            self._changed.clear()
            if matching() >= count:
                break
            await asyncio.wait_for(self._changed.wait(), remaining)

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return
        await self._register(delay)

    async def fast_sleep(self, delay: float) -> None:
        if delay > 0:
            self.now += delay
        await asyncio.sleep(0)

    async def wait_for(self, awaitable, timeout: float | None):
        if timeout is None:
            return await awaitable
        task = asyncio.ensure_future(awaitable)
        if task.done():
            return task.result()
        if timeout <= 0:
            await asyncio.sleep(0)
            if task.done():
                return task.result()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            raise asyncio.TimeoutError()
        timer = self._register(timeout)
        try:
            done, _ = await asyncio.wait(
                {task, timer}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            timer.cancel()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            raise
        if task in done:
            timer.cancel()
            return task.result()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise asyncio.TimeoutError()

    async def advance(self, seconds: float) -> None:
        target = self.now + seconds
        while True:
            while self._waiters and self._waiters[0][3].done():
                heapq.heappop(self._waiters)
            if not self._waiters or self._waiters[0][0] > target + 1e-12:
                break
            wake_time, _delay, _seq, fut = heapq.heappop(self._waiters)
            self.now = wake_time
            if not fut.done():
                fut.set_result(None)
            for _ in range(3):
                await asyncio.sleep(0)
        self.now = max(self.now, target)
        for _ in range(3):
            await asyncio.sleep(0)


def wait_for_ssdp_datagrams(count: int = 2, timeout: float = 2.0):
    """Return an ssdp.WAIT_SEARCH hook that finishes once `count` datagrams arrive."""

    async def wait(_timeout: float, protocol) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while protocol.received_count < count:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            protocol.received.clear()
            if protocol.received_count >= count:
                return
            try:
                await asyncio.wait_for(protocol.received.wait(), remaining)
            except asyncio.TimeoutError:
                return

    return wait


_MEMORY_EOF = object()


class FastThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that skips reverse DNS on bind and wakes immediately on shutdown."""

    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate: bool = True):
        self._stop_event = threading.Event()
        self._stopped_event = threading.Event()
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        try:
            super().__init__(server_address, RequestHandlerClass, bind_and_activate)
        except BaseException:
            for sock in (self._wake_r, self._wake_w):
                sock.close()
            raise

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    def serve_forever(self, poll_interval: float = 0.5):
        self._stopped_event.clear()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self, selectors.EVENT_READ)
                selector.register(self._wake_r, selectors.EVENT_READ)
                while not self._stop_event.is_set():
                    ready = selector.select(poll_interval)
                    if self._stop_event.is_set():
                        break
                    for key, _ in ready:
                        if key.fileobj is self:
                            self._handle_request_noblock()
                    self.service_actions()
        finally:
            self._stopped_event.set()

    def shutdown(self):
        self._stop_event.set()
        try:
            self._wake_w.send(b"\x00")
        except OSError:
            pass
        self._stopped_event.wait()

    def server_close(self):
        try:
            super().server_close()
        finally:
            for sock in (self._wake_r, self._wake_w):
                try:
                    sock.close()
                except OSError:
                    pass


class InMemoryStreamReader:
    def __init__(self):
        self._chunks: asyncio.Queue = asyncio.Queue()
        self._buffer = bytearray()
        self._eof = False

    def feed_data(self, data: bytes) -> None:
        self._chunks.put_nowait(data)

    def feed_eof(self) -> None:
        if not self._eof:
            self._eof = True
            self._chunks.put_nowait(_MEMORY_EOF)

    async def readexactly(self, count: int) -> bytes:
        while len(self._buffer) < count:
            if self._eof and self._chunks.empty():
                partial = bytes(self._buffer)
                self._buffer.clear()
                raise asyncio.IncompleteReadError(partial, count)
            chunk = await self._chunks.get()
            if chunk is _MEMORY_EOF:
                continue
            self._buffer.extend(chunk)
        result = bytes(self._buffer[:count])
        del self._buffer[:count]
        return result

    async def readuntil(self, separator: bytes = b"\n") -> bytes:
        while True:
            position = self._buffer.find(separator)
            if position >= 0:
                end = position + len(separator)
                result = bytes(self._buffer[:end])
                del self._buffer[:end]
                return result
            if self._eof and self._chunks.empty():
                partial = bytes(self._buffer)
                self._buffer.clear()
                raise asyncio.IncompleteReadError(partial, None)
            chunk = await self._chunks.get()
            if chunk is _MEMORY_EOF:
                continue
            self._buffer.extend(chunk)

    async def readline(self) -> bytes:
        try:
            return await self.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            return exc.partial


class InMemoryStreamWriter:
    def __init__(
        self,
        peer: InMemoryStreamReader,
        on_write: Callable[[bytes], None] | None = None,
    ):
        self._peer = peer
        self._on_write = on_write
        self._closed = False

    def write(self, data: bytes) -> None:
        if self._closed:
            raise ConnectionError("memory stream is closed")
        if self._on_write:
            self._on_write(data)
        self._peer.feed_data(bytes(data))

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._peer.feed_eof()

    def is_closing(self) -> bool:
        return self._closed

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


class InMemoryDuplex:
    """A duplex-stream adapter with the subset used by asyncio stream drivers."""

    def __init__(
        self,
        handler: Callable[[InMemoryStreamReader, InMemoryStreamWriter], Awaitable[None]],
        *,
        clock: Callable[[], float] | None = None,
    ):
        self.handler = handler
        self._clock = clock
        self.connections: list[tuple[InMemoryStreamReader, InMemoryStreamWriter]] = []
        self.client_writes: list[tuple[int, float, bytes]] = []
        self._tasks: set[asyncio.Task] = set()

    async def connect(self):
        client_reader = InMemoryStreamReader()
        server_reader = InMemoryStreamReader()
        connection_index = len(self.connections)

        def record(data: bytes) -> None:
            now = (
                self._clock()
                if self._clock is not None
                else asyncio.get_running_loop().time()
            )
            self.client_writes.append((connection_index, now, bytes(data)))

        client_writer = InMemoryStreamWriter(server_reader, record)
        server_writer = InMemoryStreamWriter(client_reader)
        self.connections.append((client_reader, client_writer))
        task = asyncio.create_task(self.handler(server_reader, server_writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return client_reader, client_writer

    async def close(self) -> None:
        for _reader, writer in self.connections:
            writer.close()
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)


class FakeEiscp:
    def __init__(self, *, sleep: Callable[[float], Awaitable[None]] | None = None):
        self.volume = 48
        self.muted = False
        self.power = True
        self.mode = "00"
        self.standby = False
        self.refused_mode: str | None = None
        self.status_delay = 0.0
        self.sleep = sleep or asyncio.sleep
        self.report_power = True
        self.stale_volume_before_ack: int | None = None
        self.suppress_volume_ack = False
        self.server = None
        self.connections = 0
        self.commands: list[str] = []
        self._command_event = asyncio.Event()

    async def wait_for_command(self, expected: str, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while expected not in self.commands:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"Command {expected!r} not received")
            self._command_event.clear()
            if expected in self.commands:
                return
            await asyncio.wait_for(self._command_event.wait(), remaining)

    async def start(self, host: str = "127.0.0.1", port: int = 0):
        self.server = await asyncio.start_server(self.handle, host, port)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def send(self, writer, message: str):
        writer.write(packet(message))
        await writer.drain()

    async def send_later(self, writer, message: str):
        await self.sleep(self.status_delay)
        try:
            await self.send(writer, message)
        except (ConnectionError, OSError):
            pass

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.connections += 1
        await self.send(writer, "!1NJA2-http://127.0.0.1/album_art.cgi")
        try:
            while True:
                header = await reader.readexactly(16)
                header_size, data_size = struct.unpack(">II", header[4:12])
                if header_size > 16:
                    await reader.readexactly(header_size - 16)
                command = (await reader.readexactly(data_size)).decode("ascii").strip()
                command = re.sub(r"^![0-9]", "", command)
                if command == "MVLQSTN":
                    if not self.standby:
                        response = f"MVL{self.volume:02X}"
                        if self.status_delay:
                            asyncio.create_task(self.send_later(writer, response))
                        else:
                            await self.send(writer, response)
                elif command == "AMTQSTN":
                    if not self.standby:
                        response = f"AMT{'01' if self.muted else '00'}"
                        if self.status_delay:
                            asyncio.create_task(self.send_later(writer, response))
                        else:
                            await self.send(writer, response)
                elif command == "LMDQSTN":
                    if not self.standby:
                        await self.send(writer, f"LMD{self.mode}")
                elif command == "PWRQSTN":
                    if self.report_power:
                        await self.send(writer, f"PWR{'01' if self.power else '00'}")
                elif command.startswith("MVL"):
                    stale_volume = self.stale_volume_before_ack
                    self.stale_volume_before_ack = None
                    self.volume = int(command[3:], 16)
                    if stale_volume is not None:
                        await self.send(writer, f"!1MVL{stale_volume:02X}")
                    if not self.suppress_volume_ack:
                        await self.send(writer, f"MVL{self.volume:02X}")
                    self.suppress_volume_ack = False
                elif command.startswith("AMT"):
                    self.muted = command[3:] == "01"
                    await self.send(writer, f"AMT{'01' if self.muted else '00'}")
                elif command == "PWR01" or command == "PWR00":
                    self.power = command == "PWR01"
                    await self.send(writer, command)
                elif command.startswith("LMD"):
                    code = command[3:].upper()
                    if code != self.refused_mode:
                        self.mode = code
                        await self.send(writer, f"LMD{self.mode}")
                self.commands.append(command)
                self._command_event.set()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class FakePioneerTelnet:
    def __init__(self):
        self.volume = 48
        self.muted = False
        self.power = True
        self.off_power_reply = "2"
        self.report_volume = True
        self.report_mute = True
        self.stale_volume_before_ack: int | None = None
        self.server = None

    async def start(self, host: str = "127.0.0.1", port: int = 0):
        self.server = await asyncio.start_server(self.handle, host, port)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                command = line.decode("ascii").strip()
                if command == "?V":
                    if not self.report_volume:
                        continue
                    response = f"VOL{self.volume:03d}"
                elif command == "?M":
                    if not self.report_mute:
                        continue
                    response = f"MUT{'0' if self.muted else '1'}"
                elif command == "?P":
                    response = f"PWR{'0' if self.power else self.off_power_reply}"
                elif command == "MO":
                    self.muted = True
                    response = "MUT0"
                elif command == "MF":
                    self.muted = False
                    response = "MUT1"
                elif command == "PO":
                    self.power = True
                    response = "PWR0"
                elif command == "PF":
                    self.power = False
                    response = f"PWR{self.off_power_reply}"
                elif command.endswith("VL"):
                    requested = int(command[:-2])
                    stale_volume = self.stale_volume_before_ack
                    self.stale_volume_before_ack = None
                    if stale_volume is not None:
                        writer.write(f"VOL{stale_volume:03d}\r\n".encode("ascii"))
                        await writer.drain()
                    self.volume = requested
                    response = f"VOL{self.volume:03d}"
                else:
                    continue
                writer.write((response + "\r\n").encode("ascii"))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class FakeEiscpDiscovery(asyncio.DatagramProtocol):
    def __init__(self):
        self.transport = None
        self.probes = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, address):
        self.probes.append(data)
        payload = "!1ECNVSX-935/60128/XX/0009B0617D30\r"
        response = packet(payload)
        self.transport.sendto(response, address)
        self.transport.sendto(response, address)


class FakeSsdpResponder(asyncio.DatagramProtocol):
    def __init__(self, location: str):
        self.transport = None
        self.requests = []
        self.location = location

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data: bytes, address):
        self.requests.append(data.decode("ascii", errors="ignore"))
        response = (
            "HTTP/1.1 200 OK\r\n"
            f"LOCATION: {self.location}\r\n"
            "USN: uuid:device-1::upnp:rootdevice\r\n"
            "SERVER: Fake/1.0 UPnP/1.1\r\n"
            "ST: upnp:rootdevice\r\n\r\n"
        ).encode("ascii")
        self.transport.sendto(response, address)
        self.transport.sendto(response, address)
