"""
FeedVision RPi Core — Chamber Camera / UI Screen Camera akış sunucusu + STM32 köprüsü

Ne yapar: FastAPI ile küçük bir web sunucusu açar, tarayıcıdan "Kamera Aç"
butonlarına basınca canlı görüntüyü MJPEG olarak akıtır (picamera2/libcamera
üzerinden, bkz. vision.py); ayrıca STM32'ye seri port üzerinden JSON komut
gönderir, canlı durumu WebSocket ile akıtır.

Nasıl çalıştırılır:
    python3 -m venv .venv
    ./.venv/bin/pip install -r requirements.txt
    ./.venv/bin/python3 main.py
    # tarayıcıda: http://localhost:8000

Kamera notu: Pi Camera (CSI) kameraları `picamera2` (libcamera tabanlı)
gerektirir — bu Raspberry Pi OS dışında kurulamaz, Mac/Windows'ta
`vision.py` picamera2'siz de import edilir ama kamera endpoint'leri
503 döner (bkz. vision.py PICAMERA2_AVAILABLE).
"""

import asyncio
import json
import logging
import re
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import psutil
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from typing import Literal

import alarm_sounds
import calibration_store
import digit_reader
import digit_templates_store
import journal
import motion_calc
import motion_params
import roi_store
import rules_store
import vision_raw_log
import vision_settings_store
from feed_totalizer import totalizer as feed_totalizer
import actuator
from image_preprocess import apply_clahe
from motion_monitor import motion_monitor
from rule_engine import evaluate_rules
from screen_calibration import (
    compute_warp_matrix,
    compute_warp_matrix_from_anchors,
    detect_screen_corners,
    find_template_anchor,
    warp_roi_quad,
    warp_roi_rect,
)
from screen_reader import TESSEROCR_AVAILABLE, average_color_hsv, average_color_rgb, crop_roi, crop_roi_quad, read_roi
from serial_bridge import bridge, make_assist_command
from vision import CAMERA_NUMS, STREAM_SIZE, vision

VALID_CAM_IDS = set(CAMERA_NUMS)  # {"chamber", "ui_screen"}

# Kontrol Kriterleri (madde 1 ROI kriter mantığı + madde 2 güvenlik interlock +
# madde 7 aralık dışı alarm — bkz. rule_engine.py docstring'i) kaç saniyede
# bir kontrol yapacağı. 2sn seçildi: OCR+kırpma işlemi (~birkaç 10ms, bkz.
# read-test duration_ms) yanında ek yük yaratmaz, ama "nadiren" olan bir
# arızayı (proje kapsamı) makul sürede yakalar. Sahada gerekirse kısaltılır.
RULE_CHECK_INTERVAL_S = 2.0

# En son Kontrol Kriterleri değerlendirmesinin sonucu — /rules/status ve /ws/status bunu
# okur. Modül seviyesinde tutuluyor (bridge/vision ile aynı desen): tek
# süreç, tek paylaşılan durum, thread/task güvenliği için ekstra kilide
# gerek yok çünkü SADECE _rule_engine_loop() yazıyor, başkaları sadece okuyor.
_current_violations: list[dict] = []
_current_skipped: list[dict] = []
_rule_engine_task: "asyncio.Task | None" = None

# Operasyonel journal (madde 6): Kontrol Kriterleri'nden (2sn) daha seyrek —
# ekrandaki değerler bu sıklıkta değişse bile her 2sn'de bir diske yazmak
# günlük dosyayı gereksiz şişirir; 10sn "ne oldu" sorusuna cevap vermek için
# yeterli çözünürlük, disk/CPU yükü ihmal edilebilir düzeyde kalır.
JOURNAL_INTERVAL_S = 10.0
_journal_task: "asyncio.Task | None" = None

# Görüntü İşleme Ham Veri Kaydı (15-09-2026): journal.py'den AYRI, sadece
# ROI-kaynaklı Kontrol Kriterlerinin ham okumalarını insan-gözüyle-okunur
# sabit-genişlikli bir .txt'ye yazar (bkz. vision_raw_log.py). Periyodu
# Admin'den ayarlanabilir (GET/POST /vision-raw-log/config) — varsayılan
# vision_raw_log.DEFAULT_INTERVAL_S.
_vision_raw_log_task: "asyncio.Task | None" = None

# Senkron start/stop (23-09-2026, madde GÖREV 3) — /motor/feed-start ile
# başlatılan bir besleme oturumuna ÖZEL, step motorun bitişini izleyip DC
# motoru otomatik durduran arka plan task'ı. _rule_engine_task ile AYNI
# iptal deseni: yeni bir /motor/feed-start çağrısı öncekini cancel() eder
# (bkz. motor_feed_start()). Bilerek edge-triggered (running: 0->1, sonra
# 1->0 GEÇİŞİ izlenir, düz seviye kontrolü DEĞİL) — admin panelindeki
# bağımsız DC testini etkilemesin diye SADECE bu endpoint'in kendi
# oturumuna özel bir task, DC'nin genel durumuna dayanmıyor.
_sync_watcher_task: "asyncio.Task | None" = None
# Mevcut watcher'ın durdurmakla yükümlü olduğu yardımcı motorlar
# ("dc"/"rot"/"assist") — yeni feed-start eski watcher'ı iptal ederken bu küme
# yeni watcher'a devredilir.
_sync_watcher_motors: set[str] = set()

# Hareket durum lambası (21-10-2026): STM32 durum akışını ~10 Hz örnekleyip
# encoder hareketini izleyen arka plan görevi (bkz. motion_monitor.py).
MOTION_MONITOR_INTERVAL_S = 0.1
_motion_monitor_task: "asyncio.Task | None" = None

# 24-09-2026 saha bugı: /motor/feed-start SENKRON bir endpoint (def, async def
# değil) — FastAPI/Starlette onu bir THREAD POOL işçi thread'inde çalıştırır
# (anyio.to_thread.run_sync), o thread'in kendi çalışan bir asyncio event
# loop'u YOKTUR. Eskiden orada doğrudan asyncio.create_task(...) çağrılıyordu,
# bu da "RuntimeError: no running event loop" ile patlıyordu (step+DC zaten
# gönderilmiş oluyordu ama _sync_watcher hiç doğmuyordu — step bitince DC hiç
# durmuyordu). Çözüm: GERÇEK çalışan event loop'un referansını lifespan()
# içinde (o KESİNLİKLE loop thread'inde çalışır) burada saklıyoruz,
# motor_feed_start bunu asyncio.run_coroutine_threadsafe ile kullanır (bkz.
# aşağısı) — farklı bir thread'den loop'a görev iletmenin doğru/güvenli yolu.
_main_event_loop: "asyncio.AbstractEventLoop | None" = None

# Günlük besleme sayacı yalnızca "Besleme Başlat" hareketini sayar: homing, başa
# sarma ve elle hareket kelepçe açıkken yapılır (bkz. _set_feed_counting).
_feed_counting = False

# ROI drift düzeltme: bir önceki karede gerçekten bulunan bezel köşeleri,
# kamera başına bellekte tutulur. Neden gerekli: kalibrasyon anındaki
# REFERANS köşeler sabit ama bezel HER karede yeniden aranıyor — tek bir
# karede (ör. anlık parlama/glare) bulunamazsa, tamamen ROI'yi düzeltmeden
# (kalibrasyon-öncesi ham haline) dönmek yerine son bilinen iyi köşeyi
# kullanmak daha az sıçramalı/daha güvenli bir davranış. Süreç yeniden
# başlarsa (servis restart) sıfırlanır — sorun değil, bir sonraki başarılı
# karede yeniden dolar.
_last_known_corners: dict[str, "np.ndarray"] = {}

# ROI drift düzeltme — ŞABLON (template) kaynağı için aynı fikir: bir önceki
# karede gerçekten eşleşen (referans_anchor, şimdiki_konum) nokta çiftleri
# kamera başına bellekte tutulur (bkz. _adjust_rois_via_templates, 2026-09-30
# Görev A). Tek bir karede şablon(lar) bulunamazsa (glare/obstrüksiyon) son
# bilinen eşleşmeye düşülür — _last_known_corners ile birebir aynı gerekçe.
_last_known_anchors: dict[str, tuple[list, list]] = {}

# ROI okuma CPU optimizasyonu (01-10-2026): kamera başına son işlenen HAM kare
# (CLAHE/drift-düzeltme ÖNCESİ, bkz. _read_all_rois'ta raw_frame) + o karenin
# ürettiği sonuçlar burada tutulur. Yeni kare bir öncekiyle "pratik olarak
# aynı" (bkz. _ROI_FRAME_DIFF_THRESHOLD) VE önceki okumaların HEPSİ başarılıysa
# (bkz. _roi_result_is_ok) OCR tekrar çalıştırılmaz, önceki sonuç aynen
# döndürülür. GÜVENLİK NOTU: bu SADECE CPU tasarrufu için — rule_engine'in
# motor durdurma kararını ASLA geciktirmemeli, bu yüzden eşik kasıtlı olarak
# agresif düşük tutuldu (şüpheli durumda "değişti" sonucuna düşsün). Süreç
# yeniden başlarsa (servis restart) sıfırlanır — sorun değil, bir sonraki
# karede yeniden dolar. Testler arası sızıntıyı önlemek için
# tests/conftest.py'deki reset_roi_read_cache autouse fixture'ı kullanır.
_roi_read_cache: dict[str, dict] = {}

# Çok düşük/agresif eşik (0-255 gri tonlama ortalama fark) — amaç CPU
# tasarrufundan çok güvenlik: sensör gürültüsü bile çoğu zaman bunu aşıp
# "değişti" sonucuna düşürsün, böylece gerçek bir değişikliği "aynı" sanıp
# bayat bir okumayı rule_engine'e döndürme riski en aza inmiş olur.
_ROI_FRAME_DIFF_THRESHOLD = 1.0


def _frames_practically_identical(prev_frame: "np.ndarray | None", curr_frame: "np.ndarray") -> bool:
    """İki kare arasında (piksel-piksel birebir eşitlik DEĞİL — kamera sensör
    gürültüsü yüzünden iki ardışık kare asla bit-bit aynı olmaz) pratik
    olarak fark olup olmadığına bakar. Boyut uyuşmazlığında (ör. çözünürlük
    ayarı değişti) güvenli taraf: "farklı" kabul edilir."""
    if prev_frame is None or prev_frame.shape != curr_frame.shape:
        return False
    diff = cv2.absdiff(prev_frame, curr_frame)
    return float(diff.mean()) < _ROI_FRAME_DIFF_THRESHOLD


def _roi_result_is_ok(result: dict) -> bool:
    """Bir ROI okuma sonucunun önbellekten tekrar kullanılabilecek kadar
    "başarılı" olup olmadığını söyler. "boolean" ROI'lerde bool_state None
    ise okunamamış demektir; "numeric" ROI'lerde ocr_error doluysa ya da
    metinde digit_reader'ın UNKNOWN_LABEL'i ("?") GEÇİYORSA okunamamış
    sayılır (bkz. digit_reader.py UNKNOWN_LABEL docstring'i) — tam eşitlik
    DEĞİL substring kontrolü: digit_reader.read_digits çok karakterli
    metinlerde HER karakteri ayrı ayrı "?" ile işaretleyebiliyor (ör. "1?4"),
    tam string "?" olmasa bile bu kısmi başarısızlık "başarılı" sayılıp
    cache'lenmemeli (tester bulgusu, 01-10-2026)."""
    if result.get("kind") == "boolean":
        return result.get("bool_state") is not None
    if result.get("ocr_error") is not None:
        return False
    if digit_reader.UNKNOWN_LABEL in (result.get("text") or ""):
        return False
    return True


def reset_roi_read_cache(cam_id: str | None = None) -> None:
    """_roi_read_cache'i temizler — cam_id verilirse sadece o kamera, yoksa
    hepsi. Üretimde kullanılmaz (servis restart zaten sıfırlıyor); testlerin
    bu modül-seviyesi cache'i test'ler arası sızdırmadan temizleyebilmesi için
    (bkz. tests/conftest.py)."""
    if cam_id is None:
        _roi_read_cache.clear()
    else:
        _roi_read_cache.pop(cam_id, None)


class _PollingAccessLogFilter(logging.Filter):
    """/system/temp ve /system/resources icin uvicorn erisim log satirlarini bastirir.

    Web app'teki sicaklik/CPU/RAM panelleri bu iki endpoint'e saniyede birkac
    kez fetch atiyor; bu da journalctl'e (ve oradan "Sistem Logları" pop-up'ina)
    saniyede birkac satir rutin polling gurultusu dusuruyor ve gercek
    hata/baslama-durma kayitlarini bulmayi imkansiz hale getiriyor. Baska hicbir
    endpoint'in (motor, seri, kamera, /system/logs, /system/uptime, /vision/*
    dahil) erisim logu ya da uygulama seviyesindeki hata/baslama-durma loglari
    bu filtreden etkilenmez — sadece asagidaki iki path icin uvicorn.access
    kaydini eler.
    """

    _SUPPRESSED_PATHS = ("/system/temp", "/system/resources")

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.access, path'i genelde record.args icinde (request_line olarak)
        # tasir; olmadigi durumda getMessage() ile birlesmis mesaja da bakiyoruz —
        # ikisi de kapsanmazsa gurultusuz her seyi (varsayilan) gecirmeye devam eder.
        message = record.getMessage()
        if any(path in message for path in _PollingAccessLogFilter._SUPPRESSED_PATHS):
            return False
        return True


# Modul import edilir edilmez (fonksiyon govdesine gomulu degil, ust seviyede)
# calisir — bu sayede hem systemd'nin `python3 -m uvicorn main:app` cagrisinda
# hem de `python3 main.py`'nin kendi `uvicorn.run(...)` cagrisinda ayni sekilde
# devreye girer, ayrica cagri yolundan bagimsizdir.
logging.getLogger("uvicorn.access").addFilter(_PollingAccessLogFilter())

# Modul import edilir edilmez (surec baslarken) sabitlenir — restart olunca
# otomatik yenilenir, "kod guncellendi ama eski surec calismaya devam ediyordu"
# durumunu web'den fark edebilmek icin (bkz. /system/uptime).
SERVER_START_TIME = time.time()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _rule_engine_task, _journal_task, _vision_raw_log_task, _main_event_loop, _motion_monitor_task
    # /motor/feed-start (senkron endpoint, threadpool'da çalışır) bu ÇALIŞAN
    # loop referansına ihtiyaç duyar (bkz. _main_event_loop tanımı yukarıda) —
    # lifespan() kesinlikle loop'un kendi thread'inde çalıştığı için burada
    # yakalamak güvenli.
    _main_event_loop = asyncio.get_running_loop()
    # Servis açılırken iki kamerayı da açmayı dener (biri takılı değilse
    # diğerini/motor kontrolünü engellemez), kapanırken serbest bırakır —
    # systemd restart'ta "device busy" ile kilitlenmesin diye.
    vision.start()
    psutil.cpu_percent()  # priming cagrisi: ilk cagri referans alir, anlamli deger dondurmez —
    # asagidaki /system/resources'daki interval=None cagrilari bastan itibaren dogru deger versin diye.
    _rule_engine_task = asyncio.create_task(_rule_engine_loop())
    _journal_task = asyncio.create_task(_journal_loop())
    _vision_raw_log_task = asyncio.create_task(_vision_raw_log_loop())
    _motion_monitor_task = asyncio.create_task(_motion_monitor_loop())
    yield
    _motion_monitor_task.cancel()
    _rule_engine_task.cancel()
    _journal_task.cancel()
    _vision_raw_log_task.cancel()
    if _sync_watcher_task is not None:
        _sync_watcher_task.cancel()
    vision.stop()


app = FastAPI(title="FeedVision RPi Core", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """422 gövdesini JSON-güvenli hale getirir (21-10-2026). FastAPI'nin
    varsayılan işleyicisi hata kaydına GİRDİ DEĞERİNİ de koyar; istemci JSON'da
    NaN/Infinity gönderdiyse bu değer serileştirilemez ve 422 yerine 500 döner
    ("Out of range float values are not JSON compliant"). Burada yalnızca alan
    yolu + mesaj + tür döndürülür, girdi değeri eklenmez. Gövde biçimi
    FastAPI'ninkiyle aynı: {"detail": [{"loc","msg","type"}, ...]}."""
    detail = [
        {"loc": list(err.get("loc", ())), "msg": str(err.get("msg", "")), "type": str(err.get("type", ""))}
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})

# Sistemsel journal ucu icin sabitler: unit adi disaridan verilemez (guvenlik),
# istenen satir sayisina ust sinir var (asiri yuklenmeyi/CPU'yu bogmayi onlemek icin).
JOURNAL_UNIT = "feedvision"
JOURNAL_MAX_LINES = 1000


