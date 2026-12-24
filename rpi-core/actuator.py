"""
FeedVision — vidalı mil hareketleri: homing, elle hareket, başa sarma, yazılım sınırı.

Switch'te durdurma firmware'dedir; burada yalnızca hareket sırası kurulur ve her
adımın sonucu durum satırından doğrulanır (lstop, lim, pos). dir 0 = ileri,
dir 1 = geri; `pos` ileri yönde artar ve yalnızca homing sonrası anlamlıdır.

main.py'den bağımsızdır (köprü ve parametreler dışarıdan verilir), donanımsız
test edilir.
"""

import logging
import threading
import time

import motion_calc

DIR_FWD = 0
DIR_BACK = 1

POLL_S = 0.05
# Komuttan önceki durum damgasından bu kadar ms sonrası, komutu kesin yansıtır.
STATUS_SETTLE_MS = 120
STATUS_STALE_S = 1.0
# Homing'de switch aranırken strokun üstüne eklenen pay.
HOME_SEARCH_MARGIN_MM = 50.0
# 3. adım, 2. adımda açılan mesafeden bu kadar fazlasını arar.
HOME_RETOUCH_EXTRA_MM = 2.0
ACCEL_MMS2 = 20.0

_logger = logging.getLogger("feedvision.actuator")


class ActuatorError(Exception):
    """Operatöre gösterilecek Türkçe nedenle reddedilen ya da yarıda kalan hareket."""


def position_mm(status: dict, screw_lead_mm: float) -> float:
    return (status.get("pos") or 0) * motion_calc.mm_per_step(screw_lead_mm)


def travel_block_reason(status: dict, step_dir: int, distance_mm: float, params: dict) -> str | None:
    """Homing yapılmışsa 0..stroke_mm yazılım sınırını uygular."""
    if not status.get("homed"):
        return None
    pos = position_mm(status, params["screw_lead_mm"])
    # Yarım mm tolerans: yuvarlama yüzünden tam strok reddedilmesin
    if step_dir == DIR_FWD and pos + distance_mm > params["stroke_mm"] + 0.5:
        remaining = max(0.0, params["stroke_mm"] - pos)
        return f"Strok sonu: ileride {remaining:.1f} mm kaldı. Kelepçeyi açıp 'Başa Sar', sonra kelepçeyi sıkıp devam edin."
    if step_dir == DIR_BACK and distance_mm > pos + 0.5:
        return f"0 noktasının gerisine gidilemez: geride {max(0.0, pos):.1f} mm var."
    return None


