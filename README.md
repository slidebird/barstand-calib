# BarStand – Flaschen-Kalibrierdienst

Wandelt ein kurzes Orbit-Video einer Flasche in eine **Höhe→Volumen-Eichkurve**
um, die deine Base44-App im Produktfeld `height_volume_curve` speichert. Danach
liefert ein Foto mit Füllstrich über Kurven-Interpolation die **korrekten cl**.

## Endpoint

`POST /calibrate` (multipart/form-data)

| Feld | Typ | Beschreibung |
|------|-----|--------------|
| `video` | file | kurzes Orbit-Video (~10–15 s, einmal um die Flasche) |
| `product_id` | string | ID des Base44-Produkts |
| `full_volume_cl` | number | Nennfüllmenge laut Etikett, z. B. 70 |

Optionaler Header `Authorization: Bearer <API_KEY>`, falls die Env-Variable
`API_KEY` gesetzt ist.

**Antwort:**
```json
{
  "height_volume_curve": [
    {"h_pct": 0.0, "cl": 0.0},
    {"h_pct": 4.17, "cl": 2.1},
    ...
    {"h_pct": 100.0, "cl": 74.8}
  ],
  "full_at_h_pct": 78.5,
  "method": "solid_of_revolution",
  "frames_used": 22
}
```

## Lokal testen

```bash
pip install -r requirements.txt
python main.py            # läuft auf http://localhost:8000
# Test:
curl -F "video=@flasche.mp4" -F "product_id=test" -F "full_volume_cl=70" \
     http://localhost:8000/calibrate
```

## Deploy

### Railway / Render (empfohlen, nutzt das Dockerfile)
1. Repo mit diesen Dateien zu GitHub pushen.
2. Neues Projekt → „Deploy from GitHub" → das Dockerfile wird automatisch erkannt.
3. Optional Env-Variable `API_KEY` setzen.
4. Die öffentliche URL (z. B. `https://barstand-calib.up.railway.app`) ist dein
   `EXTERNAL_CALIBRATION_URL`.

> Hinweis: Der erste Build dauert etwas (lädt das U2Net-Modell). Plane auf dem
> kostenlosen Tier genug RAM ein (≥ 1 GB) – die Bildverarbeitung braucht Speicher.

## Anbindung in Base44

In **Prompt B** (Video-Kalibrierung) `{EXTERNAL_CALIBRATION_URL}` durch deine
URL ersetzen. Base44 schickt `video`, `product_id`, `full_volume_cl` und
speichert die zurückgegebene `height_volume_curve` im Produkt. Den restlichen
Ablauf (Foto + Füllstrich → `volumeFromHeight`) übernehmen Prompt A und D.

## Genauigkeit & Grenzen

- **Rund/oval/rechteckig:** durch Messung über alle Blickwinkel (w_min/w_max,
  Ellipsen-Näherung) gut abgedeckt.
- **Skalierung ohne Marker:** die Kurve wird über `full_volume_cl` an der Schulter
  normiert – kein Maßstabsmarker nötig.
- **Restfehler:** dicker Boden / „Punt" (Innen- vs. Außenvolumen am Boden) und
  Glasbrechung. Für die letzten Prozent: Flasche frontal, gut ausgeleuchtet,
  neutraler Hintergrund filmen. Bei eckigen Flaschen langsam und vollständig
  einmal herumführen, damit sowohl die schmale Seite als auch die Diagonale
  erfasst werden.
- Kommt eine Flasche ganz ohne Schulter (z. B. Zylinder) vor, gilt die Oberkante
  als „voll"; das ist für solche Flaschen korrekt.