@app.get("/vision/{cam_id}/stream")
def vision_stream(cam_id: str):
    """MJPEG canlı akış. cam_id: chamber (Chamber Camera) / ui_screen (UI Screen Camera)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    if vision.get(cam_id) is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı")
    return StreamingResponse(
        vision.mjpeg_generator(cam_id),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@app.get("/vision/{cam_id}/snapshot")
def vision_snapshot(cam_id: str):
    """Tek kare JPEG — UI Screen Camera OCR/debug için (ileride görüntü işleme adımı)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    jpg = vision.capture_jpeg(cam_id)
    if jpg is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı")
    return Response(content=jpg, media_type="image/jpeg")


# "Scan Save" (madde 8): operatör bir anı (ör. şüpheli bir okuma) kalıcı
# olarak kaydetmek isterse tek tıkla — tarih-saat dosya adıyla diske yazılır.
# snapshot endpoint'inden FARKI: o tarayıcıya gösterir/indirtir, bu SUNUCUDA
# kalıcı olarak saklar (operatör dosyayı sonra Pi'den alabilsin diye).
SCANS_DIR = Path(__file__).resolve().parent / "scans"


@app.post("/vision/{cam_id}/scan-save")
def vision_scan_save(cam_id: str):
    """Şimdiki kareyi tarih-saat isimli bir JPEG olarak SCANS_DIR'e kaydeder."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    jpg = vision.capture_jpeg(cam_id)
    if jpg is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı")
    SCANS_DIR.mkdir(parents=True, exist_ok=True)
    # Dosya adında ':' gibi karakterler olmasın diye (bazı dosya sistemleri/
    # araçlar sorun çıkarır) saat kısmı da '-' ile ayrılıyor.
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    filename = f"{cam_id}_{timestamp}.jpg"
    path = SCANS_DIR / filename
    with open(path, "wb") as f:
        f.write(jpg)
    return {"success": True, "filename": filename}


def _warp_rois_with_matrix(rois: list[dict], matrix: np.ndarray) -> list[dict]:
    """Ortak son adım: kaynağı ne olursa olsun (bezel KÖŞE yöntemi ya da
    ŞABLON yöntemi, bkz. çağıranlar) hesaplanan dönüşüm matrisini ROI
    listesine uygular — iki kaynağın da ürettiği matris compute_warp_matrix
    ile AYNI 3x3 formatta olduğu için warp_roi_rect/warp_roi_quad ortak
    kalabiliyor (2026-09-30, Görev A entegrasyonu)."""
    adjusted = []
    for roi_def in rois:
        roi_tuple = (roi_def["x"], roi_def["y"], roi_def["w"], roi_def["h"])
        x, y, w, h = warp_roi_rect(roi_tuple, matrix)
        quad = warp_roi_quad(roi_tuple, matrix)
        adjusted.append({**roi_def, "x": x, "y": y, "w": w, "h": h, "quad": quad.tolist()})
    return adjusted


def _adjust_rois_via_templates(
    cam_id: str, frame: np.ndarray, rois: list[dict], templates: list[dict]
) -> tuple[list[dict], bool]:
    """Görev A (2026-09-30) — BİRİNCİL referans kaynağı: sabit UI şablon(lar)ı
    (ör. dişli ikonu). Kayıtlı her şablonu find_template_anchor ile şimdiki
    karede arar; bulunanlardan (referans_anchor, şimdiki_konum) çiftleri
    biriktirip compute_warp_matrix_from_anchors ile dönüşüm hesaplar (1
    nokta -> sadece öteleme, 2+ nokta -> dönme+ölçek de kestirilir).

    Neden bu, eski bezel yönteminden AYRI bir fonksiyon: bezel yöntemi TEK
    bir 4-köşe kümesi arıyordu, bu yöntem 1..N ayrı nokta arıyor — eşleşme
    bulma/uncertain mantığı farklı (bazı şablonlar bulunup bazıları
    bulunamayabilir, bezelde ise "ya hep ya hiç").
    """
    ref_points: list[list[float]] = []
    cur_points: list[list[float]] = []
    for tpl in templates:
        img_bytes = calibration_store.read_template_image_bytes(cam_id, tpl["filename"])
        if img_bytes is None:
            continue
        template_img = cv2.imdecode(np.frombuffer(img_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if template_img is None:
            continue
        found = find_template_anchor(frame, template_img)
        if found is None:
            continue
        ref_points.append(list(tpl["anchor"]))
        cur_points.append([float(found[0]), float(found[1])])

    if ref_points:
        _last_known_anchors[cam_id] = (ref_points, cur_points)
        uncertain = False
    else:
        cached = _last_known_anchors.get(cam_id)
        if cached is None:
            # Hiç iyi kare görülmedi (servis yeni başladı) VE bu karede de
            # hiçbir şablon bulunamadı — düzeltmesiz devam, ama belirsiz.
            return rois, True
        ref_points, cur_points = cached
        uncertain = True

    matrix = compute_warp_matrix_from_anchors(ref_points, cur_points)
    if matrix is None:
        # Nokta sayıları tutarsız ya da affine kestirimi başarısız (çok
        # nadir) — sessizce yanlış konumlamak yerine düzeltmesiz devam.
        return rois, True
    return _warp_rois_with_matrix(rois, matrix), uncertain


def _adjust_rois_via_bezel(cam_id: str, frame: np.ndarray, rois: list[dict]) -> tuple[list[dict], bool]:
    """Eski/YEDEK referans kaynağı — ekranın dış siyah bezel köşeleri
    (bkz. detect_screen_corners). Şablon hiç kaydedilmemişse buraya
    GERİYE UYUMLU olarak düşülür (2026-09-30, Görev A) — bu fonksiyonun
    gövdesi, şablon entegrasyonundan ÖNCEKİ _adjust_rois_for_drift ile
    birebir aynı, davranış değişmedi."""
    reference = calibration_store.get_reference(cam_id)
    if reference is None or reference.get("corners") is None:
        return rois, False

    reference_corners = np.array(reference["corners"], dtype=np.float32)
    current_corners = detect_screen_corners(frame)
    uncertain = False

    if current_corners is None:
        current_corners = _last_known_corners.get(cam_id)
        uncertain = True
        if current_corners is None:
            # Hiç iyi kare görülmedi (servis yeni başladı) — düzeltmesiz devam,
            # ham ROI referansla aynı olduğu için bu, "kalibrasyonsuz" ile aynı.
            return rois, True
    else:
        _last_known_corners[cam_id] = current_corners

    matrix = compute_warp_matrix(reference_corners, current_corners)
    return _warp_rois_with_matrix(rois, matrix), uncertain


def _adjust_rois_for_drift(cam_id: str, frame: np.ndarray, rois: list[dict]) -> tuple[list[dict], bool]:
    """Kayıtlı ROI'leri, kamera kaymasını (drift) telafi edecek şekilde günceller.

    Sıra (2026-09-30, Görev A+B):
    1. Kalibrasyon KAPALI (calibration_store.get_enabled) ise hiçbir referans
       araması yapılmadan (CPU tasarrufu) ROI'ler ham haliyle döner — bu artık
       operatörün BİLİNÇLİ seçimi (bkz. ui/admin.html toggle), "kalibrasyon
       hiç yapılmamış" durumuyla aynı davranış ama farklı gerekçe.
    2. AÇIKSA: önce kayıtlı referans ŞABLON(lar)ı var mı bakılır (BİRİNCİL
       kaynak — Fatih'in talebi: bezel yerine dişli ikonu gibi sabit bir UI
       öğesi). Varsa _adjust_rois_via_templates kullanılır.
    3. Şablon hiç kaydedilmemişse eski bezel-köşe yöntemine
       (_adjust_rois_via_bezel) GERİYE UYUMLU olarak düşülür — regresyon yok,
       kalibrasyon hiç kurulmamış kurulumlarda eski davranış aynen çalışır.

    Döner: (düzeltilmiş roi listesi, uncertain) — uncertain=True ise referans
    (köşe ya da şablon) bu karede bulunamadı ve son bilinen değer kullanıldı;
    çağıran taraf bunu kullanıcıya/Kontrol Kriterleri'ne "ROI referansı belirsiz"
    olarak iletmeli (sessizce yanlış okumak yerine açıkça bildirmek).

    Referans (köşe ya da şablon) bulunduğunda, her roi_def'e ayrıca "quad"
    (4x2 liste, gerçek/olası eğik dörtgen köşeleri — bkz. warp_roi_quad)
    eklenir; x/y/w/h alanları geriye uyumluluk için bounding box olarak
    kalmaya devam eder.
    """
    if not calibration_store.get_enabled(cam_id):
        return rois, False

    templates = calibration_store.get_templates(cam_id)
    if templates:
        return _adjust_rois_via_templates(cam_id, frame, rois, templates)

    return _adjust_rois_via_bezel(cam_id, frame, rois)


@app.post("/vision/{cam_id}/calibrate")
def vision_calibrate(cam_id: str):
    """ROI drift düzeltme referansını (bezel köşeleri) şimdiki kareden yeniden kaydeder.

    Ne zaman çağrılır: kamera ilk kurulduğunda/ROI'ler ilk çizildiğinde, ya da
    kamera fiziksel olarak yeniden konumlandırıldığında (operatör elle
    tetikler — otomatik değil, çünkü "yeni konum artık doğru" kararı insan
    kararı). Bulunamazsa eski referans DOKUNULMADAN kalır (yarım/yanlış
    referansla üzerine yazmamak için).
    """
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    jpg = vision.capture_jpeg(cam_id)
    if jpg is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı")
    frame = cv2.imdecode(np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise HTTPException(status_code=500, detail="Kare çözümlenemedi (JPEG decode hatası)")
    corners = detect_screen_corners(frame)
    if corners is None:
        raise HTTPException(
            status_code=422,
            detail="Ekran çerçevesi (bezel) bu karede bulunamadı — kamera açısını/ışığı kontrol edip tekrar deneyin.",
        )
    entry = calibration_store.save_reference(cam_id, corners.tolist())
    _last_known_corners[cam_id] = corners
    return {"success": True, "calibration": entry}


@app.get("/vision/{cam_id}/calibration")
def vision_get_calibration(cam_id: str):
    """Kamera için kayıtlı kalibrasyon referansını (hiç yapılmamışsa null) +
    açık/kapalı durumunu + kayıtlı referans şablon listesini döner
    (2026-09-30, Görev B: "enabled" eklendi — Admin sayfa açılışında toggle'ı
    doğru durumla doldurabilsin diye; "templates" de aynı gerekçeyle, ayrı
    bir endpoint açıp Admin'i iki istek atmaya zorlamamak için buraya eklendi)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    return {
        "calibration": calibration_store.get_reference(cam_id),
        "enabled": calibration_store.get_enabled(cam_id),
        "templates": calibration_store.get_templates(cam_id),
    }


class CalibrationTemplateRegion(BaseModel):
    """Operatörün Admin'de (ROI çizimiyle AYNI tıkla-sürükle mekanizmasıyla)
    işaretlediği referans şablon bölgesi — RoiDef ile aynı geometri
    kısıtları (bkz. yukarısı), ama ayrı bir model: ROI değil, kalibrasyon
    referans şablonu (kind/ocr_whitelist gibi ROI'ye özgü alanlar yok)."""

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    w: int = Field(gt=0)
    h: int = Field(gt=0)


@app.post("/vision/{cam_id}/calibration/template")
def vision_add_calibration_template(cam_id: str, payload: CalibrationTemplateRegion):
    """Görev A (2026-09-30) — Fatih'in talebi: bezel/köşe yerine ekranın
    SABİT bir UI öğesini (ör. dişli ikonu) referans olarak kullan. Operatör
    Admin'de ROI çizim mekanizmasıyla AYNI şekilde bir dikdörtgen çizer
    (bkz. ui/admin.html calibrationTemplateMode) — burada o bölge ŞİMDİKİ
    kareden kırpılıp kalıcı olarak saklanır (calibration_store.add_template).

    Var olan şablonlara EKLENİR (replace değil) — en az 1, tercihen 2+
    (birbirinden uzak) şablon seçilebilsin diye (bkz. calibration_store
    docstring'i: 2+ nokta dönme+ölçek de kestirebiliyor).
    """
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    frame = _capture_frame(cam_id)
    if frame is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı / kare çözümlenemedi")
    frame_h, frame_w = frame.shape[:2]
    if payload.x + payload.w > frame_w or payload.y + payload.h > frame_h:
        raise HTTPException(
            status_code=400,
            detail=f"Şablon bölgesi kare sınırlarını aşıyor (kare: {frame_w}x{frame_h})",
        )
    crop = frame[payload.y : payload.y + payload.h, payload.x : payload.x + payload.w]
    ok, jpg = cv2.imencode(".jpg", crop)
    if not ok:
        raise HTTPException(status_code=500, detail="Şablon görüntüsü kodlanamadı (JPEG encode hatası)")
    entry = calibration_store.add_template(
        cam_id,
        anchor=[float(payload.x), float(payload.y)],
        size=[payload.w, payload.h],
        image_bytes=jpg.tobytes(),
    )
    return {"success": True, "template": entry, "templates": calibration_store.get_templates(cam_id)}


@app.delete("/vision/{cam_id}/calibration/template/{index}")
def vision_delete_calibration_template(cam_id: str, index: int):
    """Görev A — kayıtlı bir referans şablonunu (metadata + diskteki JPEG)
    siler. Geçersiz index sessizce yok sayılır (bkz. calibration_store.remove_template)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    templates = calibration_store.remove_template(cam_id, index)
    return {"success": True, "templates": templates}


class CalibrationTogglePayload(BaseModel):
    enabled: bool


@app.post("/vision/{cam_id}/calibration/toggle")
def vision_toggle_calibration(cam_id: str, payload: CalibrationTogglePayload):
    """Görev B (2026-09-30) — kalibrasyon (drift düzeltme) açık/kapalı.
    KAPALI iken _adjust_rois_for_drift hiçbir referans araması (ne şablon ne
    bezel) yapmadan ham ROI'leri döner — operatörün "ROI'ler tamamen sabit
    kalsın" bilinçli tercihi, CPU'yu da gereksiz yere yormaz."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    calibration_store.set_enabled(cam_id, payload.enabled)
    return {"success": True, "enabled": payload.enabled}


@app.get("/vision/{cam_id}/current-corners")
def vision_current_corners(cam_id: str):
    """Şimdiki kareden (canlı) ekran bezel köşelerini tespit edip döner —
    kalıcı bir referans DEĞİL, Admin panelindeki canlı overlay'in "şimdiki
    tespit" (yeşil) noktalarını çizebilmesi için (Görev B, 2026-09-29).
    Bulunamazsa hata değil, corners: null (bezel bu karede görünmüyor olabilir,
    bu normal — overlay o an sadece referans noktasını gösterir).
    """
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    frame = _capture_frame(cam_id)
    if frame is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı / kare çözümlenemedi")
    corners = detect_screen_corners(frame)
    return {"corners": corners.tolist() if corners is not None else None}


class DigitTemplateCapture(BaseModel):
    """Operatörün Admin'de (ROI/kalibrasyon şablonu çizimiyle AYNI tıkla-
    sürükle mekanizmasıyla) işaretlediği TEK BİR karakterin bölgesi + o
    bölgenin HANGİ karakter (0-9, '.', '-') olduğu (Görev B, 2026-09-30).
    label, digit_reader.CHARACTER_LABELS ile birebir kısıtlı — geçersiz bir
    karakter (ör. yanlışlıkla harf) Pydantic tarafından 422 ile reddedilir,
    main.py'nin kendisi ayrıca kontrol etmek zorunda kalmaz."""

    x: int = Field(ge=0)
    y: int = Field(ge=0)
    w: int = Field(gt=0)
    h: int = Field(gt=0)
    label: Literal["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", ".", "-"]


