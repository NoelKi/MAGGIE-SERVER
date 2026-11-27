"""
MAGGIE – OBC Downlink Frame Parser (20-Byte MAGGIE-Downlink)
============================================================

Decodiert das feste 20-Byte-Downlink-Frame, das der OBC (Teensy 4.1, Serial4)
über den seriellen RXSM-Downlink sendet.

Ground-Truth: MAGGIE_OBC/include/hal/telemetry_hal.hpp + telemetry_hal.cpp

Frame (20 Bytes, big-endian):
  Idx  Feld     Bytes  Beschreibung
  ───  ───────  ─────  ─────────────────────────────────────────────
   0   START     1     Frame-Start-Marker (DL_START = 0x7E)
   1   MSGID1    1     Subsystem / Kategorie (DownlinkSubsystem)
   2   MSGID2    1     Nachrichtentyp im Subsystem
   3   ACK       1     Acknowledge-Flag (0 bei reiner Telemetrie)
  4-5  COUNTER   2     Frame-Zähler, big-endian
  6-7  TIME      2     On-Board-Zeit, big-endian (untere 16 Bit von millis())
 8-15  DATA      8     Nutzdaten, Layout je MSGID (big-endian)
  16   STATUS1   1     Status-Bitfeld 1
  17   STATUS2   1     Status-Bitfeld 2
  18   CRC       1     CRC-8 (poly 0x07, init 0x00) über Bytes 1..17
  19   END       1     Frame-End-Marker (DL_END = 0x7F)

DATA-Layout:
  IMU/ACCEL:   [ax ay az 0 0]  (3× int16 BMI088-Counts)
  IMU/GYRO :   [gx gy gz 0 0]  (3× int16 BMI088-Counts)
  MOTOR/STATE: [pos(int32) pwm(int16) state(uint8) 0]
  SYS/STATE:   [state(uint8) subsys(uint8) uptime_ms(uint32) rexus(uint8) 0]
  SYS/UPLINK:  [rx_bytes(uint16) frames_ok(uint16) frames_bad(uint16) opcode 0]
  FORCE/TARGET1: [c0 c1 c2 0]    (3× int16: X, Y, Z)
  FORCE/TARGET2: [c0 c1 c2 c3]   (4× int16: A, B, C, D)
                 Flags beider FORCE-Typen stehen in STATUS2, nicht in DATA —
                 TARGET2 braucht alle acht DATA-Bytes für seine vier Zellen.
  ARM/JOINT:     [node state angle_urad(int32) 0 0]
  ARM/VOLTAGE:   [node 0 bus_mv(uint16) stepper_mv(uint16) 0 0]
  ARM/TEMP:      [node 0 mcu(int16) imu(int16) 0 0]
  ARM/RCU_ACCEL: [ax ay az 0 0]   (3× int16, ±4 g)
  ARM/RCU_GYRO:  [gx gy gz 0 0]   (3× int16, ±500 °/s)
  SYS/ARM_LINK:  [frames_ok(uint16) frames_bad(uint16) last_msg last_node
                  silence(0,1 s) freefall_count], STATUS2 bit0 = Link lebt
  SYS/ARM_TRAJ:  [phase result node step(uint16) max_err(uint16, 0,01°) runs]

Die ARM-Werte reicht der OBC unverändert von der Roboterarm-RCU durch
(LISA-ODISEE ICD v0.9, MAGGIE_OBC/include/hal/arm_hal.hpp). Referenz für die
Skalierung: MAGGIE_OBC/extern/lisa-if/lisa/payloads.py.

Skalierung (Bodenstation):
  accel [m/s²] = count · 9.80665 / 10920   (±3 g)
  gyro  [°/s]  = count · 1 / 65.536         (±500 °/s)
  force [N]    = count · FORCE{1,2}_TELE_DIV / counts_per_gram · 9.80665/1000

Kraftsensor 2 ist ein Eigenbau: Der OBC funkt nur die vier Rohzellen, den
Kraftvektor rechnet erst dieser Parser (siehe FORCE2_CELL_ANGLES_DEG).
"""

from __future__ import annotations

import logging
import math
import struct
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# ── Protokoll-Konstanten (aus telemetry_hal.hpp) ────────────────────────────────
FRAME_SIZE = 20
DATA_SIZE = 8

DL_START = 0x7E
DL_END = 0x7F

# MSGID1 – Subsystem
SUBSYS_IMU = 0x01
SUBSYS_MOTOR = 0x02
SUBSYS_SYS = 0x03
SUBSYS_FORCE = 0x04
SUBSYS_ARM = 0x05  # Roboterarm, von der RCU durchgereicht

# MSGID2 – Nachrichtentyp (IMU-Subsystem)
IMU_ACCEL = 0x01
IMU_GYRO = 0x02

# MSGID2 – Nachrichtentyp (MOTOR-Subsystem)
MOTOR_STATE = 0x01  # Motor 1
MOTOR_STATE2 = 0x02  # Motor 2 (baugleich zu Motor 1)

# MSGID2 – Nachrichtentyp (FORCE-Subsystem)
FORCE_TARGET1 = 0x01  # 3 Zellen X/Y/Z
FORCE_TARGET2 = 0x02  # 4 Zellen A/B/C/D (Eigenbau, 3× 120° + Z)

# MSGID2 – Nachrichtentyp (SYS-Subsystem)
SYS_STATE = 0x01
SYS_UPLINK = 0x02
SYS_UPLINK_RAW = 0x03
SYS_ARM_LINK = 0x04
SYS_ARM_TRAJ = 0x05
SYS_ARM_FLIGHT = 0x06
SYS_CAMERA = 0x07
SYS_CAMERA_INFO = 0x08
SYS_SD = 0x09  # Bordspeicher (SdLogger)
SYS_BOOT = 0x0A  # Start-/Watchdog-Diagnose (boot_guard.hpp)

# SYS/SD – Zustand des Bordspeichers (SdLogStatus / SdLogFail in sd_logger.hpp)
SD_STATUS_NAMES = {
    0: "keine Karte",
    1: "legt Ordner an",
    2: "aktiv",
    3: "FEHLER",
    4: "aus (Boot-Guard)",
    5: "sammelt",
    6: "bereit (zeichnet ab SODS auf)",
    7: "abgeschlossen (LO + 500 s, Dateien zu)",
}
SD_FAIL_NAMES = {
    0: None,
    1: "Ordner anlegen",
    2: "Datei öffnen",
    3: "Schreiben",
    4: "Sichern",
    5: "Karte zu langsam",
    6: "LIESMICH.TXT",
}

# SYS/BOOT – Stage aus boot_guard.hpp (wo der OBC beim Watchdog-Reset hing)
BOOT_STAGE_NAMES = {
    0: None,
    1: "INIT_PERSIST",
    2: "INIT_IMU",
    3: "INIT_DOWNLINK",
    4: "INIT_SD",
    5: "INIT_MOTOR",
    6: "INIT_FORCE",
    7: "INIT_ARM",
    8: "INIT_CAM",
    9: "INIT_REXUS",
    10: "INIT_STATE",
    20: "LOOP_UPLINK",
    21: "LOOP_ARM",
    22: "LOOP_CAM",
    23: "LOOP_STATE",
    24: "LOOP_FLIGHT",
    25: "LOOP_MOTOR",
    26: "LOOP_FORCE",
    27: "LOOP_IMU",
    28: "LOOP_TELEMETRY",
    29: "LOOP_CHECKPOINT",
    30: "LOOP_SD",
    31: "LOOP_SD_FORMAT",
}
# GUARD_OFF_* – fuer diesen Start abgeschaltete Subsysteme
BOOT_DISABLED_NAMES = {0x01: "sd", 0x02: "imu", 0x04: "force", 0x08: "camera", 0x10: "arm"}

