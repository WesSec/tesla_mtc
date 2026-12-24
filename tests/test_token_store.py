import json
import logging
import os
import subprocess
import sys
import threading
import time

import pytest
import requests

import fake_tesla
import main
import tesla_refresh
import token_store


@pytest.fixture
def tesla(monkeypatch):
    """Fakes Tesla's token endpoint: records the refresh tokens sent and answers from a list."""
    sent, answers = [], []

    def post(url, data=None, timeout=None, allow_redirects=True):
        assert allow_redirects is False  # a redirect would send the token to another address
        sent.append(data["refresh_token"])
        status, body = answers.pop(0)
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(main.requests, "post", post)
    monkeypatch.setenv("TESLA_REFRESH_TOKEN", "env-1")
    return sent, answers


def ok(refresh_token=None):
    body = {"access_token": "access", "expires_in": 3600}
    return 200, dict(body, refresh_token=refresh_token) if refresh_token else body


def test_new_token_is_used_in_the_same_run_and_the_next(tesla):
    sent, answers = tesla
    answers += [ok("new-1"), ok("new-2"), ok()]
    auth = main.TeslaAuth()
    auth.get_new_access_token()
    auth.get_new_access_token()
    main.TeslaAuth().get_new_access_token()
    assert sent == ["env-1", "new-1", "new-2"]


def test_changed_env_token_wins(tesla, monkeypatch):
    sent, answers = tesla
    answers += [ok("new-1"), ok()]
    main.TeslaAuth().get_new_access_token()
    monkeypatch.setenv("TESLA_REFRESH_TOKEN", "env-2")
    main.TeslaAuth().get_new_access_token()
    assert sent == ["env-1", "env-2"]


def test_unchanged_token_is_kept(tesla):
    sent, answers = tesla
    answers += [ok(), ok("env-1"), ok()]
    for _ in range(3):
        main.TeslaAuth().get_new_access_token()
    assert sent == ["env-1"] * 3


def test_unreadable_file_falls_back_to_env():
    path = os.environ["TESLA_TOKEN_FILE"]
    os.makedirs(os.path.dirname(path))
    for content in ("not json", "[]", "{}"):
        with open(path, "w") as f:
            f.write(content)
        assert token_store.load("env-1") == "env-1"


def test_failing_to_save_does_not_stop_the_run(tesla, monkeypatch, tmp_path, caplog):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("TESLA_TOKEN_FILE", str(tmp_path / "file" / "token.json"))
    tesla[1].append(ok("secret-new"))
    assert main.TeslaAuth().get_new_access_token()["access_token"] == "access"
    assert "Could not save" in caplog.text
    assert "secret-new" not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_file_is_private():
    token_store.save("env-1", "new-1")
    assert os.stat(os.environ["TESLA_TOKEN_FILE"]).st_mode & 0o777 == 0o600


def test_rejected_token_is_explained(tesla, caplog):
    tesla[1].append((401, {"error": "login_required"}))
    with caplog.at_level(logging.ERROR), pytest.raises(requests.HTTPError):
        main.TeslaAuth().get_new_access_token()
    assert "TESLA_REFRESH_TOKEN" in caplog.text


def test_answer_without_access_token_is_not_saved(tesla):
    tesla[1].append((200, {}))
    assert tesla_refresh.refresh_if_due() == tesla_refresh.FAILED
    assert token_store.last_refresh("env-1") == 0


# --- Periodic refresh -------------------------------------------------------------------

def test_refresh_only_when_due(tesla, monkeypatch):
    sent, answers = tesla
    answers += [ok("new-1"), ok("new-2")]
    start = time.time()
    for day in (0, 1, 6.9, 7.1, 8):
        monkeypatch.setattr(time, "time", lambda day=day: start + day * 86400)
        assert tesla_refresh.refresh_if_due() == tesla_refresh.OK
    assert sent == ["env-1", "new-1"]


def test_new_env_token_is_refreshed_at_once(tesla, monkeypatch):
    sent, answers = tesla
    answers += [ok("new-1"), ok()]
    tesla_refresh.refresh_if_due()
    monkeypatch.setenv("TESLA_REFRESH_TOKEN", "env-2")
    tesla_refresh.refresh_if_due()
    assert sent == ["env-1", "env-2"]


@pytest.mark.parametrize("name, value", [("TESLA_REFRESH_DAYS", "0"), ("TESLA_REFRESH_TOKEN", "")])
def test_refresh_switched_off_or_not_configured(tesla, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert tesla_refresh.refresh_if_due() == tesla_refresh.OK
    assert tesla[0] == []


@pytest.mark.parametrize("status, expected", [(401, tesla_refresh.REJECTED), (503, tesla_refresh.FAILED)])
def test_failed_refresh_is_tried_again(tesla, status, expected):
    tesla[1].extend([(status, {}), ok()])
    assert tesla_refresh.refresh_if_due() == expected
    assert tesla_refresh.refresh_if_due() == tesla_refresh.OK
    assert len(tesla[0]) == 2


def test_no_refresh_when_the_new_token_cannot_be_kept(tesla, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("TESLA_TOKEN_FILE", str(tmp_path / "file" / "token.json"))
    assert tesla_refresh.refresh_if_due() == tesla_refresh.FAILED
    assert tesla[0] == []


# --- Real processes and real HTTP, against a server that accepts every token only once ------

@pytest.fixture
def strict_tesla(monkeypatch):
    server = fake_tesla.make_server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("TESLA_AUTH_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("TESLA_REFRESH_TOKEN", "refresh-0")
    yield server
    server.shutdown()
    server.server_close()


def run_refresh():
    return subprocess.run([sys.executable, tesla_refresh.__file__], capture_output=True, text=True, timeout=60)


def test_next_process_uses_the_saved_token(strict_tesla):
    path = os.environ["TESLA_TOKEN_FILE"]
    for expected in (1, 2):
        result = run_refresh()
        assert result.returncode == tesla_refresh.OK, result.stderr
        assert strict_tesla.refreshes == expected
        assert "refresh-" not in result.stdout + result.stderr  # tokens never end up in the log
        with open(path) as f:
            stored = json.load(f)
        assert stored["refresh_token"] == f"refresh-{expected}"
        with open(path, "w") as f:  # long ago, so the next process refreshes again
            json.dump(dict(stored, refreshed=1), f)

    os.unlink(path)  # what happens without the Docker volume
    assert run_refresh().returncode == tesla_refresh.REJECTED


def test_redirect_does_not_pass_the_token_on(strict_tesla, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{strict_tesla.server_port}/token")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, fmt, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Redirect) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("TESLA_AUTH_URL", f"http://127.0.0.1:{server.server_port}")
        assert run_refresh().returncode == tesla_refresh.FAILED
        server.shutdown()
    assert strict_tesla.refreshes == 0
