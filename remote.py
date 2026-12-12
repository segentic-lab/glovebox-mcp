"""Remote desktops for connect_remote: the list of allowed targets, their passwords, and a short
probe of each target before a display is started.

The agent names a target; it never passes a host or a password. Targets live in a JSON file the
person writes (GLOVEBOX_REMOTES, default ~/.config/glovebox/remotes.json):

    {
      "win-test": {"protocol": "rdp", "host": "192.168.1.20", "user": "tester",
                   "password_file": "win-test.pass"},
      "mac-mini": {"protocol": "vnc", "host": "mac-mini.local", "password_env": "MAC_VNC_PASSWORD"}
    }

A host that is not in the file cannot be reached through glovebox. A password_file given as a plain
name sits next to the targets file. Passwords come from a file, an
environment variable or the entry itself, and reach the client through its environment (VNC) or
its stdin (RDP), never through a command line that `ps` would show.
"""
from __future__ import annotations

import json
import os
import re
import socket
import stat
import struct

PROTOCOLS = {"vnc": 5900, "rdp": 3389}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CERT = re.compile(r"^(tofu|ignore|deny|fingerprint:[A-Za-z0-9:,]+)$")
KEYS = {"protocol", "host", "port", "user", "domain", "password", "password_file", "password_env",
        "size", "certificate", "keyboard", "note"}
PROBE_TIMEOUT = 8.0


class RemoteError(Exception):
    def __init__(self, error: str, fix: str = ""):
        super().__init__(error)
        self.error, self.fix = error, fix


def config_path() -> str:
    p = os.environ.get("GLOVEBOX_REMOTES", "").strip()
    if p:
        return os.path.expanduser(p)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "glovebox", "remotes.json")


EXAMPLE = ('{"win-test": {"protocol": "rdp", "host": "192.168.1.20", "user": "tester", '
           '"password_file": "win-test.pass"}}')


def load() -> dict:
    """{name: entry} from the targets file; {} when the file does not exist."""
    path = config_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise RemoteError(f"cannot read the remote targets file {path}: {e}",
                          f"fix the JSON in {path}; the shape is {EXAMPLE}") from None
    if not isinstance(data, dict):
        raise RemoteError(f"{path} must hold a JSON object of named targets", f"the shape is {EXAMPLE}")
    out = {}
    for name, entry in data.items():
        if not NAME.fullmatch(str(name)) or not isinstance(entry, dict):
            raise RemoteError(f"{path}: target {name!r} is not a name (letters, digits, . _ -) with an object",
                              f"the shape is {EXAMPLE}")
        unknown = set(entry) - KEYS
        if unknown:
            raise RemoteError(f"{path}: target {name!r} has unknown keys {sorted(unknown)}",
                              f"allowed keys: {', '.join(sorted(KEYS))}")
        proto = str(entry.get("protocol", "")).lower()
        if proto not in PROTOCOLS:
            raise RemoteError(f"{path}: target {name!r} needs \"protocol\": \"vnc\" or \"rdp\"",
                              "Windows: rdp; macOS Screen Sharing: vnc; Linux: vnc or rdp (xrdp, GNOME)")
        host = str(entry.get("host", "")).strip()
        if not host or any(c.isspace() for c in host) or host.startswith(("-", "/")):
            raise RemoteError(f"{path}: target {name!r} needs a \"host\" (name or address)", f"the shape is {EXAMPLE}")
        port = entry.get("port", PROTOCOLS[proto])
        if not isinstance(port, int) or not 0 < port < 65536:
            raise RemoteError(f"{path}: target {name!r} has a bad port {port!r}", "use a number from 1 to 65535")
        size = entry.get("size", "")
        if size and not re.fullmatch(r"\d{3,5}x\d{3,5}", str(size)):
            raise RemoteError(f"{path}: target {name!r} has a bad size {size!r}", "use WIDTHxHEIGHT, e.g. 1440x900")
        cert = str(entry.get("certificate", "tofu"))
        if not CERT.fullmatch(cert):
            raise RemoteError(f"{path}: target {name!r} has a bad certificate rule {cert!r}",
                              "use tofu (trust the first certificate seen), ignore, deny or fingerprint:sha256:<hex>")
        kbd = str(entry.get("keyboard", ""))
        if kbd and not re.fullmatch(r"[A-Za-z]{2,8}(\([A-Za-z0-9_]{1,30}\))?", kbd):
            raise RemoteError(f"{path}: target {name!r} has a bad keyboard layout {kbd!r}",
                              "use the remote's X layout name, e.g. si, de, fr, gb or si(nodeadkeys)")
        for k in ("user", "domain"):
            v = str(entry.get(k, ""))
            if "\n" in v or "\r" in v:
                raise RemoteError(f"{path}: target {name!r} has a line break in {k!r}", f"remove it from {k}")
        out[name] = {"name": name, "protocol": proto, "host": host, "port": port,
                     "user": str(entry.get("user", "")), "domain": str(entry.get("domain", "")),
                     "size": str(size), "certificate": cert, "keyboard": kbd, "note": str(entry.get("note", ""))[:300],
                     "_secret": {k: entry[k] for k in ("password", "password_file", "password_env") if k in entry}}
    return out


