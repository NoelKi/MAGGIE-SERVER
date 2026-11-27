from flask import Flask
from flask_cors import CORS

from app.extensions import socketio


def create_app():
    """
    Flask App Factory.

    Initialisiert alle Extensions (CORS, Socket.IO),
    registriert Blueprints und startet den UDP-Listener für OBC-Pakete.
    """
    app = Flask(__name__)

    # Config laden
    app.config.from_object("config.settings.Config")

    # Extensions initialisieren
    CORS(app, resources={r"/api/*": {"origins": "*"}})
    socketio.init_app(app)

    # Socket.IO-Handler registrieren (Import genügt — Dekoratoren binden sich
    # an die socketio-Instanz aus app.extensions)
    from app import events  # noqa: F401  pylint: disable=unused-import
    from app.routes.command import command_bp
    from app.routes.downlink import downlink_bp

    # Blueprints registrieren
    from app.routes.health import health_bp
    from app.routes.telemetry import telemetry_bp

    app.register_blueprint(health_bp, url_prefix="/api")
    app.register_blueprint(telemetry_bp, url_prefix="/api")
    app.register_blueprint(downlink_bp, url_prefix="/api")
    app.register_blueprint(command_bp, url_prefix="/api")

    # ── Listener nur einmal starten (nicht im Werkzeug-Reloader-Parent) ─
    import os as _os

    if not app.debug or _os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        # UDP-Listener für OBC-Pakete (MAGGIE-Protokoll)
        from app.services.packet_listener import start_udp_listener

        start_udp_listener(app)

        # Serieller RXSM-Downlink (Rohbytes → Live-Hexdump)
        from app.services.serial_listener import init_serial_listener

        init_serial_listener(app)

        # Serieller RXSM-Telecommand-Uplink (Motor-Steuerung → OBC)
        from app.services.tc_uplink import init_tc_uplink

        init_tc_uplink(app)

        # Uhrzeit an den OBC (SD-Ordner beim SODS mit richtigem Datum)
        from app.services.time_sync import start_time_sync

        start_time_sync()

        # Watchdog: markiert den OBC als offline, wenn Pakete ausbleiben
        from app.services.obc_state import start_state_watchdog

        start_state_watchdog()

    return app
