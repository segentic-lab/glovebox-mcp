"""connect_remote's target file, password sources and probes, against small in-process fake
VNC and RDP servers (no display, no real remote computer needed)."""
import json
import os
import socket
import struct
import threading

import pytest

import remote


@pytest.fixture
def targets(tmp_path, monkeypatch):
    path = tmp_path / "remotes.json"
    monkeypatch.setenv("GLOVEBOX_REMOTES", str(path))

    def write(data):
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return path
    return write


def test_missing_file_means_no_targets(tmp_path, monkeypatch):
    monkeypatch.setenv("GLOVEBOX_REMOTES", str(tmp_path / "none.json"))
    assert remote.load() == {}


def test_default_path_is_xdg(monkeypatch, tmp_path):
    monkeypatch.delenv("GLOVEBOX_REMOTES", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert remote.config_path() == str(tmp_path / "glovebox" / "remotes.json")


@pytest.mark.parametrize("entry, says", [
    ({"protocol": "ssh", "host": "a"}, "protocol"),
    ({"protocol": "rdp"}, "host"),
    ({"protocol": "rdp", "host": "-oProxyCommand=x"}, "host"),
    ({"protocol": "rdp", "host": "a", "port": 70000}, "port"),
    ({"protocol": "rdp", "host": "a", "size": "big"}, "size"),
    ({"protocol": "rdp", "host": "a", "certificate": "yes"}, "certificate"),
    ({"protocol": "rdp", "host": "a", "user": "x\n/p:injected"}, "line break"),
    ({"protocol": "rdp", "host": "a", "bogus": 1}, "unknown keys"),
    ({"protocol": "rdp", "host": "a", "keyboard": "si; rm -rf"}, "keyboard"),
])
def test_bad_entries_are_refused_with_a_reason(targets, entry, says):
    targets({"t": entry})
    with pytest.raises(remote.RemoteError) as e:
        remote.load()
    assert says in e.value.error and e.value.fix


def test_public_view_hides_every_password_source(targets):
    targets({"a": {"protocol": "rdp", "host": "h", "user": "u", "password": "s3cret"},
             "b": {"protocol": "vnc", "host": "h", "password_file": "/x"},
             "c": {"protocol": "vnc", "host": "h", "password_env": "X"}})
    shown = json.dumps([remote.public(t) for t in remote.load().values()])
    assert "s3cret" not in shown and "/x" not in shown and '"X"' not in shown and "password" not in shown
    assert '"certificate"' in json.dumps(remote.public(remote.load()["a"]))     # RDP only


def test_password_sources(targets, tmp_path, monkeypatch):
    pw = tmp_path / "pw"
    pw.write_text("from-file\n")
    pw.chmod(0o600)
    monkeypatch.setenv("REMOTE_PW", "from-env")
    targets({"f": {"protocol": "vnc", "host": "h", "password_file": str(pw)},
             "e": {"protocol": "vnc", "host": "h", "password_env": "REMOTE_PW"},
             "m": {"protocol": "vnc", "host": "h", "password_env": "NOT_SET_ANYWHERE"},
             "n": {"protocol": "vnc", "host": "h"}})
    t = remote.load()
    assert remote.password(t["f"]) == ("from-file", [])
    assert remote.password(t["e"]) == ("from-env", [])
    assert remote.password(t["n"]) == ("", [])
    with pytest.raises(remote.RemoteError):
        remote.password(t["m"])
    pw.chmod(0o644)
    assert remote.password(t["f"])[1], "a world-readable password file must be warned about"


# ---- a fake VNC server -----------------------------------------------------------------------

def _serve(handler):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        with conn:
            try:
                handler(conn)
            except OSError:
                pass
        srv.close()
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


def _vnc(password, size=(1366, 768)):
    def handler(c):
        c.sendall(b"RFB 003.008\n")
        c.recv(12)
        c.sendall(b"\x01\x02")                       # one type: VNC authentication
        assert c.recv(1) == b"\x02"
        challenge = os.urandom(16)
        c.sendall(challenge)
        answer = c.recv(16)
        if answer != remote._vnc_response(password, challenge):
            reason = b"wrong password"
            c.sendall(struct.pack(">I", 1) + struct.pack(">I", len(reason)) + reason)
            return
        c.sendall(struct.pack(">I", 0))
        assert c.recv(1) == b"\x01"                  # shared
        name = b"test desktop"
        c.sendall(struct.pack(">HH", *size) + b"\0" * 16 + struct.pack(">I", len(name)) + name)
    return handler


def test_vnc_password_is_padded_and_cut_at_8_bytes():
    # RFB keys are the first 8 password bytes, zero-padded. (The answer itself was checked live
    # against x11vnc, which accepted it.)
    challenge = bytes(range(16))
    assert remote._vnc_response("secret", challenge).hex() == remote._vnc_response("secret\0\0", challenge).hex()
    assert remote._vnc_response("12345678", challenge) == remote._vnc_response("123456789", challenge)


def test_vnc_probe_reads_the_remote_screen_size():
    port = _serve(_vnc("secret"))
    t = {"name": "x", "protocol": "vnc", "host": "127.0.0.1", "port": port}
    assert remote.probe_vnc(t, "secret") == {"width": 1366, "height": 768, "desktop": "test desktop"}


def test_vnc_probe_reports_a_rejected_password():
    port = _serve(_vnc("secret"))
    t = {"name": "x", "protocol": "vnc", "host": "127.0.0.1", "port": port}
    with pytest.raises(remote.RemoteError) as e:
        remote.probe_vnc(t, "wrong")
    assert "rejected the password" in e.value.error and "wrong password" in e.value.error


def test_vnc_probe_hands_unknown_security_to_the_viewer():
    def handler(c):
        c.sendall(b"RFB 003.008\n")
        c.recv(12)
        c.sendall(b"\x01\x13")                       # VeNCrypt only
        c.recv(1)
    port = _serve(handler)
    assert remote.probe_vnc({"name": "x", "host": "127.0.0.1", "port": port}, "") == {"auth": [19]}


def test_probes_name_a_closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(remote.RemoteError) as e:
        remote.probe_rdp({"name": "x", "protocol": "rdp", "host": "127.0.0.1", "port": port})
    assert "cannot connect" in e.value.error


def test_rdp_probe_tells_rdp_from_something_else():
    def rdp(c):
        c.recv(19)
        c.sendall(bytes.fromhex("0300001300" "d0" "0000123400" "02" "00" "0800" "02000000"))
    port = _serve(rdp)
    assert remote.probe_rdp({"name": "x", "host": "127.0.0.1", "port": port}) == {}

    def http(c):
        c.recv(19)
        c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
    port = _serve(http)
    with pytest.raises(remote.RemoteError) as e:
        remote.probe_rdp({"name": "x", "host": "127.0.0.1", "port": port})
    assert "does not answer as an RDP server" in e.value.error


def test_rdp_certificate_problem_names_the_pin(tmp_path):
    """FreeRDP's log on an IP-addressed Windows machine (as seen live on a Windows 11 VM)."""
    import server
    log = tmp_path / "app.log"
    log.write_text(
        "[22:01:01:001] [1:2] [ERROR][com.freerdp.crypto] - [tls_print_certificate_name_mismatch_error]: "
        "@           WARNING: CERTIFICATE NAME MISMATCH!           @\n"
        "[22:01:01:001] [1:2] [ERROR][com.freerdp.crypto] - [tls_print_certificate_name_mismatch_error]: "
        "Common Name (CN):\n"
        "[22:01:01:001] [1:2] [ERROR][com.freerdp.crypto] - [tls_print_certificate_name_mismatch_error]: "
        "\tDESKTOP-AB12CD3\n"
        "[22:01:01:002] [1:2] [WARN][com.freerdp.crypto] - [tls_print_new_certificate_warn]: The fingerprint "
        "for the host key sent by the remote host is 67:00:2e:d3:be:8c:d1:13:a3:69:ce:20:bc:69:ff:f4:6c:e0:44:57:"
        "ca:8d:95:c9:51:ef:52:f4:19:f4:da:c8\n")
    error, fix = server._rdp_certificate_problem(str(log))
    assert "DESKTOP-AB12CD3" in error
    assert '"certificate": "fingerprint:sha256:67002ed3be8cd113a369ce20bc69fff46ce04457ca8d95c951ef52f419f4dac8"' in fix
    clean = tmp_path / "clean.log"
    clean.write_text("[WARN] keycode 0x08 -> no RDP scancode found\n")
    assert server._rdp_certificate_problem(str(clean)) is None


def test_a_plain_password_file_name_sits_next_to_the_targets_file(targets, tmp_path):
    path = targets({"t": {"protocol": "rdp", "host": "h", "password_file": "t.pass"}})
    (path.parent / "t.pass").write_text("next-to-it\n")
    (path.parent / "t.pass").chmod(0o600)
    assert remote.password(remote.load()["t"]) == ("next-to-it", [])
