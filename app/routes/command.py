"""
MAGGIE – Telecommand Routes
===========================

REST-Schnittstelle zum Senden von Telecommands an den OBC über das RXSM.
Die Ground Station postet hierhin; der Server verpackt das Kommando als
SDC-Nutzlast (rxsm_tc_parser.build_sdc_packet) und schreibt es auf den
seriellen TC-Port (tc_uplink).

  POST /api/command/motor        — Motor 1 oder 2 drehen/stoppen (Open Loop)
  POST /api/command/force/tare   — Kraftsensor 1 und/oder 2 nullen
  POST /api/command/arm          — Roboterarm: Gelenk joggen, freigeben, stoppen …
  POST /api/command/test         — Bodentest-Zustand betreten/verlassen
  POST /api/command/camera       — Kamera: Aufnahme starten/stoppen, abfragen
  (ohne Route) Uhrzeit            — app/services/time_sync.py, alle 30 s automatisch
  GET  /api/command/status       — TC-Uplink-Verbindungsstatus
  POST /api/command/connect      — TC-Port (neu)starten
  POST /api/command/disconnect   — TC-Port trennen

Command-Frame (6 Bytes, in der SDC-Nutzlast) — identisch zur OBC-Firmware
(include/hal/uplink_hal.hpp):

  [START(0x7E)][OPCODE][ARG_hi][ARG_lo][CRC8][END(0x7F)]
  CRC-8 (poly 0x07) über OPCODE..ARG_lo.

Motorkommandos führt der OBC NUR im Zustand TEST aus (siehe StateMachine) —
vorher muss POST /api/command/test {"action":"enter"} kommen. Einzige Ausnahme
ist "off": das Ausschalten ist ein Sicherheitskommando und immer erlaubt.
"""

from flask import Blueprint, jsonify, request

from app.extensions import socketio
from app.services.tc_uplink import tc

command_bp = Blueprint("command", __name__)

# ── Command-Frame (muss zu uplink_hal.hpp passen) ───────────────────────────
UL_START = 0x7E
UL_END = 0x7F

# OPCODE (UplinkOpcode) — Aktoren, nur im TEST-Zustand ausgeführt
# 0x02..0x04 (MOTOR_HALF_TURN / HALF_TURN_FWD / HALF_TURN_REV) sind stillgelegt:
# Die Positionsregelung im OBC ist entfallen, der Encoder ist nur noch Sensor.
# Werte nicht neu vergeben.
MOTOR1_OPCODES = {
    "off": 0x00,  # Motor aus
    "on": 0x01,  # Motor drehen, ARG = Geschwindigkeit -255..+255
    "zero": 0x05,  # Encoder-Zähler auf 0 setzen
    "turn": 0x06,  # Drehung um ARG Grad RELATIV, OBC stoppt am Encoder-Ziel
    "goto": 0x07,  # Fahrt auf ARG Grad ABSOLUT (bezogen auf die Encoder-Null)
}

# Motor 2 — baugleich zu Motor 1, eigene Opcodes (siehe uplink_hal.hpp:
# MOTOR2_OFF..MOTOR2_GOTO). ARG-Bedeutung je Aktion identisch zu Motor 1.
MOTOR2_OPCODES = {
    "off": 0x08,
    "on": 0x09,
    "zero": 0x0A,
    "turn": 0x0B,
    "goto": 0x0C,
}

# Motor-Auswahl für POST /api/command/motor — welches Opcode-Set gilt.
MOTOR_OPCODES_BY_UNIT = {1: MOTOR1_OPCODES, 2: MOTOR2_OPCODES}

# Aktionen, die 'angle' brauchen und im ARG-Feld transportieren.
MOTOR_ANGLE_ACTIONS = ("turn", "goto")

# Grenzen für 'speed' bei action="on" — entspricht dem PWM-Bereich der
# MotorHAL (setSpeed clamped auf ±255). 0 heißt: OBC nimmt DEFAULT_ON_SPEED.
MOTOR_SPEED_MIN = -255
MOTOR_SPEED_MAX = 255

