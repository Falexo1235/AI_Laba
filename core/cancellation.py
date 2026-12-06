"""A stop signal shared by the runner and its active model connection."""

from contextlib import contextmanager, suppress
from http.client import HTTPConnection, HTTPSConnection
from io import BufferedReader, RawIOBase
import socket
import threading
import time
from urllib.request import HTTPHandler, HTTPSHandler, build_opener


class RunStopped(Exception):
    pass


class StopSignal:
    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._sockets = set()

    def is_set(self):
        return self._event.is_set()

    def check(self):
        if self.is_set():
            raise RunStopped()

    def stop(self):
        with self._lock:
            self._event.set()
            connections = tuple(self._sockets)
        for connection in connections:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)

    def attach(self, connection):
        with self._lock:
            if not self.is_set():
                self._sockets.add(connection)
                return
        with suppress(OSError):
            connection.shutdown(socket.SHUT_RDWR)
        raise RunStopped()

    def detach(self, connection):
        with self._lock:
            self._sockets.discard(connection)


class CancellableReader(RawIOBase):
    def __init__(self, connection, timeout, stop):
        super().__init__()
        self.connection = connection
        self.timeout = timeout
        self.stop = stop

    def readable(self):
        return True

    def readinto(self, buffer):
        # Windows can leave an in-progress socket read blocked after shutdown.
        deadline = time.monotonic() + self.timeout
        while True:
            self.stop.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            self.connection.settimeout(min(0.2, remaining))
            try:
                return self.connection.recv_into(buffer)
            except TimeoutError:
                continue


class ResponseSocket:
    def __init__(self, socket, timeout, stop):
        self.socket, self.timeout, self.stop = socket, timeout, stop

    def __getattr__(self, name):
        return getattr(self.socket, name)

    def makefile(self, mode):
        return BufferedReader(CancellableReader(self.socket, self.timeout, self.stop))

    def close(self):
        # urllib closes its connection while the body can still be read. The context owns the socket.
        pass


@contextmanager
def open_until_stopped(request, timeout, stop):
    connections = []

    def connection_factory(connection_type):
        def create(host, **kwargs):
            connection = connection_type(host, **kwargs)
            connect = connection.connect

            def watched_connect():
                stop.check()
                connect()
                raw_socket = connection.sock
                connections.append(raw_socket)
                stop.attach(raw_socket)
                connection.sock = ResponseSocket(raw_socket, timeout, stop)

            connection.connect = watched_connect
            return connection
        return create

    class Http(HTTPHandler):
        def http_open(self, req):
            return self.do_open(connection_factory(HTTPConnection), req)

    class Https(HTTPSHandler):
        def https_open(self, req):
            return self.do_open(connection_factory(HTTPSConnection), req, context=self._context)

    try:
        stop.check()
        with build_opener(Http(), Https()).open(request, timeout=timeout) as response:
            yield response
    finally:
        for connection in connections:
            stop.detach(connection)
            connection.close()
