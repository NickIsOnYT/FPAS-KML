# FPAS Alert Viewer

A Python application that harvests Common Alerting Protocol (CAP) data from `alerts.kde.org`, processes it into a localized memory cache + disk storage, and displays it onto a map in the desktop client.


## Setup

- Install Python 3.14.
- Install the project dependencies:

```bash
python -m pip install -r requirements.txt
```

## Launch the desktop app

Run:

```bash
python desktop.py
```

The desktop window opens the local alert viewer. Its home page links to the live map, alerts grouped by category, and alert visibility settings. The JSON feed link is omitted in the desktop app; it remains available on the home page when running `python app.py`.

On Windows, the embedded window uses the Microsoft Edge WebView2 runtime.

## Run as a local web server

Alternatively, run:

```bash
python app.py
```

Then open `http://localhost:5000/` in a browser. The server also listens on the local network so other devices can access the pages using the host computer's LAN address.

## Extra setup/troubleshooting:
- View [Extra setup.md](https://github.com/NickIsOnYT/FPAS-KML/blob/main/Extras/Extra%20setup.md)
- View [Local server setup.md](https://github.com/NickIsOnYT/FPAS-KML/blob/main/Extras/Local%20server%20setup.md)