@app.post("/vision/{cam_id}/digit-template")
def vision_add_digit_template(cam_id: str, payload: DigitTemplateCapture):
    """Görev B (2026-09-30) — Fatih'in sahada, GERÇEK HMI ekranından, tek bir
    karakterin (ör. gerçekten "1" gösteren bir ROI içinden küçük bir bölge)
    görüntüsünü yakalayıp digit_reader'ın kullanacağı referans şablonu olarak
    kaydetmesi. calibration/template endpoint'iyle AYNI akış (şimdiki kareyi
    yakala, bölgeyi kırp, JPEG'e kodla, depoya yaz) — TEK fark: index değil
    LABEL bazında saklanır, aynı etiket ÜZERİNE YAZILIR (bkz.
    digit_templates_store.add_template docstring'i)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    frame = _capture_frame(cam_id)
    if frame is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı / kare çözümlenemedi")
    frame_h, frame_w = frame.shape[:2]
    if payload.x + payload.w > frame_w or payload.y + payload.h > frame_h:
        raise HTTPException(
            status_code=400,
            detail=f"Şablon bölgesi kare sınırlarını aşıyor (kare: {frame_w}x{frame_h})",
        )
    crop = frame[payload.y : payload.y + payload.h, payload.x : payload.x + payload.w]
    ok, jpg = cv2.imencode(".jpg", crop)
    if not ok:
        raise HTTPException(status_code=500, detail="Şablon görüntüsü kodlanamadı (JPEG encode hatası)")
    entry = digit_templates_store.add_template(cam_id, payload.label, jpg.tobytes())
    return {"success": True, "label": payload.label, "template": entry, "templates": digit_templates_store.get_templates(cam_id)}


@app.get("/vision/{cam_id}/digit-templates")
def vision_get_digit_templates(cam_id: str):
    """Kamera için kayıtlı rakam şablonlarını (etiket -> {filename,
    captured_at}) döner — hiç yakalanmamış etiketler sözlükte hiç yer almaz
    (main._load_digit_template_set o eksik etiketler için sentetik yedeğe
    düşer, bkz. o fonksiyonun docstring'i)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    return {"templates": digit_templates_store.get_templates(cam_id)}


@app.delete("/vision/{cam_id}/digit-template/{label}")
def vision_delete_digit_template(cam_id: str, label: str):
    """Kayıtlı bir karakter şablonunu (metadata + diskteki JPEG) siler.
    Kayıtlı olmayan bir etiket sessizce yok sayılır (bkz.
    digit_templates_store.remove_template)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    templates = digit_templates_store.remove_template(cam_id, label)
    return {"success": True, "templates": templates}


def _capture_frame(cam_id: str) -> np.ndarray | None:
    """Kameradan tek kare alip decode eder. Kamera kapaliysa/decode
    basarisizsa None doner (cagiran taraf HTTP hatasi ya da sessiz atlama
    olarak kendi baglaminda ele alir — bu fonksiyon FastAPI'ye bagli degil,
    hem endpoint hem arka plan Kontrol Kriterleri dongusu tarafindan kullanilabilsin diye)."""
    jpg = vision.capture_jpeg(cam_id)
    if jpg is None:
        return None
    return cv2.imdecode(np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR)


def _load_digit_template_set(cam_id: str) -> digit_reader.DigitTemplateSet:
    """Kamera icin kullanima hazir rakam sablon setini kurar: ONCE
    digit_reader.generate_default_templates() (PIL sentetik yedek -- "hic
    gercek sablon yoksa bile calisir" garantisi, bkz. o fonksiyonun
    docstring'i) ile baslar, SONRA digit_templates_store'da kayitli GERCEK
    sablonlar (varsa) per-etiket bazinda UZERINE YAZAR (bkz.
    digit_templates_store modul docstring'i).

    Her cagrida YENIDEN olusturulur (ontbellek/cache YOK) -- asagidaki
    _adjust_rois_via_templates (kalibrasyon sablonlari) ile AYNI kasitli
    tercih: sablon sayisi kucuk (en fazla 12 karakter), JPEG decode/PIL
    render maliyeti Tesseract subprocess baslatma maliyetinin yaninda
    ONEMSIZ kaliyor (bkz. tests/test_digit_reader.py::TestPerformanceComparison)
    -- cache gecersizleme (invalidation) karmasikligina bugun saha zamaninda
    girmeye deger degil (Görev C, 2026-09-30, kapsam kararı)."""
    template_set = digit_reader.generate_default_templates()
    for label, meta in digit_templates_store.get_templates(cam_id).items():
        image_bytes = digit_templates_store.read_template_image_bytes(cam_id, meta["filename"])
        if image_bytes is None:
            continue
        image = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            continue
        template_set.add(label, image)
    return template_set


def _read_all_rois(cam_id: str, frame: np.ndarray) -> tuple[list[dict], bool]:
    """Bir kamera icin kayitli TUM ROI'leri (kalibrasyona gore kaymayi
    telafi ederek) okur. Hem /vision/{cam_id}/read-test endpoint'i hem
    Kontrol Kriterleri dongusu tarafindan kullanilan ORTAK yol — iki yerde ayni
    mantigin tekrarlanip zamanla birbirinden sapmasini onler.

    Doner: (okuma sonuc listesi [{"name","roi","kind","text","ocr_error",
    "bool_state","match_ratio","avg_color_hsv","avg_color_rgb","reader",
    "confidence","engine_used"}, ...], roi_reference_uncertain)

    engine_used (30-09-2026 eklendi): fiilen hangi OCR/okuma yolunun
    kullanildigi — "tesserocr" | "pytesseract" | "template" | None (OCR hic
    calismadi, ör. bos goruntu ya da hicbir motor kurulu degil). Amac: her
    okuma sonucu arka planda ne calistigi konusunda seffaf olsun.

    reader (Görev C, 2026-09-30): ROI'nin "reader" alani "template" ise
    (bkz. RoiDef) Tesseract YERINE digit_reader.read_digits (sablon
    eslestirme) cagrilir -- SADECE o ROI icin, digerleri etkilenmez. Alan
    yoksa/varsayilan "tesseract" ise ASAGIDAKI ESKI YOL AYNEN calisir --
    bu fonksiyonun geri kalani (kind/quad/ocr_whitelist islenmesi) 30-09-2026
    ONCESI ile birebir ayni, HICBIR SATIRI degismedi.

    On-isleme (CLAHE): SADECE ui_screen icin, Admin'den acilmissa (bkz.
    vision_settings_store.py) ROI kirpmadan ONCE karenin tamamina uygulanir.
    Chamber Camera'ya kasitli olarak dokunulmuyor (18-09-2026 kapsam karari —
    bu tur sadece UI Screen Camera'nin ROI okuma pipeline'ini degistiriyor).

    CPU önbelleği (01-10-2026): kare bir öncekiyle pratik olarak aynıysa VE
    önceki okumaların hepsi başarılıysa OCR'ı atlayıp önbellekteki sonucu
    aynen döndürür (bkz. _roi_read_cache docstring'i, modülün üstünde) —
    rule_engine'in motor durdurma kararını GECİKTİRMEMESİ için eşik kasıtlı
    agresif düşük.
    """
    rois = roi_store.get_rois(cam_id)
    if not rois:
        return [], False

    cached = _roi_read_cache.get(cam_id)
    if (
        cached is not None
        and cached["rois"] == rois
        and _frames_practically_identical(cached["frame"], frame)
        and all(_roi_result_is_ok(r) for r in cached["results"])
    ):
        return cached["results"], cached["uncertain"]

    raw_frame = frame  # cache karşılaştırması HAM kareyle yapılır (CLAHE sonrası değil)
    if cam_id == "ui_screen" and vision_settings_store.get_settings(cam_id)["preprocess"]["clahe_enabled"]:
        frame = apply_clahe(frame)
    adjusted_rois, uncertain = _adjust_rois_for_drift(cam_id, frame, rois)
    results = []
    for roi_def in adjusted_rois:
        roi_tuple = (roi_def["x"], roi_def["y"], roi_def["w"], roi_def["h"])
        kind = roi_def.get("kind", "numeric")  # eski kayitli ROI'lerde alan yok -> "numeric" (geriye uyumlu)
        quad = roi_def.get("quad")  # kalibrasyon yoksa yok -> read_roi eski duz-dikdortgen davranisina duser
        quad_arr = np.array(quad, dtype=np.float32) if quad is not None else None
        ocr_whitelist = roi_def.get("ocr_whitelist")  # eski kayitli ROI'lerde alan yok -> None (whitelist yok)
        reader = roi_def.get("reader", "tesseract")  # eski kayitli ROI'lerde alan yok -> "tesseract" (geriye uyumlu)
        bool_threshold = roi_def.get("bool_threshold")  # eski kayitli ROI'lerde alan yok -> None (read_roi sabit 0.28 kullanir)

        if kind == "numeric" and reader == "template":
            # Görev C — opsiyonel/deneysel yol: SADECE operator acikca
            # reader="template" secmisse buraya girilir (bkz. yukaridaki
            # docstring). crop/renk hesabi read_roi ile AYNI yardimci
            # fonksiyonlarla (screen_reader.crop_roi/crop_roi_quad/
            # average_color_*) yapiliyor ki iki yol arasinda renk/kirpma
            # davranisi tutarli kalsin.
            cropped = crop_roi_quad(frame, quad_arr) if quad_arr is not None else crop_roi(frame, roi_tuple)
            text, confidence = digit_reader.read_digits(cropped, _load_digit_template_set(cam_id))
            results.append(
                {
                    "name": roi_def["name"],
                    "roi": list(roi_tuple),
                    "roi_quad": quad,
                    "kind": "numeric",
                    "text": text,
                    "ocr_error": None,
                    "bool_state": None,
                    "match_ratio": None,
                    "avg_color_hsv": list(average_color_hsv(cropped)),
                    "avg_color_rgb": list(average_color_rgb(cropped)),
                    "reader": "template",
                    "confidence": confidence,
                    # engine_used (30-09-2026): Tesseract hic devreye girmedi,
                    # digit_reader sablon eslestirme kullanildi — bkz. ScreenReadResult.engine_used docstring'i.
                    "engine_used": "template",
                }
            )
            continue

        result = read_roi(frame, roi_tuple, kind=kind, quad=quad_arr, ocr_whitelist=ocr_whitelist, bool_threshold=bool_threshold)
        results.append(
            {
                "name": roi_def["name"],
                "roi": list(result.roi),
                "roi_quad": quad,  # None (kalibrasyonsuz) ya da 4x2 liste — admin overlay ciziminde kullanilir
                "kind": result.kind,
                "text": result.text,
                "ocr_error": result.ocr_error,
                "bool_state": result.bool_state,
                "match_ratio": result.match_ratio,
                "avg_color_hsv": list(result.avg_color_hsv),
                "avg_color_rgb": list(result.avg_color_rgb),
                "reader": reader,
                "confidence": None,
                "engine_used": result.engine_used,
            }
        )
    _roi_read_cache[cam_id] = {
        "frame": raw_frame.copy(),
        "rois": rois,
        "results": results,
        "uncertain": uncertain,
    }
    return results, uncertain


@app.get("/vision/{cam_id}/read-test")
def vision_read_test(cam_id: str):
    """UI Screen Camera ekran-okuma — tek kare al, o kamera icin KAYITLI TUM ROI'leri
    (varsa kalibrasyona göre kaymayi telafi ederek) sirayla kirpar, her biri
    icin hem OCR (Tesseract) hem ortalama renk (HSV) sonucu doner.

    Kayitli ROI yoksa (henuz /vision/{cam_id}/rois ile hic cizilmemis)
    hata degil, bos sonuc listesi doner — bu normal/beklenen bir durum.
    """
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    if not roi_store.get_rois(cam_id):
        return {"results": [], "roi_reference_uncertain": False}
    # Sure olcumu burada basliyor (kare alinmadan hemen once) — "saniyede kac
    # kez bu islemi yapabiliriz" sorusuna cevap vermek icin; JSON serialize/
    # network gonderimi kasitli olarak disarida birakildi (bizim kontrolumuzde
    # degil, olcmenin anlami yok).
    start = time.perf_counter()
    frame = _capture_frame(cam_id)
    if frame is None:
        raise HTTPException(status_code=503, detail=vision.errors.get(cam_id) or "Kamera açılamadı / kare çözümlenemedi")
    results, uncertain = _read_all_rois(cam_id, frame)
    duration_ms = (time.perf_counter() - start) * 1000
    return {"results": results, "duration_ms": duration_ms, "roi_reference_uncertain": uncertain}


# ==============================================================================
#  ROI YONETIMI — kamera basina adlandirilmis, kalici ROI listesi
#  (operatorun canvas uzerinde elle cizdigi dikdortgenler; bkz. roi_store.py)
# ==============================================================================


class RoiDef(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    w: int = Field(gt=0)
    h: int = Field(gt=0)
    # "numeric" (varsayilan, OCR ile okunur — Grup 1/3) ya da "boolean"
    # (Grup 2 durum kareleri — OCR YERINE turkuaz/cyan renk (Hue+Saturation)
    # kriteriyle 0/1 okunur, bkz. screen_reader.read_boolean_state). Eski
    # kayitli ROI'lerde bu alan hic yoktu -> Pydantic varsayilani "numeric"
    # ile geriye uyumlu.
    kind: Literal["numeric", "boolean"] = "numeric"
    # Opsiyonel/ROI-bazinda Tesseract karakter whitelist'i (ör. "0123456789.-"
    # sayisal bir ROI icin) — bkz. screen_reader.read_text_ocr docstring'i
    # (30-09-2026 eklendi). None = whitelist yok (varsayilan, geriye uyumlu).
    # GLOBAL/sabit yapilmadi cunku ROI'ler arasi beklenen karakter kumesi
    # farkli olabilir (bazilari ileride harf de icerebilir).
    ocr_whitelist: str | None = Field(default=None, max_length=32)
    # Görev C (2026-09-30) — hangi motor bu ROI'yi okuyacak: "tesseract"
    # (varsayilan, OCR — GERİYE UYUMLU, mevcut hiçbir ROI bozulmaz) ya da
    # "template" (deneysel — digit_reader.read_digits, sabit-fontlu HMI
    # rakamları için template-matching). Sadece kind="numeric" ROI'lerde
    # anlamlı (bkz. main._read_all_rois) — "boolean" ROI'lerde zaten hiç OCR
    # çağrılmıyor, bu alan orada yok sayılır.
    reader: Literal["tesseract", "template"] = "tesseract"
    # Saha bulgusu (01-10-2026): sabit BOOLEAN_MATCH_RATIO_THRESHOLD (0.28) bazi
    # kamera/isik kosullarinda "0" ROI'lerini kararsiz okuyor — operator sahada
    # admin UI'daki slider ile ROI-bazinda ayarlayabilsin diye eklendi. Sadece
    # kind="boolean" ROI'lerde anlamli. None = eski sabit 0.28 davranisi
    # (gerıye uyumlu, mevcut ROI'ler bozulmaz) — bkz. screen_reader.read_roi.
    bool_threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class RoiListPayload(BaseModel):
    rois: list[RoiDef]


@app.get("/vision/{cam_id}/rois")
def get_rois(cam_id: str):
    """Kamera icin kayitli ROI listesini doner (hic cizilmemisse bos liste)."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    return {"rois": roi_store.get_rois(cam_id)}


@app.post("/vision/{cam_id}/rois")
def set_rois(cam_id: str, payload: RoiListPayload):
    """Kamera icin TUM ROI listesini degistirir (replace-all).

    Dogrulama: koordinatlar zaten Pydantic ile pozitif/sifirdan buyuk
    zorunlu kilinir; burada ayrica her ROI'nin STREAM_SIZE (kameranin
    gercek kare boyutu) sinirlari icinde kaldigi kontrol edilir — asiri
    buyuk/kare disina tasan bir ROI 400 ile reddedilir.
    """
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    frame_w, frame_h = STREAM_SIZE
    for roi in payload.rois:
        if roi.x + roi.w > frame_w or roi.y + roi.h > frame_h:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"ROI '{roi.name}' kare sınırlarını aşıyor "
                    f"(kare: {frame_w}x{frame_h}, ROI: x={roi.x}, y={roi.y}, w={roi.w}, h={roi.h})"
                ),
            )
    rois_as_dicts = [r.model_dump() for r in payload.rois]
    roi_store.save_rois(cam_id, rois_as_dicts)
    return {"success": True, "rois": roi_store.get_rois(cam_id)}


# ==============================================================================
#  KAMERA POZLAMA (EXPOSURE) + ON-ISLEME (CLAHE) AYARLARI — sadece UI Screen
#  Camera'nin ROI okuma dogrulugunu iyilestirmek icin (Chamber Camera'ya
#  dokunulmuyor, Admin UI sadece UI Screen Camera icin kontrol gosteriyor).
#  Kalici depo: vision_settings_store.py (roi_store.py ile ayni JSON deseni).
# ==============================================================================


class ExposureSettings(BaseModel):
    auto: bool = True
    exposure_time: int | None = Field(default=None, ge=1)  # mikrosaniye (picamera2 ExposureTime birimi)
    gain: float | None = Field(default=None, gt=0)  # AnalogueGain (picamera2)


class PreprocessSettings(BaseModel):
    clahe_enabled: bool