def public(t: dict) -> dict:
    """What the agent may see of a target: no password, no password location."""
    return {k: v for k, v in t.items() if not k.startswith("_") and v != ""
            and not (k == "certificate" and t["protocol"] != "rdp")}


def password(t: dict) -> tuple[str, list]:
    """(password or '', warnings). Raises RemoteError if a named source is missing."""
    s, warnings = t["_secret"], []
    if "password_env" in s:
        v = os.environ.get(str(s["password_env"]))
        if v is None:
            raise RemoteError(f"target {t['name']!r}: the environment variable {s['password_env']} is not set",
                              "set it where the glovebox server starts (the MCP client's env), then retry")
        pw = v
    elif "password_file" in s:
        p = os.path.expanduser(str(s["password_file"]))
        if not os.path.isabs(p):        # a plain name: next to the targets file (works in the container too)
            p = os.path.join(os.path.dirname(config_path()), p)
        try:
            st = os.stat(p)
            with open(p, encoding="utf-8") as f:
                pw = f.read().rstrip("\r\n")
        except OSError as e:
            raise RemoteError(f"target {t['name']!r}: cannot read its password file: {e.strerror}",
                              "create the file with the password on one line, readable only by you (chmod 600)") from None
        if st.st_mode & (stat.S_IRGRP | stat.S_IROTH):
            warnings.append(f"the password file of {t['name']!r} is readable by other users: chmod 600 it")
    elif "password" in s:
        pw = str(s["password"])
        try:
            if os.stat(config_path()).st_mode & (stat.S_IRGRP | stat.S_IROTH):
                warnings.append("the remote targets file holds a password and is readable by other users: chmod 600 it")
        except OSError:
            pass
    else:
        pw = ""
    if "\n" in pw or "\r" in pw:
        raise RemoteError(f"target {t['name']!r}: the password holds a line break", "store the password on one line")
    return pw, warnings


# ---- probes: fail early, before a display starts, with a reason a person can act on ----------

def _connect(t: dict) -> socket.socket:
    try:
        return socket.create_connection((t["host"], t["port"]), timeout=PROBE_TIMEOUT)
    except socket.gaierror:
        raise RemoteError(f"the host {t['host']} of target {t['name']!r} does not resolve",
                          "check the name in the targets file, or use the IP address") from None
    except (TimeoutError, socket.timeout):
        raise RemoteError(f"{t['host']}:{t['port']} did not answer within {PROBE_TIMEOUT:.0f} s",
                          "check that the machine is on, on a network this computer (or container) reaches, "
                          "and that a firewall lets the port through") from None
    except OSError as e:
        raise RemoteError(f"cannot connect to {t['host']}:{t['port']}: {e.strerror or e}",
                          f"check that remote access ({t['protocol'].upper()}) is turned on at the remote machine "
                          "and listens on that port") from None