# Bisher am Aufbau beobachtete Anlaufschwelle (MotorHAL::MIN_DRIVE_SPEED),
# NICHT mehr als harte Untergrenze durchgesetzt (Stand 2026-08-26) — dient nur
# noch als Referenzwert für die GUI, seit ein Bodentest die reale Schwelle
# durch Werte darunter vermessen soll.
MOTOR_MIN_DRIVE = 220

# Grenzen für 'angle' bei action="turn". ±3600° = 10 Umdrehungen; alles darüber
# ist am Tischaufbau eher ein Tippfehler als eine Absicht.
MOTOR_ANGLE_MIN = -3600
MOTOR_ANGLE_MAX = 3600

# OPCODE (UplinkOpcode) — Zustandsmaschine, immer erlaubt
TEST_OPCODES = {
    "enter": 0x10,
    "exit": 0x11,
}

# Zurueck nach PRE_LAUNCH, aus jedem Zustand (Testwerkzeug - im Flug gibt es
# keinen Uplink). Zustaende bleiben sonst ueber jeden Neustart erhalten.
OPCODE_STATE_RESET = 0x12

# Flug-Schalter des Roboterarms (UplinkOpcode::ARM_FLIGHT_ENABLE). ARG 1 = an
# (OBC nimmt das nur in PRE_LAUNCH an), 0 = aus (Boden + ARMED). An: Die
# Flug-Trajektorie startet in ROBOT_ARM sofort; aus: erst, wenn eine IMU
# Schwerelosigkeit misst. TEST betreten schaltet ihn im OBC wieder aus.
OPCODE_ARM_FLIGHT_ENABLE = 0x13

# Uhr des OBC stellen (UplinkOpcode::TIME_SET_HI/LO): ARG = obere bzw. untere
# 16 Bit der Ortszeit in s seit 1970. Sendet app/services/time_sync.py von
# selbst - beide Frames in EINEM RXSM-Telecommand (12 von 15 Nutzbytes).
OPCODE_TIME_SET_HI = 0x14
OPCODE_TIME_SET_LO = 0x15

# Kamera (RunCam, camera_hal.hpp): ARG High-Byte = Kamera 1..4 (0 = alle),
# Low-Byte = Aktion. Stopp fuehrt der OBC nur in PRE_LAUNCH/TEST aus.
OPCODE_CAMERA = 0x40
CAMERA_ACTIONS = {"start": 1, "stop": 2, "probe": 3}

# OPCODE (UplinkOpcode) — Sensoren (0x2x), zustandsunabhängig.
# Tarieren bewegt keinen Aktor und liegt deshalb bewusst nicht hinter der
# TEST-Sperre.
OPCODE_FORCE_TARE = 0x20

# ARG von FORCE_TARE: 0 = beide Kraftsensoren, 1 = Sensor 1, 2 = Sensor 2.
FORCE_SENSOR_MIN = 0
FORCE_SENSOR_MAX = 2

# OPCODE (UplinkOpcode) — Roboterarm (0x3x). Der OBC reicht sie als LISA-Befehl
# an die RCU des Arms weiter (MAGGIE_OBC/include/hal/arm_hal.hpp).
# ARG: High-Byte = Gelenk (Node-ID), Low-Byte = Wert.
ARM_OPCODES = {
    "stop": 0x30,  # sofort anhalten — immer erlaubt (Boden + ARMED)
    "inhibit": 0x31,  # sperren — immer erlaubt (Boden + ARMED)
    "release": 0x32,  # freigeben, Voraussetzung für "jog" — nur TEST
    "jog": 0x33,  # relativ drehen, Low-Byte = int8 Grad — nur TEST
    "velocity": 0x34,  # Geschwindigkeit, Low-Byte = Grad/s — nur TEST
    "blink": 0x35,  # LED blinken (Gelenk finden) — alle Bodenzustände
    # Trajektorientest an 1–2 Gelenken (Tabelle in der Firmware, ±30° um den
    # aktuellen Winkel, Ende = Start) — nur TEST. Abbruch mit "stop".
    # Low-Byte = Node für Spalte 2 ("joint2", 0 = nur ein Gelenk).
    "traj_test": 0x36,
}

# Gelenk 0 = "alle" — nur in die sichere Richtung (stop, inhibit).
ARM_ALL_JOINTS_ACTIONS = ("stop", "inhibit")