# RunCam-Feature-Bits (GET_DEVICE_INFO), Belegung wie ArduPilot AP_RunCam.h
CAM_FEATURE_NAMES = {
    0: "power_button",
    1: "wifi_button",
    2: "change_mode",
    3: "5key_osd",
    4: "settings_access",
    5: "display_port",
    6: "start_recording",
    7: "stop_recording",
    8: "cms_menu",
    9: "fc_attitude",
}

# SYS/CAMERA – Flags je Kamera (DATA[0..3]), siehe telemetry_hal.hpp DL_CAM_*
CAM_ALIVE = 0x01
CAM_ANSWERED = 0x02
CAM_FEAT_START = 0x04
CAM_FEAT_STOP = 0x08
CAM_SENT_START = 0x10
CAM_SENT_STOP = 0x20
CAM_RX_ANY = 0x40  # Diagnose: irgendein Byte auf eine Abfrage
CAM_RX_GARBAGE = 0x80  # Diagnose: Bytes, aber keine gueltige Antwort

# MSGID2 – ARM (DownlinkArmMsg)
ARM_JOINT = 0x01
ARM_VOLTAGE = 0x02
ARM_TEMP = 0x03
ARM_RCU_ACCEL = 0x04
ARM_RCU_GYRO = 0x05

# SYS/ARM_LINK – STATUS2
ARM_LINK_ALIVE = 0x01

# Die ersten acht Bytes, die ein fehlerfrei uebertragenes SDC-Telecommand
# an der OBC-UART erzeugen muss: SYNC1 SYNC2 MSGID MCNT DEST/LEN START OPCODE ARGHI.
# MCNT und DEST/LEN sind variabel und werden beim Vergleich uebersprungen.
SDC_EXPECTED_HEAD = [0xEB, 0x90, 0xA5, None, None, 0x7E, None, 0x00]

# STATUS1-Bits
STATUS1_SYSTEM_HEALTHY = 0x01
STATUS1_IMU_VALID = 0x02

# MOTOR-STATE-Bits (DATA[6], identisch zu telemetry_hal.hpp)
# Bit 4 war HDRM_CLOSED der frueheren Positionsregelung und ist mit ihr
# entfallen. Bleibt reserviert.
MOTOR_STATE_ON = 0x01
MOTOR_STATE_ENCODER_OK = 0x02
MOTOR_STATE_TURNING = 0x04
MOTOR_STATE_TURN_FAILED = 0x08

# FORCE-Flags (in STATUS2, identisch zu DL_FORCE_* in telemetry_hal.hpp).
# Ein Sättigungsbit je Kanal, in DATA-Reihenfolge:
#   TARGET1 → bit0 = X, bit1 = Y, bit2 = Z
#   TARGET2 → bit0 = A, bit1 = B, bit2 = C, bit3 = D
FORCE_FLAG_SAT = (0x01, 0x02, 0x04, 0x08)
FORCE_FLAG_TARED = 0x10
FORCE_FLAG_STALE = 0x20

# SYS-STATE-Subsystembits (DATA[1], identisch zu telemetry_hal.hpp)
SUBSYS_BIT_IMU = 0x01
SUBSYS_BIT_MOTOR = 0x02
SUBSYS_BIT_DOWNLINK = 0x04
SUBSYS_BIT_FORCE1 = 0x08
SUBSYS_BIT_FORCE2 = 0x10
SUBSYS_BIT_MOTOR2 = 0x20

# Rohe REXUS-Leitungspegel (DATA[6], identisch zu DL_REXUS_* in rexus_hal.hpp)
REXUS_BIT_L0 = 0x01
REXUS_BIT_SOE = 0x02
REXUS_BIT_SODS = 0x04

# Aktiv-Pegel der REXUS-Startsignale — identisch zu REXUS_ACTIVE_HIGH in
# MAGGIE_OBC/include/pin_config.hpp. Die rexus_l0/soe/sods-Bits oben sind der
# ROHE elektrische Pegel (bewusst so gewaehlt, siehe REXUSHAL::rawBits()) —
# bei aktiv-LOW-Verdrahtung bedeutet raw=true also "Leitung ruht", nicht
# "Signal ausgeloest". Fuer eine Anzeige "aktiv/inaktiv" muss das umgedreht
# werden (siehe _decode_sys unten, l0_active/soe_active/sods_active).
REXUS_ACTIVE_HIGH = False

# MissionState-Werte (identisch zu MAGGIE_OBC/include/statemachine/mission_state.hpp)
# Flugablauf: ARMED -> ASCENT -> EXPERIMENT -> ROBOT_ARM -> DESCENT
# (Zeiten: MAGGIE_OBC/include/mission_timeline.hpp)
MISSION_STATES = {
    0: "PRE_LAUNCH",
    1: "ARMED",
    2: "ASCENT",
    3: "EXPERIMENT",
    4: "DESCENT",
    5: "ABORT",  # nur alte Firmware/Aufzeichnungen - Zustand am 17.11.2026 entfernt
    6: "TEST",
    7: "ROBOT_ARM",
}

# Motor-Positionsskalierung (identisch zur OBC-Firmware motor_hal.hpp).
# Am Aufbau bestaetigt; deckt sich mit 12 CPR x 380:1 Getriebe = 4550.
# Muss mit MAGGIE_OBC/include/hal/motor_hal.hpp uebereinstimmen — dort haengt
# ausserdem der Zielwert von MOTOR_TURN daran.
MOTOR_COUNTS_PER_REV = 4550  # Encoder-Counts pro voller Umdrehung
MOTOR_DEG_PER_COUNT = 360.0 / MOTOR_COUNTS_PER_REV

# Skalierungsfaktoren (identisch zur OBC-Firmware imu_hal.cpp)
ACCEL_SCALE = 9.80665 / 10920.0  # int16-Count → m/s²
GYRO_SCALE = 1.0 / 65.536  # int16-Count → °/s

# ── Roboterarm (LISA-RCU) ──────────────────────────────────────────────────────
# Identisch zu MAGGIE_OBC/extern/lisa-if/lisa/protocol.py (RCU_*_SCALE): rohe
# int16-Counts der RCU-IMU, ±4 g bzw. ±500 °/s Vollausschlag.
ARM_RCU_ACC_SCALE_MS2 = 4.0 / 32768.0 * 9.80665
ARM_RCU_GYRO_SCALE_DPS = 500.0 / 32768.0

# Temperatur der Gelenke: /100 statt der in der ICD genannten /10 — mit /10
# lagen reale Werte bei ~800 °C. Übernommen aus lisa-if (decode_temperature),
# dort vom Team bestätigt. Ändert die RCU-Firmware das, hier mitziehen.
ARM_TEMP_DIV = 100.0

_URAD_TO_DEG = 180.0 / math.pi / 1e6

