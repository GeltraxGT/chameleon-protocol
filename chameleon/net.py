"""Threaded TCP echo server/client, one ChameleonSession per connection."""
from __future__ import annotations

import socket
import threading

from .forms import Form
from .session import ChameleonSession

_TIMEOUT = 5.0


class ChameleonServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self.host = host
        self.port = port
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._conns: set[socket.socket] = set()
        self._workers: list[threading.Thread] = []
        self._stopping = threading.Event()
        self.sessions: list[ChameleonSession] = []

    def start(self) -> int:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((self.host, self.port))
        self._listener.listen(16)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.port

    def _accept_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self._conns.add(conn)
            worker = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self._workers.append(worker)
            worker.start()

    def _serve(self, conn: socket.socket) -> None:
        session = ChameleonSession(role="server")
        self.sessions.append(session)
        conn.settimeout(_TIMEOUT)
        try:
            while not self._stopping.is_set():
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    return
                messages = session.receive(data)
                out = bytearray(session.take_outbound())
                for msg in messages:
                    out += session.send_data(msg.payload)
                out += session.flush()
                out += session.take_outbound()
                if out:
                    conn.sendall(bytes(out))
        except OSError:
            return
        finally:
            self._conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stopping.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        for conn in list(self._conns):
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)
        for worker in self._workers:
            worker.join(timeout=2)


class ChameleonClient:
    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.session = ChameleonSession(role="client")
        self._sock: socket.socket | None = None

    def connect(self) -> None:
        self._sock = socket.create_connection((self.host, self.port),
                                              timeout=_TIMEOUT)
        self._sock.settimeout(_TIMEOUT)

    def _pump_until(self, want_data: bool) -> bytes | None:
        """Read until one echo payload arrives (or, if not want_data,
        until no morph is pending). Control bytes are handled and any
        outbound replies flushed back."""
        while True:
            data = self._sock.recv(65536)
            if not data:
                raise ConnectionError("server closed the connection")
            messages = self.session.receive(data)
            outbound = self.session.take_outbound()
            if outbound:
                self._sock.sendall(outbound)
            if messages:
                if len(messages) > 1:
                    raise ConnectionError("unexpected extra echo payloads")
                return messages[0].payload
            if not want_data and self.session._pending is None:
                return None

    def send(self, payload: bytes) -> bytes:
        """Echo round-trip: returns the echoed payload."""
        out = self.session.send_data(payload) + self.session.flush()
        out += self.session.take_outbound()
        if out:
            self._sock.sendall(out)
        reply = self._pump_until(want_data=True)
        assert reply is not None
        return reply

    def morph(self, form: Form, reason: str = "manual") -> None:
        """Propose a morph and wait for the peer's accept/reject."""
        out = self.session.propose_morph(form, reason=reason)
        if not out:
            return
        self._sock.sendall(out)
        self._pump_until(want_data=False)

    def idle_tick(self, now: float) -> None:
        """Send an idle downgrade proposal if due, wait for the reply."""
        out = self.session.idle_tick(now)
        if out:
            self._sock.sendall(out)
            self._pump_until(want_data=False)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
