"""
BarStand – Flaschen-Kalibrierdienst
===================================

Nimmt ein kurzes Orbit-Video einer Flasche entgegen und liefert eine
Hoehe->Volumen-Eichkurve zurueck, die Base44 im Feld `height_volume_curve`
des Produkts speichert.

Prinzip:
  1. Frames aus dem Video ziehen.
  2. Pro Frame die Silhouette freistellen (rembg / U2Net) und vertikal
     ausrichten.
  3. Pro normalisierter Hoehe die Breite messen -> ueber alle Blickwinkel
     w_min und w_max (robuste Perzentile).
  4. Querschnittsflaeche als Ellipse A(h) = pi/4 * w_max * w_min annaehern
     (rund -> Kreis, eckig/oval -> Ellipse). Kumulativ integrieren = V(h).
  5. Skalieren: die Schulter (wo sich der Koerper zum Hals verengt) gilt als
     "voll" -> dort V == full_volume_cl. Damit faellt der absolute Massstab
     weg, ein Marker ist nicht noetig.

Rueckgabe (JSON):
  {
    "height_volume_curve": [{"h_pct": 0.0, "cl": 0.0}, ...],   # aufsteigend
    "full_at_h_pct": 78.5,
    "method": "solid_of_revolution",
    "warning": "..."        # nur falls Qualitaet niedrig
  }

h_pct = Hoehe der Fluessigkeitslinie als Prozent der gesamten Flaschenhoehe
        (0 = Boden innen, 100 = Oberkante/Verschluss).
cl    = kumuliertes Fluessigkeitsvolumen bis zu dieser Hoehe.
"""

import io
import os
import tempfile

import cv2
import numpy as np
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from rembg import new_session, remove

# ----------------------------------------------------------------------------
# Konfiguration
# ----------------------------------------------------------------------------
API_KEY = os.getenv("API_KEY", "")          # optional: wenn gesetzt, wird Header geprueft
NUM_FRAMES = int(os.getenv("NUM_FRAMES", "24"))    # so viele Frames gleichmaessig sampeln
NUM_BINS = int(os.getenv("NUM_BINS", "200"))       # vertikale Aufloesung der Kurve
OUTPUT_POINTS = int(os.getenv("OUTPUT_POINTS", "25"))  # Stuetzpunkte in der Rueckgabe
ALPHA_THRESHOLD = 128                              # Schwelle fuer die rembg-Alphamaske
SHOULDER_FRAC = 0.70    # Schulter = wo Breite (von oben) wieder >= 70 % der Koerperbreite

app = FastAPI(title="BarStand Bottle Calibration")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # bei Bedarf auf die Base44-Domain einschraenken
    allow_methods=["*"],
    allow_headers=["*"],
)

# rembg-Session einmalig laden (laedt beim ersten Start das U2Net-Modell herunter)
_session = new_session("u2net")


# ----------------------------------------------------------------------------
# Bildverarbeitung
# ----------------------------------------------------------------------------
def extract_frames(video_path: str, n: int) -> list[np.ndarray]:
    """n gleichmaessig verteilte Frames als RGB-Arrays."""
    cap = cv2.VideoCapture(video_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
    frames: list[np.ndarray] = []
    if total <= 0:
        # Fallback: sequentiell lesen, falls Frame-Count unbekannt ist
        while len(frames) < n:
            ok, frame = cap.read()
            if not ok:
                break
            frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        cap.release()
        return frames

    idxs = np.linspace(0, total - 1, min(n, total)).astype(int)
    for i in idxs:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(i))
        ok, frame = cap.read()
        if ok:
            frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    cap.release()
    return frames


def silhouette_mask(frame_rgb: np.ndarray) -> np.ndarray | None:
    """Freigestellte Binaermaske der groessten Vordergrundflaeche (die Flasche)."""
    rgba = remove(frame_rgb, session=_session)          # -> HxWx4
    alpha = rgba[:, :, 3]
    mask = (alpha > ALPHA_THRESHOLD).astype(np.uint8)

    # groessten zusammenhaengenden Bereich behalten (Stoerflaechen entfernen)
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    biggest = max(cnts, key=cv2.contourArea)
    if cv2.contourArea(biggest) < 0.01 * mask.size:     # zu klein -> unbrauchbar
        return None
    clean = np.zeros_like(mask)
    cv2.drawContours(clean, [biggest], -1, 1, thickness=cv2.FILLED)
    return clean


def deskew_vertical(mask: np.ndarray) -> np.ndarray:
    """Flasche so drehen, dass ihre Laengsachse senkrecht steht."""
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return mask
    rect = cv2.minAreaRect(max(cnts, key=cv2.contourArea))
    (cx, cy), (w, h), angle = rect
    # Winkel so korrigieren, dass die laengere Seite vertikal ist
    if w > h:
        angle += 90
    if abs(angle) < 1.0:
        return mask
    M = cv2.getRotationMatrix2D((cx, cy), angle, 1.0)
    return cv2.warpAffine(mask, M, (mask.shape[1], mask.shape[0]), flags=cv2.INTER_NEAREST)