# ── Kraftsensoren (HX711) ──────────────────────────────────────────────────────
#
# Teiler, mit dem der OBC die tarierten 24-Bit-Counts ins int16 des Frames
# bringt — je Sensor eigener Wert, weil beide Wandlergruppen unterschiedlich
# viele Rohcounts pro Gramm liefern. MUSS mit FORCE1_TELE_DIV / FORCE2_TELE_DIV
# in MAGGIE_OBC/include/hal/force_hal.hpp uebereinstimmen — wird dort erhoeht
# (weil Werte saturieren), gehoert der gleichnamige Wert hier mit.
#
# Bodentest 2026-08-24: Sensor 1 saettigte bei DIV=1 schon bei ca. 10 g
# (Nennlast 20 N ≈ 2039 g) → DIV=256 gewaehlt (Vollausschlag ≈ 2560 g).
# Sensor 2 (10 kg/Zelle) noch nicht einzeln gemessen — DIV=256 vorerst als
# Schaetzung uebernommen (siehe Herleitung in force_hal.hpp).
FORCE1_TELE_DIV = 256
FORCE2_TELE_DIV = 256

# Umrechnung Gramm → Newton.
_G_TO_N = 9.80665 / 1000.0

# Kalibrierfaktoren der Wiegezellen in Counts pro Gramm.
#
# BEWUSST HIER UND NICHT IM OBC: Das sind die Werte, die man im Labor zuletzt
# festzurrt (bekannte Masse auflegen, Counts ablesen, teilen). Am Boden sind sie
# ohne Neuflashen aenderbar — genau wie ACCEL_SCALE. Der Nullpunkt dagegen muss
# im OBC abgezogen werden, weil der Rohoffset des HX711 das int16 sprengt.
#
# NOCH NICHT KALIBRIERT: 26.0 ist der Startwert aus
# MAGGIE_OBC/src/hardwareTest/force.cpp und eine Schaetzung. Die '*_counts'-
# Felder im Decoder sind davon unabhaengig und damit der belastbare Wert —
# analog zu 'position' beim Motor.
FORCE1_COUNTS_PER_GRAM = (26.0, 26.0, 26.0)  # X, Y, Z
FORCE2_COUNTS_PER_GRAM = (26.0, 26.0, 26.0, 26.0)  # A, B, C, D

# ── Kraftsensor 2: Geometrie des Eigenbaus ─────────────────────────────────────
#
# Drei Zellen (A, B, C) stehen um 120° versetzt in der XY-Ebene, die vierte (D)
# haengt direkt in Z und ist ohne Verrechnung ablesbar.
#
# Aus den drei radialen Zellen wird der XY-Vektor per CLARKE-TRANSFORMATION —
# dieselbe Mathematik, mit der in der Motorregelung drei Phasen auf zwei Achsen
# abgebildet werden. In amplitudeninvarianter Form:
#
#     Fx = 2/3 · Σ nᵢ·cos(θᵢ)      Fy = 2/3 · Σ nᵢ·sin(θᵢ)
#
# Mit θ = 0°/120°/240° ergibt das geschlossen Fx = (2A−B−C)/3, Fy = (B−C)/√3.
#
# Der Faktor 2/3 macht die Transformation zur Pseudoinversen der Projektion:
# Misst jede Zelle den Anteil der Kraft entlang ihrer eigenen Achse
# (nᵢ = F·cos(φ−θᵢ)), kommt F nach Betrag UND Richtung exakt wieder heraus.
#
# Drei Zellen bei zwei Freiheitsgraden sind statisch ueberbestimmt — es gibt
# also einen Nullraum: Ein Gleichanteil auf allen dreien (A=B=C, z.B. eine
# Montagevorspannung oder Temperaturdrift) faellt bei dieser Rechnung exakt
# heraus und erzeugt keine Scheinkraft. Das ist der Hauptgrund fuer die
# 120°-Anordnung und nicht bloss ein Nebeneffekt.
#
# Umgekehrt heisst das auch: EINE einzeln belastete Zelle ist kein reiner
# Kraftzustand, sondern Kraft plus Vorspannung. Wer am Pruefstand nur an einer
# Zelle zieht, darf also nicht deren vollen Betrag im XY-Vektor erwarten.
#
# WINKEL STATT FESTER ZAHLEN: Wird das Element verdreht eingebaut oder die
# Zellen anders herum verkabelt, ist das hier eine Zeile — mit ausgerechneten
# Koeffizienten waere es eine Fehlersuche. Die Reihenfolge muss zu
# PIN_FORCE2_DOUT in MAGGIE_OBC/include/pin_config.hpp passen.
#
# NOCH NICHT VERMESSEN: 0/120/240 ist die Nennlage. Steht Zelle A nicht auf der
# X-Achse, gehoert der Versatz hier addiert. Pruefen laesst sich das mit einer
# bekannten Last aus einer bekannten Richtung — force2_dir_deg muss dann diese
# Richtung anzeigen.
FORCE2_CELL_ANGLES_DEG = (0.0, 120.0, 240.0)  # A, B, C in der XY-Ebene

# Vorberechnete Clarke-Koeffizienten (cos, sin) je radialer Zelle.
FORCE2_CLARKE = tuple(
    (math.cos(math.radians(a)), math.sin(math.radians(a))) for a in FORCE2_CELL_ANGLES_DEG
)


# ── Datenklasse ─────────────────────────────────────────────────────────────────
@dataclass
class DownlinkFrame:
    msgid1: int
    msgid2: int
    ack: int
    counter: int
    time_ms: int
    status1: int
    status2: int
    crc: int
    data: bytes
    fields: dict = field(default_factory=dict)  # decodierte, skalierte Werte
    valid: bool = True
    error: str | None = None

    @property
    def _mtype(self) -> MessageType | None:
        return MESSAGE_TYPES.get((self.msgid1, self.msgid2))

    @property
    def subsystem_name(self) -> str:
        mt = self._mtype
        return mt.subsystem if mt else f"unknown_0x{self.msgid1:02X}"

    @property
    def type_name(self) -> str:
        mt = self._mtype
        return mt.name if mt else f"0x{self.msgid2:02X}"

    @property
    def measurement(self) -> str | None:
        """InfluxDB-Measurement — None wenn der Typ nicht registriert ist."""
        mt = self._mtype
        return mt.measurement if mt else None

    @property
    def system_healthy(self) -> bool:
        return bool(self.status1 & STATUS1_SYSTEM_HEALTHY)

    @property
    def imu_valid(self) -> bool:
        return bool(self.status1 & STATUS1_IMU_VALID)

    def to_dict(self) -> dict:
        """JSON-freundliche Repräsentation für die GUI."""
        return {
            "counter": self.counter,
            "time_ms": self.time_ms,
            "subsystem": self.subsystem_name,
            "type": self.type_name,
            "measurement": self.measurement,
            "ack": self.ack,
            "status1": self.status1,
            "status2": self.status2,
            "system_healthy": self.system_healthy,
            "imu_valid": self.imu_valid,
            "crc": self.crc,
            "fields": self.fields,
        }


# ── CRC-8 (poly 0x07, init 0x00) ────────────────────────────────────────────────
def crc8(data: bytes) -> int:
    """CRC-8/SMBUS — identisch zur OBC-Firmware (telemetry_hal.cpp)."""
    crc = 0x00
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


