"""main.py bağlantıları: her durdurma yolu süren hareket sırasını keser, meşgulken
yeni hareket reddedilir, reddedilen istek besleme sayımını kapatmaz."""

import asyncio
import threading

import pytest
from fastapi.testclient import TestClient

import actuator
import main

STEPS_PER_MM = 640


class HoldingBoard:
    """Step komutunda 'running' kalır: hareket sırası ilk adımda bekler."""

    def __init__(self):
        self.is_connected = True
        self.commands: list[dict] = []
        self.started = threading.Event()
        self.running = 0
        self.t = 0

    def get_status_age(self):
        return 0.01

    def get_status(self):
        self.t += 100
        return {"t": self.t, "running": self.running, "pos": 0, "homed": 0, "lim": 0, "lstop": 0}

    def send_command(self, command, **_kw):
        self.commands.append(command)
        if command["cmd"] == "step":
            self.running = 1
            self.started.set()
        elif command["cmd"] == "stop":
            self.running = 0
        return {"sent": True, "raw_command": "x", "reply": {"ok": 1}, "raw_reply": "", "timed_out": False}

    def steps(self):
        return [c for c in self.commands if c["cmd"] == "step"]


@pytest.fixture
def board(monkeypatch, isolated_motion_params_config, isolated_feed_total_state):
    fake = HoldingBoard()
    monkeypatch.setattr(main, "bridge", fake)
    monkeypatch.setattr(main, "_feed_counting", False)
    monkeypatch.setattr(main.feed_totalizer, "_state_path", isolated_feed_total_state)
    yield fake
    main.actuator_ctl.abort()
    main.actuator_ctl.wait(5)


def _start_homing(board):
    main.actuator_ctl.home()
    assert board.started.wait(2)


def _assert_aborted(board):
    main.actuator_ctl.wait(5)
    assert not main.actuator_ctl.busy
    assert main.actuator_ctl.state == "error" and "durduruldu" in main.actuator_ctl.message
    assert len(board.steps()) == 1


@pytest.mark.parametrize("url", ["/motor/stop", "/motor/stop-all"])
def test_stop_endpoints_abort_the_sequence(board, url):
    _start_homing(board)
    assert TestClient(main.app).post(url).status_code == 200
    _assert_aborted(board)


def test_fault_path_aborts_the_sequence(board):
    _start_homing(board)
    main._trigger_fault("deneme", "hata")
    _assert_aborted(board)


def test_rule_stop_aborts_the_sequence(board, monkeypatch):
    class Violation:
        stop_motor = True

    monkeypatch.setattr(main.rules_store, "get_rules", lambda: [{"source": "stm32"}])
    monkeypatch.setattr(main, "evaluate_rules", lambda *a: ([Violation()], []))
    _start_homing(board)

    async def one_round():
        task = asyncio.create_task(main._rule_engine_loop())
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(one_round())
    _assert_aborted(board)


def test_abort_between_two_steps_blocks_the_next_command(board):
    ctl = actuator.Actuator(lambda: board, lambda: {})
    ctl.abort()
    with pytest.raises(actuator.ActuatorError):
        ctl._send({"cmd": "step"})
    assert board.commands == []


@pytest.mark.parametrize(
    "url,body",
    [
        ("/motor/step", {"dir": 0, "delay": 500, "steps": 10}),
        ("/motor/feed-start", {"dir": 0, "speed_mms": 1.0, "distance_mm": 10.0, "use_assist": False,
                               "use_rot": False, "use_dc": False}),
    ],
)
def test_busy_rejects_other_motion(board, url, body):
    _start_homing(board)
    r = TestClient(main.app).post(url, json=body)
    assert r.status_code == 409 and "sürüyor" in r.json()["detail"], r.text
    assert len(board.steps()) == 1


def test_rejected_jog_keeps_feed_counting(board, monkeypatch):
    main._set_feed_counting(True)
    board.running = 1  # besleme sürüyor
    r = TestClient(main.app).post("/actuator/jog", json={"dir": 0, "distance_mm": 5})
    assert r.status_code == 409
    assert main._feed_counting is True


def test_accepted_move_stops_feed_counting(board):
    main._set_feed_counting(True)
    _start_homing(board)
    assert main._feed_counting is False