@app.post("/vision/{cam_id}/exposure")
def vision_set_exposure(cam_id: str, payload: ExposureSettings):
    """Manuel pozlama/kazanc ayarlar ya da auto=true ile otomatik pozlamaya
    doner. Ayar HER ZAMAN kalici olarak saklanir (kamera acik olmasa bile) —
    kamera bir sonraki acilista bunu otomatik uygular (bkz. vision.py start()).
    Kamera su an acik degilse applied_live=false doner ama bu hata sayilmaz."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    entry = vision_settings_store.save_exposure(cam_id, payload.auto, payload.exposure_time, payload.gain)
    applied_live, error = vision.set_exposure(cam_id, payload.auto, payload.exposure_time, payload.gain)
    return {"success": True, "exposure": entry, "applied_live": applied_live, "error": error}


@app.post("/vision/{cam_id}/preprocess")
def vision_set_preprocess(cam_id: str, payload: PreprocessSettings):
    """CLAHE (kontrast artırma) on-isleme adimini acar/kapatir — bir sonraki
    ROI okumasindan itibaren gecerli olur, kamerayi yeniden baslatmak gerekmez."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    entry = vision_settings_store.save_preprocess(cam_id, payload.clahe_enabled)
    return {"success": True, "preprocess": entry}


@app.get("/vision/{cam_id}/settings")
def vision_get_settings(cam_id: str):
    """Admin panelinin sayfa acilisinda slider/checkbox'lari mevcut kayitli
    degerle doldurabilmesi icin — pozlama + on-isleme ayarlarini birlikte doner.

    ocr_engine (30-09-2026 eklendi): arka planda fiilen hangi OCR motorunun
    aktif oldugu (tesserocr hizli yol / pytesseract yavas subprocess-bazli
    yedek) — Admin'de ROI panelinin yaninda kucuk bir bilgi satirinda
    gosterilir (bkz. ui/admin.html loadVisionSettings). Kamera-bazinda
    degil, surec-genelinde SABIT bir bayrak (screen_reader.TESSEROCR_AVAILABLE,
    import zamaninda belirlenir) — ama diger ayarlarla AYNI endpoint'ten
    donmesi Admin'in zaten sayfa acilisinda cektigi tek cagriya bindirir,
    ayri bir endpoint gerektirmez."""
    if cam_id not in VALID_CAM_IDS:
        raise HTTPException(status_code=404, detail=f"Bilinmeyen kamera: {cam_id}")
    settings = vision_settings_store.get_settings(cam_id)
    settings["ocr_engine"] = "tesserocr" if TESSEROCR_AVAILABLE else "pytesseract"
    return settings


# ==============================================================================
#  KONTROL KRİTERLERİ — madde 1 (ROI kriter mantığı) + madde 2 (güvenlik
#  interlock) + madde 7 (aralık dışı alarm), TEK motor olarak (bkz.
#  rule_engine.py). Kriterler periyodik arka plan görevinde
#  (_rule_engine_loop) değerlendirilir; ihlal olunca motor durdurulur +
#  alarm durumu bellekte tutulup UI'a (/rules/status, /ws/status) yansıtılır.
#  (İç endpoint/değişken adları "rules" kaldı — kullanıcıya görünen tüm
#  metin/yorumlarda terim "Kontrol Kriterleri", 15-09-2026 Fatih kararı.)
# ==============================================================================