# Muss zu ARM_MAX_JOINTS (arm_hal.hpp) und ARM_JOG_MAX_DEG (system.hpp) passen.
# Der OBC prüft beides selbst noch einmal und verwirft, was nicht passt.
ARM_MAX_JOINTS = 8
ARM_JOG_MAX_DEG = 30
ARM_SPEED_MIN_DEG_S = 1
ARM_SPEED_MAX_DEG_S = 10  # Vorgabe Team: 10 °/s (OBC: ARM_JOG_MAX_VEL_DEG_S)

# UART-Ziel-Adresse am RXSM (0-7), auf der der OBC lauscht. Ggf. an den
# physischen Aufbau des Test Modules anpassen.
DEFAULT_MOTOR_DEST = 0


def _crc8(data: bytes) -> int:
    """CRC-8/SMBUS (poly 0x07, init 0x00) — identisch zu telemetry_hal/uplink_hal."""
    crc = 0x00
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def _build_payload(opcode: int, arg: int = 0) -> bytes:
    """Baut das 6-Byte-Command-Frame für die SDC-Nutzlast."""
    body = bytes([opcode & 0xFF, (arg >> 8) & 0xFF, arg & 0xFF])
    return bytes([UL_START]) + body + bytes([_crc8(body), UL_END])


def build_time_payload(t: int) -> bytes:
    """TIME_SET_HI + TIME_SET_LO (12 Bytes) für eine Uhrzeit t in s seit 1970."""
    t &= 0xFFFFFFFF
    return _build_payload(OPCODE_TIME_SET_HI, t >> 16) + _build_payload(
        OPCODE_TIME_SET_LO, t & 0xFFFF
    )


class _BadRequest(Exception):
    """Ungültiger Request-Parameter — wird zu 400 + {"error": msg}."""

    def __init__(self, msg: str):
        super().__init__(msg)
        self.msg = msg


@command_bp.errorhandler(_BadRequest)
def _bad_request(e: _BadRequest):
    return jsonify({"error": e.msg}), 400


def _read_dest(body: dict) -> int:
    """Liest 'dest' aus dem Request-Body. Ungültig -> _BadRequest (400)."""
    try:
        dest = int(body.get("dest", DEFAULT_MOTOR_DEST))
    except (TypeError, ValueError):
        raise _BadRequest("'dest' must be an integer") from None
    if not 0 <= dest <= 7:
        raise _BadRequest("'dest' must be in range 0..7")
    return dest


def _read_ranged_int(body: dict, key: str, lo: int, hi: int, default: int = 0) -> int:
    """
    Liest einen optionalen ganzzahligen Parameter aus dem Request-Body.

    Ein vertippter Wert soll auffallen und nicht still in den Bereich geklemmt
    werden — deshalb 400 statt clamp.

    Returns:
        den Wert (oder default, wenn er fehlt). Ungültig -> _BadRequest (400).
    """
    if key not in body or body[key] is None:
        return default
    try:
        value = int(body[key])
    except (TypeError, ValueError):
        raise _BadRequest(f"'{key}' must be an integer") from None
    if not lo <= value <= hi:
        raise _BadRequest(f"'{key}' must be in range {lo}..{hi}")
    return value


def _send(opcode: int, dest: int, label: str, arg: int = 0):
    """
    Sendet ein Telecommand und broadcastet das Ergebnis als 'command:ack'.

    Args:
        arg: 16-Bit-Argument im Command-Frame (bei MOTOR_ON die Geschwindigkeit).

    Returns:
        Flask-Response-Tupel — 201 bei Erfolg, 503 wenn der TC-Port zu ist.
    """
    payload = _build_payload(opcode, arg)

    try:
        result = tc.send_sdc(dest, payload)
    except RuntimeError as exc:
        # Auch der Fehlschlag geht an alle Clients — nicht nur an den Absender
        socketio.emit(
            "command:ack",
            {
                "cmd_id": -1,
                "success": False,
                "detail": f"{label}: {exc}",
            },
        )
        return jsonify({"error": str(exc)}), 503

    socketio.emit(
        "command:ack",
        {
            "cmd_id": result["mcnt"],
            "success": True,
            "detail": f"{label} → dest {result['dest']}",
        },
    )

    return jsonify(
        {
            "status": "ok",
            "action": label,
            "opcode": opcode,
            "arg": arg,
            "mcnt": result["mcnt"],
            "dest": result["dest"],
            "sent_hex": result["sent_hex"],
        }
    ), 201


