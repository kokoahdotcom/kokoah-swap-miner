"""Keys of the nodes that want one. The config never holds a key: its `rpc_keys` names, for a node's address as the
config has it, the file the key is in, and how the node takes it:

    "rpc_keys": {"https://api.trongrid.io": {"file": "trongrid.key", "header": "TRON-PRO-API-KEY"},
                 "https://base.example.com/v2/{key}": {"file": "base-node.key"}}

With `header`, the key goes in that request header, to the address and every path under it; a node that also answers
without one is asked without it while there is no key file. With `{key}` in the address, the key takes that place as the
request is made; such an address is left out of the config while there is no key file.

The service gets a key file as a systemd credential named node- and the file's name; a program started by hand finds it in
the folder KOKOAH_SWAP_RPC_KEYS_DIR. What is logged names the address as the config has it, and a key that a node repeats
in its answer is blotted out (`scrub`).
"""

from __future__ import annotations

import contextlib
import copy
import os
import re
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

PLACE = "{key}"
CREDENTIAL = "node-"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
KEY = re.compile(r"[A-Za-z0-9._~-]{8,512}")  # nothing that could end a header or an address, or change by quoting
_seen: dict[str, str] = {}  # file name -> its key, read once a process


def addresses(config: dict) -> list[str]:
    """Every node address the config names."""
    out = [config.get("bittensor_rpc"), *(config.get("bittensor") or {}).get("rpc_fallbacks", ())]
    pacer = config.get("rpc_pacer") or {}
    out += [pacer.get("upstream"), *(s.get("upstream") for s in pacer.get("spares", ()))]
    for c in (config.get("chains") or {}).values():
        out += [c.get("rpc"), *c.get("rpc_fallbacks", ()), *c.get("log_rpcs", ()), *c.get("http", ())]
    return [u for u in out if u]


def entry(keys: dict, url: str) -> dict | None:
    """The `rpc_keys` entry for an address: its own, or that of an address it is under."""
    u = url.rstrip("/") + "/"
    return next((e for base, e in (keys or {}).items() if u.startswith(base.rstrip("/") + "/")), None)


def problems(config: dict) -> list[str]:
    """What is wrong with the config's `rpc_keys`: no service starts with any of it."""
    keys, out = config.get("rpc_keys") or {}, []
    for url, e in keys.items():
        p = urlsplit(url)
        if p.scheme != "https" and p.hostname not in ("127.0.0.1", "localhost", "::1"):
            out.append(f"rpc_keys: {url} is not https: the key would travel in the clear")
        if not isinstance(e, dict) or not NAME.fullmatch(str(e.get("file") or "")):
            out.append(f"rpc_keys: {url} needs `file`, the name of the file its key is in")
        elif (PLACE in url) == bool(e.get("header")):
            out.append(f"rpc_keys: {url} takes its key either in a `header` or at {PLACE} in the address")
        if e and isinstance(e, dict) and e.get("header") and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", str(e["header"])):
            out.append(f"rpc_keys: {url}: {e['header']!r} is not a header's name")
        if PLACE in (p.hostname or ""):
            out.append(f"rpc_keys: {url}: a key in a host name would show in every lookup")
    out += [f"{u} has {PLACE} and no entry in rpc_keys" for u in addresses(config) if PLACE in u and not entry(keys, u)]
    return out


def read(name: str) -> str | None:
    """The key in the file `name`, or None if there is no such file. A file that holds anything but a key stops the
    service: the text says which file, never what is in it."""
    if name in _seen:
        return _seen[name]
    for folder, file in ((os.environ.get("CREDENTIALS_DIRECTORY"), CREDENTIAL + name), (os.environ.get("KOKOAH_SWAP_RPC_KEYS_DIR"), name)):
        if folder and (Path(folder) / file).is_file():
            key = (Path(folder) / file).read_text(errors="replace").strip()
            if not KEY.fullmatch(key):
                raise SystemExit(f"{name}: not a node's key (one line of letters, digits and . _ ~ -)")
            _seen[name] = key
            return key
    return None