class RuleDef(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    source: str  # "roi" | "stm"
    cam_id: str | None = None  # source="roi" ise zorunlu
    roi_name: str | None = None  # source="roi" ise zorunlu
    timeout_s: float | None = None  # source="stm" ise zorunlu — bağlantı kaç sn sessiz kalınca ihlal
    min: float | None = None
    max: float | None = None
    stop_motor: bool = False
    enabled: bool = True
    alarm_sound: str | None = None  # ui/alarm_sounds/ icindeki bir dosya adi (ör. "kritik.mp3"),
    # None ise UI'daki Web Audio ton sistemi (fallback) calar (bkz. shared.js).


class RuleListPayload(BaseModel):
    rules: list[RuleDef]


@app.get("/rules")
def get_rules():
    """Kayıtlı TÜM Kontrol Kriterlerini döner (hiç tanımlanmamışsa boş liste)."""
    return {"rules": rules_store.get_rules()}


@app.post("/rules")
def set_rules(payload: RuleListPayload):
    """TÜM Kontrol Kriterleri listesini değiştirir (replace-all, ROI yönetimiyle aynı desen).

    Basit doğrulama: source="roi" için cam_id+roi_name, source="stm" için
    timeout_s zorunlu — eksikse kriter sessizce yanlış çalışmak yerine 400
    ile reddedilir (ör. hangi ROI/alan izleneceği belirsiz bir kriter, motor
    durdurma kararını asla veremeyecek bir kriter demektir, kaydedilmemeli).
    """
    for rule in payload.rules:
        if rule.source == "roi" and not (rule.cam_id and rule.roi_name):
            raise HTTPException(status_code=400, detail=f"Kriter '{rule.name}': source=roi için cam_id+roi_name zorunlu")
        if rule.source == "stm" and rule.timeout_s is None:
            raise HTTPException(status_code=400, detail=f"Kriter '{rule.name}': source=stm için timeout_s zorunlu")
        if rule.source not in ("roi", "stm"):
            raise HTTPException(status_code=400, detail=f"Kriter '{rule.name}': bilinmeyen source '{rule.source}'")
    rules_as_dicts = [r.model_dump() for r in payload.rules]
    rules_store.save_rules(rules_as_dicts)
    return {"success": True, "rules": rules_store.get_rules()}


@app.get("/rules/status")
def get_rules_status():
    """En son Kontrol Kriterleri değerlendirmesinin sonucu — UI'ın alarm
    banner'ı ve "şu kriter şu an okunamıyor" listesi bunu periyodik olarak çeker."""
    return {"violations": _current_violations, "skipped": _current_skipped}


def _collect_roi_readings(cam_ids: set[str]) -> dict[tuple[str, str], dict]:
    """Verilen kameralardan kayıtlı TÜM ROI'leri okuyup, Kontrol
    Kriterleri'nin beklediği {(cam_id, roi_name): {"text":..., "avg_color_hsv":...}}
    formatına çevirir. Kamera açılamazsa o kamera sessizce atlanır (bağlı
    kriter değerlendirilemez -> skipped listesine düşer, motoru durdurmaz —
    bkz. rule_engine.py'deki "okunamayan değer ihlal sayılmaz" prensibi)."""
    readings: dict[tuple[str, str], dict] = {}
    for cam_id in cam_ids:
        frame = _capture_frame(cam_id)
        if frame is None:
            continue
        results, _uncertain = _read_all_rois(cam_id, frame)
        for r in results:
            readings[(cam_id, r["name"])] = r
    return readings


actuator_ctl = actuator.Actuator(
    lambda: bridge, motion_params.get_params, on_start=lambda: _set_feed_counting(False)
)


def _update_feed_total(status: dict) -> None:
    lead = motion_params.get_params()["screw_lead_mm"]
    feed_totalizer.update(status, motion_calc.mm_per_step(lead), counting=_feed_counting)


def _set_feed_counting(counting: bool) -> None:
    """Önce eski moda ait adımları işler, sonra modu değiştirir."""
    global _feed_counting
    _update_feed_total(bridge.get_status())
    _feed_counting = counting


async def _rule_engine_loop():
    """Arka planda sürekli çalışır: RULE_CHECK_INTERVAL_S'te bir kayıtlı
    Kontrol Kriterlerini değerlendirir, ihlal varsa motoru durdurur + alarm
    durumunu günceller. AYRICA (15-09-2026) günlük toplam besleme miktarını
    (feed_totalizer) günceller — STM32 durumunu ZATEN her turda okuyan bu
    döngüye eklendi, ayrı bir döngü açıp kod/örnekleme tekrarı yaratmamak
    için (Fatih talimatı: 'TEK BİR yerde hesapla'). lifespan() içinde
    başlatılır/iptal edilir (bkz. yukarısı)."""
    global _current_violations, _current_skipped
    while True:
        try:
            stm32_status = bridge.get_status()
            _update_feed_total(stm32_status)

            rules = rules_store.get_rules()
            if rules:
                cam_ids_needed = {r["cam_id"] for r in rules if r.get("source") == "roi" and r.get("cam_id")}
                roi_readings = _collect_roi_readings(cam_ids_needed) if cam_ids_needed else {}
                stm32_meta = {"is_connected": bridge.is_connected, "status_age_s": bridge.get_status_age()}
                violations, skipped = evaluate_rules(rules, roi_readings, stm32_status, stm32_meta)
                _current_violations = [v.__dict__ for v in violations]
                _current_skipped = [s.__dict__ for s in skipped]
                # Herhangi bir ihlal stop_motor=true ise motoru durdur. Her
                # döngüde tekrar gönderiliyor (ihlal sürdüğü sürece) — "bir
                # kere durdur, unut" değil, interlock ihlal bitene kadar
                # ısrarla durdurmalı (ör. UI'dan yanlışlıkla tekrar
                # başlatılırsa bir sonraki döngüde yine durdurulur).
                if any(v.stop_motor for v in violations):
                    actuator_ctl.abort()
                    bridge.send_command({"cmd": "stop"})
            else:
                _current_violations = []
                _current_skipped = []
        except Exception:  # noqa: BLE001 — arka plan görevi hicbir hatada tamamen olmemeli
            logging.getLogger("feedvision.rules").exception("Kontrol Kriterleri dongusunde beklenmeyen hata")
        await asyncio.sleep(RULE_CHECK_INTERVAL_S)


async def _journal_loop():
    """Arka planda sürekli çalışır: JOURNAL_INTERVAL_S'te bir, o an ekrandan
    takip edilen TÜM değerleri (Kontrol Kriterleri'nin baktığı belirli ROI'lerle
    sınırlı değil — kayıtlı her iki kameranın da tüm ROI'leri + STM32
    durumu) günün journal dosyasına ekler (bkz. journal.py). lifespan()
    içinde başlatılır/iptal edilir."""
    while True:
        try:
            roi_readings: dict = {}
            for cam_id in VALID_CAM_IDS:
                if not roi_store.get_rois(cam_id):
                    continue
                frame = _capture_frame(cam_id)
                if frame is None:
                    continue
                results, uncertain = _read_all_rois(cam_id, frame)
                roi_readings[cam_id] = {"results": results, "roi_reference_uncertain": uncertain}
            journal.write_entry(
                {
                    "operator_username": _current_operator["username"],
                    "stm32_status": bridge.get_status(),
                    "stm32_connected": bridge.is_connected,
                    "roi_readings": roi_readings,
                    "rule_violations": _current_violations,
                }
            )
        except Exception:  # noqa: BLE001 — arka plan görevi hicbir hatada tamamen olmemeli
            logging.getLogger("feedvision.journal").exception("Journal dongusunde beklenmeyen hata")
        await asyncio.sleep(JOURNAL_INTERVAL_S)


def _retry_stop_after_reconnect() -> None:
    """Bağlantı geri geldi ve bir HATA hâlâ aktifse (operatör Dur'a basmadı): stop-all'u bir kez daha
    dener (yalnızca "Motorlar durdurulamadı" HATA'sında) — kopma anında stop gidememiş olabilir (motor kontrolsüz dönüyor olabilir). En az bir kanala
    gittiyse HATA kaydı "durduruldu"ya güncellenir (yeni id: konsola da yeni satır düşer)."""
    fault = motion_monitor.snapshot(time.monotonic()).get("fault")
    # Yalnızca "stop gidemedi" HATA'sında: stop zaten gittiyse ya da hiçbir motor başlatılmadıysa
    # (stopped_all False ama "Besleme başlatılamadı" varyantı) yeniden denemek anlamsız.
    if not fault or fault["stopped_all"] or "Motorlar durdurulamadı" not in fault["line"]:
        return
    results = _stop_all_channels()
    if not any(r.get("sent") for r in results.values()):
        return
    line = f"[HATA] Tüm motorlar durduruldu (bağlantı geri geldi, stop yeniden gönderildi). Sebep: {fault['motor']}: {fault['detail']}"
    _motor_fault_logger.error(line)
    motion_monitor.note_fault(line, fault["motor"], fault["detail"], stopped_all=True)


def _status_fault_text(status: dict) -> str | None:
    """Durum satırında firmware hata göstergesi varsa (fault/err/error alanı sıfırdan farklı)
    kısa metni, yoksa None. Mevcut protokolde böyle bir alan yok; firmware ileride eklerse
    ya da bir hata satırı durum akışına karışırsa HATA yolu devreye girer."""
    for key in ("fault", "err", "error"):
        value = status.get(key)
        if value not in (None, 0, False, "", "0"):
            return f"durum satırında hata göstergesi {key}={value}"
    return None


async def _motion_monitor_loop():
    """Arka planda ~10 Hz: STM32 durumunu (encoder + running) hareket izleyicisine besler
    (bkz. motion_monitor.py) ve HATA koşullarını gözler (21-10-2026):
      - besleme sürerken seri bağlantı koptu,
      - durum satırında firmware hata göstergesi belirdi,
      - bu döngünün kendisinde beklenmedik exception.
    Hepsinde _trigger_fault: tüm motorlar durdurulur, sebep arayüze/log'a yazılır.
    NOT: encoder-hareket-yok (kırmızı lamba) HATA SAYILMAZ, otomatik durdurma yok."""
    loop_failed = False
    prev_connected = False
    prev_active = False
    prev_status_fault = None
    while True:
        try:
            status = bridge.get_status()
            connected = bridge.is_connected
            motion_monitor.observe(status, connected, time.monotonic())
            watcher_active = _sync_watcher_task is not None and not _sync_watcher_task.done()
            active = watcher_active or actuator_ctl.busy or bool(status.get("running"))
            if prev_connected and not connected and prev_active and not getattr(bridge, "intentional_disconnect", False):
                # Beklenmedik kopma (kablo/USB). Operatörün bilerek kestiği bağlantı HATA sayılmaz.
                _trigger_fault("Seri bağlantı", "besleme sürerken kontrol kartı bağlantısı koptu")
                active = False
            if connected and not prev_connected:
                _retry_stop_after_reconnect()
            status_fault = _status_fault_text(status) if connected else None
            if status_fault and status_fault != prev_status_fault:
                _trigger_fault("Kontrol kartı", status_fault)
            prev_status_fault = status_fault
            prev_connected, prev_active = connected, active
            loop_failed = False
        except Exception as e:  # noqa: BLE001 — arka plan görevi hicbir hatada tamamen olmemeli
            if not loop_failed:  # aynı hata her 0,1 sn'de tekrar tekrar tetiklenmesin
                loop_failed = True
                logging.getLogger("feedvision.motion_monitor").exception("Hareket izleme dongusunde beklenmeyen hata")
                try:
                    _trigger_fault("Hareket izleme döngüsü", f"beklenmeyen hata: {e}")
                except Exception:  # noqa: BLE001 — HATA yolu bile patlarsa döngü yine ölmesin
                    logging.getLogger("feedvision.motion_monitor").exception("HATA yolu da basarisiz")
        await asyncio.sleep(MOTION_MONITOR_INTERVAL_S)


async def _vision_raw_log_loop():
    """Arka planda sürekli çalışır: vision_raw_log.get_interval_s()'te bir
    (Admin'den ayarlanabilir), SADECE ROI-kaynaklı Kontrol Kriterlerinin
    şu anki HAM okumalarını (parse edilmemiş OCR metni) sabit-genişlikli
    günün .txt dosyasına ekler (bkz. vision_raw_log.py). lifespan()
    içinde başlatılır/iptal edilir."""
    while True:
        interval = vision_raw_log.get_interval_s()
        try:
            roi_rules = [
                r for r in rules_store.get_rules()
                if r.get("source") == "roi" and r.get("enabled", True) and r.get("cam_id") and r.get("roi_name")
            ]
            if roi_rules:
                cam_ids_needed = {r["cam_id"] for r in roi_rules}
                roi_readings = _collect_roi_readings(cam_ids_needed)
                # Sütun adları "{cam_id}/{roi_name}" — ayni roi_name farkli
                # kameralarda kullanilsa bile karismasin diye. Deterministik
                # sira icin alfabetik.
                columns = sorted({f"{r['cam_id']}/{r['roi_name']}" for r in roi_rules})
                values: dict[str, str | None] = {}
                for r in roi_rules:
                    col = f"{r['cam_id']}/{r['roi_name']}"
                    reading = roi_readings.get((r["cam_id"], r["roi_name"]))
                    values[col] = reading.get("text") if reading else None
                vision_raw_log.logger.write_entry(columns, values)
        except Exception:  # noqa: BLE001 — arka plan görevi hicbir hatada tamamen olmemeli
            logging.getLogger("feedvision.vision_raw_log").exception("Goruntu isleme ham veri dongusunde beklenmeyen hata")
        await asyncio.sleep(interval)


# ==============================================================================
#  HAREKET PARAMETRELERİ (23-09-2026) — step/DC motor mm-RPM<->ham komut
#  dönüşümünde kullanılan donanım ölçüleri (bkz. motion_params.py + motion_calc.py).
#  Admin panelinden düzenlenir, aşağıdaki /motor/feed-start GERÇEK komut
#  hesaplamasında kullanır.
# ==============================================================================


class MotionParamsPayload(BaseModel):
    # allow_inf_nan=False: sonsuz/NaN çap kaydedilirse sonraki tüm hız hesapları bozulur (422).
    screw_lead_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    stroke_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    home_fast_mms: float | None = Field(default=None, gt=0, le=motion_calc.STEP_MAX_MMS, allow_inf_nan=False)
    home_backoff_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    home_backoff_mms: float | None = Field(default=None, gt=0, le=motion_calc.STEP_MAX_MMS, allow_inf_nan=False)
    home_slow_mms: float | None = Field(default=None, gt=0, le=motion_calc.STEP_MAX_MMS, allow_inf_nan=False)
    home_offset_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    home_offset_mms: float | None = Field(default=None, gt=0, le=motion_calc.STEP_MAX_MMS, allow_inf_nan=False)
    rewind_mms: float | None = Field(default=None, gt=0, le=motion_calc.STEP_MAX_MMS, allow_inf_nan=False)
    jog_mms: float | None = Field(default=None, gt=0, le=motion_calc.STEP_MAX_MMS, allow_inf_nan=False)
    D_wheel_dc_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    D_rod_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    RPM_MAX_NOLOAD: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    D_wheel_rot_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    ROT_PPR: int | None = None  # izinli değer kontrolü endpoint'te (400 + Türkçe detail), bkz. set_motion_params
    # Yardımcı çift (21-10-2026)
    D_wheel_assist_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    ASSIST_PPR: int | None = None  # ROT_PPR ile aynı izinli değerler
    assist_dir_invert: bool | None = None  # False: NEMA23 ileri iken assist "cw"; True: ters


@app.get("/motion-params")
def get_motion_params():
    """Şu an geçerli hareket parametrelerini döner (hiç kaydedilmemişse
    motion_params.DEFAULTS)."""
    return {"params": motion_params.get_params()}


@app.post("/motion-params")
def set_motion_params(payload: MotionParamsPayload):
    """Verilen alanları günceller (kısmi — boş bırakılan alan eski değerinde
    kalır, bkz. motion_params.save_params)."""
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    if "ROT_PPR" in fields and fields["ROT_PPR"] not in motion_params.ALLOWED_ROT_PPR:
        raise HTTPException(
            status_code=400,
            detail=(
                f"ROT_PPR {fields['ROT_PPR']} geçersiz — TB6600 etiket tablosundaki değerlerden biri olmalı: "
                f"{', '.join(str(v) for v in motion_params.ALLOWED_ROT_PPR)}"
            ),
        )
    if "ASSIST_PPR" in fields and fields["ASSIST_PPR"] not in motion_params.ALLOWED_ASSIST_PPR:
        raise HTTPException(
            status_code=400,
            detail=(
                f"ASSIST_PPR {fields['ASSIST_PPR']} geçersiz — 2. TB6600 etiket tablosundaki değerlerden biri olmalı: "
                f"{', '.join(str(v) for v in motion_params.ALLOWED_ASSIST_PPR)}"
            ),
        )
    saved = motion_params.save_params(fields)
    return {"success": True, "params": saved}


@app.get("/motion-limits")
def get_motion_limits():
    """Kanal bazlı izinli hız/mesafe aralıkları (geçerli hareket parametrelerinden
    hesaplanır). Arayüz hız kutularına min/max koymak ve anlamlı hata göstermek
    için kullanır; aynı sınırlar /motor/* ve /motor/feed-start'ta sunucu
    tarafında da uygulanır (aralık dışı -> 400). Birimler: step_mms/assist_mms
    mm/s, rot_rpm/dc_rpm çubuk RPM, distance_mm mm."""
    params = motion_params.get_params()
    return {
        "limits": {
            "step_mms": motion_calc.step_speed_limits_mms(params["screw_lead_mm"]),
            "distance_mm": motion_calc.step_distance_limits_mm(params["screw_lead_mm"]),
            "assist_mms": motion_calc.assist_speed_limits_mms(params["D_wheel_assist_mm"], params["ASSIST_PPR"]),
            "rot_rpm": motion_calc.rot_rpm_limits(params["D_wheel_rot_mm"], params["D_rod_mm"], params["ROT_PPR"]),
            "dc_rpm": motion_calc.dc_rpm_limits(params["D_wheel_dc_mm"], params["D_rod_mm"], params["RPM_MAX_NOLOAD"]),
        }
    }


# ==============================================================================
#  STM32 KÖPRÜSÜ — seri port bağlantısı + motor komutları
#  Protokol: /docs/protocol.md (STM32 firmware'i ile aynı JSON sözleşmesi)
# ==============================================================================


@app.get("/serial/ports")
def list_serial_ports():
    """UI'da açılır listeye doldurulacak, o an takılı seri portlar."""
    return {"ports": bridge.list_available_ports()}


@app.post("/serial/connect")
def connect_serial(port: str):
    ok = bridge.connect(port)
    return {"success": ok, "error": bridge.last_error}


@app.post("/serial/disconnect")
def disconnect_serial():
    """Operatörün bilerek bağlantıyı kesmesi. ÖNCE 4 kanala stop gönderilir (bağlantı hâlâ açıkken;
    firmware `bye` yalnızca rot/assist'i durdurur, step'i ve DC'yi durdurmaz), SONRA bağlantı kapanır.
    Bu kesinti HATA sayılmaz (bridge.intentional_disconnect), banner/konsol satırı üretmez."""
    stop_results = _stop_all_channels()
    bridge.disconnect()
    return {"success": True, "stopped": all(r.get("sent") for r in stop_results.values())}


class StepCommand(BaseModel):
    dir: int  # 0 veya 1 (yön)
    delay: int = Field(gt=0)  # mikrosaniye, hedef/sabit hız — iki darbe arası (küçük = hızlı) — 0/negatif firmware'i anlamsız hızlandırır
    steps: int = Field(gt=0)  # atılacak toplam darbe sayısı — firmware zaten <=0'ı reddediyor, burada da erken kes
    accel: int = Field(default=0, ge=0)  # kaç adımda hızlanıp/yavaşlanılacağı (0 = rampasız, sabit hız — eski davranış)


def _with_fault_on_failure(result: dict, channel: str) -> dict:
    """Bağımsız panel komutu için: firmware err ya da zaman aşımı döndüyse HATA yolunu çalıştırır
    (tüm motorlar durur) ve yanıta `fault` ekler. Port yazma hatası da (raw_command dolu ama sent:false:
    port bağlı, yazma başarısız) HATA sayılır — feed-start ile tutarlı. `raw_command` boşsa ("kart bağlı
    değil", komut hiç hazırlanmadı) HATA sayılmaz: durdurulacak bir şey başlamadı. Durdurma
    komutlarında çağrılmaz."""
    write_failed = not result.get("sent") and result.get("raw_command") is not None
    if write_failed or (result.get("sent") and (result.get("timed_out") or "err" in (result.get("reply") or {}))):
        fault = _trigger_fault(_MOTOR_NAMES[channel], _fault_detail(result))
        return {**result, "fault": fault}
    return result


def _command_ack(result: dict) -> tuple[bool, str | None]:
    """bridge.send_command sonucundan (ok, neden): komut seri porta yazıldı,
    zaman aşımı olmadı ve firmware `err` dönmedi mi? Başarısızsa Türkçe kısa neden."""
    if not result.get("sent"):
        return False, "komut seri porta yazılamadı (kontrol kartı bağlı değil)"
    if result.get("timed_out"):
        return False, "kontrol kartı komuta yanıt vermedi"
    reply = result.get("reply") or {}
    if "err" in reply:
        return False, f"kontrol kartı komutu reddetti ({reply['err']})"
    return True, None


_motor_fault_logger = logging.getLogger("feedvision.motor_fault")

# Durdurma sırası (tüm kanallar bağımsız; rot SONA bırakıldı — eski davranışla uyumlu):
# firmware `stop` step+rot+assist'i keser, açık dc/assist/rot stop'ları ek güvence
# (DC'yi yalnızca açık `dc stop` durdurur).
_STOP_ALL_COMMANDS = (
    ("step", {"cmd": "stop"}),
    ("dc", {"cmd": "dc", "dir": "stop"}),
    ("assist", {"cmd": "assist", "dir": "stop"}),
    ("rot", {"cmd": "rot", "dir": "stop"}),
)

_MOTOR_NAMES = {
    "step": "NEMA23 step",
    "assist": "Yardımcı çift (assist)",
    "rot": "Rotasyon çifti (rot)",
    "dc": "DC",
}


def _stop_all_channels() -> dict:
    """4 kanala BAĞIMSIZ stop gönderir; biri exception verse ya da yanıt vermese de
    diğerleri yine denenir. Çalışan feed-start watcher'ı iptal edilir. Asla exception
    fırlatmaz. Dönen: kanal -> bridge.send_command sonucu ({"sent": False, "error": ...} hata halinde)."""
    actuator_ctl.abort()  # süren homing/başa sarma bir sonraki adımı göndermesin
    if _sync_watcher_task is not None and not _sync_watcher_task.done():
        _sync_watcher_task.cancel()
    results: dict = {}
    for name, command in _STOP_ALL_COMMANDS:
        try:
            results[name] = bridge.send_command(command)
        except Exception as e:  # noqa: BLE001 — bir kanalın hatası diğerlerinin durdurulmasını engellemesin
            results[name] = {"sent": False, "error": str(e), "command": command}
    return results


def _fault_detail(result: dict) -> str:
    """Başarısız bir komut sonucunu (firmware yanıtı ya da hata) tek cümlelik nedene çevirir."""
    if result is None:
        return "komut gönderimi sırasında hata"
    if not result.get("sent"):
        if result.get("raw_command") is not None:
            # Port bağlı ama yazma başarısız (kablo/USB hatası): komutun kendisi hazırlanmıştı
            last_error = getattr(bridge, "last_error", None)
            return "komut seri porta yazılamadı (port yazma hatası" + (f": {last_error}" if last_error else "") + ")"
        return "komut gönderilemedi (kontrol kartı bağlı değil)"
    if result.get("timed_out"):
        return "kontrol kartı komuta yanıt vermedi (timeout)"
    reply = result.get("reply") or {}
    if "err" in reply:
        return str(result.get("raw_reply") or json.dumps(reply, ensure_ascii=False))
    return "beklenmeyen yanıt"


def _trigger_fault(motor: str, detail: str, stop_all: bool = True) -> dict:
    """HATA yolu (21-10-2026, Fatih kararı): bir motor komutu err/timeout/exception verdiyse,
    seri bağlantı koptuysa ya da izleyici beklenmedik hata aldıysa TÜM motorlar durdurulur
    (stop-all mantığı, hata olsa da diğer kanallara devam), watcher iptal edilir, lamba kırmızı +
    arayüz banner'ı/konsol satırı için HATA kaydı tutulur ve aynı satır sistem log'una yazılır.

    stop_all=False: hiçbir motor başlatılmamış durum (ör. NEMA23 komutu daha ilk adımda reddedildi) —
    durdurma gönderilmez, satır "hiçbir motor başlatılmadı" der. Asla exception fırlatmaz."""
    stopped = stop_all
    if stop_all:
        results = _stop_all_channels()
        failed = [name for name, r in results.items() if not r.get("sent")]
        if len(failed) == len(results):
            # Hiçbir kanala stop gidemedi (bağlantı yok): "durduruldu" demek yalan olurdu.
            stopped = False
            line = f"[HATA] Motorlar durdurulamadı (kontrol kartına ulaşılamıyor). Sebep: {motor}: {detail}"
        else:
            line = f"[HATA] Tüm motorlar durduruldu. Sebep: {motor}: {detail}"
            if failed:
                line += f" (durdurma komutu gitmeyen kanallar: {', '.join(_MOTOR_NAMES[n] for n in failed)})"
    else:
        line = f"[HATA] Besleme başlatılamadı, hiçbir motor başlatılmadı. Sebep: {motor}: {detail}"
    _motor_fault_logger.error(line)
    return motion_monitor.note_fault(line, motor, detail, stopped_all=stopped)


@app.post("/motor/step")
def motor_step(c: StepCommand):
    _reject_if_busy()
    status = bridge.get_status() or {}
    params = motion_params.get_params()
    blocked = _limit_block_reason(status, c.dir)
    fastest_delay = int(1_000_000 * motion_calc.mm_per_step(params["screw_lead_mm"]) / motion_calc.STEP_MAX_MMS)
    if not blocked and c.delay < fastest_delay:
        blocked = f"Hız en fazla {motion_calc.STEP_MAX_MMS:g} mm/s: gecikme en az {fastest_delay} µs olmalı."
    if not blocked and "t" in status:  # gerçek kart durumu varsa
        if not status.get("homed"):
            min_delay = round(1_000_000 * motion_calc.mm_per_step(params["screw_lead_mm"]) / params["jog_mms"])
            if c.delay < min_delay:
                blocked = f"Home yapılmadan hız sınırlı: gecikme en az {min_delay} µs olmalı."
        else:
            distance = c.steps * motion_calc.mm_per_step(params["screw_lead_mm"])
            blocked = actuator.travel_block_reason(status, c.dir, distance, params)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)
    _set_feed_counting(False)
    # send_command artık {"sent","raw_command","command","raw_reply","reply","timed_out"}
    # döndürüyor — UI hem gönderdiğimiz ham komutu hem STM32'nin ok/err yanıtını gösterebilsin diye.
    try:
        result = bridge.send_command({"cmd": "step", "dir": c.dir, "delay": c.delay, "steps": c.steps, "accel": c.accel})
    except Exception as e:  # noqa: BLE001 — seri port hatası: tüm motorları durdur, 502
        fault = _trigger_fault(_MOTOR_NAMES["step"], f"seri port hatası: {e}")
        raise HTTPException(status_code=502, detail=f"{fault['line']} (STM32 ile haberleşme hatası: {e})")
    ok, reason = _command_ack(result)
    motion_monitor.note_command(ok, reason, time.monotonic())
    return _with_fault_on_failure(result, "step")


@app.post("/motor/stop")
def motor_stop():
    # Kozmetik (23-09-2026, GÖREV 3 madde 6): DUR'un davranışı DEĞİŞMİYOR —
    # step'i hâlâ doğrudan/koşulsuz durduruyor, hiçbir watcher/session
    # state'ine BAĞIMLI değil (güvenlik gereği). Sadece varsa aktif bir
    # feed-start watcher'ını burada da cancel() ediyoruz ki DUR'dan sonra
    # watcher'ın kendi fail-safe timeout'u boşuna bekleyip gereksiz bir
    # uyarı log'u düşmesin — cancel() edilmese de DUR'un kendisi zaten
    # motoru durdurmuş olur, bu satır sadece log gürültüsünü önler.
    if _sync_watcher_task is not None and not _sync_watcher_task.done():
        _sync_watcher_task.cancel()
    actuator_ctl.abort()
    motion_monitor.note_stop()
    return bridge.send_command({"cmd": "stop"})


@app.post("/motor/stop-all")
def motor_stop_all():
    """Büyük kırmızı DUR: NEMA23 (step), yardımcı çift (assist), rotasyon çifti
    (rot) ve DC'yi BİRBİRİNDEN BAĞIMSIZ durdurur — biri seri hatayla patlasa
    diğerleri yine denenir (fail-safe). Firmware `stop` zaten step+rot+assist'i
    keser; açık assist/rot stop'ları ek güvence, DC'yi ise yalnızca açık
    `dc stop` durdurur. Çalışan feed-start watcher'ı da iptal edilir (DUR'dan
    sonra boşuna fail-safe bekleyip log kirletmesin). Hiçbir durumda 5xx
    dönmez: sonuç `results` içinde kanal kanal, `success` hepsi gittiyse true.
    Operatörün Dur'u olduğu için varsa HATA durumu (lamba/banner) da temizlenir."""
    motion_monitor.note_stop()  # operatörün Dur'u: HATA durumu da kalkar
    results = _stop_all_channels()
    return {"success": all(r.get("sent") for r in results.values()), "results": results}


class DcCommand(BaseModel):
    dir: str  # "forward" / "backward" / "stop"
    speed: int = 100  # 0-100 arası PWM hız yüzdesi


@app.post("/motor/dc")
def motor_dc(c: DcCommand):
    speed = max(0, min(100, c.speed))
    try:
        result = bridge.send_command({"cmd": "dc", "dir": c.dir, "speed": speed})
    except Exception as e:  # noqa: BLE001 — seri port hatası: tüm motorları durdur, 502
        if c.dir == "stop":
            raise HTTPException(status_code=502, detail=f"STM32 ile haberleşme hatası: {e}")
        fault = _trigger_fault(_MOTOR_NAMES["dc"], f"seri port hatası: {e}")
        raise HTTPException(status_code=502, detail=f"{fault['line']} (STM32 ile haberleşme hatası: {e})")
    return result if c.dir == "stop" else _with_fault_on_failure(result, "dc")