@command_bp.route("/command/motor", methods=["POST"])
def motor():
    """
    Steuert einen der beiden (baugleichen) Motoren.

    Body (JSON):
      { "motor":  1|2, optional (Standard: 1),
        "action": "on"|"off"|"zero"|"turn"|"goto",
        "speed":  <-255..255, optional, nur bei "on">,
        "angle":  <-3600..3600, bei "turn" und "goto">,
        "dest":   <0-7, optional> }

    'on' läuft ungeregelt, bis 'off' kommt. 'speed' ist der PWM-Stellwert; das
    Vorzeichen gibt die Drehrichtung vor. Fehlt er (oder ist 0), nimmt der OBC
    seine DEFAULT_ON_SPEED vorwärts.

    'turn' dreht um 'angle' Grad RELATIV zur aktuellen Position.
    'goto' fährt auf 'angle' Grad ABSOLUT, bezogen auf die Encoder-Null. Für
    wiederholtes Auf/Zu ist 'goto' die richtige Wahl: Bei 'turn' addiert sich
    der Überschwinger jeder Fahrt auf und die Nullage wandert.

    Beide stoppen selbst, sobald der Encoder das Ziel erreicht — mit fester
    Geschwindigkeit (TURN_SPEED), 'speed' gilt dort nicht. Ohne angeschlossenen
    Encoder verwirft der OBC die Kommandos.

    Der OBC führt diese Kommandos nur im TEST-Zustand aus ("off" immer).
    """
    body = request.get_json(silent=True) or {}
    action = str(body.get("action", "")).strip().lower()

    unit = _read_ranged_int(body, "motor", 1, 2, default=1)
    motor_opcodes = MOTOR_OPCODES_BY_UNIT[unit]

    if action not in motor_opcodes:
        return jsonify(
            {
                "error": f"'action' muss eines von {sorted(motor_opcodes)} sein",
            }
        ), 400

    dest = _read_dest(body)

    # ARG bedeutet je nach Aktion etwas anderes und bleibt sonst 0.
    if action == "on":
        arg = _read_ranged_int(body, "speed", MOTOR_SPEED_MIN, MOTOR_SPEED_MAX)
        # KEINE MOTOR_MIN_DRIVE-Sperre mehr (Stand 2026-08-26): Bodentest, um
        # die reale Anlaufschwelle zu vermessen ("ab welchem PWM reagiert er
        # noch"). setSpeed() im OBC hebt kleine Werte auch nicht mehr an
        # (siehe motor_hal.cpp) — 0 bleibt weiterhin "OBC nimmt DEFAULT_ON_SPEED".
        label = f"motor {unit} on (speed={arg})"
    elif action in MOTOR_ANGLE_ACTIONS:
        arg = _read_ranged_int(body, "angle", MOTOR_ANGLE_MIN, MOTOR_ANGLE_MAX)
        # 'goto 0' ist gueltig (Fahrt auf die Nullage), 'turn 0' waere sinnlos.
        if arg == 0 and action == "turn":
            return jsonify({"error": "'angle' ist bei action='turn' erforderlich"}), 400
        if "angle" not in body:
            return jsonify(
                {
                    "error": f"'angle' ist bei action='{action}' erforderlich",
                }
            ), 400
        bezug = "absolut" if action == "goto" else "relativ"
        label = f"motor {unit} {action} ({arg} Grad {bezug})"
    else:
        arg, label = 0, f"motor {unit} {action}"

    return _send(motor_opcodes[action], dest, label, arg)


