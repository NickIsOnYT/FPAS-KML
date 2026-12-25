from pathlib import Path
import os
import threading

from werkzeug.serving import make_server

import app as alert_app


HOST = "127.0.0.1"
PORT = 5000
APP_ICON_PATH = Path(__file__).resolve().parent / "Extras" / "logo.ico"
APP_USER_MODEL_ID = "NickIsOnYT.FPASAlertViewer"


def set_windows_taskbar_app_id():
    if os.name != "nt":
        return

    import ctypes

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    set_app_id = shell32.SetCurrentProcessExplicitAppUserModelID
    set_app_id.argtypes = [ctypes.c_wchar_p]
    set_app_id.restype = ctypes.c_long
    result = set_app_id(APP_USER_MODEL_ID)
    if result < 0:
        raise OSError(
            f"Unable to set the Windows taskbar app ID "
            f"(HRESULT 0x{result & 0xFFFFFFFF:08X})."
        )


def wait_for_initial_sync():
    alert_app.initial_sync_complete.wait()


def main():
    set_windows_taskbar_app_id()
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
        if alert_app.load_desktop_wait_for_initial_sync():
            print("[Desktop] Waiting for the first FPAS alert sync...", flush=True)
            wait_for_initial_sync()
            print("[Desktop] Initial FPAS sync finished; opening window.", flush=True)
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
