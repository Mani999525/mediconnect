import asyncio
import json
import logging
import os
import time
import math
import uuid
import random


NGROK_AUTH_TOKEN = "3FCmLmi5UQ3yqm1ZabKSGKZSHlH_7m6GX7NkrZ3UBL3hDMncQ" 
NGROK_STATIC_DOMAIN = "roman-front-managing.ngrok-free.dev" 
import subprocess
import threading
import sys
try:
    import serial
    from pyngrok import ngrok
except ImportError:
    print("Installing pyngrok and pyserial...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pyngrok", "pyserial", "--break-system-packages"])
    import serial
    from pyngrok import ngrok

def start_public_tunnel(port, is_https):
    import time
    time.sleep(2)  # Wait for uvicorn to start
    try:
        print("\nStarting Public Internet Tunnel...", flush=True)
        import subprocess, os

        # Kill ALL local ngrok processes (both OS-level and pyngrok-managed)
        try:
            ngrok.kill()  # Kills pyngrok-managed ngrok daemon
        except Exception:
            pass
        try:
            if os.name == 'nt':
                subprocess.call(["taskkill", "/F", "/IM", "ngrok.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.call(["pkill", "-f", "ngrok"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        time.sleep(2)  # Wait for ngrok to fully die before reconnecting


        local_url = f"https://127.0.0.1:{port}" if is_https else f"http://127.0.0.1:{port}"

        # Open the local browser (optimized for Raspberry Pi Chromium)
        import subprocess, sys
        if sys.platform == 'linux':
            try:
                # Force Chromium to grant camera permissions and treat localhost as secure
                subprocess.Popen([
                    "chromium-browser",
                    f"--unsafely-treat-insecure-origin-as-secure={local_url}",
                    "--use-fake-ui-for-media-stream",
                    local_url
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                import webbrowser
                webbrowser.open(local_url)
        else:
            import webbrowser
            webbrowser.open(local_url)

        global NGROK_AUTH_TOKEN, NGROK_STATIC_DOMAIN

        if globals().get("NGROK_AUTH_TOKEN"):
            ngrok.set_auth_token(NGROK_AUTH_TOKEN)

            # Kill any REMOTE sessions using this token so the Pi can claim the domain
            try:
                import urllib.request
                import json as _json
                req = urllib.request.Request(
                    "https://api.ngrok.com/endpoints",
                    headers={"Authorization": f"Bearer {NGROK_AUTH_TOKEN}", "Ngrok-Version": "2"}
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    endpoints = _json.loads(resp.read())
                for ep in endpoints.get("endpoints", []):
                    try:
                        del_req = urllib.request.Request(
                            f"https://api.ngrok.com/endpoints/{ep['id']}",
                            method="DELETE",
                            headers={"Authorization": f"Bearer {NGROK_AUTH_TOKEN}", "Ngrok-Version": "2"}
                        )
                        urllib.request.urlopen(del_req, timeout=5)
                        print(f"[Ngrok] Cleared old remote session: {ep.get('public_url','?')}", flush=True)
                    except Exception:
                        pass
                time.sleep(2)  # Wait for remote session to fully clear
            except Exception as e:
                print(f"[Ngrok] Could not clear remote sessions: {e}", flush=True)

        if globals().get("NGROK_STATIC_DOMAIN"):
            try:
                # First try claiming domain exclusively
                public_url = ngrok.connect(local_url, domain=NGROK_STATIC_DOMAIN).public_url
            except Exception as e:
                if "334" in str(e) or "already online" in str(e).lower():
                    # Domain is taken by another device - use pooling to share it
                    print("[Ngrok] Domain in use, enabling load-balanced pooling...", flush=True)
                    public_url = ngrok.connect(
                        local_url,
                        domain=NGROK_STATIC_DOMAIN,
                        **{"pooling-enabled": "true"}
                    ).public_url
                else:
                    raise
        else:
            public_url = ngrok.connect(local_url).public_url

        print("\n" + "="*65, flush=True)
        print(" SUCCESS: TELEMEDICINE IS NOW LIVE ON THE INTERNET!", flush=True)
        print("="*65, flush=True)
        print("\n   -> SHARE THIS EXACT LINK WITH THE REMOTE DOCTOR:\n", flush=True)
        print(f"         {public_url}\n", flush=True)
        print("="*65, flush=True)
    except Exception as e:
        print(f"\nFailed to start public tunnel: {e}", flush=True)
        print("   -> Using local access only: http://127.0.0.1:8010", flush=True)


from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from jose import jwt
from pydantic import BaseModel

# ── LiveKit credentials ──────────────────────────────────────────────────────
LIVEKIT_API_KEY    = os.getenv("LIVEKIT_API_KEY",    "APIreYMe9cqVtwG")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET", "xjmYmIGvgQrKiriXIU0HOnQW1wk545Xt6eAoyd59kkR")
LIVEKIT_URL        = os.getenv("LIVEKIT_URL",        "wss://telemedicine-xay9yqez.livekit.cloud")

app = FastAPI()

# ── In-memory state ──────────────────────────────────────────────────────────
sessions: Dict[str, dict] = {}
prescriptions: Dict[str, List[dict]] = {}
questionnaires: Dict[str, dict] = {}
questionnaire_answers: Dict[str, List[dict]] = {}
vitals_profile: Dict[str, str] = {}   # room → profile name
waiting_room: Dict[str, List[dict]] = {} # room → [{id, name, details}]
admitted: Dict[str, bool] = {}           # request_id → bool

# ── Pydantic models ──────────────────────────────────────────────────────────
class JoinRequest(BaseModel):
    room: str
    name: str
    details: str = ""
    is_host: bool = False

class AdmitRequest(BaseModel):
    room: str
    req_id: str

class TokenRequest(BaseModel):
    room: str
    identity: str
    role: str = "participant"

class PrescriptionRequest(BaseModel):
    room: str
    doctor: str
    patient_name: str
    date: str
    medications: List[dict]   # [{name, dosage, frequency, duration}]
    instructions: str = ""

class QuestionnaireRequest(BaseModel):
    room: str
    doctor: str
    questions: List[str]

class AnswerRequest(BaseModel):
    room: str
    patient: str
    answers: List[str]

class VitalsProfileRequest(BaseModel):
    room: str
    profile: str   # "normal" | "tachycardia" | "bradycardia" | "hypoxic" | "hypertensive"

class SessionRequest(BaseModel):
    room: str
    host: str


# ── Vitals simulation ────────────────────────────────────────────────────────

from collections import deque
import threading

# =========================================================
# HARDWARE SIGNAL PROCESSING CLASSES
# =========================================================
class HighPassFilter:
    def __init__(self, alpha=0.995):
        self.alpha = alpha
        self.prev_raw = self.prev_out = 0.0
    def process(self, x):
        out = self.alpha * (self.prev_out + x - self.prev_raw)
        self.prev_raw = x; self.prev_out = out
        return out

class LowPassFilter:
    def __init__(self, alpha=0.15):
        self.alpha = alpha; self.prev = 0.0
    def process(self, x):
        out = self.alpha * x + (1 - self.alpha) * self.prev
        self.prev = out; return out

class DCBlocker:
    def __init__(self, alpha=0.99):
        self.alpha = alpha
        self.prev_raw = self.prev_out = 0.0
    def process(self, x):
        out = self.alpha * (self.prev_out + x - self.prev_raw)
        self.prev_raw = x; self.prev_out = out
        return out

class RPeakDetector:
    def __init__(self):
        self.adaptive_threshold = 500.0
        self.last_peak_time     = 0.0
        self.rr_buffer          = deque(maxlen=8)
        self.heart_rate         = 0.0
        self._prev = self._prev2 = 0.0

    def update(self, sample, timestamp):
        self.adaptive_threshold = (self.adaptive_threshold * 7 + abs(sample)) / 8.0
        threshold = self.adaptive_threshold * 2.0
        peak = False
        if (sample > threshold and sample > self._prev and self._prev > self._prev2
                and (timestamp - self.last_peak_time) > 0.33):
            if self.last_peak_time > 0:
                rr_ms = (timestamp - self.last_peak_time) * 1000.0
                if 333 < rr_ms < 2000:
                    self.rr_buffer.append(rr_ms)
                    if len(self.rr_buffer) >= 2:
                        recent = list(self.rr_buffer)[-5:]
                        self.heart_rate = 60000.0 / (sum(recent) / len(recent))
            self.last_peak_time = timestamp
            peak = True
        self._prev2 = self._prev; self._prev = sample
        return peak

class RespRateDetector:
    def __init__(self):
        self.last_peak_time     = 0.0
        self.resp_rate          = 0.0
        self.adaptive_threshold = 200.0
        self._prev = self._prev2 = 0.0
        self.interval_buffer    = deque(maxlen=5)

    def update(self, sample, timestamp):
        self.adaptive_threshold = (self.adaptive_threshold * 15 + abs(sample)) / 16.0
        threshold = max(self.adaptive_threshold * 1.5, 100.0)
        if (sample > threshold and sample > self._prev and self._prev > self._prev2
                and (timestamp - self.last_peak_time) > 2.0):
            if self.last_peak_time > 0:
                iv = timestamp - self.last_peak_time
                if 2.0 < iv < 10.0:
                    self.interval_buffer.append(iv)
                    if len(self.interval_buffer) >= 2:
                        self.resp_rate = 60.0 / (sum(self.interval_buffer) / len(self.interval_buffer))
            self.last_peak_time = timestamp
        self._prev2 = self._prev; self._prev = sample

LATEST_HARDWARE_VITALS = {
    "ecg": 0.0, "ppg": 0.0, "hr": 0, "spo2": 0, "temp": 0.0,
    "bp_sys": 0, "bp_dia": 0, "rr": 0, "glucose": 0, "profile": "hardware"
}

def hardware_reader_thread():
    global LATEST_HARDWARE_VITALS
    ecg_hp = HighPassFilter(alpha=0.995)
    ppg_lp = LowPassFilter(alpha=0.12)
    ppg_dc = DCBlocker(alpha=0.99)
    r_peak = RPeakDetector()
    resp_det = RespRateDetector()
    
    while True:
        try:
            # Fallback for Windows/Mac testing if no ttyACM0 exists
            port_name = '/dev/ttyACM0' if os.name != 'nt' else 'COM3' 
            with serial.Serial(port_name, 115200, timeout=1) as ser:
                print(f"[Hardware] Connected to {port_name}")
                while True:
                    raw = ser.readline()
                    line = raw.decode(errors='ignore').strip()
                    if line:
                        parts = line.split(',')
                        if len(parts) >= 5:
                            now = time.time()
                            ecg_raw = float(parts[0])
                            bioz_raw = float(parts[1])
                            try: spo2_val = float(parts[2].strip())
                            except ValueError: spo2_val = 0.0
                            ir_raw = float(parts[3])
                            try: temp_val = float(parts[4].strip()) + 3.0
                            except ValueError: temp_val = 0.0
                            
                            ecg_clean = ecg_hp.process(ecg_raw)
                            ppg_clean = ppg_lp.process(ppg_dc.process(ir_raw))
                            r_peak.update(ecg_clean, now)
                            resp_det.update(bioz_raw, now)
                            
                            LATEST_HARDWARE_VITALS["ecg"] = round(ecg_clean, 2)
                            LATEST_HARDWARE_VITALS["ppg"] = round(ppg_clean, 2)
                            LATEST_HARDWARE_VITALS["hr"] = int(r_peak.heart_rate) if r_peak.heart_rate > 0 else 0
                            LATEST_HARDWARE_VITALS["spo2"] = int(spo2_val) if spo2_val > 0 else 0
                            LATEST_HARDWARE_VITALS["temp"] = round(temp_val, 1) if temp_val > 0 else 0.0
                            LATEST_HARDWARE_VITALS["rr"] = int(round(resp_det.resp_rate)) if resp_det.resp_rate > 0 else 0
                            
        except Exception as e:
            # If USB is unplugged, zero out vitals and wait
            LATEST_HARDWARE_VITALS = {
                "ecg": 0.0, "ppg": 0.0, "hr": 0, "spo2": 0, "temp": 0.0,
                "bp_sys": 0, "bp_dia": 0, "rr": 0, "glucose": 0, "profile": "hardware_offline"
            }
            time.sleep(2)

threading.Thread(target=hardware_reader_thread, daemon=True).start()

PROFILES = {
    "normal":       {"hr": (70, 85),  "spo2": (97, 100), "temp": (36.4, 37.1), "bp_sys": (112, 124), "bp_dia": (72, 82),  "rr": (14, 18), "glucose": (80, 100)},
    "tachycardia":  {"hr": (110, 140),"spo2": (95, 99),  "temp": (36.8, 37.4), "bp_sys": (130, 150), "bp_dia": (85, 98),  "rr": (18, 24), "glucose": (85, 110)},
    "bradycardia":  {"hr": (40, 58),  "spo2": (96, 99),  "temp": (36.2, 36.8), "bp_sys": (90, 108),  "bp_dia": (60, 72),  "rr": (10, 14), "glucose": (75, 95)},
    "hypoxic":      {"hr": (88, 105), "spo2": (88, 93),  "temp": (37.2, 38.0), "bp_sys": (118, 135), "bp_dia": (78, 90),  "rr": (22, 30), "glucose": (90, 120)},
    "hypertensive": {"hr": (80, 100), "spo2": (96, 99),  "temp": (36.5, 37.2), "bp_sys": (155, 185), "bp_dia": (100, 118),"rr": (16, 22), "glucose": (95, 130)},
}

def generate_vital_sample(t: float, room: str = "default") -> dict:
    # Returns REAL hardware data from the background serial reader thread.
    # If hardware is offline (USB unplugged), all values are 0.
    return LATEST_HARDWARE_VITALS.copy()


# ── HTML (single-file SPA) ───────────────────────────────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no"/>
  <title>MediConnect Telemedicine</title>
  <script src="https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js"></script>
  <style>
    :root {
      --bg-deepest: #010409; --bg-deep: #020912;
      --bg-panel: rgba(10,20,35,0.6); --glass-border: rgba(0,212,255,0.15);
      --accent1: #00d4ff; --accent2: #00e676; --danger: #ff5252;
      --text-1: #fff; --text-2: #8ab4f8; --text-3: #5f83b1;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg-deepest); color: var(--text-1); height: 100vh; display: flex; flex-direction: column; overflow: hidden; }
    input, textarea { user-select: auto; -webkit-user-select: auto; }

    /* TOASTS */
    #toastContainer { position: fixed; top: 8px; right: 8px; z-index: 9999; display: flex; flex-direction: column; gap: 6px; pointer-events: none; }
    .toast { background: rgba(20,30,45,0.95); color: #fff; padding: 8px 14px; border-radius: 8px; font-size: 11px; font-weight: 500; border-left: 4px solid var(--accent1); }
    .toast.success { border-color: var(--accent2); } .toast.danger { border-color: var(--danger); } .toast.warning { border-color: #ffab40; }

    /* TOPBAR - compact for 480px height */
    .topbar { height: 44px; background: var(--bg-deep); border-bottom: 1px solid var(--glass-border); display: flex; align-items: center; padding: 0 10px; gap: 8px; flex-shrink: 0; }
    .topbar .name { font-size: 15px; font-weight: 700; color: var(--accent1); }
    .room-pill { background: rgba(0,212,255,0.1); border: 1px solid rgba(0,212,255,0.3); color: var(--accent1); padding: 3px 8px; border-radius: 20px; font-size: 11px; font-weight: 600; }
    .role-pill { padding: 3px 8px; border-radius: 20px; font-size: 11px; font-weight: 600; border: 1px solid; }
    .role-pill.doctor { background: rgba(0,230,118,0.1); border-color: rgba(0,230,118,0.3); color: #00e676; }
    .role-pill.patient { background: rgba(255,171,64,0.1); border-color: rgba(255,171,64,0.3); color: #ffab40; }
    .session-timer { font-family: monospace; font-size: 13px; color: var(--text-2); }
    .topbar-spacer { flex: 1; }
    .conn-quality { font-size: 11px; color: var(--accent2); }

    /* MAIN LAYOUT */
    .main-body { flex: 1; display: flex; overflow: hidden; }

    /* LEFT - Charts and vitals */
    .center-stage { flex: 1; display: flex; flex-direction: column; background: var(--bg-deepest); overflow: hidden; padding: 5px 8px; }
    .section-title { font-size: 9px; font-weight: 700; color: var(--text-3); text-transform: uppercase; letter-spacing: 1px; margin-bottom: 3px; }
    .vitals-canvas-wrap { width: 100%; background: #000; border: 1px solid rgba(255,255,255,0.08); border-radius: 8px; margin-bottom: 5px; position: relative; padding: 3px; }
    .vitals-canvas-wrap canvas { width: 100%; display: block; }
    .canvas-label { position: absolute; top: 3px; left: 8px; font-size: 9px; font-weight: bold; color: rgba(255,255,255,0.35); letter-spacing: 1px; }
    .metrics-row { display: flex; gap: 5px; width: 100%; margin-top: 5px; }
    .metric-card { flex: 1; background: var(--bg-panel); border: 1px solid var(--glass-border); border-radius: 10px; padding: 8px 4px; display: flex; flex-direction: column; align-items: center; }
    .m-val { font-size: 24px; font-weight: 800; font-family: monospace; }
    .m-unit { font-size: 8px; color: var(--text-3); margin-top: 2px; font-weight: bold; text-align: center; }

    /* RIGHT SIDEBAR */
    .sidebar { width: 255px; display: flex; flex-direction: column; background: var(--bg-deep); border-left: 1px solid var(--glass-border); flex-shrink: 0; overflow: hidden; }
    .video-section { height: 170px; overflow: hidden; padding: 5px; border-bottom: 1px solid var(--glass-border); flex-shrink: 0; }
    .grid-container { display: flex; flex-direction: column; gap: 5px; height: 100%; }
    .participant-tile { position: relative; width: 100%; flex: 1; background: #111; border-radius: 8px; overflow: hidden; border: 1px solid var(--glass-border); cursor: pointer; }
    .participant-tile video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; z-index: 2; }
    .tile-avatar { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; background: rgba(20,30,45,0.9); z-index: 1; }
    .tile-avatar .initials { width: 44px; height: 44px; border-radius: 50%; background: linear-gradient(135deg, #1e3c72, #2a5298); display: flex; align-items: center; justify-content: center; font-size: 18px; font-weight: bold; }
    .tile-avatar .av-name { margin-top: 5px; font-size: 10px; color: #ccc; }
    .tile-label { position: absolute; bottom: 3px; left: 3px; right: 3px; background: rgba(0,0,0,0.75); padding: 2px 6px; border-radius: 6px; font-size: 9px; z-index: 3; display: flex; justify-content: space-between; align-items: center; }

    /* TABS */
    .tabs-nav { display: flex; border-bottom: 1px solid var(--glass-border); flex-shrink: 0; }
    .tab-btn { flex: 1; background: transparent; border: none; color: var(--text-3); padding: 7px 0; font-size: 11px; font-weight: 700; cursor: pointer; border-bottom: 2px solid transparent; }
    .tab-btn.active { color: var(--accent1); border-bottom-color: var(--accent1); }
    .tab-pane { display: none; flex: 1; overflow-y: auto; padding: 8px; font-size: 11px; }
    .tab-pane.active { display: flex; flex-direction: column; }

    /* TOOLBAR */
    .toolbar { display: flex; justify-content: center; gap: 8px; padding: 7px 8px; border-top: 1px solid var(--glass-border); flex-shrink: 0; }
    .tb-btn { background: var(--bg-panel); color: #fff; border: 1px solid rgba(255,255,255,0.15); padding: 7px 12px; border-radius: 8px; font-size: 12px; font-weight: 700; cursor: pointer; }
    .tb-leave { background: rgba(255,82,82,0.1); border-color: rgba(255,82,82,0.3); color: #ff5252; }

    /* LANDING */
    #landing { position: fixed; inset: 0; background: var(--bg-deepest); display: flex; align-items: center; justify-content: center; z-index: 1000; }
    .join-card { background: var(--bg-deep); padding: 28px; border-radius: 16px; border: 1px solid var(--glass-border); width: 90%; max-width: 380px; }
    .rx-field { margin-bottom: 10px; }
    .rx-field label { display: block; font-size: 10px; color: var(--text-2); margin-bottom: 4px; text-transform: uppercase; }
    input, textarea { width: 100%; background: rgba(0,0,0,0.3); border: 1px solid rgba(255,255,255,0.1); color: #fff; padding: 9px; border-radius: 6px; font-family: inherit; font-size: 12px; outline: none; }
    input:focus { border-color: var(--accent1); }
    .btn-primary { width: 100%; background: var(--accent1); color: #000; font-weight: bold; padding: 11px; border-radius: 8px; border: none; cursor: pointer; font-size: 13px; }

    /* MISC */
    .rx-card { background: var(--bg-panel); border: 1px solid var(--glass-border); border-radius: 8px; padding: 10px; }
    .doctor-only { display: none; } .patient-only { display: none; }
    .chat-messages { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 5px; }
    .chat-msg { padding: 5px 9px; border-radius: 9px; max-width: 85%; font-size: 11px; line-height: 1.4; }
    .chat-msg.mine { background: rgba(0,212,255,0.2); align-self: flex-end; }
    .chat-msg.other { background: rgba(255,255,255,0.05); align-self: flex-start; border: 1px solid rgba(255,255,255,0.05); }
    .chat-msg .sender { font-size: 9px; color: var(--text-3); margin-bottom: 2px; font-weight: bold; }
    #max-video-view { display: none; position: absolute; inset: 0; background: #000; z-index: 50; flex-direction: column; }
    #max-video-container { flex: 1; display: flex; align-items: center; justify-content: center; }
    #max-video-container video { width: 100%; height: 100%; object-fit: contain; }
    .close-video-btn { position: absolute; top: 8px; right: 8px; z-index: 55; background: rgba(255,82,82,0.85); color: #fff; border: none; padding: 7px 12px; border-radius: 6px; font-weight: bold; cursor: pointer; font-size: 12px; }
    .mini-vitals { position: absolute; bottom: 8px; left: 8px; z-index: 55; background: rgba(10,20,35,0.88); padding: 8px 12px; border-radius: 10px; border: 1px solid var(--glass-border); display: flex; gap: 14px; }
    .mini-vitals div { display: flex; flex-direction: column; align-items: center; }
    .mini-vitals span { font-size: 8px; color: var(--text-3); }
    .mini-vitals b { font-size: 15px; font-family: monospace; }
    #waitingAlert { display:none; background:#ffab40; color:#000; text-align:center; padding:5px; font-weight:bold; cursor:pointer; font-size:11px; flex-shrink:0; }
  </style>
</head>
<body>

  <!-- LANDING -->
  <div id="landing">
    <div class="join-card">
      <div style="text-align:center; margin-bottom:18px;">
        <div style="font-size:20px; font-weight:700; color:var(--accent1);">MediConnect</div>
        <div style="font-size:11px; color:var(--text-3); margin-top:3px;">Secure Telemedicine Portal</div>
      </div>
      <div class="rx-field"><label>Full Name</label><input type="text" id="l-name" placeholder="Dr. Smith or John Doe" /></div>
      <div class="rx-field"><label>Room Code</label><input type="text" id="l-room" value="room-1" /></div>
      <div class="rx-field"><label>Role</label><input type="text" id="l-details" placeholder="Patient, Doctor, Caregiver..." /></div>
      <div style="margin:8px 0; font-size:10px; color:var(--text-3); text-align:center;"><i>Prefix name with "Dr." for host controls.</i></div>
      <button class="btn-primary" onclick="joinRoom()">Connect Securely</button>
      <div id="wait-msg" style="display:none; text-align:center; color:#ffab40; margin-top:12px; padding:10px; background:rgba(255,171,64,0.1); border-radius:8px; border:1px solid rgba(255,171,64,0.3);">
        <b style="font-size:13px;">Waiting for Physician...</b><br>
        <span style="font-size:11px; color:var(--text-2);">You will be admitted shortly.</span>
      </div>
    </div>
  </div>

  <!-- APP -->
  <div id="app" style="display:none; flex:1; flex-direction:column; overflow:hidden;">
    <div id="waitingAlert" onclick="switchTab('room')">! PATIENT IN WAITING ROOM - TAP TO ADMIT</div>

    <!-- TOPBAR -->
    <div class="topbar">
      <div class="name">MediConnect</div>
      <div class="room-pill" id="roomPill">Room: --</div>
      <div class="role-pill" id="rolePill">Patient</div>
      <div class="session-timer" id="sessionTimer">00:00</div>
      <div class="topbar-spacer"></div>
      <div class="conn-quality" id="netStatus">Connected</div>
    </div>

    <!-- MAIN BODY -->
    <div class="main-body">

      <!-- CENTER - Charts -->
      <div class="center-stage">
        <div id="vitals-view" style="display:flex; flex-direction:column; flex:1; overflow:hidden;">

          <div class="section-title">ECG WAVEFORM</div>
          <div class="vitals-canvas-wrap">
            <canvas id="ecgCanvas" width="600" height="88"></canvas>
            <div class="canvas-label">ECG</div>
          </div>

          <div class="section-title">PPG / PULSE</div>
          <div class="vitals-canvas-wrap">
            <canvas id="ppgCanvas" width="600" height="88"></canvas>
            <div class="canvas-label">PPG</div>
          </div>

          <div class="metrics-row">
            <div class="metric-card">
              <div class="m-val" id="vHR" style="color:#00e676">--</div>
              <div class="m-unit">Heart Rate<br>(bpm)</div>
            </div>
            <div class="metric-card">
              <div class="m-val" id="vRR" style="color:#00d4ff">--</div>
              <div class="m-unit">Resp Rate<br>(br/min)</div>
            </div>
            <div class="metric-card">
              <div class="m-val" id="vSPO2" style="color:#ffab40">--</div>
              <div class="m-unit">SpO2<br>(%)</div>
            </div>
            <div class="metric-card">
              <div class="m-val" id="vTEMP" style="color:#ff5252; font-size:18px;">--</div>
              <div class="m-unit">Temp<br>(F)</div>
            </div>
          </div>
        </div>

        <!-- Maximized video overlay -->
        <div id="max-video-view">
          <button class="close-video-btn" onclick="unpinVideo()">Close X</button>
          <div id="max-video-container"></div>
          <div class="mini-vitals">
            <div><span>HR</span><b id="mini-hr" style="color:#00e676">--</b></div>
            <div><span>RR</span><b id="mini-rr" style="color:#00d4ff">--</b></div>
            <div><span>SpO2</span><b id="mini-spo2" style="color:#ffab40">--</b></div>
          </div>
        </div>
      </div>

      <!-- RIGHT SIDEBAR -->
      <div class="sidebar">

        <!-- Video grid -->
        <div class="video-section">
          <div class="grid-container" id="gridContainer"></div>
        </div>

        <!-- Tabs -->
        <div class="tabs-nav">
          <button class="tab-btn active" onclick="switchTab('room')" id="tab-room">ROOM</button>
          <button class="tab-btn" onclick="switchTab('pad')" id="tab-pad">PAD</button>
          <button class="tab-btn" onclick="switchTab('chat')" id="tab-chat">CHAT</button>
        </div>

        <!-- Tab: Room -->
        <div class="tab-pane active" id="pane-room">
          <div class="doctor-only" style="margin-bottom:8px; background:rgba(255,171,64,0.1); border:1px solid rgba(255,171,64,0.3); border-radius:8px; padding:8px;">
            <div style="font-weight:700; color:#ffab40; margin-bottom:5px; font-size:10px;">WAITING ROOM</div>
            <div id="waitingList" style="color:var(--text-3);">No one waiting.</div>
          </div>
          <div style="font-weight:700; color:var(--text-3); margin-bottom:5px; font-size:10px;">IN SESSION (<span id="pCount">0</span>)</div>
          <div id="participantList"></div>
        </div>

        <!-- Tab: Pad -->
        <div class="tab-pane" id="pane-pad">
          <div class="doctor-only">
            <div style="font-weight:700; margin-bottom:7px; font-size:10px;">PRESCRIPTION PAD</div>
            <div class="rx-card">
              <div class="rx-field"><label>Patient Name</label><input id="rxPatient"></div>
              <div class="rx-field"><label>Date</label><input id="rxDate" type="date"></div>
              <div class="rx-field"><label>Medications</label><div id="medList"></div><button class="tb-btn" onclick="addMedRow()" style="margin-top:4px; font-size:10px; padding:5px 8px;">+ Add</button></div>
              <div class="rx-field"><label>Instructions</label><textarea id="rxInstructions" rows="2"></textarea></div>
              <button class="btn-primary" onclick="sendPrescription()" style="font-size:11px; padding:9px;">Send Prescription</button>
            </div>
          </div>
          <div class="patient-only">
            <div style="font-weight:700; margin-bottom:7px; font-size:10px;">MY PRESCRIPTIONS</div>
            <div id="patientRxList" class="rx-card"><div style="color:var(--text-3);">No prescriptions received.</div></div>
          </div>
        </div>

        <!-- Tab: Chat -->
        <div class="tab-pane" id="pane-chat" style="padding:0; display:none; flex-direction:column;">
          <div class="chat-messages" id="chatMessages" style="padding:8px; flex:1;"></div>
          <div style="display:flex; gap:6px; padding:7px; border-top:1px solid var(--glass-border);">
            <input type="text" id="chatInput" placeholder="Message..." onkeypress="if(event.key==='Enter')sendChat()" style="flex:1; font-size:11px; padding:7px;">
            <button class="btn-primary" style="width:auto; padding:0 10px; font-size:12px;" onclick="sendChat()">Send</button>
          </div>
        </div>

        <!-- Toolbar - no emojis, Pi-friendly -->
        <div class="toolbar">
          <button class="tb-btn" id="btnMic" onclick="toggleMic()" style="color:#00e676; border-color:#00e676; font-size:12px;">MIC ON</button>
          <button class="tb-btn" id="btnCam" onclick="toggleCam()" style="color:#00e676; border-color:#00e676; font-size:12px;">CAM ON</button>
          <button class="tb-btn tb-leave" onclick="leaveRoom()" style="font-size:12px;">LEAVE</button>
        </div>

      </div>
    </div>
  </div>

  <div id="toastContainer"></div>
  <div id="audioElements" style="display:none"></div>

  <script>
    // STATE
    let room = null, joining = false;
    let myIdentity = "", myRoomName = "", myRole = "patient";
    let micEnabled = false, camEnabled = false;
    let sessionTimerInterval = null, sessionStart = null;
    let participants = new Map();
    let vitalsESS = null, pinnedId = null;
    let chatUnread = 0, activeTab = "room";
    let lastReceivedRx = null, waitingRoomInterval = null;
    const ROLE_COLORS = { doctor: "#00e676", patient: "#ffab40" };

    // TABS
    function switchTab(name) {
      activeTab = name;
      document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
      document.querySelectorAll(".tab-pane").forEach(p => { p.classList.remove("active"); p.style.display="none"; });
      document.getElementById("tab-" + name).classList.add("active");
      const pane = document.getElementById("pane-" + name);
      pane.classList.add("active");
      pane.style.display = name === "chat" ? "flex" : "block";
      if (name === "chat") { chatUnread = 0; document.getElementById("tab-chat").textContent = "CHAT"; }
    }

    // TOASTS
    function toast(msg, type="info", dur=3500) {
      const c = document.getElementById("toastContainer");
      const t = document.createElement("div"); t.className = `toast ${type}`; t.textContent = msg;
      c.appendChild(t);
      setTimeout(() => { t.style.opacity="0"; t.style.transition="opacity .4s"; setTimeout(()=>t.remove(),400); }, dur);
    }

    function configureRoleUI() {
      document.querySelectorAll(".doctor-only").forEach(el => el.style.display = myRole==="doctor"?"block":"none");
      document.querySelectorAll(".patient-only").forEach(el => el.style.display = myRole!=="doctor"?"block":"none");
    }

    async function admitUser(rName, reqId) {
      try {
        await fetch('/admit', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({room:rName,req_id:reqId})});
        toast("Admitted!", "success");
      } catch(e) { toast("Failed to admit","danger"); }
    }

    // JOIN - with explicit camera permission request first
    async function joinRoom() {
      if (joining || room) { toast("Already connected.","warning"); return; }
      joining = true;

      let baseName = document.getElementById("l-name").value.trim() || "User";
      myIdentity = baseName + "-" + Math.random().toString(36).slice(2,6);
      myRoomName = document.getElementById("l-room").value.trim() || "room-1";
      const details = document.getElementById("l-details").value.trim();
      const dLower = details.toLowerCase();
      const isHost = myIdentity.toLowerCase().startsWith('dr.') || myIdentity.toLowerCase().startsWith('dr ') || dLower.includes('admin') || dLower.includes('doctor');
      myRole = isHost ? "doctor" : "patient";

      // STEP 1: Explicitly request camera+mic permissions BEFORE LiveKit
      // This is required on Raspberry Pi Chromium to trigger the permission dialog
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
        stream.getTracks().forEach(t => t.stop());
        toast("Camera and mic ready!", "success");
      } catch(e) {
        toast("Cam/Mic access failed: " + e.message, "warning");
        console.warn("Camera/Mic permission error:", e);
      }

      try {
        const reqRes = await fetch("/request-join", {
          method:"POST", headers:{"Content-Type":"application/json"},
          body:JSON.stringify({room:myRoomName, name:myIdentity, details, is_host:isHost})
        });
        const reqData = await reqRes.json();

        if (!isHost) {
          // Server auto-admits everyone in kiosk mode - no waiting needed
          // Just proceed directly to LiveKit connection
        } else {
          if (waitingRoomInterval) clearInterval(waitingRoomInterval);
          waitingRoomInterval = setInterval(async () => {
            if (!room) return;
            try {
              const r = await fetch("/waiting-room/" + myRoomName);
              const w = await r.json();
              const wl = document.getElementById("waitingList");
              const wAlert = document.getElementById("waitingAlert");
              if (wAlert) wAlert.style.display = w.length > 0 ? "block" : "none";
              if(wl) wl.innerHTML = w.map(u => `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;background:rgba(255,255,255,0.05);padding:5px;border-radius:5px;">
                <div><b style="color:#fff;font-size:10px;">${u.name}</b><br><span style="font-size:9px;color:#aaa">${u.details||''}</span></div>
                <button onclick="admitUser('${myRoomName}','${u.id}')" style="background:var(--accent2);color:#000;border:none;border-radius:4px;padding:3px 7px;font-size:10px;font-weight:bold;cursor:pointer;">Admit</button>
              </div>`).join("") || "No one waiting.";
            } catch(e){}
          }, 3000);
        }
      } catch(e) { toast("Error joining: "+e.message,"danger"); joining=false; return; }

      document.getElementById("landing").style.display = "none";
      document.getElementById("app").style.display = "flex";
      configureRoleUI();
      document.getElementById("roomPill").textContent = "Room: " + myRoomName;
      const rp = document.getElementById("rolePill");
      rp.className = `role-pill ${myRole}`; rp.textContent = myRole;
      try { document.getElementById("rxDate").valueAsDate = new Date(); } catch(e) {}

      // Fetch LiveKit Token
      let data;
      try {
        const res = await fetch("/token", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({room:myRoomName,identity:myIdentity,role:myRole})});
        data = await res.json();
      } catch(e) { toast("Token error: "+e.message,"danger"); joining=false; return; }

      room = new LivekitClient.Room({ adaptiveStream: true, dynacast: true });

      room.on(LivekitClient.RoomEvent.ParticipantConnected, p => addParticipantTile(p.identity, tryParseRole(p.metadata), false));
      room.on(LivekitClient.RoomEvent.TrackSubscribed, onTrackSubscribed);
      room.on(LivekitClient.RoomEvent.TrackUnsubscribed, onTrackUnsubscribed);
      room.on(LivekitClient.RoomEvent.ParticipantDisconnected, p => removeParticipant(p.identity));
      room.on(LivekitClient.RoomEvent.TrackMuted, (pub,p) => updateTileStatus(p.identity, pub.kind, true));
      room.on(LivekitClient.RoomEvent.TrackUnmuted, (pub,p) => updateTileStatus(p.identity, pub.kind, false));
      room.on(LivekitClient.RoomEvent.DataReceived, (payload, p) => {
        try { const msg = JSON.parse(new TextDecoder().decode(payload)); handleDataMessage(msg, p?.identity||"?"); } catch(e){}
      });
      room.on(LivekitClient.RoomEvent.Disconnected, () => { toast("Disconnected","danger"); cleanupRoom(); });

      // KEY FIX: Attach LOCAL video as soon as LiveKit publishes it
      room.on(LivekitClient.RoomEvent.LocalTrackPublished, (pub) => {
        if (pub.track && pub.track.kind === 'video') {
          attachVideo(myIdentity, pub.track);
        }
      });

      await room.connect(data.url, data.token);
      toast("Connected!", "success");

      addParticipantTile(myIdentity, myRole, true);

      try {
        await room.localParticipant.setCameraEnabled(true);
        camEnabled = true;
      } catch(e) {
        console.warn("Camera failed:", e);
        toast("Camera failed: " + e.message, "warning");
        camEnabled = false;
      }

      try {
        await room.localParticipant.setMicrophoneEnabled(true);
        micEnabled = true;
      } catch(e) {
        console.warn("Mic failed:", e);
        micEnabled = false;
      }

      syncControls();

      // Attach any already-published local video tracks
      room.localParticipant.videoTrackPublications.forEach(pub => {
        if(pub.track) attachVideo(myIdentity, pub.track);
      });
      room.remoteParticipants.forEach(p => {
        addParticipantTile(p.identity, tryParseRole(p.metadata), false);
        p.trackPublications.forEach(pub => { if(pub.track && pub.isSubscribed) onTrackSubscribed(pub.track, pub, p); });
      });

      joining = false;
      sessionStart = Date.now();
      sessionTimerInterval = setInterval(() => {
        const diff = Math.floor((Date.now()-sessionStart)/1000);
        document.getElementById("sessionTimer").textContent = String(Math.floor(diff/60)).padStart(2,'0')+":"+String(diff%60).padStart(2,'0');
      }, 1000);

      // VITALS SSE STREAM
      if (vitalsESS) vitalsESS.close();
      vitalsESS = new EventSource(`/vitals?room=${encodeURIComponent(myRoomName)}`);
      vitalsESS.onmessage = (e) => {
        try { updateVitals(JSON.parse(e.data)); } catch(err) {}
      };
      vitalsESS.onerror = () => console.warn("Vitals stream reconnecting...");
    }

    async function leaveRoom() { if(room) { await room.disconnect(); } cleanupRoom(); }
    function cleanupRoom() {
      room = null;
      document.getElementById("app").style.display = "none";
      document.getElementById("landing").style.display = "flex";
      if (sessionTimerInterval) clearInterval(sessionTimerInterval);
      if (vitalsESS) { vitalsESS.close(); vitalsESS = null; }
      if (waitingRoomInterval) clearInterval(waitingRoomInterval);
      document.getElementById("gridContainer").innerHTML = "";
      document.getElementById("participantList").innerHTML = "";
      participants.clear(); unpinVideo();
    }

    // CONTROLS
    async function toggleMic() {
      if(!room) return;
      micEnabled = !micEnabled;
      try { await room.localParticipant.setMicrophoneEnabled(micEnabled); } catch(e) { console.warn(e); }
      syncControls();
    }
    async function toggleCam() {
      if(!room) return;
      camEnabled = !camEnabled;
      try { await room.localParticipant.setCameraEnabled(camEnabled); } catch(e) { console.warn(e); }
      syncControls();
    }
    function syncControls() {
      const bM = document.getElementById("btnMic");
      const bC = document.getElementById("btnCam");
      if(bM) { bM.textContent = micEnabled?"MIC ON":"MIC OFF"; bM.style.color = micEnabled?"#00e676":"#ff5252"; bM.style.borderColor = micEnabled?"#00e676":"#ff5252"; }
      if(bC) { bC.textContent = camEnabled?"CAM ON":"CAM OFF"; bC.style.color = camEnabled?"#00e676":"#ff5252"; bC.style.borderColor = camEnabled?"#00e676":"#ff5252"; }
    }

    // PARTICIPANTS & VIDEO
    function tryParseRole(meta) { try { return JSON.parse(meta||"{}").role||"patient"; } catch(e){ return "patient"; } }
    function addParticipantTile(id, role, isMe) {
      if(participants.has(id)) return;
      participants.set(id, {id, role, isMe});
      const tile = document.createElement("div"); tile.className="participant-tile"; tile.id="tile-"+id;
      tile.innerHTML = `
        <div class="tile-avatar"><div class="initials">${(id.charAt(0)||"").toUpperCase()}</div><div class="av-name">${id}${isMe?" (You)":""}</div></div>
        <div class="tile-label">
          <div style="display:flex;align-items:center;gap:3px;"><div style="width:5px;height:5px;border-radius:50%;background:${ROLE_COLORS[role]||"#fff"}"></div><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:75px;font-size:9px;">${id}</span></div>
          <div style="display:flex;gap:3px;" id="status-${id}">
            ${isMe ?
              `<button onclick="event.stopPropagation();toggleMic()" style="background:rgba(0,0,0,0.85);border:1px solid #fff;border-radius:3px;cursor:pointer;padding:2px 5px;font-size:9px;font-weight:bold;color:#fff;" id="tile-mic-btn">MIC</button>
               <button onclick="event.stopPropagation();toggleCam()" style="background:rgba(0,0,0,0.85);border:1px solid #fff;border-radius:3px;cursor:pointer;padding:2px 5px;font-size:9px;font-weight:bold;color:#fff;" id="tile-cam-btn">CAM</button>` :
              `<span id="mic-${id}" style="color:#ff5252;display:none;background:rgba(0,0,0,0.85);padding:2px 4px;font-size:8px;font-weight:bold;border-radius:3px;">MUTED</span>
               <span id="cam-${id}" style="color:#ff5252;display:none;background:rgba(0,0,0,0.85);padding:2px 4px;font-size:8px;font-weight:bold;border-radius:3px;">NO CAM</span>`
            }
          </div>
        </div>`;
      tile.onclick = () => pinParticipant(id);
      document.getElementById("gridContainer").appendChild(tile);
      updateParticipantsList();
    }
    function removeParticipant(id) {
      if(pinnedId===id) unpinVideo();
      const t = document.getElementById("tile-"+id); if(t) t.remove();
      participants.delete(id); updateParticipantsList();
    }
    function attachVideo(id, track) {
      const tile = document.getElementById("tile-"+id); if(!tile) return;
      let vid = tile.querySelector("video");
      if(!vid) {
        vid = document.createElement("video");
        vid.autoplay = true; vid.playsInline = true; vid.muted = true;
        tile.insertBefore(vid, tile.firstChild);
      }
      track.attach(vid);
      const avatar = tile.querySelector(".tile-avatar");
      if (avatar) avatar.style.display = "none";
    }
    function attachAudio(id, track) {
      let aud = document.getElementById("audio-"+id);
      if(!aud) { aud=document.createElement("audio"); aud.id="audio-"+id; aud.autoplay=true; document.getElementById("audioElements").appendChild(aud); }
      track.attach(aud);
    }
    function onTrackSubscribed(track, pub, p) {
      addParticipantTile(p.identity, tryParseRole(p.metadata), false);
      if(track.kind==="video") attachVideo(p.identity, track);
      if(track.kind==="audio") attachAudio(p.identity, track);
    }
    function onTrackUnsubscribed(track) { track.detach(); }

    function pinParticipant(id) {
      const tile = document.getElementById("tile-"+id); if(!tile) return;
      if(pinnedId===id) { unpinVideo(); return; }
      if(pinnedId) unpinVideo();
      pinnedId = id;
      document.getElementById("max-video-container").innerHTML="";
      document.getElementById("max-video-container").appendChild(tile);
      document.getElementById("vitals-view").style.display="none";
      document.getElementById("max-video-view").style.display="flex";
    }
    function unpinVideo() {
      if(!pinnedId) return;
      const tile = document.getElementById("tile-"+pinnedId);
      if(tile) document.getElementById("gridContainer").appendChild(tile);
      pinnedId=null;
      document.getElementById("max-video-view").style.display="none";
      document.getElementById("vitals-view").style.display="flex";
    }
    function updateParticipantsList() {
      document.getElementById("pCount").textContent = participants.size;
      document.getElementById("participantList").innerHTML = Array.from(participants.values()).map(p =>
        `<div style="display:flex;justify-content:space-between;margin-bottom:4px;font-size:10px;padding:5px;background:rgba(255,255,255,0.02);border-radius:4px;">
           <span><div style="display:inline-block;width:5px;height:5px;background:${ROLE_COLORS[p.role]||"#fff"};border-radius:50%;margin-right:4px;"></div>${p.id}${p.isMe?" (You)":""}</span>
         </div>`).join("");
    }
    function updateTileStatus(id, kind, isMuted) {
      const el = document.getElementById((kind==="audio"?"mic-":"cam-")+id);
      if(el) el.style.display = isMuted?"inline-block":"none";
    }

    // DATA / CHAT
    function broadcastData(msg) {
      if(!room||!room.localParticipant) return;
      room.localParticipant.publishData(new TextEncoder().encode(JSON.stringify(msg)), {reliable:true});
    }
    function handleDataMessage(msg, from) {
      if(msg.type==="chat") {
        appendChat(from, msg.text, false);
        if(activeTab!=="chat") { chatUnread++; document.getElementById("tab-chat").textContent=`CHAT(${chatUnread})`; }
      }
      if(msg.type==="prescription") renderReceivedPrescription(msg.data);
    }
    function sendChat() {
      const i=document.getElementById("chatInput"); const txt=i.value.trim(); if(!txt)return;
      appendChat(myIdentity, txt, true); broadcastData({type:"chat",text:txt}); i.value="";
    }
    function appendChat(who, txt, isMe) {
      const div=document.createElement("div"); div.className=`chat-msg ${isMe?"mine":"other"}`;
      div.innerHTML=`<div class="sender">${who}</div><div>${txt}</div>`;
      const c=document.getElementById("chatMessages"); c.appendChild(div); c.scrollTop=c.scrollHeight;
    }

    // PRESCRIPTION
    function addMedRow() {
      const d=document.createElement("div"); d.style="display:flex;gap:4px;margin-bottom:4px;";
      d.innerHTML=`<input class="med-name" placeholder="Name" style="flex:2;font-size:10px;padding:5px;">
                   <input class="med-dosage" placeholder="Dose" style="flex:1;font-size:10px;padding:5px;">
                   <input class="med-freq" placeholder="Freq" style="flex:1;font-size:10px;padding:5px;">
                   <button style="background:#ff5252;color:#fff;border:none;border-radius:4px;padding:0 6px;cursor:pointer;" onclick="this.parentElement.remove()">X</button>`;
      document.getElementById("medList").appendChild(d);
    }
    function generatePDF(rx) {
      if(!rx) return;
      const iframe=document.createElement('iframe'); iframe.style.display='none'; document.body.appendChild(iframe);
      const doc=iframe.contentWindow.document; doc.open();
      doc.write(`<html><head><title>Prescription</title><style>body{font-family:sans-serif;padding:40px;}table{width:100%;border-collapse:collapse;margin-top:20px;}th,td{border:1px solid #ccc;padding:10px;}h2{color:#0056b3;}</style></head><body>
        <h2>MediConnect Prescription</h2><p><b>Doctor:</b> ${rx.doctor}</p><p><b>Patient:</b> ${rx.patient_name}</p><p><b>Date:</b> ${rx.date}</p>
        <table><tr><th>Medication</th><th>Dosage</th><th>Frequency</th></tr>
        ${rx.medications.map(m=>`<tr><td>${m.name}</td><td>${m.dosage}</td><td>${m.frequency}</td></tr>`).join('')}
        </table>${rx.instructions?`<p><b>Instructions:</b> ${rx.instructions}</p>`:''}
      </body></html>`);
      doc.close();
      setTimeout(()=>{iframe.contentWindow.focus();iframe.contentWindow.print();setTimeout(()=>document.body.removeChild(iframe),1000);},500);
    }
    async function sendPrescription() {
      const meds=[...document.querySelectorAll("#medList div")].map(r=>({name:r.querySelector(".med-name").value,dosage:r.querySelector(".med-dosage").value,frequency:r.querySelector(".med-freq").value})).filter(m=>m.name.trim());
      if(!meds.length) return toast("Add medication.","warning");
      const rx={room:myRoomName,doctor:myIdentity,patient_name:document.getElementById("rxPatient").value||"Patient",date:document.getElementById("rxDate").value,medications:meds,instructions:document.getElementById("rxInstructions").value};
      await fetch("/prescription",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(rx)});
      broadcastData({type:"prescription",data:rx}); toast("Sent!","success"); generatePDF(rx);
    }
    function renderReceivedPrescription(rx) {
      lastReceivedRx=rx;
      const d=document.getElementById("patientRxList");
      let h=`<div style="background:var(--bg-panel);padding:9px;border-radius:6px;border-left:3px solid var(--accent1);margin-top:7px;"><div style="font-size:9px;color:var(--text-2);margin-bottom:5px;">From: ${rx.doctor} | ${rx.date}</div>`;
      rx.medications.forEach(m=>h+=`<div style="font-size:10px;"><b>${m.name}</b> - ${m.dosage} (${m.frequency})</div>`);
      if(rx.instructions) h+=`<div style="margin-top:5px;font-size:9px;color:var(--text-3);"><i>"${rx.instructions}"</i></div>`;
      h+=`<button class="btn-primary" style="margin-top:7px;padding:5px;font-size:10px;" onclick="generatePDF(lastReceivedRx)">Download PDF</button></div>`;
      if(d.innerHTML.includes("No prescriptions")) d.innerHTML=h; else d.innerHTML=h+d.innerHTML;
      if(activeTab!=="pad") switchTab("pad");
    }

    // VITALS - auto-scaling canvas for real ADC hardware data
    const ecgCtx = document.getElementById("ecgCanvas").getContext("2d");
    const ppgCtx = document.getElementById("ppgCanvas").getContext("2d");
    const ecgData = [], ppgData = [];
    const MAX_POINTS = 150;

    function drawWave(ctx, data, color) {
      const W = ctx.canvas.width, H = ctx.canvas.height;
      ctx.clearRect(0,0,W,H);
      // Always draw a center baseline
      ctx.beginPath(); ctx.strokeStyle = "rgba(255,255,255,0.08)"; ctx.lineWidth = 1;
      ctx.moveTo(0, H/2); ctx.lineTo(W, H/2); ctx.stroke();
      if (data.length < 2) return;
      let minV = Math.min(...data), maxV = Math.max(...data);
      const range = maxV - minV;
      if(range < 0.001) { minV -= 1; maxV += 1; }
      const pMin = minV - range*0.12, pMax = maxV + range*0.12;
      ctx.beginPath(); ctx.strokeStyle = color; ctx.lineWidth = 2;
      ctx.shadowBlur = 6; ctx.shadowColor = color;
      for (let i=0; i<data.length; i++) {
        const x = (i/MAX_POINTS)*W;
        const y = H - ((data[i]-pMin)/(pMax-pMin))*H;
        if(i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
      }
      ctx.stroke();
    }

    function updateVitals(v) {
      if(v.ecg !== undefined) { ecgData.push(v.ecg); if(ecgData.length>MAX_POINTS) ecgData.shift(); drawWave(ecgCtx,ecgData,"#00e676"); }
      if(v.ppg !== undefined) { ppgData.push(v.ppg); if(ppgData.length>MAX_POINTS) ppgData.shift(); drawWave(ppgCtx,ppgData,"#00d4ff"); }
      if(v.hr  !== undefined) document.getElementById("vHR").textContent   = v.hr   > 0 ? v.hr   : "--";
      if(v.rr  !== undefined) document.getElementById("vRR").textContent   = v.rr   > 0 ? v.rr   : "--";
      if(v.spo2!== undefined) document.getElementById("vSPO2").textContent = v.spo2 > 0 ? v.spo2 : "--";
      if(v.temp!== undefined) document.getElementById("vTEMP").textContent = v.temp > 0 ? v.temp : "--";
      const mh=document.getElementById("mini-hr");   if(mh) mh.textContent  = v.hr>0?v.hr:"--";
      const mr=document.getElementById("mini-rr");   if(mr) mr.textContent  = v.rr>0?v.rr:"--";
      const ms=document.getElementById("mini-spo2"); if(ms) ms.textContent  = v.spo2>0?v.spo2:"--";
    }
  </script>
</body>
</html>
"""


# ── Routes ───────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def home():
    return HTML


@app.get("/health")
async def health():
    return {
        "ok": True,
        "livekit_url": LIVEKIT_URL,
        "api_key_set":    "PASTE" not in LIVEKIT_API_KEY,
        "api_secret_set": "PASTE" not in LIVEKIT_API_SECRET,
    }


@app.get("/vitals")
async def vitals(room: str = "default"):
    """Server-Sent Events stream of simulated patient vitals."""
    async def event_generator():
        while True:
            sample = generate_vital_sample(time.time(), room)
            yield f"data: {json.dumps(sample)}\n\n"
            await asyncio.sleep(0.08)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@app.post("/vitals/profile")
async def set_vitals_profile(req: VitalsProfileRequest):
    if req.profile not in PROFILES:
        raise HTTPException(status_code=400, detail=f"Unknown profile. Choose from: {list(PROFILES.keys())}")
    vitals_profile[req.room] = req.profile
    return {"ok": True, "room": req.room, "profile": req.profile}


@app.post("/request-join")
async def request_join(req: JoinRequest):
    import os
    req_id = os.urandom(8).hex()
    # AUTO-ADMIT everyone immediately — kiosk mode.
    # The doctor joins via the ngrok link; the patient is at the physical kiosk.
    # No need to make anyone wait at the door.
    admitted[req_id] = True
    if not req.is_host:
        # Still log to waiting room so doctor can see who joined
        if req.room not in waiting_room:
            waiting_room[req.room] = []
        waiting_room[req.room].append({"id": req_id, "name": req.name, "details": req.details})
    return {"id": req_id}


@app.get("/join-status/{req_id}")
async def join_status(req_id: str):
    return {"admitted": admitted.get(req_id, False)}


@app.get("/waiting-room/{room}")
async def get_waiting_room(room: str):
    return waiting_room.get(room, [])


@app.post("/admit")
async def admit_user(req: AdmitRequest):
    admitted[req.req_id] = True
    if req.room in waiting_room:
        waiting_room[req.room] = [u for u in waiting_room[req.room] if u["id"] != req.req_id]
    return {"success": True}


@app.post("/token")
async def token(req: TokenRequest):
    """Issue a signed LiveKit JWT for the requested room + identity."""
    now = int(time.time())
    is_host = req.role == "doctor"
    claims = {
        "iss": LIVEKIT_API_KEY,
        "sub": req.identity,
        "nbf": now,
        "exp": now + 7200,
        "metadata": json.dumps({"role": req.role}),
        "video": {
            "room":            req.room,
            "roomJoin":        True,
            "canPublish":      True,
            "canSubscribe":    True,
            "canPublishData":  True,
            "roomAdmin":       is_host,
            "canUpdateOwnMetadata": True,
        },
    }
    try:
        token_str = jwt.encode(claims, LIVEKIT_API_SECRET, algorithm="HS256")
        return {"token": token_str, "url": LIVEKIT_URL}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Token error: {e}")


@app.post("/prescription")
async def save_prescription(req: PrescriptionRequest):
    if req.room not in prescriptions:
        prescriptions[req.room] = []
    entry = req.dict()
    entry["timestamp"] = time.time()
    prescriptions[req.room].append(entry)
    return {"ok": True, "id": len(prescriptions[req.room]) - 1}


@app.get("/prescription/{room}")
async def get_prescriptions(room: str):
    return {"prescriptions": prescriptions.get(room, [])}


@app.post("/questionnaire")
async def save_questionnaire(req: QuestionnaireRequest):
    questionnaires[req.room] = {
        "doctor": req.doctor,
        "questions": req.questions,
        "timestamp": time.time(),
    }
    return {"ok": True}


@app.get("/questionnaire/{room}")
async def get_questionnaire(room: str):
    return questionnaires.get(room, {"questions": []})


@app.post("/questionnaire/answers")
async def save_answers(req: AnswerRequest):
    if req.room not in questionnaire_answers:
        questionnaire_answers[req.room] = []
    questionnaire_answers[req.room].append({
        "patient": req.patient,
        "answers": req.answers,
        "timestamp": time.time(),
    })
    return {"ok": True}


@app.post("/session/start")
async def start_session(req: SessionRequest):
    sessions[req.room] = {"host": req.host, "start": time.time(), "participants": [req.host]}
    return {"ok": True, "session_id": req.room}


@app.get("/session/{room}")
async def get_session(room: str):
    s = sessions.get(room)
    if not s:
        raise HTTPException(status_code=404, detail="Session not found")
    s["duration"] = int(time.time() - s["start"])
    return s


if __name__ == "__main__":
    import uvicorn
    import socket

    HOST = "0.0.0.0"
    # Railway / Render / Fly.io all inject $PORT — fall back to 8010 locally
    PORT = int(os.getenv("PORT", 8010))

    # Resolve local LAN IP for display
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        lan_ip = "127.0.0.1"

    is_cloud = os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RENDER") or os.getenv("FLY_APP_NAME")

    # Detect local SSL certs
    cert_file = os.path.join(os.path.dirname(__file__), "cert.pem")
    key_file  = os.path.join(os.path.dirname(__file__), "key.pem")
    # Disable local SSL entirely. Chromium treats 127.0.0.1 as a Secure Context over HTTP.
    # Self-signed certs actually break Chromium's camera/mic permissions and EventSource.
    use_ssl = False

    scheme = "https" if use_ssl else "http"

    print("\n" + "="*55)
    print("  MediConnect Telemedicine Server")
    print("="*55)
    if is_cloud:
        print("  Running on CLOUD — HTTPS provided by platform")
        print(f"  PORT : {PORT}")
    else:
        print(f"  This PC       : {scheme}://localhost:{PORT}")
        print(f"  Other devices : {scheme}://{lan_ip}:{PORT}")
        if use_ssl:
            print("  SSL           : cert.pem / key.pem")
        print()
        print("  NOTE: For cross-location access deploy to Railway.")
        print("  See DEPLOY.md for instructions.")
    print("="*55 + "\n")

    if not is_cloud:
        threading.Thread(target=start_public_tunnel, args=(PORT, use_ssl), daemon=True).start()

    ssl_kwargs = {"ssl_certfile": cert_file, "ssl_keyfile": key_file} if use_ssl else {}
    uvicorn.run(app, host=HOST, port=PORT, **ssl_kwargs)