@command_bp.route("/command/force/tare", methods=["POST"])
def force_tare():
    """
    Setzt den Nullpunkt der Kraftsensoren neu.

    Body (JSON): { "sensor": 0|1|2, optional, "dest": <0-7, optional> }
      sensor = 0 (Standard) → beide, 1 → Kraftsensor 1, 2 → Kraftsensor 2

    Die Wiegezellen müssen dabei UNBELASTET sein — der gemessene Mittelwert
    wird zum neuen Nullpunkt. Der OBC mittelt dafür über 8 Wandlungen (~0,8 s
    je Sensor) und meldet den Erfolg über das Flag 'force_tared' bzw.
    'force2_tared' im jeweiligen FORCE-Frame.

    Bei Kraftsensor 2 wiegt das schwerer als bei Sensor 1: Aus dessen vier
    Zellen rechnet der Server einen Kraftvektor. Ein unter Last gesetzter
    Nullpunkt verschiebt nicht nur einen Kanal, sondern verdreht den Vektor.

    Zustandsunabhängig: Tarieren bewegt keinen Aktor.
    """
    body = request.get_json(silent=True) or {}

    dest = _read_dest(body)

    sensor = _read_ranged_int(body, "sensor", FORCE_SENSOR_MIN, FORCE_SENSOR_MAX)

    label = "force tare (beide)" if sensor == 0 else f"force tare (Sensor {sensor})"
    return _send(OPCODE_FORCE_TARE, dest, label, sensor)


@command_bp.route("/command/arm", methods=["POST"])
def arm():
    """
    Steuert ein Gelenk des Roboterarms.

    Body (JSON):
      { "action": "stop"|"inhibit"|"release"|"jog"|"velocity"|"blink"|"traj_test",
        "joint":  <1..8; 0 = alle, nur bei stop/inhibit>,
        "angle":  <±1..±30 Grad, bei "jog">,
        "speed":  <1..10 Grad/s, bei "velocity">,
        "dest":   <0-7, optional> }

    Ablauf am Boden: TEST betreten → "velocity" (langsam!) → "release" →
    "jog" in kleinen Schritten → "inhibit". Ein Gelenk im Zustand INHIBITED
    ignoriert Fahrbefehle (ICD 3.2).

    Der OBC führt release/jog/velocity nur im TEST-Zustand aus. stop und
    inhibit gehen immer, beim Verlassen von TEST und bei der Rückkehr nach PRE_LAUNCH schickt der OBC
    beides selbst an alle Gelenke.
    """
    body = request.get_json(silent=True) or {}
    action = str(body.get("action", "")).strip().lower()

    if action not in ARM_OPCODES:
        return jsonify(
            {
                "error": f"'action' muss eines von {sorted(ARM_OPCODES)} sein",
            }
        ), 400

    dest = _read_dest(body)

    if "joint" not in body:
        return jsonify({"error": "'joint' ist erforderlich"}), 400
    joint_min = 0 if action in ARM_ALL_JOINTS_ACTIONS else 1
    joint = _read_ranged_int(body, "joint", joint_min, ARM_MAX_JOINTS)

    value = 0
    if action == "jog":
        if "angle" not in body:
            return jsonify({"error": "'angle' ist bei action='jog' erforderlich"}), 400
        value = _read_ranged_int(body, "angle", -ARM_JOG_MAX_DEG, ARM_JOG_MAX_DEG)
        if value == 0:
            return jsonify({"error": "'angle' darf nicht 0 sein"}), 400
        label = f"arm jog Gelenk {joint} ({value:+d} Grad)"
    elif action == "velocity":
        if "speed" not in body:
            return jsonify({"error": "'speed' ist bei action='velocity' erforderlich"}), 400
        value = _read_ranged_int(body, "speed", ARM_SPEED_MIN_DEG_S, ARM_SPEED_MAX_DEG_S)
        label = f"arm velocity Gelenk {joint} ({value} Grad/s)"
    elif action == "traj_test":
        # Höchstens zwei Gelenke (Freigabe des Teams, MAGGIE_OBC/CLAUDE.md).
        value = _read_ranged_int(body, "joint2", 0, ARM_MAX_JOINTS, default=0)
        if value == joint:
            return jsonify({"error": "'joint2' muss sich von 'joint' unterscheiden"}), 400
        label = f"arm traj_test Gelenk {joint}" + (f" + {value}" if value else "")
    else:
        target = "alle Gelenke" if joint == 0 else f"Gelenk {joint}"
        label = f"arm {action} {target}"

    # Low-Byte als Zweierkomplement (negative Jog-Winkel), ARG als int16 —
    # _build_payload maskiert ohnehin auf 16 Bit.
    arg = (joint << 8) | (value & 0xFF)
    return _send(ARM_OPCODES[action], dest, label, arg)