class RotCommand(BaseModel):
    dir: str  # "cw" / "ccw" / "stop" — "cw" = motorun mil ucuna bakınca saat yönü
    rpm: float | None = Field(default=None, allow_inf_nan=False)  # çubuk RPM'i — "stop" dışında zorunlu, >0


@app.post("/motor/rot")
def motor_rot(c: RotCommand):
    """NEMA17 dönüş eksenini (TB6600, sürekli dönüş) bağımsız başlatır/durdurur
    — /motor/dc'nin NEMA17 karşılığı. Fiziksel birimden (çubuk RPM) ham
    `{"cmd":"rot","dir":...,"delay":<µs>}` komutuna çevirme sunucuda yapılır
    (bkz. motion_calc.compute_rot_command); D_wheel_rot/D_rod/ROT_PPR
    motion_params'tan okunur. Dönüşüm hatası -> 400, hiçbir şey gönderilmez.
    Yanıt /motor/dc ile aynı biçimde (bridge.send_command sonucu), dönüşüm
    sonucu ek `rot_calc` alanıyla (stop'ta yok)."""
    if c.dir not in ("cw", "ccw", "stop"):
        raise HTTPException(status_code=400, detail=f"dir 'cw', 'ccw' veya 'stop' olmalı ('{c.dir}' geçersiz)")

    if c.dir == "stop":
        command = {"cmd": "rot", "dir": "stop"}
        rot_calc = None
    else:
        if c.rpm is None:
            raise HTTPException(status_code=400, detail="rpm zorunlu (dir 'cw'/'ccw' iken)")
        params = motion_params.get_params()
        try:
            rot_calc = motion_calc.compute_rot_command(
                rpm_rod=c.rpm,
                d_wheel_rot_mm=params["D_wheel_rot_mm"],
                d_rod_mm=params["D_rod_mm"],
                ppr=params["ROT_PPR"],
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Rotasyon çifti — NEMA17 RPM dönüşüm hatası: {e}")
        command = {"cmd": "rot", "dir": c.dir, "delay": rot_calc["delay_us"]}

    try:
        result = bridge.send_command(command)
    except Exception as e:  # noqa: BLE001 — donanım/seri port hatası, HTTPException'a çevriliyor
        if c.dir == "stop":
            raise HTTPException(status_code=502, detail=f"STM32 ile haberleşme hatası: {e}")
        fault = _trigger_fault(_MOTOR_NAMES["rot"], f"seri port hatası: {e}")
        raise HTTPException(status_code=502, detail=f"{fault['line']} (STM32 ile haberleşme hatası: {e})")
    if c.dir != "stop":
        result = _with_fault_on_failure(result, "rot")
    if rot_calc is not None:
        result = {**result, "rot_calc": rot_calc}
    return result


class AssistCommand(BaseModel):
    dir: str  # "cw" / "ccw" / "stop" — doğrudan motor yönü (NEMA23'ü izlemez)
    speed_mms: float | None = Field(default=None, allow_inf_nan=False)  # çubuk yüzey hızı mm/s — "stop" dışında zorunlu, >0


@app.post("/motor/assist")
def motor_assist(c: AssistCommand):
    """Yardımcı çifti (2× NEMA17 paralel + 2. TB6600) bağımsız başlatır/durdurur
    — /motor/rot'un aynası. Girdi çubuk yüzey hızı (mm/s); ham
    `{"cmd":"assist","dir":...,"delay":<µs>}` komutuna çevirme sunucuda yapılır
    (bkz. motion_calc.compute_assist_command, D_wheel_assist_mm/ASSIST_PPR).
    Buradaki `dir` doğrudan motor yönüdür; `assist_dir_invert` yalnızca
    Besleme Başlat'taki "NEMA23'ü izle" yönüne uygulanır. Dönüşüm hatası ->
    400, hiçbir şey gönderilmez. Yanıt /motor/rot ile aynı biçim + `assist_calc`."""
    if c.dir not in ("cw", "ccw", "stop"):
        raise HTTPException(status_code=400, detail=f"dir 'cw', 'ccw' veya 'stop' olmalı ('{c.dir}' geçersiz)")

    assist_calc = None
    try:
        if c.dir == "stop":
            command = make_assist_command("stop")
        else:
            if c.speed_mms is None:
                raise HTTPException(status_code=400, detail="speed_mms zorunlu (dir 'cw'/'ccw' iken)")
            params = motion_params.get_params()
            try:
                assist_calc = motion_calc.compute_assist_command(
                    speed_mms=c.speed_mms,
                    d_wheel_assist_mm=params["D_wheel_assist_mm"],
                    ppr=params["ASSIST_PPR"],
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"Yardımcı çift hız dönüşüm hatası: {e}")
            command = make_assist_command(c.dir, assist_calc["delay_us"])
    except ValueError as e:  # make_assist_command savunma hattı (normalde hesapla zaten aralıkta)
        raise HTTPException(status_code=400, detail=f"Yardımcı çift komut hatası: {e}")

    try:
        result = bridge.send_command(command)
    except Exception as e:  # noqa: BLE001 — donanım/seri port hatası, HTTPException'a çevriliyor
        if c.dir == "stop":
            raise HTTPException(status_code=502, detail=f"STM32 ile haberleşme hatası: {e}")
        fault = _trigger_fault(_MOTOR_NAMES["assist"], f"seri port hatası: {e}")
        raise HTTPException(status_code=502, detail=f"{fault['line']} (STM32 ile haberleşme hatası: {e})")
    if c.dir != "stop":
        result = _with_fault_on_failure(result, "assist")
    if assist_calc is not None:
        result = {**result, "assist_calc": assist_calc}
    return result


@app.post("/motor/reset")
def motor_reset():
    motion_monitor.reset_samples()  # sayaçlar sıfırlanıyor: eski örnekler sahte "hareket" üretmesin
    return bridge.send_command({"cmd": "reset"})


# ==============================================================================
#  SENKRON BESLEME BAŞLAT (23-09-2026, GÖREV 3) — step (mm/s,mm,mm/s²) + DC
#  (RPM) parametrelerini TEK istekte alır, mm->ham dönüşümü yapar (bkz.
#  motion_calc.py), step'i başlatır, DC'yi başlatır, arka planda step'in
#  bitişini izleyip DC'yi otomatik durduran bir watcher spawn eder.
# ==============================================================================

# Faz 1 (ARM): step komutu gönderildikten sonra firmware'in "running:1"e
# geçtiğini kısa sürede görmemiz beklenir (komut zaten senkron send_command
# ile "ok" aldıktan sonra çağrılıyor) — 1sn makul bir üst sınır. Kısa/hızlı
# bir hareket bu 1sn'lik pencere içinde tamamen başlayıp bitebilir, bu
# durumda running:1 hiç GÖRÜLMEYEBİLİR (100ms'lik poll aralığının arasından
# kaçar) — 24-09-2026 sahada gözlemlendi. Bu yüzden ARM gözlenemezse artık
# watcher PES ETMİYOR (eski davranış: DC'ye hiç dokunmadan return — DC
# sonsuza dek dönmeye devam ediyordu), WAIT fazına her durumda geçiyor.
FEED_SYNC_ARM_TIMEOUT_S = 1.0
FEED_SYNC_POLL_INTERVAL_S = 0.1

# Faz 2 (BEKLE) fail-safe üst sınırı: gerçek bitiş "running:1->0" geçişiyle
# ANINDA yakalanır, bu süre sadece "bağlantı koptu/kart resetlendi" gibi bir
# durumda sonsuza dek beklememek için bir GÜVENLİK AĞI. Teorik süreye (mesafe/
# hız) bolca pay bırakan bir çarpan + sabit ek — rampa/step kaybı gibi
# sebeplerle gerçek süre teorikten biraz uzun sürebilir, bu ağ çok sık
# tetiklenmemeli. Sahada gerekirse ince ayar (main.c STEP_RAMP_START_DELAY_US
# gibi diğer "sahada ayarlanır" sabitlerle aynı ruhta).
FEED_SYNC_WAIT_SAFETY_FACTOR = 3.0
FEED_SYNC_WAIT_SAFETY_MARGIN_S = 5.0
FEED_SYNC_WAIT_MIN_TIMEOUT_S = 10.0

_sync_watcher_logger = logging.getLogger("feedvision.sync_watcher")


class FeedStartCommand(BaseModel):
    """Besleme Başlat isteği. NEMA23 (step) HER ZAMAN çalışır; yardımcı çift,
    rotasyon çifti ve DC `use_*` ile açılır, her birinin KENDİ hız alanı vardır
    (21-10-2026: tek ortak RPM kutusu hatası, backlog #120 madde 4).

    YENİ (açık alanlar, arayüz bunu kullanır):
      use_assist + assist_speed_mms  (yardımcı çift, mm/s çubuk yüzey hızı;
                                      yön NEMA23'ü izler, assist_dir_invert'e tabi)
      use_rot    + rot_rpm + rot_dir (rotasyon çifti, çubuk RPM; yön kendi seçimi)
      use_dc     + dc_rpm  + dc_dir  (DC, çubuk RPM -> duty%)
    ESKİ (geriye uyumlu, kullanımdan kalkıyor): rot_motor ("dc" varsayılan /
    "nema17" / "both") + ortak `rpm` + (both'ta) `dc_speed_pct`. `use_*`
    alanlarının HİÇBİRİ gönderilmezse ya da `rot_motor` verilirse eski yorum
    geçerlidir. İkisini birlikte göndermek 400.
    """

    dir: int  # step motor yönü — 0 (ileri) veya 1 (geri)
    speed_mms: float = Field(gt=0, allow_inf_nan=False)
    distance_mm: float = Field(gt=0, allow_inf_nan=False)
    accel_mms2: float = Field(default=0, ge=0, allow_inf_nan=False)

    use_assist: bool | None = None
    use_rot: bool | None = None
    use_dc: bool | None = None
    assist_speed_mms: float | None = Field(default=None, allow_inf_nan=False)
    rot_rpm: float | None = Field(default=None, allow_inf_nan=False)
    dc_rpm: float | None = Field(default=None, allow_inf_nan=False)
    rot_dir: str = "cw"  # rotasyon çifti yönü: "cw" / "ccw" (dc_dir'den bağımsız)
    dc_dir: str = "forward"  # "forward" / "backward" — "stop" burada anlamsız, ayrıca reddedilir

    # --- ESKİ biçim (geriye uyumlu) ---
    # rpm: "dc" modunda DC çubuk RPM'i (RPM->duty), "nema17" ve "both" modunda
    # rotasyon çifti için çubuk RPM'i (05-10-2026).
    rpm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    rot_motor: str | None = None  # None = eski biçim da değil; use_* yoksa "dc" sayılır
    # Yalnızca eski "both" modunda DC'nin HAM güç yüzdesi (zorunlu).
    dc_speed_pct: float | None = Field(default=None, allow_inf_nan=False)


async def _sync_watcher(max_wait_s: float, stop_dc: bool = True, stop_rot: bool = False, stop_assist: bool = False):
    """Step motorun running:0->1 (ARM) sonra running:1->0 (BİTİŞ) geçişini
    izler, bitişte feed-start'ın KULLANDIĞI yardımcı motor(lar)ı durdurur
    (stop_dc: DC, stop_rot: rotasyon çifti, stop_assist: yardımcı çift;
    varsayılan eski davranış, sadece DC). SADECE /motor/feed-start'ın kendi
    oturumuna özel — bridge.get_status() genel/paylaşılan bir okuma olsa da,
    bu task'ın kendisi sadece bu fonksiyon çalışırken var oluyor ve YALNIZCA
    motor_feed_start() tarafından spawn ediliyor; admin panelindeki bağımsız
    "DC İleri/Geri/Dur" butonları bu task'tan habersiz, onu tetiklemez/
    etkilemez. Yeni bir /motor/feed-start çağrısı önceki task'ı cancel()
    eder (bkz. motor_feed_start) — CancelledError burada YUTULMUYOR, motor
    durdurma komutu göndermeden sessizce sonlanıyor (yeni çağrı zaten kendi
    komutlarını gönderiyor, üzerine binmesin diye).

    ÖNEMLİ (24-09-2026 saha düzeltmesi): ARM fazında running:1 hiç
    gözlenemese bile fonksiyon motorlara dokunmadan return ETMEZ — WAIT fazına
    (fail-safe max_wait_s deadline'ıyla) HER DURUMDA geçilir, durdurma
    komutları bu fonksiyonun her çalışmasında en geç ARM_TIMEOUT +
    max_wait_s içinde kesin gönderilir. Eskiden ARM kaçırılırsa (kısa/hızlı
    bir hareket 100ms'lik poll aralığının arasından tamamen kaçabiliyor)
    DC sonsuza dek dönmeye devam ediyordu — bu garanti bunu ortadan kaldırır."""
    try:
        armed = False
        deadline = time.monotonic() + FEED_SYNC_ARM_TIMEOUT_S
        while time.monotonic() < deadline:
            if bridge.get_status().get("running") == 1:
                armed = True
                break
            await asyncio.sleep(FEED_SYNC_POLL_INTERVAL_S)
        if not armed:
            _sync_watcher_logger.warning(
                "feed-start: step motor %.1f sn icinde 'running' olarak gozlenmedi "
                "(kisa/hizli bir hareket ARM penceresini kacirmis olabilir), "
                "yine de BEKLE fazina geciliyor",
                FEED_SYNC_ARM_TIMEOUT_S,
            )

        finished = False
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            if bridge.get_status().get("running") == 0:
                finished = True
                break
            await asyncio.sleep(FEED_SYNC_POLL_INTERVAL_S)

        if not finished:
            _sync_watcher_logger.warning(
                "feed-start: step motor %.1f sn icinde bitmedi (baglanti kopmus olabilir), "
                "fail-safe durdurma gonderiliyor",
                max_wait_s,
            )
            # Fail-safe süresi doldu: bu bir HATA — yalnızca yardımcı motorları değil TÜM
            # motorları (NEMA23 dahil) durdur ve nedeni arayüze/log'a yaz.
            _trigger_fault(_MOTOR_NAMES["step"], f"{max_wait_s:.0f} sn içinde bitmedi (bağlantı kopmuş olabilir)")
            return

        # Her motorun durdurma komutu BİRBİRİNDEN BAĞIMSIZ denenir: biri seri
        # hatayla patlasa da diğeri yine durdurulsun (fail-safe).
        stop_commands = []
        if stop_dc:
            stop_commands.append({"cmd": "dc", "dir": "stop"})
        if stop_rot:
            stop_commands.append({"cmd": "rot", "dir": "stop"})
        if stop_assist:
            stop_commands.append({"cmd": "assist", "dir": "stop"})
        for stop_command in stop_commands:
            try:
                bridge.send_command(stop_command)
            except Exception:  # noqa: BLE001 — bir motorun hatası diğerinin durdurulmasını engellemesin
                _sync_watcher_logger.exception("feed-start: %s durdurma komutu gonderilemedi", stop_command["cmd"])
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 — arka plan görevi hicbir hatada tamamen olmemeli
        _sync_watcher_logger.exception("feed-start senkron izleyicisinde beklenmeyen hata")
        _trigger_fault("Besleme izleyicisi", f"beklenmeyen hata: {e}")


def _feed_fail_safe_timeout_s(step_calc: dict) -> float:
    """Watcher'ın "NEMA23 bitmedi" fail-safe süresi. Tahmin firmware'in GERÇEK hareket süresinden
    (rampa dahil, bkz. motion_calc.estimate_step_duration_s) hesaplanır; eskiden distance/speed
    kullanılıyordu ve ivme açıkken rampa süresini hesaba katmadığı için sağlıklı bir besleme
    NEMA23 dahil kesiliyordu (21-10-2026 tester bulgusu)."""
    estimated_duration_s = motion_calc.estimate_step_duration_s(
        step_calc["steps"], step_calc["delay_us"], step_calc["accel_steps"]
    )
    return max(
        FEED_SYNC_WAIT_MIN_TIMEOUT_S,
        estimated_duration_s * FEED_SYNC_WAIT_SAFETY_FACTOR + FEED_SYNC_WAIT_SAFETY_MARGIN_S,
    )


# Yardımcı motorların kanal adı -> arayüzde görünen Türkçe ad (uyarı/hata metinleri için).
_AUX_LABELS = {"assist": "Yardımcı çift", "rot": "Rotasyon çifti", "dc": "DC"}
# Hatada durdurma sırası: rot SONA bırakıldı (eski davranışla uyumlu: son komut rot stop).
_AUX_STOP_ORDER = ("dc", "assist", "rot")


def _resolve_aux_selection(c: "FeedStartCommand") -> dict:
    """İstekten hangi yardımcı motorların hangi hızla çalışacağını çıkarır.
    Dönen: {"use_assist","use_rot","use_dc","assist_speed_mms","rot_rpm","dc_rpm",
    "dc_speed_pct"} — eski (rot_motor) ve yeni (use_*) biçimi tek biçime indirger.
    Geçersiz birleşim/seçici -> 400 (donanıma hiçbir şey gönderilmeden)."""
    if c.dc_dir not in ("forward", "backward"):
        raise HTTPException(
            status_code=400,
            detail=f"dc_dir 'forward' veya 'backward' olmalı (senkron başlatmada '{c.dc_dir}' anlamsız)",
        )
    new_style = any(v is not None for v in (c.use_assist, c.use_rot, c.use_dc))
    if c.rot_motor is not None and new_style:
        raise HTTPException(
            status_code=400,
            detail="rot_motor (eski biçim) ile use_assist/use_rot/use_dc birlikte kullanılamaz",
        )

    if not new_style:
        # ESKİ biçim: rot_motor ("dc" varsayılan) + ortak rpm
        mode = c.rot_motor if c.rot_motor is not None else "dc"
        if mode not in ("dc", "nema17", "both"):
            raise HTTPException(status_code=400, detail=f"rot_motor 'dc', 'nema17' veya 'both' olmalı ('{mode}' geçersiz)")
        if c.rot_dir not in ("cw", "ccw"):
            raise HTTPException(status_code=400, detail=f"rot_dir 'cw' veya 'ccw' olmalı ('{c.rot_dir}' geçersiz)")
        if mode == "both" and (c.dc_speed_pct is None or not 0 < c.dc_speed_pct <= 100):
            raise HTTPException(
                status_code=400,
                detail="rot_motor 'both' iken dc_speed_pct zorunlu ve 0'dan büyük, en fazla 100 olmalı (DC ham güç yüzdesi)",
            )
        if c.rpm is None:
            raise HTTPException(status_code=422, detail="rpm zorunlu (eski biçim; yeni biçimde rot_rpm/dc_rpm kullanın)")
        return {
            "use_assist": False,
            "use_rot": mode in ("nema17", "both"),
            "use_dc": mode in ("dc", "both"),
            "assist_speed_mms": None,
            "rot_rpm": c.rpm,
            "dc_rpm": c.rpm if mode == "dc" else None,
            "dc_speed_pct": c.dc_speed_pct if mode == "both" else None,
        }

    if c.rot_dir not in ("cw", "ccw"):
        raise HTTPException(status_code=400, detail=f"rot_dir 'cw' veya 'ccw' olmalı ('{c.rot_dir}' geçersiz)")
    use_assist, use_rot, use_dc = bool(c.use_assist), bool(c.use_rot), bool(c.use_dc)
    missing = [
        name
        for name, used, value in (
            ("assist_speed_mms (Yardımcı çift hızı, mm/s)", use_assist, c.assist_speed_mms),
            ("rot_rpm (Rotasyon çifti hızı, RPM)", use_rot, c.rot_rpm),
            ("dc_rpm (DC hızı, RPM)", use_dc, c.dc_rpm),
        )
        if used and value is None
    ]
    if missing:
        raise HTTPException(status_code=400, detail="Seçili motor için hız zorunlu: " + ", ".join(missing))
    return {
        "use_assist": use_assist,
        "use_rot": use_rot,
        "use_dc": use_dc,
        "assist_speed_mms": c.assist_speed_mms if use_assist else None,
        "rot_rpm": c.rot_rpm if use_rot else None,
        "dc_rpm": c.dc_rpm if use_dc else None,
        "dc_speed_pct": None,
    }


def _reject_if_busy() -> None:
    if actuator_ctl.busy:
        raise HTTPException(status_code=409, detail="Homing ya da başka bir hareket sürüyor: bitmesini bekleyin ya da Dur'a basın.")


def _run_actuator(action) -> dict:
    try:
        action()
    except actuator.ActuatorError as e:
        raise HTTPException(status_code=409, detail=str(e))
    motion_monitor.clear_fault()
    return {"success": True, "actuator": actuator_ctl.snapshot()}


class ClampConfirmation(BaseModel):
    clamp_open: bool = False  # operatör kelepçenin açık olduğunu onayladı


class JogCommand(BaseModel):
    dir: int = Field(ge=0, le=1)  # 0 ileri, 1 geri
    distance_mm: float = Field(gt=0, allow_inf_nan=False)


def _require_open_clamp(c: ClampConfirmation) -> None:
    if not c.clamp_open:
        raise HTTPException(status_code=409, detail="Kelepçenin açık olduğunu onaylayın (çubuk geri çekilmesin).")


@app.post("/actuator/home")
def actuator_home(c: ClampConfirmation):
    _require_open_clamp(c)
    return _run_actuator(actuator_ctl.home)


@app.post("/actuator/rewind")
def actuator_rewind(c: ClampConfirmation):
    _require_open_clamp(c)
    return _run_actuator(actuator_ctl.rewind)


@app.post("/actuator/jog")
def actuator_jog(c: JogCommand):
    return _run_actuator(lambda: actuator_ctl.jog(c.dir, c.distance_mm))


def _limit_block_reason(status: dict, step_dir: int) -> str | None:
    """Basılı uç switch bu yöne hareketi engelliyorsa operatöre gösterilecek metin.
    Asıl koruma firmware'dedir; bu kontrol reddi motor HATASI saymadan önce bildirir."""
    lim = (status or {}).get("lim") or 0
    if lim == 3:
        return "İki uç switch birden basılı: switch kablolarını kontrol edin."
    if step_dir == 0 and lim & 2:
        return "İleri uçtasınız: yalnızca geri hareket edilebilir."
    if step_dir == 1 and lim & 1:
        return "Geri uçtasınız: yalnızca ileri hareket edilebilir."
    return None


@app.post("/motor/feed-start")
def motor_feed_start(c: FeedStartCommand):
    """Besleme Başlat. NEMA23 (step: mm/s + mm + mm/s²) HER ZAMAN çalışır;
    yanında yardımcı çift (mm/s), rotasyon çifti (RPM) ve DC (RPM) isteğe bağlı
    açılır, hepsi KENDİ hızıyla (hız oranı/çarpanı/patinaj hesabı YOK). Fiziksel
    birimden ham komuta çevirme motion_calc.py'de.

    Süre mevcut mantıkla NEMA23'ten gelir (mesafe/hız); NEMA23 adımları bitince
    _sync_watcher kullanılan diğer tüm motorları durdurur (assist dahil).

    Dönüşüm hataları (aralık dışı hız vb.) TÜM kanallar için donanıma HİÇBİR
    komut gönderilmeden ÖNCE kontrol edilir ve topluca tek 400 ile döner (hata
    metninde kanal adı var); yarım başlamış hareket oluşmaz. NEMA23 komutu
    "ok" DEĞİLSE diğer motorlara hiç dokunulmaz (Fatih'in açık talebi).

    Seri port seviyesinde beklenmedik hata (exception) olursa: o ana kadar
    başlatılan her şey (NEMA23 + yardımcı motorlar) best-effort durdurulur ve
    502 döner. Komut gitti ama firmware reddetti/yanıt vermediyse (err/timeout)
    hareket sürer, durum `warnings` listesinde Türkçe olarak döner.

    Yanıt: success, step_calc, assist_calc/rot_calc/dc_calc (kullanılmayan None),
    *_result (ham send_command sonucu), started (kanal listesi), assist_dir,
    warnings.
    """
    global _sync_watcher_task, _sync_watcher_motors

    if c.dir not in (0, 1):
        raise HTTPException(status_code=400, detail=f"dir 0 (ileri) veya 1 (geri) olmalı ({c.dir} geçersiz)")
    sel = _resolve_aux_selection(c)

    _reject_if_busy()
    status = bridge.get_status() or {}
    params = motion_params.get_params()
    blocked = _limit_block_reason(status, c.dir)
    if not blocked and "t" in status and not status.get("homed"):
        blocked = "Önce Home yapın: konum bilinmeden besleme başlatılamaz."
    if not blocked:
        blocked = actuator.travel_block_reason(status, c.dir, c.distance_mm, params)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)

    errors: list[str] = []

    step_calc = None
    try:
        step_calc = motion_calc.compute_step_command(
            speed_mms=c.speed_mms, distance_mm=c.distance_mm, accel_mms2=c.accel_mms2, screw_lead_mm=params["screw_lead_mm"]
        )
    except ValueError as e:
        errors.append(f"Step dönüşüm hatası: {e}")

    # Eski "both"ta DC ham yüzdeyle çalışır (duty doğrudan dc_speed_pct), diğer
    # durumlarda DC çubuk RPM'inden duty'ye çevrilir.
    dc_calc = None
    if sel["use_dc"]:
        if sel["dc_speed_pct"] is not None:
            dc_calc = {"duty": round(sel["dc_speed_pct"]), "duty_exact": sel["dc_speed_pct"]}
        else:
            try:
                dc_calc = motion_calc.compute_dc_duty(
                    rpm_rod=sel["dc_rpm"],
                    d_wheel_dc_mm=params["D_wheel_dc_mm"],
                    d_rod_mm=params["D_rod_mm"],
                    rpm_max_noload=params["RPM_MAX_NOLOAD"],
                )
            except ValueError as e:
                errors.append(f"DC RPM dönüşüm hatası: {e}")

    rot_calc = None
    if sel["use_rot"]:
        try:
            rot_calc = motion_calc.compute_rot_command(
                rpm_rod=sel["rot_rpm"],
                d_wheel_rot_mm=params["D_wheel_rot_mm"],
                d_rod_mm=params["D_rod_mm"],
                ppr=params["ROT_PPR"],
            )
        except ValueError as e:
            errors.append(f"Rotasyon çifti — NEMA17 RPM dönüşüm hatası: {e}")

    assist_calc = None
    assist_dir = None
    if sel["use_assist"]:
        try:
            assist_calc = motion_calc.compute_assist_command(
                speed_mms=sel["assist_speed_mms"],
                d_wheel_assist_mm=params["D_wheel_assist_mm"],
                ppr=params["ASSIST_PPR"],
            )
        except ValueError as e:
            errors.append(f"Yardımcı çift hız dönüşüm hatası: {e}")
        # Yön NEMA23'ü izler: ileri (dir 0) -> cw, geri (dir 1) -> ccw; assist_dir_invert ters çevirir.
        assist_dir = "cw" if (c.dir == 0) != bool(params["assist_dir_invert"]) else "ccw"

    if errors:
        raise HTTPException(status_code=400, detail=" | ".join(errors))

    # Komutlar (gönderim sırası: yardımcı çift, rotasyon çifti, DC — hepsi NEMA23'ün
    # hemen ardından arka arkaya, aralarında bekleme yok).
    aux_commands: list[tuple[str, dict]] = []
    if assist_calc is not None:
        aux_commands.append(("assist", make_assist_command(assist_dir, assist_calc["delay_us"])))
    if rot_calc is not None:
        aux_commands.append(("rot", {"cmd": "rot", "dir": c.rot_dir, "delay": rot_calc["delay_us"]}))
    if dc_calc is not None:
        aux_commands.append(("dc", {"cmd": "dc", "dir": c.dc_dir, "speed": dc_calc["duty"]}))

    _set_feed_counting(True)
    step_command = {
        "cmd": "step",
        "dir": c.dir,
        "delay": step_calc["delay_us"],
        "steps": step_calc["steps"],
        "accel": step_calc["accel_steps"],
    }
    # bridge.send_command seri port seviyesinde beklenmedik bir şeyle
    # (timeout, bağlantı kopması, vb.) karşılaşırsa exception fırlatabilir —
    # bu, motion_calc'ın ValueError'ları gibi kontrollü değil, çıplak 500
    # olarak dışarı sızar ve frontend'in "Reddedildi: ${detail}" gösterimi
    # devreye girmez (24-09-2026 sahada gözlemlendi). Diğer ValueError
    # yakalama deseniyle tutarlı olacak şekilde 502 + açıklamalı detail'e
    # çevriliyor.
    try:
        step_result = bridge.send_command(step_command)
    except Exception as e:  # noqa: BLE001 — donanım/seri port hatası, HTTPException'a çevriliyor
        motion_monitor.note_command(False, f"seri port hatası ({e})", time.monotonic())
        # Hiçbir motor başlatılmadı (NEMA23 komutu daha ilk adımda patladı): durdurma gönderilmez.
        fault = _trigger_fault(_MOTOR_NAMES["step"], f"seri port hatası: {e}", stop_all=False)
        raise HTTPException(status_code=502, detail=f"{fault['line']} (STM32 ile haberleşme hatası: {e})")

    step_ok, step_reason = _command_ack(step_result)
    motion_monitor.note_command(step_ok, step_reason, time.monotonic())
    if not step_ok:
        fault = _trigger_fault(_MOTOR_NAMES["step"], _fault_detail(step_result), stop_all=False)
        return {
            "success": False,
            "stage": "step",
            "reason": step_reason,
            "fault": fault,
            "step_calc": step_calc,
            "step_result": step_result,
        }

    # Seçili yardımcı motorlar NEMA23'ün hemen ardından başlatılır. HATA (21-10-2026):
    # bunlardan biri firmware'den err/timeout/ok-olmayan yanıt alır ya da seri hatayla patlarsa
    # TÜM motorlar (NEMA23 dahil) durdurulur, kalan motorlar hiç başlatılmaz, sebep arayüze/log'a yazılır.
    aux_results: dict[str, dict] = {}
    for name, command in aux_commands:
        try:
            aux_results[name] = bridge.send_command(command)
        except Exception as e:  # noqa: BLE001 — donanım/seri port hatası, HTTPException'a çevriliyor
            fault = _trigger_fault(_MOTOR_NAMES[name], f"seri port hatası: {e}")
            raise HTTPException(status_code=502, detail=f"{fault['line']} (STM32 ile haberleşme hatası: {e})")
        ok, _reason = _command_ack(aux_results[name])
        if not ok:
            fault = _trigger_fault(_MOTOR_NAMES[name], _fault_detail(aux_results[name]))
            return {
                "success": False,
                "stage": name,
                "reason": fault["detail"],
                "failed_motor": name,
                "fault": fault,
                "step_calc": step_calc,
                "assist_calc": assist_calc,
                "rot_calc": rot_calc,
                "dc_calc": dc_calc,
                "step_result": step_result,
                "assist_result": aux_results.get("assist"),
                "rot_result": aux_results.get("rot"),
                "dc_result": aux_results.get("dc"),
                "started": [],
                "warnings": [],
            }

    warnings: list[str] = []
    motion_monitor.clear_fault()  # yeni besleme eksiksiz başladı: önceki HATA durumu kalkar

    # Yarış durumu (GÖREV 3 madde 5): yeni bir feed-start önceki watcher'ı
    # cancel() eder — _rule_engine_task.cancel() ile AYNI desen. cancel()/
    # done() hem asyncio.Task hem concurrent.futures.Future'da aynı isimle
    # var — aşağıdaki run_coroutine_threadsafe'e geçişten ETKİLENMEZ.
    # Önceki watcher hâlâ canlıysa iptal edilirken onun durdurmakla yükümlü
    # olduğu motorlar da yeni watcher'a devredilir (ör. önceki "both", yeni
    # "nema17": DC kontrolsüz dönmeye devam etmesin).
    motors = {name for name, _ in aux_commands}
    if _sync_watcher_task is not None and not _sync_watcher_task.done():
        motors |= _sync_watcher_motors
        _sync_watcher_task.cancel()
    _sync_watcher_motors = motors

    response = {
        "success": True,
        "step_calc": step_calc,
        "assist_calc": assist_calc,
        "dc_calc": dc_calc,
        "rot_calc": rot_calc,
        "step_result": step_result,
        "assist_result": aux_results.get("assist"),
        "dc_result": aux_results.get("dc"),
        "rot_result": aux_results.get("rot"),
        "started": ["step", *[name for name, _ in aux_commands]],
        "assist_dir": assist_dir,
        "warnings": warnings,
    }
    if not motors:
        return response  # yalnızca NEMA23: durdurulacak başka motor yok, watcher gerekmez

    # Savunma amaçlı (teorik olarak imkansız — lifespan startup her zaman
    # ilk istekten önce tamamlanır): _main_event_loop henüz set edilmemişse
    # run_coroutine_threadsafe'e None loop veremeyiz; adım/DC komutu zaten
    # gönderildi ama gözetimsiz kalmasın diye en azından çıplak 500 yerine
    # açıklamalı bir 503 dönüyoruz.
    if _main_event_loop is None:
        raise HTTPException(
            status_code=503,
            detail="Servis henüz hazır değil (event loop başlatılmadı) — besleme başlatıldı ama senkron izleme kurulamadı, birazdan tekrar deneyin",
        )

    max_wait_s = _feed_fail_safe_timeout_s(step_calc)
    # asyncio.create_task DEĞİL: bu SENKRON endpoint (def, async def değil)
    # FastAPI'nin thread pool'unda çalışıyor, o thread'in kendi çalışan bir
    # event loop'u YOK — create_task orada "RuntimeError: no running event
    # loop" fırlatırdı (24-09-2026 sahada gerçek bug, bkz. main.py başındaki
    # _main_event_loop yorumu). run_coroutine_threadsafe farklı bir thread'den
    # asıl loop'a güvenli şekilde görev iletmenin doğru API'si; bir
    # concurrent.futures.Future döner (asyncio.Task değil) ama .cancel()/
    # .done() aynı isimle çalışır, yukarıdaki/aşağıdaki (motor_stop, lifespan
    # shutdown) kullanımlar değişmeden çalışmaya devam eder.
    # Sadece-DC (eski davranış) çağrısı BİREBİR eskisi gibi; diğer durumlarda
    # hangi motorların durdurulacağı açıkça iletilir.
    if motors == {"dc"}:
        watcher_kwargs = {}
    else:
        watcher_kwargs = {"stop_dc": "dc" in motors, "stop_rot": "rot" in motors}
        if "assist" in motors:
            watcher_kwargs["stop_assist"] = True
    _sync_watcher_task = asyncio.run_coroutine_threadsafe(
        _sync_watcher(max_wait_s, **watcher_kwargs), _main_event_loop
    )
    return response