def without(config: dict, drop: Callable[[str], bool]) -> tuple[dict, list[str]]:
    """The config without the node addresses `drop` says, and those addresses. A chain whose first address goes starts
    with its next one; one with none left raises ValueError."""
    gone = [u for u in addresses(config) if drop(u)]
    if not gone:
        return config, []
    out = copy.deepcopy(config)
    keep = lambda us: [u for u in us if u not in gone]  # noqa: E731
    if out.get("bittensor", {}).get("rpc_fallbacks"):
        out["bittensor"]["rpc_fallbacks"] = keep(out["bittensor"]["rpc_fallbacks"])
    pacer = out.get("rpc_pacer") or {}
    if "spares" in pacer:
        pacer["spares"] = [s for s in pacer["spares"] if s.get("upstream") not in gone]
    if pacer.get("upstream") in gone:
        if not pacer.get("spares"):
            raise ValueError("rpc_pacer: no upstream left without a key")
        pacer.update(pacer["spares"].pop(0))
    if out.get("bittensor_rpc") in gone:
        raise ValueError("bittensor_rpc can't be used without its key")
    for name, c in (out.get("chains") or {}).items():
        for k in ("rpc_fallbacks", "log_rpcs", "http", "no_logs"):
            if k in c:
                c[k] = keep(c[k])
        if "log_max" in c:
            c["log_max"] = {u: n for u, n in c["log_max"].items() if u not in gone}
        if c.get("rpc") in gone:
            if not c.get("rpc_fallbacks"):
                raise ValueError(f"{name}: no endpoint left without a key")
            c["rpc"] = c["rpc_fallbacks"].pop(0)
    return out, gone


def request(url: str, data: bytes, headers: dict, keys: dict) -> urllib.request.Request:
    """The POST to a node, with its key if it has one. ConnectionError, naming the address as the config has it, if the
    address can't be used without the key."""
    e = entry(keys, url)
    key = read(e["file"]) if e else None
    if PLACE in url and not key:
        raise ConnectionError(f"no key for {url}")
    req = urllib.request.Request(url.replace(PLACE, key) if key else url, data, headers)
    if key and e.get("header"):
        req.add_unredirected_header(e["header"], key)  # never sent on to another host by a redirect
    return req


def scrub(raw: bytes) -> bytes:
    """A node's answer with any key of ours in it blotted out (some repeat the address or the key in an error)."""
    for key in _seen.values():
        raw = raw.replace(key.encode(), b"***")
    return raw


def _blotted(v):
    return scrub(v) if isinstance(v, bytes) else scrub(v.encode(errors="surrogateescape")).decode(errors="surrogateescape") \
        if isinstance(v, str) else v


@contextlib.contextmanager
def quiet():
    """Around a request to a node: an error it raises carries no key either. A node may repeat one in its status line, in
    an answer that is no HTTP, or in the address it sends us on to, and the error's text is logged."""
    try:
        yield
    except Exception as e:
        todo, done = [e], set()
        while _seen and todo:  # the error, those it came from (a traceback shows them) and those it holds (URLError)
            x = todo.pop()
            if id(x) in done:
                continue
            done.add(id(x))
            with contextlib.suppress(AttributeError, TypeError):
                x.args = tuple(_blotted(a) for a in x.args)
            for k in ("msg", "reason", "strerror", "line", "url", "filename", "object", "doc"):
                v = getattr(x, k, None)
                if isinstance(v, (str, bytes)) and _blotted(v) != v:
                    with contextlib.suppress(AttributeError, TypeError):
                        setattr(x, k, _blotted(v))
            todo += [y for y in (x.__cause__, x.__context__, getattr(x, "reason", None), *x.args) if isinstance(y, BaseException)]
        raise
