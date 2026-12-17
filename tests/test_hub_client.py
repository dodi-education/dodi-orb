import json
import socket
import threading
import time

import pytest

from hub import HubClient, HubError

PAIRED = {"status": "paired", "error": None, "kids": [{"id": "1", "name": "Mia"}], "activeKidId": "1"}


class FakeHub:
    """Answers like dodi-hub: the state first, then one line per request."""

    def __init__(self, path):
        self.path, self.got, self.conn = str(path), [], None
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                self.conn, _ = self.server.accept()
            except OSError:
                return
            self.say({"event": "state", "state": PAIRED})
            for line in self.conn.makefile("r"):
                message = json.loads(line)
                self.got.append(message)
                if message["method"] == "pair":
                    self.say({"id": message["id"], "error": "already_paired"})
                elif message["method"] != "silence":
                    self.say({"id": message["id"], "result": {"echo": message["params"]}})

    def say(self, message):
        self.conn.sendall((json.dumps(message) + "\n").encode())

    def hang_up(self):
        self.conn.shutdown(socket.SHUT_RDWR)


def wait_for(check):
    for _ in range(200):
        if check():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


@pytest.fixture
def hub(tmp_path):
    fake = FakeHub(tmp_path / "hub.sock")
    client = HubClient(fake.path, retry_seconds=0.02)
    client.start()
    wait_for(lambda: client.is_paired)
    yield fake, client
    client.stop()
    fake.server.close()


def test_knows_the_state_and_gets_answers(hub):
    fake, client = hub
    assert client.snapshot() == PAIRED
    assert client.request("conversation_start", {"a": "ü"}) == {"echo": {"a": "ü"}}
    with pytest.raises(HubError) as e:
        client.request("pair", {"code": "x"})
    assert e.value.code == "already_paired"
    fake.say({"event": "state", "state": {**PAIRED, "status": "unpaired"}})
    wait_for(lambda: not client.is_paired)


def test_a_lost_hub_ends_the_waiting_and_is_found_again(hub):
    fake, client = hub
    errors = []

    def ask():
        try:
            client.request("silence")
        except HubError as e:
            errors.append(e.code)

    waiting = threading.Thread(target=ask)
    waiting.start()
    wait_for(lambda: fake.got)
    fake.hang_up()
    waiting.join(timeout=2)
    assert errors == ["unavailable"]
    wait_for(lambda: client.is_paired)


def test_without_a_hub_everything_says_unavailable(tmp_path):
    client = HubClient(str(tmp_path / "nothing.sock"), retry_seconds=0.02)
    client.start()
    assert client.is_available is False
    with pytest.raises(HubError):
        client.request("state")
    client.send("conversation_end")  # only logs
    client.stop()