@app.websocket("/ws/status")
async def ws_status(websocket: WebSocket):
    """Tarayıcıya STM32'nin en son durumunu saniyede ~10 kez akıtır
    (WebSocket ile — sayfa yenilenmeden canlı gösterge güncellenir)."""
    await websocket.accept()
    try:
        while True:
            await websocket.send_json(
                {
                    "is_connected": bridge.is_connected,
                    "last_error": bridge.last_error,
                    "status": bridge.get_status(),
                    # Bridge'in kendi tanılama bilgisi (bozuk satır sayacı,
                    # otomatik yeniden bağlanma durumu) — 22-09-2026 eklendi,
                    # mevcut alanları değiştirmiyor, sadece ekliyor (eski UI
                    # bu alanı okumasa da bozulmaz).
                    "diagnostics": bridge.get_diagnostics(),
                    # Kontrol Kriterleri'nin en son değerlendirmesi — UI polling'e
                    # gerek kalmadan alarm banner'ını canlı güncelleyebilsin
                    # diye zaten var olan bu akışa iğnelendi (ayrı bir
                    # WebSocket açmaya gerek yok).
                    "rule_violations": _current_violations,
                    "rule_skipped": _current_skipped,
                    # Hareket durum lambası (21-10-2026): encoder'dan ölçülen çubuk
                    # hareketi (bkz. motion_monitor.py) — Operatör + Admin aynı veriyi çizer.
                    "motion": motion_monitor.snapshot(time.monotonic()),
                    "actuator": actuator_ctl.snapshot(),
                }
            )
            await asyncio.sleep(0.1)
    except WebSocketDisconnect:
        pass


