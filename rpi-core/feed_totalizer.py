"""
FeedVision — Günlük toplam besleme miktarı (Operasyonel Kayıt sayfası)

Kartın adım sayacından (`pos`) hesaplanır ve yalnızca "Besleme Başlat"
hareketini sayar; homing, başa sarma ve elle hareket sayılmaz. Encoder
olmadığından adım kaybı görülmez: değer komut edilen harekettir.

main.py'ye bağımlı değildir (saf mantık + dosya G/Ç).
"""

import json
import threading
from datetime import datetime
from pathlib import Path

STATE_PATH = Path(__file__).resolve().parent / "feed_total_state.json"

def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _default_state(date: str) -> dict:
    return {"date": date, "total_forward_mm": 0.0, "total_backward_mm": 0.0}


def _load_state(state_path: Path = STATE_PATH) -> dict:
    today = _today_str()
    try:
        with open(state_path, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return _default_state(today)
    # Gün değişmişse ya da dosya eski şemadaysa sıfırdan başla
    if not isinstance(data, dict) or data.get("date") != today or not set(_default_state(today)) <= set(data):
        return _default_state(today)
    return {key: data[key] for key in _default_state(today)}


def _save_state(state: dict, state_path: Path = STATE_PATH) -> None:
    tmp_path = state_path.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    tmp_path.replace(state_path)


class FeedTotalizer:
    """Günlük besleme toplamı (tek örnek: `totalizer`)."""

    def __init__(self, state_path: Path = STATE_PATH):
        self._state_path = state_path
        self._state = _load_state(state_path)
        self._prev_pos: int | None = None
        self._prev_t = 0
        self._lock = threading.Lock()

    def update(self, status: dict, mm_per_step: float, counting: bool) -> dict:
        """Bir durum örneğini işler. `pos` farkı yalnızca `counting` iken eklenir;
        kart yeniden başlarsa (`t` geriye giderse) sıçrama sayılmaz."""
        with self._lock:
            today = _today_str()
            if self._state["date"] != today:
                self._state = _default_state(today)
            pos, t = status.get("pos"), status.get("t", 0)
            if pos is None:
                return self.get_summary()
            if counting and self._prev_pos is not None and t >= self._prev_t and pos != self._prev_pos:
                delta_mm = (pos - self._prev_pos) * mm_per_step
                key = "total_forward_mm" if delta_mm > 0 else "total_backward_mm"
                self._state[key] += abs(delta_mm)
                _save_state(self._state, self._state_path)
            self._prev_pos, self._prev_t = pos, t
            return self.get_summary()

    def get_summary(self) -> dict:
        """`total_mm` net beslemedir (ileri - geri)."""
        forward = self._state["total_forward_mm"]
        backward = self._state["total_backward_mm"]
        return {
            "date": self._state["date"],
            "total_mm": round(forward - backward, 2),
            "total_forward_mm": round(forward, 2),
            "total_backward_mm": round(backward, 2),
        }


totalizer = FeedTotalizer()