# ── Message-Registry (skalierbar) ───────────────────────────────────────────────
#
# Ein neuer Downlink-Wert = eine Decoder-Funktion + ein register_message()-Aufruf.
# Alles Weitere (Namen, InfluxDB-Measurement, GUI-Frames) leitet sich automatisch
# daraus ab — es muss an KEINER anderen Stelle etwas geändert werden.
#
# Decoder-Signatur:  (data: bytes[8]) -> dict[str, float]   (skalierte Messwerte)

Decoder = Callable[[bytes, int], dict]


@dataclass(frozen=True)
class MessageType:
    subsystem: str  # Kategorie-Name, z.B. "imu"
    name: str  # Typ-Name, z.B. "accel"
    measurement: str  # InfluxDB-Measurement, z.B. "imu"
    decoder: Decoder  # DATA-Bytes → skalierte Felder


# (MSGID1, MSGID2) → MessageType
MESSAGE_TYPES: dict[tuple[int, int], MessageType] = {}


def register_message(
    msgid1: int, msgid2: int, subsystem: str, name: str, measurement: str, decoder: Decoder
) -> None:
    """Registriert einen Downlink-Nachrichtentyp. Beim Import einmalig aufrufen."""
    MESSAGE_TYPES[(msgid1, msgid2)] = MessageType(subsystem, name, measurement, decoder)


# ── Decoder-Funktionen ───────────────────────────────────────────────────────────
def _decode_imu_accel(data: bytes, status2: int) -> dict:
    ax, ay, az = struct.unpack_from(">hhh", data)
    return {
        "ax": round(ax * ACCEL_SCALE, 4),
        "ay": round(ay * ACCEL_SCALE, 4),
        "az": round(az * ACCEL_SCALE, 4),
    }


def _decode_imu_gyro(data: bytes, status2: int) -> dict:
    gx, gy, gz = struct.unpack_from(">hhh", data)
    return {
        "gx": round(gx * GYRO_SCALE, 4),
        "gy": round(gy * GYRO_SCALE, 4),
        "gz": round(gz * GYRO_SCALE, 4),
    }


def _motor_fields(data: bytes, status2: int, prefix: str) -> dict:
    """Gemeinsame Vorarbeit für Motor 1 und Motor 2 — siehe _decode_motor(2)."""
    # DATA: [pos(int32 BE) pwm(int16 BE) state(uint8) spare]
    # 'pwm' = vorzeichenbehafteter PWM-Wert (-255..255).
    position, pwm, state, _spare = struct.unpack_from(">ihBB", data)
    return {
        f"{prefix}position": position,  # rohe Encoder-Counts, der belastbare Wert
        f"{prefix}revolutions": round(position / MOTOR_COUNTS_PER_REV, 4),
        f"{prefix}angle_deg": round(position * MOTOR_DEG_PER_COUNT, 2),
        f"{prefix}pwm": pwm,
        f"{prefix}on": bool(state & MOTOR_STATE_ON),
        f"{prefix}encoder_ok": bool(state & MOTOR_STATE_ENCODER_OK),
        f"{prefix}turning": bool(state & MOTOR_STATE_TURNING),
        f"{prefix}turn_failed": bool(state & MOTOR_STATE_TURN_FAILED),
    }


def _decode_motor(data: bytes, status2: int) -> dict:
    """MOTOR/STATE — Motor 1."""
    return _motor_fields(data, status2, "")


def _decode_motor2(data: bytes, status2: int) -> dict:
    """
    MOTOR/STATE2 — Motor 2, baugleich zu Motor 1.

    Eigenes Measurement ("motor2") und mit "motor2_" prefixte Feldnamen, damit
    beide Motoren gleichzeitig in denselben Live-Werten (GUI) auftauchen
    können, ohne sich gegenseitig zu überschreiben — analog zu Kraftsensor 2
    ("force2_*").
    """
    return _motor_fields(data, status2, "motor2_")


def _force_channels(
    data: bytes, status2: int, count: int, counts_per_gram: tuple, tele_div: int
) -> tuple[list[int], list[float], dict]:
    """
    Gemeinsame Vorarbeit beider FORCE-Typen.

    Zerlegt die DATA-Bytes in `count` tarierte Kanäle und rechnet sie in Newton
    um. Zurück kommen (counts, newton, gemeinsame_flags).
    """
    raw = struct.unpack_from(">" + "h" * count, data)

    counts = [v * tele_div for v in raw]
    newton = [c / counts_per_gram[i] * _G_TO_N for i, c in enumerate(counts)]

    flags = {
        # Ohne gueltigen Nullabgleich sind die Werte gegen den Rohoffset des
        # Wandlers gemessen und praktisch bedeutungslos.
        "tared": bool(status2 & FORCE_FLAG_TARED),
        # Wandler haengt: der OBC sendet den letzten Wert weiter (1 Hz), damit
        # die Kurve nicht einfach verschwindet.
        "stale": bool(status2 & FORCE_FLAG_STALE),
    }
    return counts, newton, flags


def _decode_force(data: bytes, status2: int) -> dict:
    """FORCE/TARGET1 — drei Zellen X/Y/Z, keine Verrechnung noetig."""
    counts, newton, flags = _force_channels(
        data, status2, 3, FORCE1_COUNTS_PER_GRAM, FORCE1_TELE_DIV
    )
    axes = ("x", "y", "z")

    out = {}
    for i, axis in enumerate(axes):
        # Counts sind der belastbare Wert: unabhaengig vom noch nicht
        # kalibrierten Faktor. Analog zu 'position' beim Motor.
        out[f"force_{axis}_counts"] = counts[i]
        out[f"force_{axis}"] = round(newton[i], 4)
        # Saturiert = der Wert lag ausserhalb des int16 und ist abgeschnitten.
        # In der Kurve sieht das aus wie ein Plateau, ist aber keins —
        # Gegenmittel: FORCE1_TELE_DIV im OBC UND hier erhoehen.
        out[f"force_sat_{axis}"] = bool(status2 & FORCE_FLAG_SAT[i])

    out["force_tared"] = flags["tared"]
    out["force_stale"] = flags["stale"]
    return out