# ==============================================================================
#  SISTEMSEL JOURNAL — servisin systemd/journalctl loglarini web'den gormek icin
#  (operasyonel journal — motor komutlari/besleme miktari — AYRI ve KAPSAM DISI,
#  burada SADECE servis basladi/durdu/hata/crash gibi sistem loglari var.)
# ==============================================================================


@app.get("/system/logs", response_class=PlainTextResponse)
def system_logs(lines: int = 200):
    """Son N satir journald kaydini duz metin olarak dondurur.

    Guvenlik: unit adi sabit ("feedvision") — disaridan baska bir unit
    istenemez. `lines` JOURNAL_MAX_LINES ile sinirlanir, sunucu asiri
    yuklenmesin diye. Calismasi icin kullanicinin `systemd-journal`
    grubunda olmasi gerekir (bkz. setup_pi.sh) — aksi halde journalctl
    izin hatasi verir, bu da HTTPException 500 olarak donulur.
    """
    if lines < 1:
        raise HTTPException(status_code=400, detail="lines 1 veya daha buyuk olmali")
    lines = min(lines, JOURNAL_MAX_LINES)

    try:
        result = subprocess.run(
            [
                "journalctl",
                "-u", JOURNAL_UNIT,
                "-n", str(lines),
                "--no-pager",
                "-o", "short-iso",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="journalctl bulunamadi (Linux/systemd disinda mi calisiyor?)")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="journalctl zaman asimina ugradi")

    if result.returncode != 0:
        raise HTTPException(status_code=500, detail=f"journalctl hata verdi: {result.stderr.strip()}")

    return result.stdout


# ==============================================================================
#  OPERASYONEL JOURNAL (madde 6) — yukaridaki sistemsel journal'dan AYRI:
#  bu, servis basladi/durdu degil, EKRANDAN TAKIP EDILEN DEGERLERIN periyodik
#  kaydi (bkz. journal.py + yukaridaki _journal_loop). Gun basina bir
#  .jsonl dosyasi.
# ==============================================================================

OPERATIONAL_JOURNAL_MAX_LINES = 2000


@app.get("/journal/today")
def journal_today(lines: int = 200):
    """Bugunun operasyonel journal dosyasindan son N satiri (parse edilmis
    JSON listesi olarak) doner. Henuz hic yazilmadiysa (servis yeni acildi,
    ilk JOURNAL_INTERVAL_S dolmadi) bos liste doner — hata degil."""
    if lines < 1:
        raise HTTPException(status_code=400, detail="lines 1 veya daha buyuk olmali")
    lines = min(lines, OPERATIONAL_JOURNAL_MAX_LINES)

    path = journal._file_path_for_today()
    if not path.exists():
        return {"date": path.stem, "entries": []}

    with open(path, encoding="utf-8") as f:
        all_lines = f.readlines()
    tail = all_lines[-lines:]
    entries = []
    for raw_line in tail:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            entries.append(json.loads(raw_line))
        except json.JSONDecodeError:
            continue  # yarim yazilmis son satir olabilir (crash aninda) — sessizce atla
    return {"date": path.stem, "entries": entries}


# ==============================================================================
#  GÜNLÜK TOPLAM BESLEME MİKTARI (Operasyonel Kayıt sayfası, 15-09-2026) —
#  bkz. feed_totalizer.py. _rule_engine_loop içinde her turda güncellenir,
#  burada SADECE en son özeti okuyup döner (hesaplama tek yerde).
# ==============================================================================


@app.get("/feed-total/today")
def get_feed_total_today():
    """Günün toplam beslemesi (motor adımından): `total_mm` (net), `total_forward_mm`,
    `total_backward_mm`."""
    return feed_totalizer.get_summary()


# ==============================================================================
#  GÖRÜNTÜ İŞLEME HAM VERİ KAYDI (15-09-2026) — bkz. vision_raw_log.py +
#  yukarıdaki _vision_raw_log_loop. Admin'den periyot ayarlanabilir.
# ==============================================================================


class VisionRawLogConfigPayload(BaseModel):
    interval_s: float = Field(gt=0, le=3600)


@app.get("/vision-raw-log/config")
def get_vision_raw_log_config():
    """Şu an ayarlı yazım periyodunu (saniye) döner."""
    return {"interval_s": vision_raw_log.get_interval_s()}


@app.post("/vision-raw-log/config")
def set_vision_raw_log_config(payload: VisionRawLogConfigPayload):
    """Yazım periyodunu değiştirir — bir sonraki döngü turundan itibaren
    geçerli olur (o an uyuyan görev kesintiye uğratılmaz, en fazla bir
    önceki periyot kadar gecikmeli devreye girer)."""
    vision_raw_log.set_interval_s(payload.interval_s)
    return {"success": True, "interval_s": payload.interval_s}


# ==============================================================================
#  SESLİ ALARM — MP3 ALTYAPISI (15-09-2026) — bkz. alarm_sounds.py. Fiziksel
#  USB hoparlör donanımı BUGÜN YOK, bu yüzden gerçek ses çıkışı sahada test
#  edilemiyor — ama dosya seçimi + tarayıcı üzerinden çalma test edilebilir.
# ==============================================================================


@app.get("/alarm-sounds")
def get_alarm_sounds():
    """ui/alarm_sounds/ klasöründeki mevcut MP3 dosyalarını listeler (Admin'de
    Kontrol Kriteri başına 'Alarm Sesi' dropdown'ını doldurmak için)."""
    return {"sounds": alarm_sounds.list_alarm_sounds()}


@app.get("/alarm-sounds/{filename}")
def get_alarm_sound_file(filename: str):
    """Tek bir MP3 dosyasını servis eder (tarayıcı <audio>/Audio() ile çalar).

    Güvenlik: filename'de yol ayıracı (path traversal) varsa ya da klasör
    dışına çıkıyorsa 404 döner (bkz. alarm_sounds.resolve_sound_path)."""
    path = alarm_sounds.resolve_sound_path(filename)
    if path is None:
        raise HTTPException(status_code=404, detail=f"Ses dosyası bulunamadı: {filename}")
    return FileResponse(path, media_type="audio/mpeg")


# ==============================================================================
#  SOC SICAKLIGI — `vcgencmd measure_temp` ile Pi'nin SoC sicakligini web'e
#  tasir (daha once elle `watch -n 0.5 vcgencmd measure_temp` ile bakiliyordu).
# ==============================================================================

VCGENCMD_TIMEOUT_S = 5
TEMP_RE = re.compile(r"temp=([\d.]+)")


@app.get("/system/temp")
def system_temp():
    """SoC sicakligini `{"temp_c": 42.8}` olarak doner.

    Mac/Windows gelistirme ortaminda `vcgencmd` bulunmaz — sunucu cokmesin
    diye 503 + gercek hata sebebi `detail` alaninda donulur (vision.py'deki
    errors pattern'iyle ayni felsefe, uydurma mesaj yok).
    """
    try:
        result = subprocess.run(
            ["vcgencmd", "measure_temp"],
            capture_output=True,
            text=True,
            timeout=VCGENCMD_TIMEOUT_S,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=503, detail="vcgencmd bulunamadi (Raspberry Pi disinda mi calisiyor?)")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=503, detail="vcgencmd zaman asimina ugradi")

    if result.returncode != 0:
        raise HTTPException(status_code=503, detail=f"vcgencmd hata verdi: {result.stderr.strip()}")

    match = TEMP_RE.search(result.stdout)
    if not match:
        raise HTTPException(status_code=503, detail=f"vcgencmd ciktisi ayristirilamadi: {result.stdout.strip()!r}")

    return {"temp_c": float(match.group(1))}


@app.get("/system/resources")
def system_resources():
    """CPU ve RAM kullanimini `{"cpu_percent": 12.3, "ram_percent": 41.7}` olarak doner.

    psutil hem Mac hem Pi'de calisir (vcgencmd gibi Pi'ye ozel degil).
    interval=None non-blocking'tir (lifespan'daki priming cagrisina bagli) —
    yine de beklenmedik bir hata cikarsa sunucu cokmesin diye 503 + gercek
    hata metni donulur (yukaridaki /system/temp pattern'iyle ayni felsefe).
    """
    try:
        cpu_percent = psutil.cpu_percent(interval=None)
        ram_percent = psutil.virtual_memory().percent
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"psutil hata verdi: {exc}")

    return {"cpu_percent": cpu_percent, "ram_percent": ram_percent}


@app.get("/system/uptime")
def system_uptime():
    """Su anki sürecin ne zaman başladığını ve ne kadar süredir çalıştığını döner.

    Restart farkedilebilsin diye: süreç her yeniden başladığında SERVER_START_TIME
    de otomatik yenilenir (yukarıda modül seviyesinde tanımlı) — dış komuta bağımlı
    değil, hata senaryosu yok.
    """
    return {
        "started_at": datetime.fromtimestamp(SERVER_START_TIME).astimezone().isoformat(),
        "uptime_seconds": time.time() - SERVER_START_TIME,
    }


def _read_ui_file(filename: str) -> str:
    """ui/ klasöründen bir HTML dosyasını okur. __file__'e göre yol kurar —
    script'in nereden çalıştırıldığına (VS Code Play, terminalden farklı
    bir klasörden vb.) bağlı kalmasın diye. Landing/operator/admin/wall
    sayfalarının hepsi bu ortak yardımcıyı kullanır."""
    ui_path = Path(__file__).resolve().parent.parent / "ui" / filename
    with open(ui_path, encoding="utf-8") as f:
        return f.read()


@app.get("/", response_class=HTMLResponse)
def landing():
    """FeedVision landing page — "Operatör" / "Admin" seçim ekranı.

    15-09-2026 karar: Admin/Operatör ayrımı GÜVENLİK değil KULLANIM
    KOLAYLIĞI amaçlı (aynı yetki seviyesindeki insanlar kullanıyor) — bu
    yüzden admin tarafında şifre YOK. Operatör'e giden kullanıcı adı
    sorusu da gerçek bir login değil, sadece "kim kullandı" bilgisini
    operasyonel journal'a düşmek için (bkz. /operator/session).
    """
    return _read_ui_file("landing.html")


# Şu an operasyon başında olan kişinin adı — gerçek bir auth/oturum SİSTEMİ
# DEĞİL (madde 1'deki karar: şifre yok, sadece "kim kullandı" bilgisi).
# Operatör ekranı açılıp isim girildiğinde /operator/session ile güncellenir;
# journal döngüsü (bkz. _journal_loop) bunu her kayda ekler. Tek kiosk
# istasyonu senaryosuna uygun tek/paylaşılan bir global — birden fazla
# operatörün aynı anda ayrı oturumu yok, en son giren "şu an kullanan" sayılır.
_current_operator: dict = {"username": None, "since": None}


class OperatorSessionPayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)


@app.post("/operator/session")
def set_operator_session(payload: OperatorSessionPayload):
    """Operatör ekranı açılırken girilen kullanıcı adını kaydeder — DOĞRULAMA
    YOK (parola değil), sadece journal kayıtlarına düşecek bir etiket."""
    _current_operator["username"] = payload.username.strip()
    _current_operator["since"] = time.time()
    return {"success": True, "operator": dict(_current_operator)}


@app.get("/operator/session")
def get_operator_session():
    """Şu an kayıtlı operatör adını döner (hiç girilmediyse username=None)."""
    return {"operator": dict(_current_operator)}


@app.get("/operator", response_class=HTMLResponse)
def operator_page():
    """Operatör ekranı — sade, teknik detaysız (bkz. UI/UX planı: DURDUR,
    canlı encoder mm, kamera görüntüleri, alarm banner, Scan Save)."""
    return _read_ui_file("operator.html")


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    """Admin ekranı — tam erişim (ROI/kalibrasyon, Kontrol Kriterleri tanımlama, ham
    motor komutları, sistem logları/journal, hareket analizi). Şifre YOK
    (15-09-2026 kararı — bkz. landing() docstring'i)."""
    return _read_ui_file("admin.html")


@app.get("/operational-log", response_class=HTMLResponse)
def operational_log_page():
    """Operasyonel Kayıt sayfası (15-09-2026) — günlük toplam besleme miktarı
    (öncelikli rakam) + günün operasyonel journal kayıtları (ikincil, ham liste)."""
    return _read_ui_file("operational_log.html")


@app.get("/shared.js")
def shared_js():
    """Operatör + Admin sayfalarının paylaştığı JS (bkz. ui/shared.js docstring'i).
    Tek dosya, statik dosya sunucusu (StaticFiles) kurmaya gerek olmayacak
    kadar küçük bir yüzey — diğer sayfa route'larıyla aynı basit desen."""
    return Response(content=_read_ui_file("shared.js"), media_type="application/javascript")


@app.get("/touch_scroll.js")
def touch_scroll_js():
    """Dokunmatik ekran Chromium'a 'mouse' olarak geldiğinde sürüklemeyi kaydırmaya
    çeviren yedek JS (bkz. ui/touch_scroll.js). shared.js ile aynı basit desen."""
    return Response(content=_read_ui_file("touch_scroll.js"), media_type="application/javascript")


@app.get("/wall", response_class=HTMLResponse)
def wall():
    """Canlı yayın duvarı: 2x2 grid (Chamber Camera, UI Screen Camera, FeedVision UI, custom alan) —
    TV/telefon gibi izleme amaçlı bağımsız sayfa, ana kontrol UI'sinden ayrı
    (bkz. ui/wall.html üstündeki mimari not). Mevcut hiçbir endpoint'in
    davranışı değişmiyor, sadece statik HTML servis eden yeni bir uç."""
    return _read_ui_file("wall.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
