"""JSON-RPC 2.0 peer, transport-agnostic and bidirectional.

One Peer per connection. The transport hands every received line to
`handle_line` and gives the Peer a `send` callable for outgoing lines.
- Requests from the other side run on a small thread pool (a slow method never
  blocks the reader), and their replies go out through `send`.
- `request()` sends a core→host call (the plan's `host.*` methods) and returns a
  Future resolved by the matching response.
- `notify()` sends an event (no id, no reply).
- Methods named in `inline` run on the READER thread, in arrival order, instead
  of the pool. They must not block: the downloads actor (aio_core/downloads.py)
  uses this so run states, exits and intents reach it in the order the host
  sent them (the pool would reorder them). Such a handler returns a Future;
  its result becomes the reply when it resolves (any handler may do this).

Desktop: transport_fd.py feeds it fd 3 and writes fd 4. Android:
transport_inproc.py shares the interpreter with its host, so it skips the text
form both ways: `handle_message` takes a parsed message and `send_obj` receives
each outgoing message as a dict (one JSON encode per page message instead of
an encode and a re-parse).

Error codes follow JSON-RPC 2.0; application errors use APP_ERROR with
`data.type` set to the Python exception class, so a host can tell a refused
call (ValueError/TypeError: bad input) from a failure (OSError: disk).
"""

from __future__ import annotations

import itertools
import json
import sys
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
APP_ERROR = -32000

Handler = Callable[[dict[str, Any]], Any]


def _finite(v: Any) -> Any:
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return None
    if isinstance(v, dict):
        return {k: _finite(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_finite(x) for x in v]
    return v


def wire_json(obj: Any) -> str:
    """One message line, always valid JSON the host can parse, written the way
    JSON.stringify would write the same value:
    - NaN/±Infinity become null (Python would write the invalid `Infinity`; a
      ledger number like 1e400 parses to inf and would otherwise take down
      the whole scan reply);
    - a lone UTF-16 surrogate (a JSON "\\ud800" escape round-trips into a
      Python str) is written escaped, as JSON.stringify does; ensure_ascii=False
      output could not be encoded as UTF-8 at all.
    The common case costs one dumps and one isascii/encode check."""
    try:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ValueError:
        obj = _finite(obj)
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if not line.isascii():
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:
            line = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return line


class RpcError(Exception):
    """A response's error, raised from a Future returned by Peer.request."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class Peer:
    def __init__(self, send: Callable[[str], None] | None, methods: dict[str, Handler], workers: int = 8,
                 inline: frozenset[str] | set[str] = frozenset(),
                 send_obj: Callable[[dict[str, Any]], None] | None = None):
        """Give `send` (one wire line per message) or `send_obj` (the message
        dict; the receiver must not keep or change it). Either is called under
        the send lock, one message at a time, and must not call back into this
        Peer synchronously (the lock is not re-entrant)."""
        assert (send is None) != (send_obj is None), "exactly one of send / send_obj"
        self._send_raw = send
        self._send_obj = send_obj
        self._methods = methods
        self._inline = frozenset(inline)
        self._send_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="aio-core-rpc")
        self._ids = itertools.count(1)
        self._pending: dict[int, Future] = {}
        self._pending_lock = threading.Lock()
        self._closed = False

    # ── outgoing ──
    def _send(self, obj: dict[str, Any]) -> None:
        with self._send_lock:
            if self._send_obj is not None:
                self._send_obj(obj)
            else:
                self._send_raw(wire_json(obj))

    def notify(self, method: str, params: Any = None) -> None:
        if self._closed:
            return
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: Any = None) -> Future:
        fut: Future = Future()
        rid = next(self._ids)
        with self._pending_lock:
            self._pending[rid] = fut
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except Exception as e:  # transport gone
            with self._pending_lock:
                self._pending.pop(rid, None)
            fut.set_exception(e)
        return fut

    # ── incoming ──
    def handle_line(self, line: str | bytes) -> None:
        if isinstance(line, bytes):
            line = line.decode("utf-8")
        if not line.strip():
            return
        try:
            msg = json.loads(line)
        except ValueError as e:
            self._send({"jsonrpc": "2.0", "id": None,
                        "error": {"code": PARSE_ERROR, "message": f"parse error: {e}"}})
            return
        self.handle_message(msg)

    def handle_message(self, msg: Any) -> None:
        """One received message, already parsed (handle_line's second half)."""
        if not isinstance(msg, dict):
            self._send({"jsonrpc": "2.0", "id": None,
                        "error": {"code": INVALID_REQUEST, "message": "not an object"}})
            return
        if "method" in msg:
            if msg.get("method") in self._inline:
                self._run_method(msg)
            else:
                self._pool.submit(self._run_method, msg)
        elif "id" in msg:
            self._resolve(msg)

    def _resolve(self, msg: dict[str, Any]) -> None:
        with self._pending_lock:
            fut = self._pending.pop(msg.get("id"), None)
        if fut is None:
            return
        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            fut.set_exception(RpcError(err.get("code", APP_ERROR), err.get("message", ""), err.get("data")))
        else:
            fut.set_result(msg.get("result"))

    def _run_method(self, msg: dict[str, Any]) -> None:
        mid = msg.get("id")
        is_notification = "id" not in msg
        name = msg.get("method")
        handler = self._methods.get(name) if isinstance(name, str) else None
        if handler is None:
            if not is_notification:
                self._send({"jsonrpc": "2.0", "id": mid,
                            "error": {"code": METHOD_NOT_FOUND, "message": f"unknown method {name!r}"}})
            return
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if not is_notification:
                self._send({"jsonrpc": "2.0", "id": mid,
                            "error": {"code": INVALID_PARAMS, "message": "params must be an object"}})
            return
        try:
            result = handler(params)
        except Exception as e:
            self._reply_error(name, mid, is_notification, e)
            return
        if isinstance(result, Future):
            def _done(f: Future) -> None:
                try:
                    value = f.result()
                except Exception as e:  # noqa: BLE001 - reported to the caller
                    self._reply_error(name, mid, is_notification, e)
                    return
                if not is_notification:
                    self._send({"jsonrpc": "2.0", "id": mid, "result": value})
            result.add_done_callback(_done)
            return
        if not is_notification:
            self._send({"jsonrpc": "2.0", "id": mid, "result": result})

    def _reply_error(self, name: Any, mid: Any, is_notification: bool, e: BaseException) -> None:
        # Logged on stderr (the host drains it into its log); the caller gets
        # the class and message, never a silent success.
        tb = "".join(traceback.format_exception(type(e), e, e.__traceback__))
        print(f"[aio_core] {name} failed:\n{tb}", file=sys.stderr, flush=True)
        if not is_notification:
            code = INVALID_PARAMS if isinstance(e, (TypeError, ValueError, KeyError)) else APP_ERROR
            self._send({"jsonrpc": "2.0", "id": mid,
                        "error": {"code": code, "message": str(e) or type(e).__name__,
                                  "data": {"type": type(e).__name__}}})

    def close(self) -> None:
        """Stop accepting work and fail every outstanding host request."""
        self._closed = True
        with self._pending_lock:
            pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(RpcError(APP_ERROR, "connection closed"))
        self._pool.shutdown(wait=True)