class Actuator:
    """Aynı anda tek hareket sırası çalıştırır (arka plan thread'i)."""

    def __init__(self, get_bridge, get_params, on_start=lambda: None):
        self._on_start = on_start  # yalnızca kabul edilen hareket başlamadan önce çağrılır
        self._get_bridge = get_bridge
        self._get_params = get_params
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._abort = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = "idle"  # idle | running | done | error
        self.message = ""

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def abort(self) -> None:
        """Dur: sıradaki adım gönderilmez. Dönüşte uçuşta komut kalmamıştır,
        çağıran taraf ardından `stop` gönderir."""
        self._abort.set()
        with self._send_lock:
            pass

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def snapshot(self) -> dict:
        params = self._get_params()
        status = self._get_bridge().get_status() or {}
        return {
            "state": self.state,
            "busy": self.busy,
            "message": self.message,
            "homed": bool(status.get("homed")),
            "position_mm": round(position_mm(status, params["screw_lead_mm"]), 2),
            "stroke_mm": params["stroke_mm"],
            "mm_per_step": motion_calc.mm_per_step(params["screw_lead_mm"]),
        }

    # ---- hareketler -------------------------------------------------------
    def home(self) -> None:
        params = self._get_params()
        self._check_ready()
        self._start("Homing", lambda: self._home_sequence(params), "Homing tamam: konum 0.")

    def jog(self, step_dir: int, distance_mm: float) -> None:
        params = self._get_params()
        status = self._check_ready()
        if not 0 < distance_mm <= params["stroke_mm"]:
            raise ActuatorError(f"Elle hareket mesafesi 0 ile {params['stroke_mm']:g} mm (strok) arasında olmalı.")
        reason = travel_block_reason(status, step_dir, distance_mm, params)
        if reason:
            raise ActuatorError(reason)
        self._start(
            "Elle hareket",
            lambda: self._move_exact(step_dir, distance_mm, params["jog_mms"], params),
            "Elle hareket bitti.",
        )

    def rewind(self) -> None:
        params = self._get_params()
        status = self._check_ready()
        if not status.get("homed"):
            raise ActuatorError("Önce Home yapın.")
        distance = position_mm(status, params["screw_lead_mm"])
        if distance <= 0:
            raise ActuatorError("Zaten başlangıç noktasındasınız.")
        self._start(
            "Başa sarma",
            lambda: self._move_exact(DIR_BACK, distance, params["rewind_mms"], params),
            "Başa sarıldı: kelepçeyi sıkıp devam edin.",
        )

    # ---- iç ---------------------------------------------------------------
    def _check_ready(self) -> dict:
        bridge = self._get_bridge()
        status = bridge.get_status() or {}
        if self.busy:
            raise ActuatorError("Başka bir hareket sürüyor.")
        if not bridge.is_connected:
            raise ActuatorError("Kontrol kartı bağlı değil.")
        if "pos" not in status:
            raise ActuatorError("Kontrol kartı eski yazılımda: önce kartı flaşlayın.")
        if status.get("running"):
            raise ActuatorError("Motor hareket halinde.")
        if status.get("lim") == 3:
            raise ActuatorError("İki uç switch birden basılı: switch kablolarını kontrol edin.")
        return status

    def _start(self, name: str, work, done_message: str) -> None:
        with self._lock:
            if self.busy:
                raise ActuatorError("Başka bir hareket sürüyor.")
            self._on_start()
            self._abort.clear()
            self.state, self.message = "running", f"{name} sürüyor…"
            self._thread = threading.Thread(target=self._run, args=(name, work, done_message), daemon=True)
            self._thread.start()

    def _run(self, name: str, work, done_message: str) -> None:
        try:
            work()
            self.state, self.message = "done", done_message
        except ActuatorError as e:
            self.state, self.message = "error", f"{name} yarıda kaldı: {e}"
            _logger.warning(self.message)
        except Exception as e:  # noqa: BLE001 — beklenmeyen hatada motor durdurulur
            self.state, self.message = "error", f"{name} hatası: {e}"
            _logger.exception(self.message)
            try:
                self._get_bridge().send_command({"cmd": "stop"})
            except Exception:  # noqa: BLE001
                _logger.exception("Durdurma komutu da gönderilemedi")

    def _send(self, command: dict) -> None:
        with self._send_lock:
            if self._abort.is_set():
                raise ActuatorError("durduruldu.")
            result = self._get_bridge().send_command(command)
        reply = result.get("reply") or {}
        if not result.get("sent") or result.get("timed_out") or "err" in reply:
            # Yanıt kaybolsa da kart hareket ediyor olabilir
            self._get_bridge().send_command({"cmd": "stop"})
            raise ActuatorError(f"kart komutu kabul etmedi ({reply.get('err', 'yanıt yok')}).")

    def _move(self, step_dir: int, distance_mm: float, speed_mms: float, params: dict) -> tuple[dict, dict, int]:
        """Tek hareket; bitince (önceki durum, son durum, komut edilen adım) döner."""
        bridge = self._get_bridge()
        try:
            calc = motion_calc.compute_step_command(speed_mms, distance_mm, ACCEL_MMS2, params["screw_lead_mm"])
        except ValueError as e:
            raise ActuatorError(str(e)) from e
        before = bridge.get_status() or {}
        self._send(
            {"cmd": "step", "dir": step_dir, "delay": calc["delay_us"], "steps": calc["steps"], "accel": calc["accel_steps"]}
        )
        expected_s = motion_calc.estimate_step_duration_s(calc["steps"], calc["delay_us"], calc["accel_steps"])
        deadline = time.monotonic() + expected_s * 1.5 + 5.0
        while True:
            if self._abort.wait(POLL_S):
                raise ActuatorError("durduruldu.")
            status = bridge.get_status() or {}
            age = bridge.get_status_age()
            if not bridge.is_connected or age is None or age > STATUS_STALE_S:
                raise ActuatorError("kontrol kartından durum gelmiyor.")
            if status.get("t", 0) - before.get("t", 0) >= STATUS_SETTLE_MS and not status.get("running"):
                return before, status, calc["steps"]
            if time.monotonic() > deadline:
                bridge.send_command({"cmd": "stop"})
                raise ActuatorError("hareket beklenen sürede bitmedi.")

    def _move_exact(self, step_dir: int, distance_mm: float, speed_mms: float, params: dict) -> dict:
        """Mesafenin tamamı gidilmeli (switch ya da dışarıdan Dur kesmemeli)."""
        before, after, steps = self._move(step_dir, distance_mm, speed_mms, params)
        if after.get("lstop") or abs(after.get("pos", 0) - before.get("pos", 0)) != steps:
            raise ActuatorError("hareket tamamlanmadan durdu (uç switch ya da Dur).")
        return after

    def _seek_back(self, distance_mm: float, speed_mms: float, params: dict) -> None:
        _, after, _ = self._move(DIR_BACK, distance_mm, speed_mms, params)
        if after.get("lstop") != 1:
            raise ActuatorError("geri uç switch'ine ulaşılamadı.")

    def _home_sequence(self, params: dict) -> None:
        self._send({"cmd": "unhome"})  # yarıda kalan homing geçerli sayılmaz
        backoff = params["home_backoff_mm"]
        if not (self._get_bridge().get_status().get("lim", 0) & 1):
            self.message = "Homing 1/4: geri uç aranıyor…"
            self._seek_back(params["stroke_mm"] + HOME_SEARCH_MARGIN_MM, params["home_fast_mms"], params)
        self.message = "Homing 2/4: geri açılıyor…"
        if self._move_exact(DIR_FWD, backoff, params["home_backoff_mms"], params).get("lim"):
            raise ActuatorError("switch geri açılmada bırakmadı.")
        self.message = "Homing 3/4: hassas dokunuş…"
        self._seek_back(backoff + HOME_RETOUCH_EXTRA_MM, params["home_slow_mms"], params)
        self.message = "Homing 4/4: 0 noktasına çıkılıyor…"
        if self._move_exact(DIR_FWD, params["home_offset_mm"], params["home_offset_mms"], params).get("lim"):
            raise ActuatorError("switch 0 noktasında hâlâ basılı: 0 mesafesini artırın.")
        self._send({"cmd": "zero"})
