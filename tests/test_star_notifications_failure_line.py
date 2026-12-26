"""The line that a failed star run posts, sent to a local receiver instead of the webhook."""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parent.parent / ".github/workflows/star-notifications.yml"
RUN_URL = "https://github.com/lufox-digital/maint/actions/runs/1"


def failure_step():
    """The last step of the job, so it also sees a failed upload of the state."""
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["check-stars"]["steps"][-1]


@pytest.fixture
def receiver():
    """An HTTP server that answers every POST with `status` and keeps the requests."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, self.headers["Content-Type"], json.loads(body)))
            self.send_response(self.server.status)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.status, server.received = 200, received
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def run_step(server):
    """Run the step's script the way Actions does, with the receiver as webhook."""
    return subprocess.run(
        ["bash", "-e", "-c", failure_step()["run"]], capture_output=True, text=True, timeout=60,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "RUN_URL": RUN_URL,
             "MATRIX_WEBHOOK_URL": f"http://127.0.0.1:{server.server_port}/webhook/secret"})


def test_a_failed_run_posts_one_line_with_the_link_to_its_log(receiver):
    result = run_step(receiver)
    assert result.returncode == 0, result.stderr
    assert len(receiver.received) == 1
    path, content_type, payload = receiver.received[0]
    assert (path, content_type) == ("/webhook/secret", "application/json")
    assert payload == {
        "text": f"⚠️ The daily star report failed: [run log]({RUN_URL})",
        "html": f'⚠️ The daily star report failed: <a href="{RUN_URL}">run log</a>',
    }


def test_a_refused_line_fails_the_step_without_naming_the_webhook(receiver):
    receiver.status = 500
    result = run_step(receiver)
    assert result.returncode != 0
    assert "secret" not in result.stdout + result.stderr


def test_the_step_runs_only_after_a_failure_and_links_its_own_run():
    step = failure_step()
    assert step["if"] == "${{ failure() }}"
    assert step["env"] == {
        "MATRIX_WEBHOOK_URL": "${{ secrets.MATRIX_WEBHOOK_URL }}",
        "RUN_URL": "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
    }