def _decode_force2(data: bytes, status2: int) -> dict:
    """
    FORCE/TARGET2 — vier Rohzellen A/B/C/D des Eigenbaus.

    A, B, C stehen um 120° versetzt in der XY-Ebene, D misst Z direkt. Der
    Kraftvektor entsteht ERST HIER (Clarke-Transformation, siehe
    FORCE2_CELL_ANGLES_DEG) — der OBC funkt bewusst nur die Rohkanaele.
    """
    counts, newton, flags = _force_channels(
        data, status2, 4, FORCE2_COUNTS_PER_GRAM, FORCE2_TELE_DIV
    )
    cells = ("a", "b", "c", "d")

    out = {}
    for i, cell in enumerate(cells):
        out[f"force2_{cell}_counts"] = counts[i]
        out[f"force2_{cell}"] = round(newton[i], 4)
        out[f"force2_sat_{cell}"] = bool(status2 & FORCE_FLAG_SAT[i])

    # Clarke: drei radiale Zellen → XY-Vektor. Amplitudeninvariant (Faktor 2/3),
    # damit eine Kraft genau auf einer Zellenachse als ihr eigener Betrag
    # herauskommt.
    fx = (2.0 / 3.0) * sum(newton[i] * FORCE2_CLARKE[i][0] for i in range(3))
    fy = (2.0 / 3.0) * sum(newton[i] * FORCE2_CLARKE[i][1] for i in range(3))
    fz = newton[3]  # haengt direkt am Element, keine Rechnung

    out["force2_x"] = round(fx, 4)
    out["force2_y"] = round(fy, 4)
    out["force2_z"] = round(fz, 4)

    # Betrag und Richtung der Querlast. Bei einer 120°-Anordnung ist das die
    # eigentliche Messgroesse — und der Weg, die Winkellage zu pruefen: bekannte
    # Last aus bekannter Richtung auflegen, force2_dir_deg muss sie anzeigen.
    out["force2_xy_mag"] = round(math.hypot(fx, fy), 4)
    out["force2_dir_deg"] = round(math.degrees(math.atan2(fy, fx)), 2)

    # Eine einzige begrenzte Zelle verdreht den GESAMTEN Vektor, nicht nur ihren
    # Kanal — deshalb hier eine Sammelmarkierung, an der die Anzeige haengt.
    out["force2_sat_any"] = any(status2 & FORCE_FLAG_SAT[i] for i in range(4))
    out["force2_tared"] = flags["tared"]
    out["force2_stale"] = flags["stale"]
    return out


# SYS/STATE DATA[7] – Flugablauf (DL_FLIGHT_* in telemetry_hal.hpp)
FLIGHT_HDRM_OPENING = 0x01
FLIGHT_HDRM_OPEN = 0x02
FLIGHT_HDRM_CLOSING = 0x04
FLIGHT_ARM_STARTED = 0x08
FLIGHT_ARM_DONE = 0x10
FLIGHT_ARM_MOVING = 0x20
FLIGHT_HDRM_BLIND = 0x40
# SYS/STATE STATUS2 – was gerade laeuft (DL_LIVE_*)
LIVE_ARM_LINK = 0x01
LIVE_SD = 0x02
LIVE_FLIGHT_SW = 0x04
LIVE_MINIMAL = 0x08
LIVE_CAM_SHIFT = 4


def _decode_sys(data: bytes, status2: int) -> dict:
    # DATA: [state(uint8) subsys(uint8) uptime_ms(uint32 BE) rexus(uint8) flight(uint8)]
    # STATUS2 = DL_LIVE_* (Arm-Link, SD, Flug-Schalter, Minimalmodus, Kameras 1..4)
    state, subsys, uptime_ms = struct.unpack_from(">BBI", data)
    rexus = data[6] if len(data) > 6 else 0
    flight = data[7] if len(data) > 7 else 0
    cams = [bool(status2 & (1 << (LIVE_CAM_SHIFT + i))) for i in range(4)]

    raw_l0 = bool(rexus & REXUS_BIT_L0)
    raw_soe = bool(rexus & REXUS_BIT_SOE)
    raw_sods = bool(rexus & REXUS_BIT_SODS)

    # asserted = Signal liegt WIRKLICH an, unabhaengig vom Leitungspegel.
    def _asserted(raw: bool) -> bool:
        return raw if REXUS_ACTIVE_HIGH else not raw

    return {
        "state": state,
        "state_name": MISSION_STATES.get(state, f"UNKNOWN_{state}"),
        "uptime_s": round(uptime_ms / 1000.0, 1),
        "imu_ok": bool(subsys & SUBSYS_BIT_IMU),
        "motor_ok": bool(subsys & SUBSYS_BIT_MOTOR),
        "downlink_ok": bool(subsys & SUBSYS_BIT_DOWNLINK),
        "force1_ok": bool(subsys & SUBSYS_BIT_FORCE1),
        "force2_ok": bool(subsys & SUBSYS_BIT_FORCE2),
        "motor2_ok": bool(subsys & SUBSYS_BIT_MOTOR2),
        # Rohe REXUS-Leitungspegel (nicht entprellt), siehe DL_REXUS_* im OBC.
        # Der OBC wertet sie derzeit nicht aus - sie dienen nur der Pruefung der
        # Verkabelung am Bodenaufbau.
        "rexus_l0": raw_l0,
        "rexus_soe": raw_soe,
        "rexus_sods": raw_sods,
        # Interpretierte Startsignale fuer die GUI-Anzeige "aktiv/inaktiv" —
        # bereits um REXUS_ACTIVE_HIGH korrigiert (siehe oben).
        # L0 = Lift-Off, SOE = Start Of Experiment, SODS = Start Of Data Storage.
        "l0_active": _asserted(raw_l0),
        "soe_active": _asserted(raw_soe),
        "sods_active": _asserted(raw_sods),
        # Flugablauf
        "hdrm_opening": bool(flight & FLIGHT_HDRM_OPENING),
        "hdrm_open": bool(flight & FLIGHT_HDRM_OPEN),
        "hdrm_closing": bool(flight & FLIGHT_HDRM_CLOSING),
        "arm_traj_started": bool(flight & FLIGHT_ARM_STARTED),
        "arm_traj_done": bool(flight & FLIGHT_ARM_DONE),
        "arm_moving": bool(flight & FLIGHT_ARM_MOVING),
        "hdrm_blind": bool(flight & FLIGHT_HDRM_BLIND),
        # Was laeuft gerade
        "arm_link_ok": bool(status2 & LIVE_ARM_LINK),
        "sd_ok": bool(status2 & LIVE_SD),
        "arm_flight_switch": bool(status2 & LIVE_FLIGHT_SW),
        "minimal_mode": bool(status2 & LIVE_MINIMAL),
        "cams_alive": sum(cams),
        "cam1_ok": cams[0],
        "cam2_ok": cams[1],
        "cam3_ok": cams[2],
        "cam4_ok": cams[3],
    }


# ── Registrierte Nachrichtentypen ─────────────────────────────────────────────────
register_message(SUBSYS_IMU, IMU_ACCEL, "imu", "accel", "imu", _decode_imu_accel)
register_message(SUBSYS_IMU, IMU_GYRO, "imu", "gyro", "imu", _decode_imu_gyro)
register_message(SUBSYS_MOTOR, MOTOR_STATE, "motor", "state", "motor", _decode_motor)
register_message(SUBSYS_MOTOR, MOTOR_STATE2, "motor", "state2", "motor2", _decode_motor2)
register_message(SUBSYS_FORCE, FORCE_TARGET1, "force", "target1", "force", _decode_force)
register_message(SUBSYS_FORCE, FORCE_TARGET2, "force", "target2", "force2", _decode_force2)


def _decode_sys_uplink(data: bytes, status2: int) -> dict:
    # DATA: [rx_bytes(uint16 BE) frames_ok(uint16 BE) frames_bad(uint16 BE)
    #        last_opcode(uint8) spare]
    rx_bytes, frames_ok, frames_bad = struct.unpack_from(">HHH", data)
    last_opcode = data[6] if len(data) > 6 else 0xFF
    return {
        # rx_bytes zaehlt JEDES Byte am RX-Pin, auch die RXSM-Huelle vor dem
        # eigentlichen Command-Frame. Bleibt der Wert beim Senden eines
        # Telecommands stehen, erreicht es die UART gar nicht erst.
        "uplink_rx_bytes": rx_bytes,
        "uplink_frames_ok": frames_ok,
        "uplink_frames_bad": frames_bad,
        "uplink_last_opcode": None if last_opcode == 0xFF else last_opcode,
    }