def _recv(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        part = s.recv(n - len(buf))
        if not part:
            raise RemoteError("the VNC server closed the connection during the handshake",
                              "another viewer may hold it exclusively, or it refused this computer")
        buf += part
    return buf


def _vnc_response(pw: str, challenge: bytes) -> bytes:
    """RFB 'VNC authentication': DES of the challenge with the first 8 password bytes, each
    byte's bits mirrored (the protocol's own quirk)."""
    from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
    from cryptography.hazmat.primitives.ciphers import Cipher, modes
    key = bytes(int(f"{b:08b}"[::-1], 2) for b in pw.encode("latin-1", "replace")[:8].ljust(8, b"\0"))
    enc = Cipher(TripleDES(key * 3), modes.ECB()).encryptor()     # 3DES with one key three times = DES
    return enc.update(challenge) + enc.finalize()


def probe_vnc(t: dict, pw: str) -> dict:
    """Handshake up to the server's desktop size. Returns {"width", "height", "desktop"} or
    {"auth": <types>} when the server only offers security this probe does not speak (the
    viewer may still: TigerVNC handles VeNCrypt/TLS). Raises RemoteError on a refused password."""
    with _connect(t) as s:
        version = _recv(s, 12)
        if not version.startswith(b"RFB "):
            raise RemoteError(f"{t['host']}:{t['port']} is not a VNC server (it answered {version[:12]!r})",
                              "check the port; VNC servers usually listen on 5900")
        minor = int(version[8:11]) if version[4:7] == b"003" else 8
        minor = 8 if minor >= 8 else 7 if minor == 7 else 3
        s.sendall(b"RFB 003.%03d\n" % minor)
        if minor == 3:
            types = [struct.unpack(">I", _recv(s, 4))[0]]
        else:
            count = _recv(s, 1)[0]
            if count == 0:
                n = struct.unpack(">I", _recv(s, 4))[0]
                raise RemoteError(f"the VNC server refused the connection: {_recv(s, n).decode(errors='replace')}",
                                  "check the server's settings")
            types = list(_recv(s, count))
        if 1 in types:
            chosen = 1
        elif 2 in types:
            chosen = 2
        else:
            return {"auth": types}
        if minor != 3:
            s.sendall(bytes([chosen]))
        if chosen == 2:
            if not pw:
                raise RemoteError(f"the VNC server of target {t['name']!r} asks for a password and the target has none",
                                  "add password_file, password_env or password to the target")
            s.sendall(_vnc_response(pw, _recv(s, 16)))
        if chosen == 2 or minor == 8:
            result = struct.unpack(">I", _recv(s, 4))[0]
            if result != 0:
                reason = ""
                if minor == 8:
                    try:
                        reason = _recv(s, struct.unpack(">I", _recv(s, 4))[0]).decode(errors="replace")
                    except RemoteError:
                        pass
                raise RemoteError(f"the VNC server of target {t['name']!r} rejected the password"
                                  + (f": {reason}" if reason else ""),
                                  "check the password (VNC uses only its first 8 characters); on a Mac it is the "
                                  "one under Screen Sharing → 'VNC viewers may control screen with password'")
        s.sendall(b"\x01")                      # shared: leave other viewers connected
        w, h = struct.unpack(">HH", _recv(s, 4))
        _recv(s, 16)
        name_len = struct.unpack(">I", _recv(s, 4))[0]
        desktop = _recv(s, min(name_len, 256)).decode(errors="replace")
        return {"width": w, "height": h, "desktop": desktop}


def probe_rdp(t: dict) -> dict:
    """RDP's own login runs in the client (NLA); here only: does the port answer as RDP?"""
    with _connect(t) as s:
        # X.224 Connection Request with an RDP Negotiation Request (TLS | CredSSP)
        s.sendall(bytes.fromhex("030000130ee000000000000100080003000000"))
        try:
            reply = s.recv(19)
        except (TimeoutError, socket.timeout):
            reply = b""
        if len(reply) < 11 or reply[0] != 3 or reply[5] != 0xD0:
            raise RemoteError(f"{t['host']}:{t['port']} does not answer as an RDP server",
                              "check the port (3389 by default) and that Remote Desktop is turned on")
        return {}