@command_bp.route("/command/test", methods=["POST"])
def test_state():
    """
    Schaltet den OBC in den Bodentest-Zustand (TEST) oder zurück.

    Body (JSON): { "action": "enter" | "exit", "dest": <0-7, optional> }

    TEST ist der einzige Zustand, in dem der OBC Aktor-Telecommands ausführt.
    'enter' wird vom OBC nur aus PRE_LAUNCH akzeptiert.
    """
    body = request.get_json(silent=True) or {}
    action = str(body.get("action", "")).strip().lower()

    if action not in TEST_OPCODES:
        return jsonify(
            {
                "error": f"'action' muss eines von {sorted(TEST_OPCODES)} sein",
            }
        ), 400

    dest = _read_dest(body)

    return _send(TEST_OPCODES[action], dest, f"test {action}")


@command_bp.route("/command/arm-flight", methods=["POST"])
def arm_flight():
    """
    Flug-Schalter des Roboterarms.

    Body (JSON): { "enable": true | false, "dest": <0-7, optional> }

    Letzter Schritt vor dem Flug (in PRE_LAUNCH). Bei Bodentests, die die
    REXUS-Signale bis ROBOT_ARM durchspielen, MUSS er aus sein - sonst fährt
    der ganze Arm unter Schwerkraft. Ob er an ist, meldet SYS/ARM_FLIGHT.
    """
    body = request.get_json(silent=True) or {}
    enable = body.get("enable")
    if not isinstance(enable, bool):
        return jsonify({"error": "'enable' (true/false) ist erforderlich"}), 400
    dest = _read_dest(body)
    return _send(
        OPCODE_ARM_FLIGHT_ENABLE,
        dest,
        f"arm flight {'an' if enable else 'aus'}",
        1 if enable else 0,
    )


@command_bp.route("/command/camera", methods=["POST"])
def camera():
    """
    Kamera-Befehl an den OBC.

    Body (JSON): { "action": "start" | "stop" | "probe",
                   "camera": 0-4 (0 = alle, Standard), "dest": <0-7, optional> }

    Die Kameras nehmen selbst ab dem Einschalten auf; der OBC meldet in
    SYS/CAMERA, ob sie antworten. "stop" nimmt der OBC nur am Boden an.
    """
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    if action not in CAMERA_ACTIONS:
        return jsonify({"error": "'action' muss start, stop oder probe sein"}), 400
    cam = body.get("camera", 0)
    if isinstance(cam, bool) or not isinstance(cam, int) or not 0 <= cam <= 4:
        return jsonify({"error": "'camera' muss 0 (alle) bis 4 sein"}), 400
    dest = _read_dest(body)
    label = f"camera {action} {'alle' if cam == 0 else cam}"
    return _send(OPCODE_CAMERA, dest, label, (cam << 8) | CAMERA_ACTIONS[action])


@command_bp.route("/command/state-reset", methods=["POST"])
def state_reset():
    """
    Zurueck nach PRE_LAUNCH - aus jedem Zustand (Testwerkzeug).

    Body (JSON): { "dest": <0-7, optional> }
    """
    dest = _read_dest(request.get_json(silent=True) or {})

    return _send(OPCODE_STATE_RESET, dest, "state reset")


@command_bp.route("/command/status", methods=["GET"])
def status():
    """TC-Uplink-Verbindungsstatus."""
    return jsonify(tc.snapshot()), 200


@command_bp.route("/command/connect", methods=["POST"])
def connect():
    """
    (Neu-)Startet den seriellen TC-Port zum RXSM.

    Body (JSON): { "port": "/dev/tty.usbserial-XXXX", "baud": 38400 }
    """
    body = request.get_json(silent=True) or {}
    port = (body.get("port") or "").strip()
    if not port:
        return jsonify({"error": "'port' is required"}), 400

    try:
        baud = int(body.get("baud", 38400))
    except (TypeError, ValueError):
        return jsonify({"error": "'baud' must be an integer"}), 400

    try:
        tc.start(port, baud)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503

    return jsonify({"status": "ok", "port": port, "baud": baud}), 200


@command_bp.route("/command/disconnect", methods=["POST"])
def disconnect():
    """Trennt den seriellen TC-Port."""
    tc.stop()
    return jsonify({"status": "ok"}), 200