def _decode_sys_uplink_raw(data: bytes, status2: int) -> dict:
    # DATA: die ersten 8 Bytes des letzten Uplink-Bursts, roh wie empfangen.
    # Die gueltige Laenge steht in STATUS2 (der OBC fuellt nur so viele Bytes,
    # wie er empfangen hat). Kam ein kurzer Burst, sind die restlichen Bytes
    # Fuellnullen und wuerden die Kopfpruefung unten sonst faelschlich
    # durchfallen lassen.
    length = min(status2, 8) if status2 else 8
    raw = list(data[:length])

    # Diagnose 1: passt der Kopf zum erwarteten SDC-Paket?
    head_ok = all(
        exp is None or got == exp for got, exp in zip(raw, SDC_EXPECTED_HEAD, strict=False)
    )

    # Diagnose 2: sind die Bytes bitweise invertiert? Klassisch bei einer
    # RS-232-Strecke, deren Invertierung in einer Richtung nicht aufgehoben wird.
    inverted = [b ^ 0xFF for b in raw]
    inverted_ok = all(
        exp is None or got == exp for got, exp in zip(inverted, SDC_EXPECTED_HEAD, strict=False)
    )

    return {
        "uplink_raw_hex": " ".join(f"{b:02X}" for b in raw),
        "uplink_raw_len": length,
        "uplink_raw_head_ok": head_ok,
        "uplink_raw_inverted": inverted_ok,
        "uplink_raw_inv_hex": " ".join(f"{b:02X}" for b in inverted),
    }


# ── Roboterarm ───────────────────────────────────────────────────────────────
#
# Feldnamen tragen das Gelenk (arm_j<node>_…): So landen alle Gelenke in EINEM
# Measurement "arm" und in denselben Live-Werten der GUI, ohne sich zu
# überschreiben — analog zu motor2_/force2_.


def _decode_arm_joint(data: bytes, status2: int) -> dict:
    # DATA: [node state angle_urad(int32 BE) 0 0]
    node, state, angle_urad = struct.unpack_from(">BBi", data)
    p = f"arm_j{node}_"
    return {
        "arm_node": node,
        # Bitbelegung laut ICD nur "SM phase + reference source" — roh lassen.
        f"{p}state": state,
        f"{p}angle_urad": angle_urad,
        f"{p}angle_deg": round(angle_urad * _URAD_TO_DEG, 3),
    }


def _decode_arm_voltage(data: bytes, status2: int) -> dict:
    # DATA: [node 0 bus_mv(uint16 BE) stepper_mv(uint16 BE) 0 0]
    node, _pad, bus_mv, stepper_mv = struct.unpack_from(">BBHH", data)
    p = f"arm_j{node}_"
    return {
        "arm_node": node,
        f"{p}bus_v": round(bus_mv / 1000.0, 3),
        f"{p}stepper_v": round(stepper_mv / 1000.0, 3),
    }


def _decode_arm_temp(data: bytes, status2: int) -> dict:
    # DATA: [node 0 mcu(int16 BE) imu(int16 BE) 0 0]
    node, _pad, mcu, imu = struct.unpack_from(">BBhh", data)
    p = f"arm_j{node}_"
    return {
        "arm_node": node,
        f"{p}mcu_temp_c": round(mcu / ARM_TEMP_DIV, 2),
        f"{p}imu_temp_c": round(imu / ARM_TEMP_DIV, 2),
    }


def _decode_arm_rcu_accel(data: bytes, status2: int) -> dict:
    ax, ay, az = struct.unpack_from(">hhh", data)
    return {
        "arm_rcu_ax": round(ax * ARM_RCU_ACC_SCALE_MS2, 4),
        "arm_rcu_ay": round(ay * ARM_RCU_ACC_SCALE_MS2, 4),
        "arm_rcu_az": round(az * ARM_RCU_ACC_SCALE_MS2, 4),
    }


def _decode_arm_rcu_gyro(data: bytes, status2: int) -> dict:
    gx, gy, gz = struct.unpack_from(">hhh", data)
    return {
        "arm_rcu_gx": round(gx * ARM_RCU_GYRO_SCALE_DPS, 4),
        "arm_rcu_gy": round(gy * ARM_RCU_GYRO_SCALE_DPS, 4),
        "arm_rcu_gz": round(gz * ARM_RCU_GYRO_SCALE_DPS, 4),
    }


def _decode_sys_arm_link(data: bytes, status2: int) -> dict:
    # DATA: [frames_ok(uint16 BE) frames_bad(uint16 BE) last_msg last_node
    #        silence(uint8, 0,1 s) freefall_count]
    frames_ok, frames_bad, last_msg, last_node, silence, freefall = struct.unpack_from(
        ">HHBBBB", data
    )
    return {
        # frames_ok bleibt 0: RCU antwortet gar nicht (Kabel, Strom, Baudrate).
        # frames_bad steigt, frames_ok nicht: Bytes kommen an, aber falsch —
        # meist eine falsche Baudrate (ARM_BAUDRATE in data_rates.hpp).
        "arm_link_alive": bool(status2 & ARM_LINK_ALIVE),
        "arm_link_frames_ok": frames_ok,
        "arm_link_frames_bad": frames_bad,
        "arm_link_last_msg": last_msg if frames_ok else None,
        "arm_link_last_node": last_node if frames_ok else None,
        # 255 = ≥ 25,5 s oder noch nie ein Frame
        "arm_link_silence_s": None if silence == 0xFF else round(silence / 10.0, 1),
        "arm_freefall_count": freefall,
    }


# SYS/ARM_TRAJ — Status des Trajektorientests (MAGGIE_OBC ArmTrajPlayer).
# Werte müssen zu ArmTrajPlayer::Phase / ::Result passen.
ARM_TRAJ_PHASES = {0: "IDLE", 1: "SETTLE", 2: "RUN", 3: "FINISH"}
ARM_TRAJ_RESULTS = {
    0: "NONE",  # seit dem Booten nicht gestartet
    1: "RUNNING",
    2: "DONE",  # fertig, alle Gelenke am Startwinkel
    3: "SETTLE_MOVED",  # bewegt sich beim Halten (Bezug MOVE_ABS)
    4: "NO_STATE",  # keine JOINT_STATE mehr
    5: "TRACK_ERROR",  # Schleppfehler zu groß
    6: "TX_FULL",
    7: "FINISH_TIMEOUT",  # Startwinkel nicht erreicht
    8: "CANCELLED",  # STOP/INHIBIT, TEST verlassen
    9: "REFUSED",  # Start abgelehnt (Tabelle, Gelenk, Link)
}


