## Alert viewer customization

### Change how often alerts are fetched

1. Open **Alert settings** from the viewer's home page.
2. Set **Alert refresh interval** in seconds (30 to 86400; default is 60).
3. Save the setting. The viewer immediately refreshes using the new interval.

Very short intervals make more requests to the alert service.

### Choose when the desktop window opens

1. Open **Alert settings** from the viewer's home page.
2. Enable **Desktop app: wait for the first alert sync before opening the window**.
3. Save all settings, then restart the desktop app.

When enabled, the desktop launcher waits for the first FPAS sync attempt to finish before opening the program window. The local web server is unaffected and always starts immediately.

### Adjust the alert search area

1. Open **Alert settings**.
2. For a rectangular search, leave **Use radius instead of a rectangular area** unchecked and enter minimum and maximum latitude/longitude.
3. To search around a point, enable the radius toggle and enter its center coordinates and radius in kilometers.
4. Save the alert area. The viewer immediately refreshes using the new area.

The alert service accepts rectangular bounding-box queries. Radius mode queries the enclosing rectangle, so alerts in its corners may also be included. Coordinates must be within latitude -90 to 90 and longitude -180 to 180; the minimum values must be less than the maximum values.


### How to update translations.py yourself

1. Open `translations.py` in a text/code editor. (Visual Studio Code Recommended)

- The side on the left is the name of the alert you want to categorize, the side on the right is the folder you want to categorize the alert to.

2. Copy an alert name from the `Uncategorized Alerts` folder
3. (optional) Translate the text to your language to know what the alert type is.
4. Add *quotes* (`""`) then paste the alert text on the left side.
6. Then add a *colon* *space* *quotes*, then add text into the quotes.
7. Then add a comma (`,`) at the end of the line
8. Make sure the text is at the same place as all the other text. (Aka press `tab` once at the start of the text if it's not equal to the other text.)

- This assigns matching alerts to the selected category in the viewer.

- Here's a template you can work off of: `"alert name": "Alert Category",`
