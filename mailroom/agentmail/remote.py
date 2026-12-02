"""Small authenticated SSH transport. Message data is JSON on stdin, never shell code."""
import json
import re
import subprocess
import sys
import uuid

from . import config

PROTOCOL = 1
# A request's bytes, either way: room for the files of a Mail-tab reply (mailbox.MAX_ANSWER_FILE_BYTES) or an agent's
# attachments (outbound.MAX_IMAGES_BYTES) once base64 has grown them by a third, and the text around them.
MAX_REQUEST = 40 * 1024 * 1024
TOO_LARGE = "request exceeds %d MiB" % (MAX_REQUEST >> 20)
UNSUPPORTED_OPERATION = "unsupported RPC operation"


class RemoteError(RuntimeError):
    pass


class RemoteUnavailable(RemoteError):
    """No configured peer, or SSH could not reach its RPC service."""


class RemoteOperationError(RemoteError):
    """The reachable peer refused or failed the operation, with its error text preserved."""

    def __init__(self, host: str, error: str):
        self.error = error
        super().__init__("%s: %s" % (host, error))


def is_session_id(sid):
    """Whether sid is a full session id as both CLIs write one: a UUID in its canonical form."""
    try:
        return isinstance(sid, str) and str(uuid.UUID(sid)) == sid
    except ValueError:
        return False


def identity(data):
    if not isinstance(data, dict) or data.get("cli") not in config.CLIS:
        raise ValueError("origin must identify Claude or Codex")
    if not is_session_id(data.get("id")):
        raise ValueError("origin must use a full canonical session UUID")
    for key in ("host", "name", "cwd"):
        if not isinstance(data.get(key), str) or len(data[key]) > 4096:
            raise ValueError("invalid origin " + key)
    return {k: data[k] for k in ("host", "cli", "id", "name", "cwd")}


def call(cfg, host, payload, timeout=None):
    """Send payload to host (a config remote_hosts name) over SSH, where config remote_command answers it, and return
    the response's result. Relays successful peer stderr without changing JSON stdout. Raises RemoteError when
    host is no configured peer, SSH fails or times out, or the answer is not valid or is an error."""
    alias = cfg["remote_hosts"].get(host)
    if not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", alias):
        raise RemoteUnavailable("host %r has no configured SSH peer" % host)
    request = dict(payload, protocol=PROTOCOL, source_host=cfg["host_id"], destination_host=host)
    wire = json.dumps(request)
    if len(wire.encode()) > MAX_REQUEST:
        raise RemoteError(TOO_LARGE)
    cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
           "-o", "ConnectionAttempts=1", "-o", "StrictHostKeyChecking=yes",
           "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=1",
           alias, cfg["remote_command"]]
    try:
        r = subprocess.run(cmd, input=wire, capture_output=True, text=True,
                           timeout=timeout or cfg["remote_timeout"])
    except subprocess.TimeoutExpired:
        raise RemoteUnavailable("%s: SSH operation timed out; outcome may be unknown; no automatic retry" % host)
    except OSError as e:
        raise RemoteUnavailable("%s: SSH could not start: %s" % (host, e))
    if r.returncode:
        raise RemoteUnavailable("%s: SSH failed (%d): %s" % (host, r.returncode, r.stderr.strip()[:500]))
    if r.stderr:
        print(r.stderr.rstrip(), file=sys.stderr)
    try:
        response = json.loads(r.stdout)
        if response.get("protocol") != PROTOCOL:
            raise ValueError("protocol mismatch")
    except (ValueError, AttributeError):
        raise RemoteError("%s: invalid RPC response; outcome may be unknown; no automatic retry" % host)
    if not response.get("ok"):
        raise RemoteOperationError(host, response.get("error", "RPC failed"))
    return response["result"]


def session_names(cfg, host, identities, timeout):
    """{(cli, session id): name} of identities ({(cli, session id)}, sessions on host) that have a name there, read on
    host by its rpc session-names (call, within timeout seconds; None for config remote_timeout). Raises RemoteError
    as call does, and when the answer names a session that was not asked for, or a name that is not text."""
    rows = call(cfg, host, {"op": "session-names", "sessions": [{"cli": c, "id": i} for c, i in sorted(identities)]},
                timeout=timeout)
    if not (isinstance(rows, list) and all(isinstance(r, dict) and isinstance(r.get("cli"), str)
                                           and isinstance(r.get("id"), str) and (r["cli"], r["id"]) in identities
                                           and isinstance(r.get("name"), str) for r in rows)):
        raise RemoteError("%s: its session-names answer is not understood: %r" % (host, rows))
    return {(r["cli"], r["id"]): r["name"] for r in rows}


def is_away(e):
    """Whether e, a RemoteError, says only that its peer cannot be reached or is too old for the operation: a peer to
    ask again later, not a failure."""
    return isinstance(e, RemoteUnavailable) or (isinstance(e, RemoteOperationError)
                                                and e.error == UNSUPPORTED_OPERATION)