# SYS/ARM_FLIGHT — Flug-Trajektorie (MAGGIE_OBC ArmFlightPlayer) und ihre
# Freigabe. Werte müssen zu ArmFlightPlayer::Phase und DL_ARM_FLIGHT_* passen.
# STATUS1 (Frame-Feld "status1") = aktuelle Fehlermaske, STATUS2 = unterstes
# Byte der CRC32 der eingebauten Tabelle.
ARM_FLIGHT_PHASES = {
    0: "IDLE",  # nicht gestartet / abgebrochen
    1: "APPROACH",  # fährt langsam in die Startpose
    2: "RUN",
    3: "FINISH",  # letzter Punkt (Verstaupose)
    4: "DONE",
    5: "RESUME_WAIT",  # nach OBC-Neustart: wartet auf Gelenkmeldungen
}
ARM_FLIGHT_SWITCH = 0x01  # Flug-Schalter an
ARM_FLIGHT_UG_OBC = 0x02  # OBC-IMU misst Schwerelosigkeit
ARM_FLIGHT_UG_RCU = 0x04  # RCU-IMU misst Schwerelosigkeit
ARM_FLIGHT_TABLE_OK = 0x08  # eingebaute Tabelle geprüft und ok
ARM_FLIGHT_RESUMED = 0x10  # nach Neustart fortgesetzt
ARM_FLIGHT_STARTED = 0x20  # in diesem Flug gestartet
ARM_FLIGHT_DONE = 0x40  # in diesem Flug fertig
ARM_FLIGHT_HOLD = 0x80  # Bahn wartet auf ein nachhängendes Gelenk


def _decode_sys_arm_flight(data: bytes, status2: int) -> dict:
    # DATA: [phase flags fault_sticky step(uint16 BE) max_err(uint16 BE, 0,01°) joints]
    phase, flags, sticky, step, max_err, joints = struct.unpack_from(">BBBHHB", data)
    return {
        "arm_flight_phase": phase,
        "arm_flight_phase_name": ARM_FLIGHT_PHASES.get(phase, f"0x{phase:02X}"),
        "arm_flight_switch": bool(flags & ARM_FLIGHT_SWITCH),
        "arm_flight_ug_obc": bool(flags & ARM_FLIGHT_UG_OBC),
        "arm_flight_ug_rcu": bool(flags & ARM_FLIGHT_UG_RCU),
        "arm_flight_table_ok": bool(flags & ARM_FLIGHT_TABLE_OK),
        "arm_flight_resumed": bool(flags & ARM_FLIGHT_RESUMED),
        "arm_flight_started": bool(flags & ARM_FLIGHT_STARTED),
        "arm_flight_done": bool(flags & ARM_FLIGHT_DONE),
        "arm_flight_hold": bool(flags & ARM_FLIGHT_HOLD),
        "arm_flight_fault_sticky": sticky,  # Bit k = Tabellenspalte k
        "arm_flight_step": step,
        "arm_flight_t_s": round(step * 0.1, 1),
        "arm_flight_max_err_deg": round(max_err / 100.0, 2),
        "arm_flight_joints": joints,
        "arm_flight_crc_lo": status2,
    }


def _decode_sys_camera(data: bytes, status2: int) -> dict:
    # DATA: [flags Kamera 1..4][Sekunden seit letzter Antwort 1..4, 255 = nie/>=255]
    out: dict = {}
    for i in range(4):
        f = data[i]
        age = data[4 + i]
        n = i + 1
        out[f"cam{n}_alive"] = bool(f & CAM_ALIVE)
        out[f"cam{n}_answered"] = bool(f & CAM_ANSWERED)
        out[f"cam{n}_feat_start"] = bool(f & CAM_FEAT_START)
        out[f"cam{n}_feat_stop"] = bool(f & CAM_FEAT_STOP)
        out[f"cam{n}_last_cmd"] = (
            "start" if f & CAM_SENT_START else "stop" if f & CAM_SENT_STOP else None
        )
        out[f"cam{n}_age_s"] = None if age == 255 else age
        out[f"cam{n}_rx_any"] = bool(f & CAM_RX_ANY)
        out[f"cam{n}_rx_garbage"] = bool(f & CAM_RX_GARBAGE)
    return out


def _decode_sys_camera_info(data: bytes, status2: int) -> dict:
    # DATA: [Kamera 1..4][Protokoll][Features LE (2)][Fehlversuche BE (2)][0][0]
    cam, protocol = data[0], data[1]
    features = data[2] | (data[3] << 8)
    failed = struct.unpack_from(">H", data, 4)[0]
    names = [n for bit, n in sorted(CAM_FEATURE_NAMES.items()) if features & (1 << bit)]
    return {
        "cam_info_cam": cam,
        "cam_info_protocol": protocol,
        "cam_info_features": features,
        "cam_info_features_hex": f"0x{features:04X}",
        "cam_info_feature_names": ",".join(names),
        "cam_info_probes_failed": failed,
    }


def _decode_sys_sd(data: bytes, status2: int) -> dict:
    # DATA: [status fail written_kb(uint32 BE) dropped(uint16 BE, gesaettigt)]
    # STATUS1 = Fuellstand des RAM-Puffers in % (nicht an den Decoder durchgereicht)
    status, fail, written_kb, dropped = struct.unpack_from(">BBIH", data)
    return {
        "sd_status": status,
        "sd_status_name": SD_STATUS_NAMES.get(status, f"0x{status:02X}"),
        "sd_active": status == 2,
        "sd_fail": fail,
        "sd_fail_name": SD_FAIL_NAMES.get(fail, f"0x{fail:02X}"),
        "sd_written_mb": round(written_kb / 1024.0, 2),
        "sd_dropped": dropped,
    }


def _decode_sys_boot(data: bytes, status2: int) -> dict:
    # DATA: [boot_count(uint16 BE) resets culprit disabled minimal loop_max(uint16 BE, 0,1 ms)]
    # STATUS2 = seit dem letzten SYS/BOOT verworfene Downlink-Frames
    boot, resets, culprit, disabled, minimal, loop_max = struct.unpack_from(">HBBBBH", data)
    return {
        "boot_count": boot,
        "boot_resets_in_row": resets,
        "boot_culprit": BOOT_STAGE_NAMES.get(culprit, f"0x{culprit:02X}"),
        "boot_disabled": ",".join(n for b, n in BOOT_DISABLED_NAMES.items() if disabled & b),
        "boot_minimal_mode": bool(minimal),
        "boot_loop_max_ms": round(loop_max / 10.0, 1),
        "downlink_dropped_1s": status2,
    }


def _decode_sys_arm_traj(data: bytes, status2: int) -> dict:
    # DATA: [phase result node step(uint16 BE) max_err(uint16 BE, 0,01°) runs]
    phase, result, node, step, max_err, runs = struct.unpack_from(">BBBHHB", data)
    return {
        "arm_traj_phase": phase,
        "arm_traj_phase_name": ARM_TRAJ_PHASES.get(phase, f"0x{phase:02X}"),
        "arm_traj_result": result,
        "arm_traj_result_name": ARM_TRAJ_RESULTS.get(result, f"0x{result:02X}"),
        "arm_traj_node": node or None,
        "arm_traj_step": step,
        "arm_traj_t_s": round(step * 0.1, 1),
        "arm_traj_max_err_deg": round(max_err / 100.0, 2),
        "arm_traj_runs": runs,
    }


register_message(SUBSYS_ARM, ARM_JOINT, "arm", "joint", "arm", _decode_arm_joint)
register_message(SUBSYS_ARM, ARM_VOLTAGE, "arm", "voltage", "arm", _decode_arm_voltage)
register_message(SUBSYS_ARM, ARM_TEMP, "arm", "temp", "arm", _decode_arm_temp)
register_message(SUBSYS_ARM, ARM_RCU_ACCEL, "arm", "rcu_accel", "arm", _decode_arm_rcu_accel)
register_message(SUBSYS_ARM, ARM_RCU_GYRO, "arm", "rcu_gyro", "arm", _decode_arm_rcu_gyro)

