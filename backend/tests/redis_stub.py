"""Minimal in-memory RESP server for local tests (no redis-server available).

Implements only the commands the application uses: PING, EVAL (the fixed-window
quota Lua script), LPUSH, LTRIM, BLPOP, DEL, FLUSHDB.  It is test scaffolding,
not production code, and lives outside the application package.
"""
import socket
import threading


class _RedisStub:
    def __init__(self):
        self.keys = {}
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)

    def _incr(self, key):
        value = int(self.keys.get(key, 0)) + 1
        self.keys[key] = value
        return value

    def _expire(self, key, seconds):
        # Tests do not rely on real expiry; keep the key present.
        return 1 if key in self.keys else 0

    def handle(self, args):
        command = args[0].upper()
        if command in ("PING", "CLIENT", "HELLO", "RESET", "SETNAME", "SELECT"):
            # Connection handshakes issued by redis-py: acknowledge and move on.
            if command == "PING":
                return "PONG"
            if command == "HELLO":
                return {"version": "6-stub", "proto": 2, "id": "stub", "mode": "standalone",
                        "role": "master", "modules": []}
            return "OK"
        if command == "EVAL":
            # The only script used is the fixed-window INCR/EXPIRE quota.
            # Arguments: script, numkeys, key, window...
            key = args[2]
            with self.lock:
                return self._incr(key)
        if command == "LPUSH":
            key = args[1]
            values = args[2:]
            with self.condition:
                self.keys.setdefault(key, [])
                for value in values:
                    self.keys[key].insert(0, value)
                self.condition.notify_all()
            return len(self.keys[key])
        if command == "LTRIM":
            key = args[1]
            start, end = int(args[2]), int(args[3])
            with self.lock:
                current = self.keys.get(key, [])
                length = len(current)
                if start < 0:
                    start = max(length + start, 0)
                if end < 0:
                    end = length + end
                end = min(end, length - 1)
                self.keys[key] = current[start:end + 1] if end >= start else []
            return "OK"
        if command == "BLPOP":
            key = args[1]
            with self.condition:
                self.condition.wait_for(lambda: bool(self.keys.get(key)), timeout=0.2)
                values = self.keys.get(key)
                if values:
                    return [key, values.pop(0)]
                return None
        if command == "DEL":
            with self.lock:
                removed = 0
                for key in args[1:]:
                    if key in self.keys:
                        del self.keys[key]
                        removed += 1
                return removed
        if command == "FLUSHDB":
            with self.lock:
                self.keys.clear()
            return "OK"
        raise ValueError(f"Unsupported stub command: {command}")


def _encode(value):
    if value is None:
        return b"$-1\r\n"
    if isinstance(value, int):
        return f":{value}\r\n".encode()
    if isinstance(value, str):
        return f"${len(value)}\r\n{value}\r\n".encode()
    if isinstance(value, list):
        parts = [f"*{len(value)}\r\n".encode()]
        parts.extend(_encode(item) for item in value)
        return b"".join(parts)
    if isinstance(value, dict):
        parts = [f"*{len(value) * 2}\r\n".encode()]
        for key, item in value.items():
            parts.append(_encode(str(key)))
            parts.append(_encode(item))
        return b"".join(parts)
    raise TypeError(value)


def _read_command(conn_file):
    header = conn_file.readline()
    if not header:
        return None
    if header[0:1] != b"*":
        raise ValueError("Expecting RESP array")
    count = int(header[1:])
    args = []
    for _ in range(count):
        bulk_header = conn_file.readline()
        if bulk_header[0:1] != b"$":
            raise ValueError("Expecting RESP bulk string")
        length = int(bulk_header[1:])
        payload = conn_file.read(length)
        conn_file.read(2)  # trailing CRLF
        args.append(payload.decode())
    return args


class RedisStubServer:
    def __init__(self, host="127.0.0.1", port=0):
        self.host = host
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind((host, port))
        self._socket.listen(8)
        self.port = self._socket.getsockname()[1]
        self.stub = _RedisStub()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _serve(self):
        self._socket.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._socket.accept()
            except socket.timeout:
                continue
            except OSError:
                # The listening socket was closed by stop(); exit quietly.
                return
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn):
        conn_file = conn.makefile("rb")
        try:
            while not self._stop.is_set():
                try:
                    args = _read_command(conn_file)
                except (ConnectionError, ValueError):
                    break
                if args is None:
                    break
                try:
                    result = self.stub.handle(args)
                    conn.sendall(_encode(result))
                except Exception as error:  # pragma: no cover - defensive
                    conn.sendall(f"-ERR {error}\r\n".encode())
                    break
        finally:
            conn.close()

    def stop(self):
        self._stop.set()
        self._socket.close()
        self._thread.join(timeout=2)
