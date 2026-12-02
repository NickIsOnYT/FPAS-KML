from pathlib import Path
import threading

from werkzeug.serving import make_server

import app as alert_app


HOST = "127.0.0.1"
PORT = 5000
APP_ICON_PATH = Path(__file__).resolve().parent / "Extras" / "logo.ico"


def main():
    import webview

    alert_app.DESKTOP_MODE = True
    server = make_server(HOST, PORT, alert_app.app)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    startup_thread = threading.Thread(
        target=alert_app.start_background_services,
        daemon=True,
    )
    server_thread.start()
    startup_thread.start()

    try:
        window = webview.create_window(
            "FPAS Alert Viewer",
            f"http://{HOST}:{PORT}/",
            width=1280,
            height=800,
            min_size=(800, 600),
        )
        webview.start(
            icon=str(APP_ICON_PATH),
        )
    finally:
        server.shutdown()
        server_thread.join()


if __name__ == "__main__":
    main()
