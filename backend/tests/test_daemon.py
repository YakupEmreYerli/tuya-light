import http.client
import json
import threading

import pytest

from tuya_light import backend, daemon

from test_light import FakeBulb  # noqa: E402


class CountingBulb(FakeBulb):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.closed = 0
        self.beats = 0
        self.beat_fails = False

    def close(self):
        self.closed += 1

    def heartbeat(self):
        self.beats += 1
        return {"Error": "gone"} if self.beat_fails else {}


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "devices.json"
    cfg.write_text(json.dumps([{"id": "abc123", "name": "Desk", "key": "k1", "ip": "10.0.0.5"}]))
    cfg.chmod(0o600)
    monkeypatch.setenv("TUYA_LIGHT_CONFIG", str(cfg))
    monkeypatch.setenv("TUYA_LIGHT_SCENES", str(tmp_path / "scenes.json"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    made = []

    def make(*a, **kw):
        made.append(CountingBulb())
        return made[-1]

    monkeypatch.setattr("tuya_light.light.tinytuya.BulbDevice", make)
    return cfg, made


def state(answer):
    assert answer["code"] == 0, answer
    return json.loads(answer["stdout"].strip().splitlines()[-1])


def test_connection_is_kept_between_commands(env):
    _, made = env
    runner = daemon.Runner()
    state(runner.run(["--json", "state"]))
    assert state(runner.run(["--json", "brightness", "20"]))["brightness"] == 20
    assert state(runner.run(["--json", "off"]))["on"] is False
    assert len(made) == 1 and made[0].closed == 0
    assert backend.open_light is not runner.pool.open_light  # restored after each command


def test_answers_like_the_command_line(env, capsys):
    from tuya_light import cli

    runner = daemon.Runner()
    via_daemon = runner.run(["--json", "state"])
    cli.main(["--json", "state"])
    assert via_daemon["stdout"] == capsys.readouterr().out


def test_a_light_that_is_really_gone_is_reported_after_one_retry(env, monkeypatch):
    _, made = env
    runner = daemon.Runner()
    state(runner.run(["--json", "state"]))
    made[0].fail = "Network Error: Device Unreachable"

    def gone(*a, **kw):
        made.append(CountingBulb())
        made[-1].fail = "Network Error: Device Unreachable"
        return made[-1]

    monkeypatch.setattr("tuya_light.light.tinytuya.BulbDevice", gone)
    answer = runner.run(["--json", "state"])
    assert answer["code"] == 2 and len(made) == 2 and made[0].closed == 1


def test_new_local_key_reopens(env):
    cfg, made = env
    runner = daemon.Runner()
    state(runner.run(["--json", "state"]))
    cfg.write_text(json.dumps([{"id": "abc123", "name": "Desk", "key": "k2", "ip": "10.0.0.5"}]))
    state(runner.run(["--json", "state"]))
    assert len(made) == 2 and made[0].closed == 1


def test_servers_and_wizards_are_not_run_inside(env):
    runner = daemon.Runner()
    for args in (["serve"], ["setup"], ["daemon"], ["mcp"]):
        answer = runner.run(args)
        assert answer["code"] == 1 and "not through the daemon" in answer["stderr"]
    # a scene that happens to be called "setup" is still just a scene
    assert "not through the daemon" not in runner.run(["--json", "scene", "setup"])["stderr"]


def test_bad_arguments_report_instead_of_exiting(env):
    answer = daemon.Runner().run(["brightness", "lots"])
    assert answer["code"] == 2 and "not a number" in answer["stderr"]


def test_heartbeat_keeps_or_drops(env):
    _, made = env
    runner = daemon.Runner()
    state(runner.run(["--json", "state"]))
    runner.heartbeat()
    assert made[0].beats == 1 and made[0].closed == 0
    made[0].beat_fails = True
    runner.heartbeat()
    assert made[0].closed == 1
    state(runner.run(["--json", "state"]))
    assert len(made) == 2


@pytest.fixture
def server(env):
    srv = daemon.Server(daemon.Runner())
    path = daemon.write_info(srv)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv, path
    srv.shutdown()
    srv.server_close()


def post(srv, body, token=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if host:
        headers["Host"] = host
    conn.request("POST", "/run", body=json.dumps(body), headers=headers)
    resp = conn.getresponse()
    return resp.status, json.loads(resp.read())


def test_info_file_is_private_and_points_at_the_server(server):
    srv, path = server
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(path.read_text())["url"] == srv.url


def test_http_needs_the_token(server):
    srv, _ = server
    assert post(srv, {"args": "--json state"})[0] == 403
    assert post(srv, {"args": "--json state"}, token="wrong")[0] == 403
    status, answer = post(srv, {"args": "--json state"}, token=srv.token)
    assert status == 200 and state(answer)["online"] is True


def test_http_refuses_a_foreign_host_name(server):
    srv, _ = server
    status, _ = post(srv, {"args": "--json state"}, token=srv.token, host="evil.example")
    assert status == 403


def test_http_takes_quoted_arguments(server):
    srv, _ = server
    status, answer = post(srv, {"args": "--json scene 'no such scene'"}, token=srv.token)
    assert status == 200 and "no such scene" in answer["stdout"] + answer["stderr"]
    assert post(srv, {"nope": 1}, token=srv.token)[0] == 400


def test_rename_shows_at_once(env):
    cfg, _ = env
    runner = daemon.Runner()
    assert state(runner.run(["--json", "state"]))["name"] == "Desk"
    cfg.write_text(json.dumps([{"id": "abc123", "name": "Lamp", "key": "k1", "ip": "10.0.0.5"}]))
    assert state(runner.run(["--json", "state"]))["name"] == "Lamp"


def test_no_runtime_dir_means_no_daemon(env, monkeypatch, capsys):
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert daemon.serve() == 1
    assert "not starting" in capsys.readouterr().err


def test_token_is_not_written_into_an_open_directory(env, tmp_path):
    open_dir = tmp_path / "run" / "tuya-light"
    open_dir.mkdir(parents=True)
    open_dir.chmod(0o777)
    srv = daemon.Server(daemon.Runner())
    try:
        with pytest.raises(daemon.UnsafeRuntimeDir):
            daemon.write_info(srv)
        assert not list(open_dir.iterdir())
    finally:
        srv.server_close()


def test_a_connection_the_bulb_closed_is_retried_silently(env):
    _, made = env
    runner = daemon.Runner()
    state(runner.run(["--json", "state"]))
    made[0].status = lambda: None  # the bulb dropped the idle connection
    assert state(runner.run(["--json", "state"]))["online"] is True
    assert len(made) == 2 and made[0].closed == 1


def test_a_fresh_connection_that_fails_is_not_retried(env):
    _, made = env
    runner = daemon.Runner()
    first = runner.run(["--json", "state"])
    assert first["code"] == 0
    runner.pool.drop()
    made.clear()
    import tuya_light.light as light_module
    original = light_module.tinytuya.BulbDevice

    def dead(*a, **kw):
        bulb = original(*a, **kw)
        bulb.fail = "Network Error: Device Unreachable"
        return bulb

    light_module.tinytuya.BulbDevice = dead
    try:
        answer = runner.run(["--json", "state"])
    finally:
        light_module.tinytuya.BulbDevice = original
    assert answer["code"] == 2 and len(made) == 1