def width_profile(mask: np.ndarray, bins: int) -> np.ndarray | None:
    """
    Breitenprofil ueber die normalisierte Hoehe.
    Index 0 = Boden (unten), Index bins-1 = Oberkante (oben).
    """
    rows = np.where(mask.any(axis=1))[0]
    if rows.size < 10:
        return None
    top, bottom = rows.min(), rows.max()
    height = bottom - top
    if height < 10:
        return None

    # Breite (horizontale Ausdehnung) pro Bildzeile
    row_width = np.zeros(mask.shape[0], dtype=np.float32)
    for r in range(top, bottom + 1):
        cols = np.where(mask[r] > 0)[0]
        if cols.size:
            row_width[r] = cols.max() - cols.min() + 1

    # auf feste Hoehenraster resamplen; i=0 unten -> i=bins-1 oben
    prof = np.zeros(bins, dtype=np.float32)
    for i in range(bins):
        src = bottom - (i / (bins - 1)) * height      # von unten nach oben
        r0 = int(np.floor(src))
        r1 = min(r0 + 1, bottom)
        frac = src - r0
        prof[i] = (1 - frac) * row_width[r0] + frac * row_width[r1]
    return prof


def build_curve(frames: list[np.ndarray], full_volume_cl: float) -> dict:
    profiles = []
    for f in frames:
        m = silhouette_mask(f)
        if m is None:
            continue
        m = deskew_vertical(m)
        p = width_profile(m, NUM_BINS)
        if p is not None:
            profiles.append(p)

    if len(profiles) < 3:
        raise HTTPException(
            status_code=422,
            detail="Zu wenige verwertbare Frames. Flasche vollstaendig, ruhig und "
                   "vor neutralem Hintergrund filmen.",
        )

    stack = np.vstack(profiles)                    # (frames, bins)
    # robuste Breiten ueber alle Blickwinkel:
    w_max = np.percentile(stack, 90, axis=0)       # breiteste Ansicht (z. B. Diagonale)
    w_min = np.percentile(stack, 10, axis=0)       # schmalste Ansicht (z. B. Seite)

    # leichte Glaettung gegen Rauschen
    k = np.ones(5) / 5
    w_max = np.convolve(w_max, k, mode="same")
    w_min = np.convolve(w_min, k, mode="same")

    # Querschnitt als Ellipse (rund -> Kreis). w_* sind Durchmesser.
    area = (np.pi / 4.0) * w_max * w_min           # (bins,)
    cum = np.cumsum(area)                          # kumuliertes Volumen ueber Hoehe (rel.)

    # Schulter finden: von oben nach unten, erster Punkt mit Breite >= SHOULDER_FRAC
    # der maximalen Koerperbreite (untere 85 % der Flasche als Koerper betrachtet).
    body = w_max[: int(0.85 * NUM_BINS)]
    w_body_max = float(body.max()) if body.size else float(w_max.max())
    shoulder_idx = NUM_BINS - 1
    for i in range(NUM_BINS - 1, -1, -1):
        if w_max[i] >= SHOULDER_FRAC * w_body_max:
            shoulder_idx = i
            break

    v_full = cum[shoulder_idx]
    if v_full <= 0:
        raise HTTPException(status_code=422, detail="Volumen konnte nicht bestimmt werden.")

    scale = full_volume_cl / v_full                # cl pro relativer Volumeneinheit
    cl = cum * scale

    # auf OUTPUT_POINTS Stuetzpunkte ausduennen
    pick = np.linspace(0, NUM_BINS - 1, OUTPUT_POINTS).astype(int)
    curve = [
        {"h_pct": round(float(idx) / (NUM_BINS - 1) * 100.0, 2), "cl": round(float(cl[idx]), 2)}
        for idx in pick
    ]
    # Monotonie sicherstellen (Rundung/Glaettung kann minimale Ausreisser erzeugen)
    for j in range(1, len(curve)):
        if curve[j]["cl"] < curve[j - 1]["cl"]:
            curve[j]["cl"] = curve[j - 1]["cl"]

    result = {
        "height_volume_curve": curve,
        "full_at_h_pct": round(shoulder_idx / (NUM_BINS - 1) * 100.0, 2),
        "method": "solid_of_revolution",
        "frames_used": len(profiles),
    }
    if len(profiles) < max(6, NUM_FRAMES // 2):
        result["warning"] = ("Wenige verwertbare Frames – Kurve ist grob. Fuer hoehere "
                             "Genauigkeit erneut filmen (langsamer, gleichmaessiger).")
    return result


# ----------------------------------------------------------------------------
# API
# ----------------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/calibrate")
async def calibrate(
    video: UploadFile = File(...),
    product_id: str = Form(...),
    full_volume_cl: float = Form(...),
    authorization: str = Header(default=""),
):
    if API_KEY and authorization != f"Bearer {API_KEY}":
        raise HTTPException(status_code=401, detail="Ungueltiger API-Key.")
    if full_volume_cl <= 0:
        raise HTTPException(status_code=422, detail="full_volume_cl muss > 0 sein.")

    data = await video.read()
    if not data:
        raise HTTPException(status_code=422, detail="Leeres Video.")

    suffix = os.path.splitext(video.filename or "")[1] or ".mp4"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(data)
        path = tmp.name

    try:
        frames = extract_frames(path, NUM_FRAMES)
        if not frames:
            raise HTTPException(status_code=422, detail="Video konnte nicht gelesen werden.")
        result = build_curve(frames, float(full_volume_cl))
        result["product_id"] = product_id
        return result
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
