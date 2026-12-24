"""actuator: homing sırası, iptal ve yazılım sınırı (sahte kart üzerinde)."""

import threading

import pytest

import actuator
import motion_calc
import motion_params

STEPS_PER_MM = 640


class SimBoard:
    """Firmware'in ilgili davranışı: geri switch konumda, hareket anında biter.
    `carriage` fiziksel konum (mm), geri switch carriage <= 0 iken basılı."""

    def __init__(self, carriage=200.0, switch_works=True):
        self.carriage = carriage
        self.switch_works = switch_works
        self.is_connected = True
        self.pos = 1234
        self.homed = 0
        self.lstop = 0
        self.t = 0
        self.commands: list[dict] = []
        self.on_step = None

    def lim(self):
        return 1 if self.switch_works and self.carriage <= 0 else 0

    def get_status_age(self):
        return 0.01

    def get_status(self):
        self.t += 100
        return {"t": self.t, "running": 0, "pos": self.pos, "homed": self.homed, "lim": self.lim(), "lstop": self.lstop}

    def send_command(self, command):
        self.commands.append(command)
        if command["cmd"] == "step":
            self._step(command)
        elif command["cmd"] == "zero":
            self.pos, self.homed = 0, 1
        elif command["cmd"] == "unhome":
            self.homed = 0
        return {"sent": True, "reply": {"ok": 1}, "timed_out": False}

    def _step(self, c):
        steps, self.lstop = c["steps"], 0
        if c["dir"] == actuator.DIR_BACK:
            to_switch = round(self.carriage * STEPS_PER_MM)
            if self.switch_works and steps >= to_switch > 0:
                steps, self.lstop = to_switch, 1
            self.carriage -= steps / STEPS_PER_MM
            self.pos -= steps
        else:
            self.carriage += steps / STEPS_PER_MM
            self.pos += steps
        if self.on_step:
            self.on_step()


def _make(board, **params):
    values = {**motion_params.DEFAULTS, **params}
    return actuator.Actuator(lambda: board, lambda: values)


def _run(ctl, action):
    action()
    ctl.wait(10)
    assert not ctl.busy


def test_homing_ends_offset_from_switch_and_zeroes():
    board = SimBoard(carriage=200.0)
    ctl = _make(board)
    _run(ctl, ctl.home)
    assert ctl.state == "done", ctl.message
    assert (board.pos, board.homed) == (0, 1)
    assert board.carriage == pytest.approx(3.0, abs=0.01)
    assert [c["cmd"] for c in board.commands] == ["unhome", "step", "step", "step", "step", "zero"]
    assert [c["dir"] for c in board.commands if c["cmd"] == "step"] == [1, 0, 1, 0]


def test_homing_starting_on_switch_skips_search():
    board = SimBoard(carriage=0.0)
    ctl = _make(board)
    _run(ctl, ctl.home)
    assert ctl.state == "done", ctl.message
    assert [c["dir"] for c in board.commands if c["cmd"] == "step"] == [0, 1, 0]


def test_homing_fails_when_switch_never_triggers():
    board = SimBoard(carriage=5000.0, switch_works=False)
    ctl = _make(board)
    _run(ctl, ctl.home)
    assert ctl.state == "error"
    assert "ulaşılamadı" in ctl.message
    assert board.homed == 0


@pytest.mark.parametrize("abort_on", [1, 2, 3, 4])
def test_stop_during_homing_sends_no_further_step(abort_on):
    board = SimBoard(carriage=200.0)
    ctl = _make(board)

    def on_step():
        if sum(c["cmd"] == "step" for c in board.commands) == abort_on:
            threading.Thread(target=ctl.abort).start()
            ctl._abort.wait(1)

    board.on_step = on_step
    _run(ctl, ctl.home)
    assert ctl.state == "error"
    assert sum(c["cmd"] == "step" for c in board.commands) == abort_on
    assert board.homed == 0


def test_move_cut_short_by_external_stop_is_an_error():
    board = SimBoard(carriage=10.0)
    board.homed, board.pos = 1, 6400

    def cut():
        board.pos -= 100

    board.on_step = cut
    ctl = _make(board)
    _run(ctl, lambda: ctl.jog(actuator.DIR_FWD, 5.0))
    assert ctl.state == "error"


def test_rewind_returns_to_zero():
    board = SimBoard(carriage=103.0)
    board.homed, board.pos = 1, 100 * STEPS_PER_MM
    ctl = _make(board)
    _run(ctl, ctl.rewind)
    assert ctl.state == "done", ctl.message
    assert board.pos == 0


def test_rewind_requires_home():
    with pytest.raises(actuator.ActuatorError, match="Home"):
        _make(SimBoard()).rewind()


def test_old_firmware_is_rejected():
    board = SimBoard()
    board.get_status = lambda: {"t": 1, "running": 0}
    with pytest.raises(actuator.ActuatorError, match="flaşlayın"):
        _make(board).home()


@pytest.mark.parametrize(
    "pos_mm,step_dir,distance,blocked",
    [(0, 0, 1000, False), (0, 0, 1001, True), (990, 0, 20, True), (10, 1, 10, False), (10, 1, 11, True), (0, 1, 1, True)],
)
def test_soft_limits(pos_mm, step_dir, distance, blocked):
    status = {"homed": 1, "pos": pos_mm * STEPS_PER_MM}
    reason = actuator.travel_block_reason(status, step_dir, distance, motion_params.DEFAULTS)
    assert (reason is not None) is blocked


def test_no_soft_limit_before_home():
    assert actuator.travel_block_reason({"homed": 0, "pos": 0}, 1, 500, motion_params.DEFAULTS) is None


def test_jog_longer_than_50mm_is_allowed():
    board = SimBoard(carriage=300.0)
    ctl = _make(board)
    _run(ctl, lambda: ctl.jog(actuator.DIR_FWD, 200.0))
    assert ctl.state == "done", ctl.message
    assert board.carriage == pytest.approx(500.0, abs=0.01)


def test_jog_longer_than_stroke_is_rejected():
    with pytest.raises(actuator.ActuatorError, match="strok"):
        _make(SimBoard()).jog(actuator.DIR_FWD, 1000.1)


def test_step_speed_is_capped():
    motion_calc.compute_step_command(20.0, 10.0, 0, 5.0)
    with pytest.raises(ValueError, match="en fazla 20"):
        motion_calc.compute_step_command(20.1, 10.0, 0, 5.0)
    assert motion_calc.step_speed_limits_mms(5.0)["max"] == 20.0
