"""One owned Node subprocess. Sent requests are never replayed."""
from __future__ import annotations
import atexit
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from . import paths


class CampusError(RuntimeError):
    def __init__(self, code: str, retry_after_ms: int | None = None, model_evidence=None):
        self.code = code
        self.retry_after_ms = retry_after_ms
        self.model_evidence = model_evidence
        super().__init__(code)


def _absolute_path(value: str, item: str) -> Path:
    """Expand a configured path without following a key-file symlink."""
    text = str(value).strip()
    if not text or any(character in text for character in ("\x00", "\n", "\r")):
        raise CampusError("SECURE_KEY_LOCATION" if item == "secure.key_file" else "PATH_INVALID")
    expanded = Path(os.path.expandvars(os.path.expanduser(text)))
    if not expanded.is_absolute():
        raise CampusError("SECURE_KEY_LOCATION" if item == "secure.key_file" else "PATH_NOT_ABSOLUTE")
    return expanded


def gateway_environment(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return the child environment for the owned Node gateway.

    The state directory and the secure-key location come from the frozen path
    resolver and explicit environment slots.  A missing Linux key is left
    missing so the first protected operation fails with a precise code; it is
    never replaced with a plaintext path or an implicit key beside the data.
    """
    source = dict(os.environ if env is None else env)
    defaults = paths.default_paths(env=source)
    explicit_state = (
        source.get("OPENTHU_STATE_DIR")
        or source.get("THU_ASSISTANT_STATE_DIR")
    )
    if explicit_state:
        state = _absolute_path(explicit_state, "storage.state_dir")
    else:
        # The gateway owns session/credential state, so it must follow the
        # same layered configuration as catalog.state_root().  Falling back
        # only to paths.default_paths() would split Python state and gateway
        # state when storage.state_dir comes from the config file.
        try:
            from .configuration import ConfigurationError, load_config
            state = load_config(env=source).storage.state_dir
        except (ConfigurationError, OSError, ValueError):
            state = defaults.state_dir
    result = dict(source)
    result["OPENTHU_STATE_DIR"] = str(state)
    result["THU_ASSISTANT_STATE_DIR"] = str(state)

    data_dir = (
        source.get("OPENTHU_SECURE_DATA_DIR")
        or source.get("THU_SECURE_DATA_DIR")
        or str(state)
    )
    data = _absolute_path(data_dir, "storage.state_dir")
    result["OPENTHU_SECURE_DATA_DIR"] = str(data)
    result["THU_SECURE_DATA_DIR"] = str(data)

    configured_key = source.get("OPENTHU_SECURE_KEY_FILE") or source.get("THU_SECURE_KEY_FILE")
    if configured_key:
        key = _absolute_path(configured_key, "secure.key_file")
        result["OPENTHU_SECURE_KEY_FILE"] = str(key)
        result["THU_SECURE_KEY_FILE"] = str(key)
    else:
        default_key = defaults.config_file.parent / "keys" / "master.key"
        if default_key.is_file():
            result["OPENTHU_SECURE_KEY_FILE"] = str(default_key)
            result["THU_SECURE_KEY_FILE"] = str(default_key)
        else:
            result.pop("OPENTHU_SECURE_KEY_FILE", None)
            result.pop("THU_SECURE_KEY_FILE", None)

    backend = source.get("OPENTHU_SECURE_BACKEND") or source.get("THU_SECURE_BACKEND")
    if backend:
        result["OPENTHU_SECURE_BACKEND"] = backend
        result["THU_SECURE_BACKEND"] = backend

    python = source.get("OPENTHU_PYTHON") or source.get("THU_PYTHON") or sys.executable
    node = source.get("OPENTHU_NODE") or source.get("THU_NODE") or find_node(source)
    result["OPENTHU_PYTHON"] = str(python)
    result["THU_PYTHON"] = str(python)
    result["OPENTHU_NODE"] = str(node)
    result["THU_NODE"] = str(node)

    learn_dir = source.get("OPENTHU_LEARN_SESSION_DIR") or source.get("THU_LEARN_SESSION_DIR")
    if not learn_dir:
        if os.name == "nt":
            base = source.get("LOCALAPPDATA") or source.get("APPDATA")
            learn_dir = str(Path(base) / "LearnAssistant") if base else str(state / "LearnAssistant")
        else:
            learn_dir = str(state / "LearnAssistant")
    result["OPENTHU_LEARN_SESSION_DIR"] = str(learn_dir)
    result["THU_LEARN_SESSION_DIR"] = str(learn_dir)
    result["THU_ACCESS_STATE_DIR"] = source.get("THU_ACCESS_STATE_DIR") or str(state / "THUAccess")

    # Resolve the two repository-level runtime helpers from the installed
    # layout descriptor (wheel) or the live checkout.  Without this the child
    # gateway would have to guess a path relative to its own directory, which
    # only works inside a src/ checkout.
    if not result.get("THU_ACCESS_HELPER"):
        helper = paths.resolve_resource("source.windows_auth")
        if helper.available and helper.path is not None:
            result["THU_ACCESS_HELPER"] = str(helper.path)
    if not result.get("THU_MADMODEL_DIR"):
        vendor = paths.resolve_resource("source.madmodel_proxy")
        if vendor.available and vendor.path is not None:
            result["THU_MADMODEL_DIR"] = str(vendor.path.parent)
    return result


def find_node(source=os.environ):
    """Node.js on PATH, else in a usual install folder.

    Desktop agents are often started with a shorter PATH than a terminal, so
    one that never configured Openthu can still start the gateway.
    """
    found = shutil.which("node", path=source.get("PATH") or source.get("Path"))
    if found or os.name != "nt":
        return found or "node"
    folders = [source.get("NVM_SYMLINK"), "C:\\nvm4w\\nodejs",
               source.get("ProgramFiles") and os.path.join(source["ProgramFiles"], "nodejs"),
               source.get("LOCALAPPDATA") and os.path.join(source["LOCALAPPDATA"], "Programs", "nodejs"),
               source.get("APPDATA") and os.path.join(source["APPDATA"], "nvm", "current")]
    for folder in filter(None, folders):
        candidate = os.path.join(folder, "node.exe")
        if os.path.isfile(candidate):
            return candidate
    return "node"


_control = ContextVar('gateway_control', default=(None, None))


@contextmanager
def request_control(cancel_event=None, progress=None):
    token = _control.set((cancel_event, progress))
    try:
        yield
    finally:
        _control.reset(token)


@dataclass
class Pending:
    process: subprocess.Popen
    event: threading.Event = field(default_factory=threading.Event)
    response: dict | None = None
    status: str = 'QUEUED'
    progress: object = None


class GatewayClient:
    def __init__(self, argv=None, env=None):
        resolved = gateway_environment() if env is None else env
        self.argv = argv or [resolved.get('THU_NODE') or os.environ.get('THU_NODE', 'node'),
                             str(Path(__file__).with_name('gateway.js')), '--stdio']
        self.env = resolved
        self.lock = threading.RLock()
        self.process = None
        self.pending = {}
        self.starts = 0
        self.closed = False

    def _start(self):
        if self.closed:
            raise CampusError('GATEWAY_EXITED')
        if self.process is None or self.process.poll() is not None:
            try:
                proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, encoding='utf-8', bufsize=1, env=self.env,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            except OSError:
                raise CampusError('CAMPUS_GATEWAY_UNAVAILABLE') from None
            self.process = proc
            self.starts += 1
            threading.Thread(target=self._read, args=(proc,), daemon=True).start()
        return self.process

    def _read(self, proc):
        try:
            for line in proc.stdout:
                response = json.loads(line)
                with self.lock:
                    item = self.pending.get(response.get('request_id'))
                    if item is None or item.process is not proc:
                        continue
                    if response.get('type') == 'progress':
                        item.status = response.get('status', item.status)
                        if item.progress:
                            try:
                                item.progress(item.status)
                            except Exception:
                                pass
                    else:
                        item.response = response
                        item.event.set()
        except (ValueError, OSError, TypeError, AttributeError):
            pass
        finally:
            self._retire(proc)

    def _retire(self, proc):
        with self.lock:
            if self.process is proc:
                self.process = None
            for item in self.pending.values():
                if item.process is proc and not item.event.is_set():
                    item.response = {'ok': False, 'error': {'code': 'GATEWAY_EXITED'}}
                    item.event.set()
            if proc.poll() is None:
                proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _send(self, proc, message):
        try:
            proc.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
            proc.stdin.flush()
        except (OSError, ValueError):
            self._retire(proc)
            raise CampusError('GATEWAY_EXITED') from None

    def call(self, command, *, timeout=240, cancel_event=None, progress=None, **arguments):
        if cancel_event and cancel_event.is_set():
            raise CampusError('CANCELLED')
        request_id = uuid.uuid4().hex
        with self.lock:
            proc = self._start()
            item = Pending(proc, progress=progress)
            self.pending[request_id] = item
            try:
                self._send(proc, {'type': 'request', 'request_id': request_id,
                                 'timeout_ms': int(timeout * 1000), 'command': {'command': command, **arguments}})
            except Exception:
                self.pending.pop(request_id, None)
                raise
        deadline = time.monotonic() + timeout
        try:
            while not item.event.wait(0.05):
                cancelled = cancel_event is not None and cancel_event.is_set()
                if cancelled or time.monotonic() >= deadline:
                    code = 'CANCELLED' if cancelled else 'QUEUE_TIMEOUT' if item.status == 'QUEUED' else 'CAMPUS_GATEWAY_TIMEOUT'
                    with self.lock:
                        try:
                            self._send(proc, {'type': 'cancel', 'request_id': request_id})
                        except CampusError:
                            pass
                    if not item.event.wait(2):
                        self._retire(proc)
                    error=(item.response or {}).get('error',{})
                    raise CampusError(code,model_evidence=error.get('model_evidence'))
            response = item.response or {}
            if not response.get('ok'):
                error = response.get('error', {})
                raise CampusError(error.get('code', 'CAMPUS_ACCESS_FAILED'), error.get('retry_after_ms'),error.get('model_evidence'))
            return response['result']
        except (KeyboardInterrupt, SystemExit):
            self._retire(proc)
            raise
        finally:
            with self.lock:
                self.pending.pop(request_id, None)

    def close(self):
        with self.lock:
            self.closed = True
            proc = self.process
        if proc is not None:
            try:
                proc.stdin.close()
                proc.wait(timeout=2)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
            self._retire(proc)


_client = GatewayClient()
atexit.register(_client.close)


def gateway(command: str, **arguments):
    cancel, progress = _control.get()
    return _client.call(command, cancel_event=cancel, progress=progress, **arguments)


def close_gateway():
    _client.close()