register_message(SUBSYS_SYS, SYS_STATE, "sys", "state", "obc", _decode_sys)
register_message(SUBSYS_SYS, SYS_UPLINK, "sys", "uplink", "obc", _decode_sys_uplink)
register_message(SUBSYS_SYS, SYS_UPLINK_RAW, "sys", "uplink_raw", "obc", _decode_sys_uplink_raw)
register_message(SUBSYS_SYS, SYS_ARM_LINK, "sys", "arm_link", "obc", _decode_sys_arm_link)
register_message(SUBSYS_SYS, SYS_ARM_TRAJ, "sys", "arm_traj", "obc", _decode_sys_arm_traj)
register_message(SUBSYS_SYS, SYS_ARM_FLIGHT, "sys", "arm_flight", "obc", _decode_sys_arm_flight)
register_message(SUBSYS_SYS, SYS_CAMERA, "sys", "camera", "obc", _decode_sys_camera)
register_message(SUBSYS_SYS, SYS_CAMERA_INFO, "sys", "camera_info", "obc", _decode_sys_camera_info)
register_message(SUBSYS_SYS, SYS_SD, "sys", "sd", "obc", _decode_sys_sd)
register_message(SUBSYS_SYS, SYS_BOOT, "sys", "boot", "obc", _decode_sys_boot)

# NEUEN WERT HINZUFÜGEN — dreimal etwas, sonst nichts. Kraftsensor 1 oben ist
# das gelebte Beispiel:
#
#   1) MSGID-Konstanten ergänzen, passend zur OBC-Firmware:
#        SUBSYS_FORCE = 0x04 / FORCE_TARGET1 = 0x01
#   2) Decoder schreiben (DATA-Bytes → skalierte Felder):  _decode_force()
#   3) Registrieren:  register_message(SUBSYS_FORCE, FORCE_TARGET1, ...)
#
# Danach wird der Typ automatisch decodiert, ins genannte Measurement
# geschrieben und im Downlink-Monitor angezeigt — ohne weitere Codeänderung.
# Für Kraftsensor 2 (Target 2, Pin 30/31/32/41) genügt später FORCE_TARGET2 =
# 0x02 plus ein register_message() auf denselben Decoder.


def _decode_fields(msgid1: int, msgid2: int, data: bytes, status2: int) -> dict:
    """Decodiert die 8 DATA-Bytes über die Registry (unbekannt → Rohbytes)."""
    mt = MESSAGE_TYPES.get((msgid1, msgid2))
    if mt is None:
        return {"raw_hex": data.hex()}
    return mt.decoder(data, status2)


def parse_frame(raw: bytes) -> DownlinkFrame:
    """
    Parst ein 20-Byte-Frame. Bei Fehler: valid=False, error gesetzt.

    Prüft START-/END-Marker und CRC-8.
    """

    def _bad(error: str, **kw) -> DownlinkFrame:
        return DownlinkFrame(
            msgid1=kw.get("msgid1", 0),
            msgid2=kw.get("msgid2", 0),
            ack=0,
            counter=0,
            time_ms=0,
            status1=0,
            status2=0,
            crc=0,
            data=b"",
            valid=False,
            error=error,
        )

    if len(raw) != FRAME_SIZE:
        return _bad(f"Falsche Länge: {len(raw)} (erwartet {FRAME_SIZE})")
    if raw[0] != DL_START:
        return _bad(f"START falsch: 0x{raw[0]:02X}")
    if raw[19] != DL_END:
        return _bad(f"END falsch: 0x{raw[19]:02X}")

    msgid1, msgid2, ack = raw[1], raw[2], raw[3]
    counter = (raw[4] << 8) | raw[5]
    time_ms = (raw[6] << 8) | raw[7]
    data = bytes(raw[8:16])
    status1, status2 = raw[16], raw[17]
    crc = raw[18]

    computed = crc8(raw[1:18])  # Bytes 1..17
    if computed != crc:
        f = _bad(f"CRC-Fehler: 0x{computed:02X} != 0x{crc:02X}", msgid1=msgid1, msgid2=msgid2)
        f.error = "crc"  # normierter Fehlercode für Zähler
        return f

    return DownlinkFrame(
        msgid1=msgid1,
        msgid2=msgid2,
        ack=ack,
        counter=counter,
        time_ms=time_ms,
        status1=status1,
        status2=status2,
        crc=crc,
        data=data,
        fields=_decode_fields(msgid1, msgid2, data, status2),
    )


# ── Stream-Extractor (Byte-Strom → Frames) ──────────────────────────────────────
class FrameExtractor:
    """
    Zerlegt einen kontinuierlichen Byte-Strom in gültige 20-Byte-Frames.

    Sync-Strategie: nach DL_START suchen, Frame-Länge prüfen, dann per
    END-Marker + CRC verifizieren. Bei ungültigem Kandidaten wird um ein
    Byte weitergerückt (Resync); Teil-Frames am Ende bleiben gepuffert.
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.crc_errors = 0  # Frames mit korrekten Markern aber falscher CRC
        self.resync_bytes = 0  # verworfene Bytes bei Resync

    def feed(self, data: bytes) -> list[DownlinkFrame]:
        self._buf.extend(data)
        buf = self._buf
        frames: list[DownlinkFrame] = []
        pos = 0
        n = len(buf)

        while True:
            start = buf.find(DL_START, pos)
            if start < 0:
                pos = n  # kein Startmarker mehr
                break
            if n - start < FRAME_SIZE:
                pos = start  # Teil-Frame → für nächstes feed behalten
                break

            frame = parse_frame(bytes(buf[start : start + FRAME_SIZE]))
            if frame.valid:
                frames.append(frame)
                pos = start + FRAME_SIZE
            else:
                if frame.error == "crc":
                    self.crc_errors += 1
                self.resync_bytes += 1
                pos = start + 1  # ein Byte weiter, neu synchronisieren

        if pos:
            del buf[:pos]
        return frames


# ── Thread-sicherer Speicher für decodierte Frames (GUI-Poll) ───────────────────
class DecodedStore:
    """Hält die zuletzt decodierten Frames + Zähler für die GUI."""

    def __init__(self, maxlen: int = 300) -> None:
        import threading

        self._lock = threading.Lock()
        self._frames: deque[dict] = deque(maxlen=maxlen)
        self._seq = 0
        self.total = 0
        self.last_counter: int | None = None

    def add(self, frame: DownlinkFrame) -> None:
        with self._lock:
            self._seq += 1
            self.total += 1
            self.last_counter = frame.counter
            entry = frame.to_dict()
            entry["seq"] = self._seq
            entry["ts"] = int(time.time() * 1000)  # Empfangszeit (epoch ms) für Live-Charts
            self._frames.append(entry)

    def since(self, since: int) -> tuple[list[dict], int]:
        with self._lock:
            if since < 0 or since > self._seq:
                return [], self._seq
            out = [f for f in self._frames if f["seq"] > since]
            return out, self._seq

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "frames_total": self.total,
                "last_counter": self.last_counter,
                "cursor": self._seq,
            }
