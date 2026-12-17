"""Tests for scripts/app_user_token.sh, with a stand-in for GitHub's login server and for `gh`."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "app_user_token.sh"
TOKEN = "ghu_" + "MadeUp" * 6
DEVICE_CODE = "device-code-made-up"
START = {
    "device_code": DEVICE_CODE,
    "user_code": "WDJB-MJHT",
    "verification_uri": "https://github.com/login/device",
    "expires_in": 900,
    "interval": 5,
}
GRANTED = {"access_token": TOKEN, "token_type": "bearer", "scope": ""}
PENDING = {"error": "authorization_pending", "error_description": "not yet"}


@pytest.fixture
def server():
    """Gives the answers in their order and records what was asked."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            asked.append((self.path, {k: v[0] for k, v in parse_qs(body).items()}))
            assert self.headers["Accept"] == "application/json"
            answer = answers.pop(0)
            status = answer if isinstance(answer, int) else 200
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(answer).encode())

        def log_message(self, *args):
            pass

    answers, asked = [], []
    http = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    http.answers, http.asked = answers, asked
    yield http
    http.shutdown()
    http.server_close()


@pytest.fixture
def run(server, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "gh": 'echo "$*" >>"$OUT/gh_args"\n'
        'if [ "$2" = list ]; then exit "${LIST_EXIT:-0}"; fi\ncat >"$OUT/secret"\nexit "${SET_EXIT:-0}"',
        "sleep": 'echo "$1" >>"$OUT/sleeps"',
    }
    for name, code in stubs.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{code}\n")
        (bin_dir / name).chmod(0o755)

    # A trace that somebody has switched on for curl would write the token to a file.
    (tmp_path / ".curlrc").write_text(f'trace-ascii = "{tmp_path}/trace"\n')

    def _run(*answers, args=("Iv23made-up",), shell=("bash",), **env):
        server.answers[:] = answers
        done = subprocess.run(
            [*shell, SCRIPT, *args],
            env={
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "OUT": str(tmp_path),
                "HOME": str(tmp_path),
                "APP_USER_TOKEN_TEST_URL": f"http://127.0.0.1:{server.server_port}",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        # Whatever happens, neither code that is worth something is shown.
        assert TOKEN not in done.stdout + done.stderr
        assert DEVICE_CODE not in done.stdout + done.stderr
        assert not (tmp_path / "trace").exists()
        return done

    return _run


def lines(path):
    return path.read_text().splitlines() if path.exists() else []


def test_the_token_goes_into_the_secret(run, server, tmp_path):
    done = run(START, PENDING, PENDING, GRANTED)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "secret").read_text() == TOKEN
    assert "WDJB-MJHT" in done.stdout and "https://github.com/login/device" in done.stdout
    assert lines(tmp_path / "gh_args")[-1] == (
        "secret set CODEX_REQUEST_TOKEN -R biodatageeks/bug-pipeline"
    )
    assert server.asked[0] == ("/login/device/code", {"client_id": "Iv23made-up"})
    assert server.asked[1:] == [
        (
            "/login/oauth/access_token",
            {
                "client_id": "Iv23made-up",
                "device_code": DEVICE_CODE,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
    ] * 3
    assert lines(tmp_path / "sleeps") == ["5", "5", "5"]


def test_a_trace_does_not_show_the_token(run, tmp_path):
    assert run(START, GRANTED, shell=("bash", "-x")).returncode == 0
    assert (tmp_path / "secret").read_text() == TOKEN


def test_it_slows_down_when_asked(run, tmp_path):
    slow = {"error": "slow_down", "interval": 12}
    assert run(START, {"error": "slow_down"}, slow, GRANTED).returncode == 0
    assert lines(tmp_path / "sleeps") == ["5", "10", "12"]


@pytest.mark.parametrize(
    "answers, reason",
    [
        ([START, {"error": "access_denied"}], "access_denied"),
        ([START, {"error": "expired_token"}], "expired_token"),
        ([{"error": "device_flow_disabled"}], "device_flow_disabled"),
        ([{"error": "Not Found"}], "GitHub did not"),  # a wrong client id
        ([START, {"access_token": ""}], "no token"),
        ([START, {**GRANTED, "expires_in": 28800, "refresh_token": "ghr_x"}], "expires"),
        ([START, {"error": f"odd {TOKEN}"}], "GitHub did not"),
        ([500], "GitHub did not"),
        ([START, 500, 500, 500], "GitHub did not"),
        ([START, 500, {"error": "incorrect_device_code"}], "incorrect_device_code"),
    ],
)
def test_no_secret_is_set(run, tmp_path, answers, reason):
    done = run(*answers)
    assert done.returncode != 0
    assert reason in done.stderr
    assert not (tmp_path / "secret").exists()


def test_a_short_network_failure_is_survived(run, server, tmp_path):
    assert run(START, 500, 502, PENDING, 500, 500, GRANTED).returncode == 0
    assert (tmp_path / "secret").read_text() == TOKEN
    assert len(server.asked) == 1 + 6


@pytest.mark.parametrize(
    "answers, env",
    [
        ([START, {**GRANTED, "expires_in": 28800}], {}),
        ([START, GRANTED], {"SET_EXIT": "1"}),
        ([START, 500, 500, 500], {}),  # the token may be in an answer that was lost
        ([START, 500, {"error": "incorrect_device_code"}], {}),
    ],
)
def test_a_token_that_is_not_stored_must_be_revoked(run, answers, env):
    assert "https://github.com/settings/apps/authorizations" in run(*answers, **env).stderr


def test_nothing_to_revoke_if_no_token_was_made(run):
    assert "revoke" not in run(START, {"error": "access_denied"}).stderr


@pytest.mark.parametrize(
    "url", ["https://example.com", "http://127.0.0.1.example.com:80", "http://127.0.0.1:80@example.com"]
)
def test_the_test_server_is_on_this_machine(run, tmp_path, url):
    done = run(START, GRANTED, APP_USER_TOKEN_TEST_URL=url)
    assert done.returncode != 0 and "APP_USER_TOKEN_TEST_URL" in done.stderr
    assert not (tmp_path / "gh_args").exists()


def test_it_stops_when_the_code_is_too_old(run, server, tmp_path):
    done = run({**START, "expires_in": 12}, *[PENDING] * 5)
    assert done.returncode != 0 and "too old" in done.stderr
    assert len(server.asked) == 1 + 2


def test_a_login_of_gh_that_cannot_set_secrets_is_found_first(run, server):
    assert run(START, GRANTED, LIST_EXIT="1").returncode != 0
    assert server.asked == []


def test_a_secret_that_was_not_set_is_an_error(run):
    done = run(START, GRANTED, SET_EXIT="1")
    assert done.returncode != 0
    assert "is set" not in done.stdout


@pytest.mark.parametrize("args", [(), ("a", "b"), ("",)])
def test_wrong_arguments(run, server, args):
    assert run(args=args).returncode != 0
    assert server.asked == []
