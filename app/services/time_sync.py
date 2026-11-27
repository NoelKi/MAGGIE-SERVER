"""
MAGGIE – Uhrzeit an den OBC (TIME_SET_HI/LO)
=============================================

Der OBC legt seine SD-Ordner beim Experimentbeginn (SODS, sonst LO) mit Datum
und Uhrzeit seiner Teensy-Uhr an. Ohne Knopfzelle steht die nach einem
Stromausfall auf 2019-01-01 - deshalb stellt der Server sie über den Uplink,
solange es ihn gibt (bis LO).

Ein Daemon-Thread sendet die Ortszeit der Bodenstation (wie der Teensy Loader
beim Flashen) sofort, sobald der TC-Port offen ist, danach alle TIME_SYNC_S
Sekunden und SOFORT, wenn der Downlink einen Neustart des OBC zeigt (Laufzeit
in SYS/STATE springt zurück, note_obc_uptime). Nach einem Stromausfall steht
die Teensy-Uhr auf 2019 - der OBC wartet bis zu 5 s mit dem SD-Ordner auf
diese Uhrzeit (SD_CLOCK_WAIT_MS). Gesendet wird immer kurz nach einem
Sekundenwechsel, damit der abgeschnittene Bruchteil klein bleibt. Kein 'command:ack' an die GUI (das wäre
alle 30 s eine Meldung); Fehler nur ins Server-Log.

Der OBC nimmt die Zeit in PRE_LAUNCH, TEST und ARMED an und stellt seine Uhr nur,
wenn sie mehr als 1 s abweicht (system.cpp, handleTimeSync).

Konfiguration (.env): TIME_SYNC_S  Abstand in s (Default 30, 0 = aus)
"""

from __future__ import annotations

import calendar
import logging
import os
import threading
import time

from app.routes.command import DEFAULT_MOTOR_DEST, build_time_payload
from app.services.tc_uplink import tc

log = logging.getLogger(__name__)

TIME_SYNC_S = int(os.getenv("TIME_SYNC_S", "30"))

_thread: threading.Thread | None = None
_reboot = threading.Event()  # OBC neu gestartet -> sofort senden
_last_uptime_s: float | None = None


def note_obc_uptime(uptime_s: float) -> None:
    """Laufzeit aus SYS/STATE (serial_listener). Springt sie zurück: OBC neu gestartet."""
    global _last_uptime_s
    if _last_uptime_s is None or uptime_s + 1.0 < _last_uptime_s:
        _reboot.set()
    _last_uptime_s = uptime_s


def local_unix_time(now: float | None = None) -> int:
    """Ortszeit als 'Sekunden seit 1970' (wie die Teensy-Uhr nach dem Flashen)."""
    return calendar.timegm(time.localtime(time.time() if now is None else now))


def send_time_now() -> int:
    """Sendet die aktuelle Ortszeit an den OBC. Wirft RuntimeError ohne TC-Port."""
    t = local_unix_time()
    tc.send_sdc(DEFAULT_MOTOR_DEST, build_time_payload(t))
    return t


def _loop() -> None:
    last_sent = 0.0
    was_connected = False
    while True:
        # Bis kurz nach dem nächsten Sekundenwechsel schlafen.
        time.sleep(1.0 - (time.time() % 1.0) + 0.02)
        connected = tc.is_running()
        reboot = _reboot.is_set()
        due = connected and (
            reboot or not was_connected or time.monotonic() - last_sent >= TIME_SYNC_S - 0.5
        )
        was_connected = connected
        if not due:
            continue
        try:
            t = send_time_now()
        except RuntimeError as exc:
            log.debug("Uhrzeit an OBC nicht gesendet: %s", exc)
            continue
        last_sent = time.monotonic()
        if reboot:
            _reboot.clear()
            log.info("OBC-Neustart erkannt - Uhrzeit sofort gesendet")
        log.debug("Uhrzeit an OBC gesendet: %s", time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)))


def start_time_sync() -> None:
    """Startet den Sende-Thread (einmalig, in create_app())."""
    global _thread
    if TIME_SYNC_S <= 0:
        log.info("Uhrzeit-Abgleich mit dem OBC aus (TIME_SYNC_S=0)")
        return
    if _thread is not None and _thread.is_alive():
        return
    _thread = threading.Thread(target=_loop, name="obc-time-sync", daemon=True)
    _thread.start()
    log.info("Uhrzeit-Abgleich mit dem OBC: alle %d s, solange der TC-Port offen ist", TIME_SYNC_S)
