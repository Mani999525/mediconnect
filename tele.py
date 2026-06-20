import asyncio
import json
import math
import os
import random
import time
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
PROFILES = {
    "normal":       {"hr": (70, 85),  "spo2": (97, 100), "temp": (36.4, 37.1), "bp_sys": (112, 124), "bp_dia": (72, 82),  "rr": (14, 18), "glucose": (80, 100)},
    "tachycardia":  {"hr": (110, 140),"spo2": (95, 99),  "temp": (36.8, 37.4), "bp_sys": (130, 150), "bp_dia": (85, 98),  "rr": (18, 24), "glucose": (85, 110)},
    "bradycardia":  {"hr": (40, 58),  "spo2": (96, 99),  "temp": (36.2, 36.8), "bp_sys": (90, 108),  "bp_dia": (60, 72),  "rr": (10, 14), "glucose": (75, 95)},
    "hypoxic":      {"hr": (88, 105), "spo2": (88, 93),  "temp": (37.2, 38.0), "bp_sys": (118, 135), "bp_dia": (78, 90),  "rr": (22, 30), "glucose": (90, 120)},
    "hypertensive": {"hr": (80, 100), "spo2": (96, 99),  "temp": (36.5, 37.2), "bp_sys": (155, 185), "bp_dia": (100, 118),"rr": (16, 22), "glucose": (95, 130)},
}

def generate_vital_sample(t: float, room: str = "default") -> dict:
    profile_name = vitals_profile.get(room, "normal")
    p = PROFILES.get(profile_name, PROFILES["normal"])

    # ECG waveform: baseline sinusoid + QRS spikes
    ecg = 0.12 * math.sin(2 * math.pi * 0.9 * t) + random.uniform(-0.02, 0.02)
    hr_mean = sum(p["hr"]) / 2
    period = 60.0 / hr_mean
    phase = t % period
    if phase < 0.08:
        ecg += 1.1 * math.exp(-((phase - 0.04) ** 2) / 0.0008)
    elif phase < 0.15:
        ecg -= 0.25 * math.exp(-((phase - 0.12) ** 2) / 0.0005)

    # PPG waveform
    ppg_center = sum(p["spo2"]) / 2 * 0.73 + 20
    ppg = ppg_center + 10 * math.sin(2 * math.pi / period * t) + random.uniform(-1.0, 1.0)

    return {
        "ecg":    round(ecg, 3),
        "ppg":    round(ppg, 2),
        "hr":     random.randint(*p["hr"]),
        "spo2":   random.randint(*p["spo2"]),
        "temp":   round(random.uniform(*p["temp"]), 1),
        "bp_sys": random.randint(*p["bp_sys"]),
        "bp_dia": random.randint(*p["bp_dia"]),
        "rr":     random.randint(*p["rr"]),
        "glucose":random.randint(*p["glucose"]),
        "profile": profile_name,
    }


# ── HTML (single-file SPA) ───────────────────────────────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>MediConnect Telemedicine</title>
  <script src="https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js"></script>
  <style>
    :root {
      --bg-deepest: #010409;
      --bg-deep: #020912;
      --bg-panel: rgba(10, 20, 35, 0.6);
      --glass-border: rgba(0, 212, 255, 0.15);
      --glass-glow: 0 0 15px rgba(0, 212, 255, 0.05);
      --accent1: #00d4ff;
      --accent2: #00e676;
      --danger: #ff5252;
      --text-1: #ffffff;
      --text-2: #8ab4f8;
      --text-3: #5f83b1;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: var(--bg-deepest);
      color: var(--text-1);
      height: 100vh; display: flex; flex-direction: column; overflow: hidden;
      user-select: none; -webkit-user-select: none;
    }

    /* ─── SCROLLBAR & BASE ─── */
    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-track { background: transparent; }
    ::-webkit-scrollbar-thumb { background: rgba(0, 212, 255, 0.3); border-radius: 3px; }
    ::-webkit-scrollbar-thumb:hover { background: rgba(0, 212, 255, 0.6); }
    
    input, textarea { user-select: auto; -webkit-user-select: auto; }

    /* ─── TOASTS ─── */
    #toastContainer { position: fixed; top: 20px; right: 20px; z-index: 9999; display: flex; flex-direction: column; gap: 10px; pointer-events: none; }
    .toast { background: rgba(20,30,45,0.95); color: #fff; padding: 12px 20px; border-radius: 8px; font-size: 13px; font-weight: 500; border-left: 4px solid var(--accent1); box-shadow: 0 4px 12px rgba(0,0,0,0.4); backdrop-filter: blur(8px); animation: slideIn 0.3s ease; }
    .toast.success { border-color: var(--accent2); }
    .toast.danger { border-color: var(--danger); }
    .toast.warning { border-color: #ffab40; }
    @keyframes slideIn { from{transform:translateX(100%);opacity:0;} to{transform:translateX(0);opacity:1;} }

    /* ─── TOP BAR ─── */
    .topbar {
      height: 60px; background: var(--bg-deep); border-bottom: 1px solid var(--glass-border);
      display: flex; align-items: center; padding: 0 20px; gap: 15px; box-shadow: var(--glass-glow);
    }
    .topbar-logo { display: flex; align-items: center; gap: 10px; }
    .topbar-logo .icon { font-size: 24px; background: linear-gradient(135deg, #4285f4, #d96570); -webkit-background-clip: text; color: transparent; background-clip: text; }
    .topbar-logo .name { font-size: 18px; font-weight: 700; letter-spacing: 0.5px; }
    .topbar-sep { width: 1px; height: 30px; background: rgba(255,255,255,0.1); margin: 0 10px; }
    
    .room-pill { background: rgba(0, 212, 255, 0.1); border: 1px solid rgba(0, 212, 255, 0.3); color: var(--accent1); padding: 4px 12px; border-radius: 20px; font-size: 12px; font-weight: 600; }
    .role-pill { padding: 4px 12px; border-radius: 20px; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.5px; border: 1px solid; }
    .role-pill.doctor { background: rgba(0,230,118,0.1); border-color: rgba(0,230,118,0.3); color: #00e676; }
    .role-pill.patient { background: rgba(255,171,64,0.1); border-color: rgba(255,171,64,0.3); color: #ffab40; }
    
    .session-timer { font-family: monospace; font-size: 15px; color: var(--text-2); margin-left: 10px; }
    .rec-badge { display: flex; align-items: center; gap: 6px; background: rgba(255,82,82,0.1); border: 1px solid rgba(255,82,82,0.3); color: #ff5252; padding: 4px 10px; border-radius: 20px; font-size: 11px; font-weight: bold; }
    .rec-dot { width: 8px; height: 8px; background: #ff5252; border-radius: 50%; animation: blink 1s infinite; }
    @keyframes blink { 50% {opacity:0.3;} }
    .topbar-spacer { flex: 1; }
    .conn-quality { display: flex; align-items: center; gap: 8px; font-size: 11px; color: var(--accent2); }
    .conn-bars { display: flex; gap: 2px; align-items: flex-end; height: 12px; }
    .conn-bars span { width: 3px; background: var(--accent2); border-radius: 1px; }
    .conn-bars span:nth-child(1) { height: 4px; } .conn-bars span:nth-child(2) { height: 7px; } .conn-bars span:nth-child(3) { height: 10px; } .conn-bars span:nth-child(4) { height: 12px; }

    /* ─── MAIN LAYOUT ─── */
    .main-body { flex: 1; display: flex; flex-direction: row; overflow: hidden; }

    /* CENTER STAGE (VITALS / PINNED VIDEO) */
    .center-stage {
      flex: 1;
      display: flex;
      flex-direction: column;
      position: relative;
      background: var(--bg-deepest);
      overflow-y: auto;
    }

    /* RIGHT SIDEBAR */
    .sidebar {
      width: 320px;
      display: flex;
      flex-direction: column;
      background: var(--bg-deep);
      border-left: 1px solid var(--glass-border);
    }

    /* TOOLBAR (Inside Sidebar top) */
    .toolbar {
      display: flex; flex-wrap: wrap; gap: 8px; padding: 12px;
      border-bottom: 1px solid var(--glass-border); background: var(--bg-deep);
    }
    .tb-btn { flex: 1; background: var(--bg-panel); color: #fff; border: 1px solid rgba(255,255,255,0.1); padding: 8px 10px; border-radius: 8px; font-size: 11px; font-weight: 600; cursor: pointer; transition: 0.2s; min-width: 45%; }
    .tb-btn:hover { background: rgba(255,255,255,0.1); }
    .tb-btn.active-mic, .tb-btn.active-cam { background: rgba(0,230,118,0.15); border-color: rgba(0,230,118,0.3); color: #00e676; }
    .tb-leave { background: rgba(255,82,82,0.1); border-color: rgba(255,82,82,0.3); color: #ff5252; }
    .tb-leave:hover { background: rgba(255,82,82,0.2); }

    /* VIDEO SECTION */
    .video-section {
      max-height: 40%;
      overflow-y: auto;
      padding: 10px;
      border-bottom: 1px solid var(--glass-border);
      background: var(--bg-deepest);
    }
    .grid-container {
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .participant-tile {
      position: relative; width: 100%; height: 160px; background: #000; border-radius: 12px; overflow: hidden; border: 1px solid var(--glass-border); transition: 0.2s; cursor: pointer;
    }
    .participant-tile video { width: 100%; height: 100%; object-fit: cover; }
    .tile-avatar { position: absolute; inset:0; display: flex; flex-direction: column; align-items: center; justify-content: center; background: rgba(20,30,45,0.8); z-index: 1; }
    .tile-avatar .initials { width: 60px; height: 60px; border-radius: 50%; background: linear-gradient(135deg, #1e3c72, #2a5298); display: flex; align-items: center; justify-content: center; font-size: 24px; font-weight: bold; color: #fff; box-shadow: 0 4px 10px rgba(0,0,0,0.5); }
    .tile-avatar .av-name { margin-top: 10px; font-size: 12px; color: #ccc; }
    .tile-label { position: absolute; bottom: 8px; left: 8px; background: rgba(0,0,0,0.6); padding: 4px 10px; border-radius: 12px; font-size: 11px; font-weight: 500; backdrop-filter: blur(4px); z-index: 2; display: flex; align-items: center; gap: 6px; }
    .role-dot { width: 6px; height: 6px; border-radius: 50%; }

    /* TABS */
    .tabs-nav {
      display: flex; border-bottom: 1px solid var(--glass-border); background: var(--bg-deep);
    }
    .tab-btn {
      flex: 1; background: transparent; border: none; color: var(--text-3); padding: 12px 0; font-size: 12px; font-weight: 600; cursor: pointer; transition: 0.2s; border-bottom: 2px solid transparent; display: flex; flex-direction: column; align-items: center; gap: 4px;
    }
    .tab-btn:hover { color: var(--text-2); background: rgba(255,255,255,0.02); }
    .tab-btn.active { color: var(--accent1); border-bottom-color: var(--accent1); background: rgba(0,212,255,0.05); }
    .tab-icon { font-size: 16px; margin-bottom: 2px; }

    .tab-pane {
      display: none; flex: 1; overflow-y: auto; background: var(--bg-deepest); padding: 15px;
    }
    .tab-pane.active { display: flex; flex-direction: column; }

    /* VITALS & CENTER DISPLAY */
    #vitals-view {
      padding: 30px;
      display: flex; flex-direction: column; align-items: center;
      width: 100%; max-width: 1000px; margin: 0 auto;
    }
    .section-title { font-size: 12px; font-weight: 700; color: var(--text-3); text-transform: uppercase; letter-spacing: 1px; margin-bottom: 12px; width: 100%; border-bottom: 1px solid rgba(255,255,255,0.05); padding-bottom: 6px; }
    
    .vitals-canvas-wrap { width: 100%; background: #000; border: 1px solid rgba(255,255,255,0.1); border-radius: 12px; margin-bottom: 25px; position: relative; padding: 15px 0; box-shadow: inset 0 0 20px rgba(0,0,0,0.8); }
    .vitals-canvas-wrap canvas { width: 100%; display: block; max-height: 100px; }
    .canvas-label { position: absolute; top: 10px; left: 15px; font-size: 10px; font-weight: bold; color: rgba(255,255,255,0.4); letter-spacing: 1px; }

    .metrics-row { display: flex; gap: 20px; width: 100%; justify-content: center; margin-top: 20px; }
    .metric-card { flex: 1; max-width: 200px; background: var(--bg-panel); border: 1px solid var(--glass-border); border-radius: 16px; padding: 25px 20px; display: flex; flex-direction: column; align-items: center; position: relative; overflow: hidden; box-shadow: 0 4px 15px rgba(0,0,0,0.2); }
    .m-val { font-size: 42px; font-weight: 800; font-family: monospace; display: flex; align-items: baseline; justify-content: center; }
    .m-unit { font-size: 14px; color: var(--text-3); margin-top: 5px; font-weight: bold; }

    /* MAXIMIZED VIDEO */
    #max-video-view {
      display: none; position: absolute; inset: 0; background: #000; z-index: 50; flex-direction: column;
    }
    #max-video-container { flex: 1; display: flex; align-items: center; justify-content: center; }
    #max-video-container video { width: 100%; height: 100%; object-fit: contain; }
    
    .close-video-btn { position: absolute; top: 15px; right: 15px; z-index: 55; background: rgba(255,82,82,0.8); color: #fff; border: none; padding: 10px 15px; border-radius: 8px; font-weight: bold; cursor: pointer; }
    
    .mini-vitals { position: absolute; bottom: 20px; left: 20px; z-index: 55; background: rgba(10,20,35,0.8); backdrop-filter: blur(10px); padding: 15px; border-radius: 12px; border: 1px solid var(--glass-border); display: flex; gap: 20px; }
    .mini-vitals div { display: flex; flex-direction: column; align-items: center; }
    .mini-vitals span { font-size: 10px; color: var(--text-3); }
    .mini-vitals b { font-size: 18px; font-family: monospace; }

    /* FORMS & INPUTS */
    .rx-card, .q-card, .chat-input-area { background: var(--bg-panel); border: 1px solid var(--glass-border); border-radius: 12px; padding: 15px; }
    .rx-field { margin-bottom: 12px; }
    .rx-field label { display: block; font-size: 11px; color: var(--text-2); margin-bottom: 5px; text-transform: uppercase; letter-spacing: 0.5px; }
    input, textarea { width: 100%; background: rgba(0,0,0,0.3); border: 1px solid rgba(255,255,255,0.1); color: #fff; padding: 10px; border-radius: 6px; font-family: inherit; font-size: 13px; outline: none; }
    input:focus, textarea:focus { border-color: var(--accent1); background: rgba(0,212,255,0.05); }
    button.btn-primary { width: 100%; background: var(--accent1); color: #000; font-weight: bold; padding: 12px; border-radius: 8px; border: none; cursor: pointer; transition: 0.2s; }
    button.btn-primary:hover { filter: brightness(1.1); }

    .chat-messages { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; padding-bottom: 10px; }
    .chat-msg { padding: 8px 12px; border-radius: 12px; max-width: 85%; font-size: 13px; line-height: 1.4; }
    .chat-msg.mine { background: rgba(0,212,255,0.2); align-self: flex-end; border-bottom-right-radius: 2px; }
    .chat-msg.other { background: rgba(255,255,255,0.05); align-self: flex-start; border-bottom-left-radius: 2px; border: 1px solid rgba(255,255,255,0.05); }
    .chat-msg .sender { font-size: 10px; color: var(--text-3); margin-bottom: 4px; font-weight: bold; }

    /* DOCTOR / PATIENT ONLY */
    .doctor-only { display: none; }
    .patient-only { display: none; }

    /* LANDING SCREEN */
    #landing { position: fixed; inset: 0; background: var(--bg-deepest); display: flex; align-items: center; justify-content: center; z-index: 1000; }
    .join-card { background: var(--bg-deep); padding: 40px; border-radius: 20px; border: 1px solid var(--glass-border); box-shadow: 0 10px 40px rgba(0,0,0,0.5); width: 100%; max-width: 400px; }

    /* ─── RESPONSIVE MOBILE CSS ─── */
    @media (max-width: 768px) {
      .main-body { flex-direction: column; }
      .sidebar { width: 100%; flex: 1; border-left: none; }
      .video-section { max-height: 150px; border-bottom: 1px solid var(--glass-border); padding: 8px; }
      .grid-container { flex-direction: row; overflow-x: auto; gap: 8px; padding-bottom: 5px; }
      .participant-tile { width: 120px; min-width: 120px; height: 120px; }
      #vitals-view { padding: 15px; }
      .metrics-row { flex-wrap: wrap; gap: 10px; }
      .metric-card { min-width: 45%; padding: 15px 10px; }
      .m-val { font-size: 32px; }
      .toolbar { position: fixed; bottom: 0; left: 0; right: 0; z-index: 100; border-top: 1px solid var(--glass-border); border-bottom: none; }
      .tabs-nav { border-top: 1px solid var(--glass-border); }
      .center-stage { padding-bottom: 80px; } /* Space for toolbar */
    }
  </style>
</head>
<body>

  <!-- ─── LANDING SCREEN ─── -->
  <div id="landing">
    <div class="join-card">
      <div class="topbar-logo" style="justify-content:center; margin-bottom: 10px;">
        <div class="icon">⚕️</div>
        <div class="name" style="font-size: 24px;">MediConnect</div>
      </div>
      <p style="text-align:center; color:var(--text-3); font-size:13px; margin-bottom:30px;">Secure Telemedicine Portal</p>

      <div class="rx-field">
        <label>Full Name</label>
        <input type="text" id="l-name" placeholder="E.g. Dr. Smith / John Doe" />
      </div>
      <div class="rx-field">
        <label>Room Code</label>
        <input type="text" id="l-room" value="room-1" />
      </div>
      <div class="rx-field">
        <label>Role / Reason for Joining</label>
        <input type="text" id="l-details" placeholder="E.g. Patient, Daughter, Caregiver, Consultation" />
      </div>

      <div style="margin: 15px 0; font-size:11px; color:var(--text-3); text-align:center;">
        <i>Note: Providers must prefix their name with "Dr." to access host controls.</i>
      </div>

      <button class="btn-primary" onclick="joinRoom()">Connect Securely</button>

      <div id="wait-msg" style="display:none; text-align:center; color:#ffab40; margin-top:20px; padding:15px; background:rgba(255,171,64,0.1); border-radius:8px; border:1px solid rgba(255,171,64,0.3);">
        <div style="font-size:24px; margin-bottom:10px;">🕒</div>
        <b>Waiting for Physician...</b><br>
        <span style="font-size:12px; color:var(--text-2);">Please wait. You will be admitted shortly.</span>
      </div>
    </div>
  </div>

  <!-- ─── MAIN APP ─── -->
  <div id="app" style="display:none; flex:1; flex-direction:column;">
    
    <!-- Waiting Alert Banner -->
    <div id="waitingAlert" style="display:none; background:#ffab40; color:#000; text-align:center; padding:8px; font-weight:bold; cursor:pointer; font-size:13px; z-index:1000;" onclick="switchTab('room')">
      🚨 A patient has entered the Waiting Room! Click here to Admit.
    </div>
    <!-- Topbar -->
    <div class="topbar">
      <div class="topbar-logo"><div class="icon">⚕️</div><div class="name">MediConnect</div></div>
      <div class="topbar-sep"></div>
      <div class="room-pill" id="roomPill">Room: --</div>
      <div class="role-pill" id="rolePill">Patient</div>
      <div class="session-timer" id="sessionTimer">00:00</div>
      <div class="topbar-spacer"></div>
      <div class="conn-quality"><span>Connected</span><div class="conn-bars"><span></span><span></span><span></span><span></span></div></div>
    </div>

    <!-- Main Body -->
    <div class="main-body">
      
      <!-- CENTER STAGE (Vitals or Video) -->
      <div class="center-stage">
        
        <!-- Vitals View -->
        <div id="vitals-view">
          <div class="section-title">📈 ECG WAVEFORM</div>
          <div class="vitals-canvas-wrap">
            <canvas id="ecgCanvas" width="800" height="120"></canvas>
            <div class="canvas-label">ECG</div>
          </div>

          <div class="section-title">🫀 PPG / PULSE</div>
          <div class="vitals-canvas-wrap">
            <canvas id="ppgCanvas" width="800" height="100"></canvas>
            <div class="canvas-label">PPG</div>
          </div>

          <div class="metrics-row">
            <div class="metric-card">
              <div class="m-val" id="vHR" style="color:#00e676">--</div>
              <div class="m-unit">Heart Rate (bpm)</div>
            </div>
            <div class="metric-card">
              <div class="m-val" id="vRR" style="color:#00d4ff">--</div>
              <div class="m-unit">Resp Rate (br/min)</div>
            </div>
            <div class="metric-card">
              <div class="m-val" id="vBP" style="color:#ffab40; font-size:32px;">--</div>
              <div class="m-unit">Blood Pressure</div>
            </div>
          </div>
          
        </div>

        <!-- Maximized Video View -->
        <div id="max-video-view">
          <button class="close-video-btn" onclick="unpinVideo()">Close Video ✕</button>
          <div id="max-video-container"></div>
          
          <!-- Mini Vitals Overlay -->
          <div class="mini-vitals">
            <div><span>HR</span> <b id="mini-hr" style="color:#00e676">--</b></div>
            <div><span>RR</span> <b id="mini-rr" style="color:#00d4ff">--</b></div>
            <div><span>BP</span> <b id="mini-bp" style="color:#ffab40">--</b></div>
          </div>
        </div>
        
      </div>

      <!-- RIGHT SIDEBAR -->
      <div class="sidebar">
        
        <!-- Video Grid -->
        <div class="video-section">
          <div class="grid-container" id="gridContainer"></div>
        </div>
        
        <!-- Tabs Nav -->
        <div class="tabs-nav">
          <button class="tab-btn active" onclick="switchTab('room')" id="tab-room"><span class="tab-icon">👥</span>Room</button>
          <button class="tab-btn" onclick="switchTab('pad')" id="tab-pad"><span class="tab-icon">📋</span>Pad</button>
          <button class="tab-btn" onclick="switchTab('chat')" id="tab-chat"><span class="tab-icon">💬</span>Chat</button>
        </div>
        
        <!-- Tab: Room -->
        <div class="tab-pane active" id="pane-room">
          <div class="doctor-only" style="margin-bottom:15px; background:rgba(255,171,64,0.1); border:1px solid rgba(255,171,64,0.3); border-radius:10px; padding:10px;">
            <div class="section-title" style="color:#ffab40;">🕒 Waiting Room</div>
            <div id="waitingList" style="font-size:12px; color:var(--text-3);">No one waiting.</div>
          </div>
          <div class="section-title">👥 In Session (<span id="pCount">0</span>)</div>
          <div id="participantList" style="margin-bottom:20px;"></div>
        </div>
        
        <!-- Tab: Pad -->
        <div class="tab-pane" id="pane-pad">
          <div class="doctor-only">
            <div class="section-title">💊 Prescription Pad</div>
            <div class="rx-card">
              <div class="rx-field"><label>Patient Name</label><input id="rxPatient"></div>
              <div class="rx-field"><label>Date</label><input id="rxDate" type="date"></div>
              <div class="rx-field"><label>Medications</label><div id="medList"></div><button class="tb-btn" onclick="addMedRow()" style="margin-top:5px">+ Add</button></div>
              <div class="rx-field"><label>Instructions</label><textarea id="rxInstructions"></textarea></div>
              <button class="btn-primary" onclick="sendPrescription()">📤 Send Prescription</button>
            </div>
          </div>
          <div class="patient-only">
            <div class="section-title">💊 My Prescriptions</div>
            <div id="patientRxList" class="rx-card"><div style="color:var(--text-3);font-size:12px;">No prescriptions received.</div></div>
          </div>
        </div>
        
        <!-- Tab: Chat -->
        <div class="tab-pane" id="pane-chat" style="padding:0; display:none; flex-direction:column;">
          <div class="chat-messages" id="chatMessages" style="padding:15px;"></div>
          <div class="chat-input-area" style="border-radius:0; border-top:1px solid var(--glass-border); border-left:none; border-right:none; border-bottom:none; display:flex; gap:10px;">
            <input type="text" id="chatInput" placeholder="Message..." onkeypress="if(event.key==='Enter') sendChat()">
            <button class="btn-primary" style="width:auto; padding:0 15px;" onclick="sendChat()">➤</button>
          </div>
        </div>

        <!-- Toolbar (Bottom on desktop) -->
        <div class="toolbar" style="margin-top:auto; border-top:1px solid var(--glass-border); border-bottom:none; display:flex; justify-content:center; gap:15px; padding:15px;">
          <button class="tb-btn active-mic" id="btnMic" onclick="toggleMic()" style="display:flex; flex-direction:column; align-items:center; gap:4px; border-radius:12px; padding:10px; flex:none; width:65px;">
            <span style="font-size:20px" id="iconMic">🎤</span><span style="font-size:10px">Mute</span>
          </button>
          <button class="tb-btn active-cam" id="btnCam" onclick="toggleCam()" style="display:flex; flex-direction:column; align-items:center; gap:4px; border-radius:12px; padding:10px; flex:none; width:65px;">
            <span style="font-size:20px" id="iconCam">📷</span><span style="font-size:10px">Stop Video</span>
          </button>
          <button class="tb-btn tb-leave" onclick="leaveRoom()" style="display:flex; flex-direction:column; align-items:center; justify-content:center; border-radius:12px; padding:10px; flex:none; width:65px; font-weight:bold;">
            <span style="font-size:16px">End</span>
          </button>
        </div>
        
      </div>
    </div>
  </div>

  <div id="toastContainer"></div>

  <!-- ─── AUDIO ELEMENTS ─── -->
  <div id="audioElements" style="display:none"></div>

  <script>
    // PRIVACY MEASURES
    document.addEventListener('contextmenu', e => e.preventDefault());
    document.addEventListener('copy', e => {
      e.preventDefault();
      toast("Copying is disabled for patient privacy.", "warning");
    });

    // STATE
    let room = null;
    let joining = false;
    let myIdentity = "";
    let myRoomName = "";
    let myRole = "patient";
    let micEnabled = false;
    let camEnabled = false;
    let screenEnabled = false;
    let sessionTimerInterval = null;
    let sessionStart = null;
    let participants = new Map();
    let vitalsESS = null;
    let pinnedId = null;
    let chatUnread = 0;
    let activeTab = "room";
    
    let lastReceivedRx = null;

    const ROLE_COLORS = { doctor: "#00e676", patient: "#ffab40", admin: "#ff5252" };

    
    async function admitUser(rName, reqId) {
      try {
        await fetch('/admit', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({room:rName, req_id:reqId})});
        toast("Participant admitted!", "success");
      } catch(e) { toast("Failed to admit", "danger"); }
    }

    
    
    // TABS
    function switchTab(name) {
      if (activeTab === name) {
        // Toggle close
        document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
        document.querySelectorAll(".tab-pane").forEach(p => { p.classList.remove("active"); p.style.display="none"; });
        activeTab = null;
        return;
      }
      activeTab = name;
      document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
      document.querySelectorAll(".tab-pane").forEach(p => { p.classList.remove("active"); p.style.display="none"; });
      document.getElementById("tab-" + name).classList.add("active");
      const pane = document.getElementById("pane-" + name);
      pane.classList.add("active");
      pane.style.display = name === "chat" ? "flex" : "block";
      if (name === "chat") { chatUnread = 0; updateTabLabel("chat","💬","Chat"); }
    }
    function updateTabLabel(tab, icon, label, badge) {
      const btn = document.getElementById("tab-" + tab);
      btn.innerHTML = `<span class="tab-icon">${icon}</span>${label}${badge ? `<span style="background:var(--danger);border-radius:9px;padding:1px 5px;font-size:9px;margin-left:3px;color:#fff">${badge}</span>` : ""}`;
    }

    // TOASTS
    function toast(msg, type="info", duration=3500) {
      const c = document.getElementById("toastContainer");
      const t = document.createElement("div"); t.className = `toast ${type}`; t.textContent = msg;
      c.appendChild(t);
      setTimeout(() => { t.style.opacity="0"; t.style.transition="opacity .4s"; setTimeout(()=>t.remove(),400); }, duration);
    }

    // UI CONFIG
    function configureRoleUI() {
      document.querySelectorAll(".doctor-only").forEach(el => el.style.display = (myRole === "doctor" ? "block" : "none"));
      document.querySelectorAll(".patient-only").forEach(el => el.style.display = (myRole !== "doctor" ? "block" : "none"));
    }

    // JOIN
    let waitingRoomInterval = null;
    async function joinRoom() {
      if (joining || room) { toast("Already connected.", "warning"); return; }
      joining = true;
      
      let baseName = document.getElementById("l-name").value.trim() || "User";
      myIdentity = baseName + "-" + Math.random().toString(36).slice(2,6);
      myRoomName = document.getElementById("l-room").value.trim() || "room-1";
      const details = document.getElementById("l-details").value.trim();
      
      const dLower = details.toLowerCase();
      const isHost = myIdentity.toLowerCase().startsWith('dr.') || myIdentity.toLowerCase().startsWith('dr ') || dLower.includes('admin') || dLower.includes('expert') || dLower.includes('doctor');
      myRole = isHost ? "doctor" : "patient";

      try {
        const reqRes = await fetch("/request-join", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ room: myRoomName, name: myIdentity, details, is_host: isHost })
        });
        const reqData = await reqRes.json();

        if (!isHost) {
          document.getElementById("wait-msg").style.display = "block";
          while(true) {
            await new Promise(r => setTimeout(r, 2000));
            const sRes = await fetch("/join-status/" + reqData.id);
            const sData = await sRes.json();
            if (sData.admitted) break;
          }
          document.getElementById("wait-msg").style.display = "none";
        } else {
          // Doctor polls waiting room
          if (waitingRoomInterval) clearInterval(waitingRoomInterval);
          waitingRoomInterval = setInterval(async () => {
            if (!room) return;
            try {
              const r = await fetch("/waiting-room/" + myRoomName);
              const w = await r.json();
              const wl = document.getElementById("waitingList");
              const wAlert = document.getElementById("waitingAlert");
              if (wAlert) wAlert.style.display = (w.length > 0) ? "block" : "none";
              if(wl) {
                wl.innerHTML = w.map(u => `<div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:5px; background:rgba(255,255,255,0.05); padding:8px; border-radius:6px;">
                  <div><b style="color:#fff">${u.name}</b><br><span style="font-size:10px; color:#aaa">${u.details||'No details'}</span></div>
                  <button onclick="admitUser('${myRoomName}', '${u.id}')" class="tb-btn" style="background:var(--accent2); color:#000; padding:4px 8px; min-width:auto;">Admit</button>
                </div>`).join("") || "No one is waiting.";
              }
            } catch(e) {}
          }, 3000);
        }
      } catch(e) {
        toast("Error joining: " + e.message, "danger");
        joining = false; return;
      }

      // Hide landing
      document.getElementById("landing").style.display = "none";
      document.getElementById("app").style.display = "flex";
      configureRoleUI();

      document.getElementById("roomPill").textContent = "Room: " + myRoomName;
      const rp = document.getElementById("rolePill");
      rp.className = `role-pill ${myRole}`;
      rp.textContent = myRole;
      document.getElementById("rxDate").valueAsDate = new Date();

      // Fetch Token
      let data;
      try {
        const res = await fetch("/token", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ room: myRoomName, identity: myIdentity, role: myRole }) });
        data = await res.json();
      } catch (e) { toast("Token error: " + e.message, "danger"); joining = false; return; }

      room = new LivekitClient.Room({ adaptiveStream: true, dynacast: true });
      room.on(LivekitClient.RoomEvent.ParticipantConnected, p => addParticipantTile(p.identity, tryParseRole(p.metadata), false));
      room.on(LivekitClient.RoomEvent.TrackSubscribed, onTrackSubscribed);
      room.on(LivekitClient.RoomEvent.TrackUnsubscribed, onTrackUnsubscribed);
      room.on(LivekitClient.RoomEvent.ParticipantDisconnected, p => removeParticipant(p.identity));
      room.on(LivekitClient.RoomEvent.TrackMuted, (pub, p) => updateTileStatus(p.identity, pub.kind, true));
      room.on(LivekitClient.RoomEvent.TrackUnmuted, (pub, p) => updateTileStatus(p.identity, pub.kind, false));
      room.on(LivekitClient.RoomEvent.DataReceived, (payload, p) => {
        try { const msg = JSON.parse(new TextDecoder().decode(payload)); handleDataMessage(msg, p?.identity||"?"); } catch(e){}
      });
      room.on(LivekitClient.RoomEvent.Disconnected, () => { toast("Disconnected", "danger"); cleanupRoom(); });

      await room.connect(data.url, data.token);
      toast(`🔗 Connected`, "success");

      addParticipantTile(myIdentity, myRole, true);
      await room.localParticipant.setCameraEnabled(true);
      await room.localParticipant.setMicrophoneEnabled(true);
      micEnabled = true; camEnabled = true; syncControls();

      room.localParticipant.videoTrackPublications.forEach(pub => { if(pub.track) attachVideo(myIdentity, pub.track); });
      room.remoteParticipants.forEach(p => {
        addParticipantTile(p.identity, tryParseRole(p.metadata), false);
        p.trackPublications.forEach(pub => { if(pub.track && pub.isSubscribed) onTrackSubscribed(pub.track, pub, p); });
      });

      joining = false;
      sessionStart = Date.now();
      sessionTimerInterval = setInterval(() => {
        const diff = Math.floor((Date.now() - sessionStart) / 1000);
        document.getElementById("sessionTimer").textContent = String(Math.floor(diff/60)).padStart(2,'0') + ":" + String(diff%60).padStart(2,'0');
      }, 1000);

      // EVERYONE CONNECTS TO VITALS STREAM
      if (vitalsESS) vitalsESS.close();
      vitalsESS = new EventSource(`/vitals?room=${encodeURIComponent(myRoomName)}`);
      vitalsESS.onmessage = (e) => {
        const v = JSON.parse(e.data);
        updateVitals(v);
      };
    }

    async function leaveRoom() { if(room) { await room.disconnect(); } cleanupRoom(); }
    function cleanupRoom() {
      room = null; document.getElementById("app").style.display = "none"; document.getElementById("landing").style.display = "flex";
      if (sessionTimerInterval) clearInterval(sessionTimerInterval);
      if (vitalsESS) { vitalsESS.close(); vitalsESS = null; }
      if (waitingRoomInterval) clearInterval(waitingRoomInterval);
      document.getElementById("gridContainer").innerHTML = "";
      document.getElementById("participantList").innerHTML = "";
      participants.clear(); unpinVideo();
    }

    // CONTROLS
    async function toggleMic() { if(!room)return; micEnabled = !micEnabled; await room.localParticipant.setMicrophoneEnabled(micEnabled); syncControls(); }
    async function toggleCam() { if(!room)return; camEnabled = !camEnabled; await room.localParticipant.setCameraEnabled(camEnabled); syncControls(); }
    function syncControls() {
      const bM = document.getElementById("btnMic"), bC = document.getElementById("btnCam");
      bM.className = `tb-btn ${micEnabled?"active-mic":""}`; 
      bM.innerHTML = `<span style="font-size:20px">${micEnabled?"🎤":"🔇"}</span><span style="font-size:10px">${micEnabled?"Mute":"Unmute"}</span>`;
      if (!micEnabled) bM.style.color = "#ff5252"; else bM.style.color = "#00e676";
      
      bC.className = `tb-btn ${camEnabled?"active-cam":""}`; 
      bC.innerHTML = `<span style="font-size:20px">${camEnabled?"📷":"🚫"}</span><span style="font-size:10px">${camEnabled?"Stop Video":"Start Video"}</span>`;
      if (!camEnabled) bC.style.color = "#ff5252"; else bC.style.color = "#00e676";
    }

    // VIDEOS & PINNING
    function tryParseRole(meta) { try { return JSON.parse(meta||"{}").role || "patient"; } catch(e){ return "patient"; } }
    function addParticipantTile(id, role, isMe) {
      if(participants.has(id)) return;
      participants.set(id, { id, role, isMe });
      const tile = document.createElement("div"); tile.className = "participant-tile"; tile.id = "tile-"+id;
      tile.innerHTML = `
        <div class="tile-avatar"><div class="initials">${(id.charAt(0)||"").toUpperCase()}</div><div class="av-name">${id} ${isMe?"(You)":""}</div></div>
        <div class="tile-label" style="display:flex; justify-content:space-between; width:calc(100% - 16px);">
          <div style="display:flex; align-items:center; gap:6px;"><div class="role-dot" style="background:${ROLE_COLORS[role]||"#fff"}"></div><span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:80px;">${id}</span></div>
          <div style="display:flex; gap:4px;" id="status-${id}">
             <span id="mic-${id}" style="color:#ff5252; display:none;">🔇</span>
             <span id="cam-${id}" style="color:#ff5252; display:none;">🚫</span>
          </div>
        </div>
      `;
      tile.onclick = () => pinParticipant(id);
      document.getElementById("gridContainer").appendChild(tile);
      updateParticipantsList();
    }
    function removeParticipant(id) {
      if(pinnedId === id) unpinVideo();
      const t = document.getElementById("tile-"+id); if(t) t.remove();
      participants.delete(id); updateParticipantsList();
    }
    function attachVideo(id, track) {
      const tile = document.getElementById("tile-"+id); if(!tile) return;
      let vid = tile.querySelector("video");
      if(!vid) { vid = document.createElement("video"); vid.autoplay = true; vid.playsInline = true; tile.appendChild(vid); }
      track.attach(vid);
      const avatar = tile.querySelector(".tile-avatar");
      if (avatar) avatar.style.display = "none";
    }
    function attachAudio(id, track) {
      let aud = document.getElementById("audio-"+id);
      if(!aud) { aud = document.createElement("audio"); aud.id = "audio-"+id; aud.autoplay = true; document.getElementById("audioElements").appendChild(aud); }
      track.attach(aud);
    }
    function onTrackSubscribed(track, pub, p) {
      addParticipantTile(p.identity, tryParseRole(p.metadata), false);
      if(track.kind === "video") attachVideo(p.identity, track);
      if(track.kind === "audio") attachAudio(p.identity, track);
    }
    function onTrackUnsubscribed(track, pub, p) { track.detach(); }
    
    function pinParticipant(id) {
      const tile = document.getElementById("tile-" + id); if(!tile) return;
      if (pinnedId === id) { unpinVideo(); return; }
      if (pinnedId) unpinVideo();
      
      pinnedId = id;
      const maxContainer = document.getElementById("max-video-container");
      maxContainer.innerHTML = "";
      maxContainer.appendChild(tile);
      
      document.getElementById("vitals-view").style.display = "none";
      document.getElementById("max-video-view").style.display = "flex";
    }
    function unpinVideo() {
      if (!pinnedId) return;
      const tile = document.getElementById("tile-" + pinnedId);
      if (tile) document.getElementById("gridContainer").appendChild(tile);
      pinnedId = null;
      document.getElementById("max-video-view").style.display = "none";
      document.getElementById("vitals-view").style.display = "flex";
    }

    function updateParticipantsList() {
      document.getElementById("pCount").textContent = participants.size;
      document.getElementById("participantList").innerHTML = Array.from(participants.values()).map(p => 
        `<div style="display:flex; justify-content:space-between; margin-bottom:5px; font-size:13px; padding:6px; background:rgba(255,255,255,0.02); border-radius:4px;">
           <span><div class="role-dot" style="display:inline-block; width:8px; height:8px; background:${ROLE_COLORS[p.role]||"#fff"}; margin-right:6px;"></div>${p.id} ${p.isMe?"(You)":""}</span>
         </div>`
      ).join("");
    }

    // DATA CHANNELS
    function broadcastData(msg, reliable=true) {
      if(!room || !room.localParticipant) return;
      room.localParticipant.publishData(new TextEncoder().encode(JSON.stringify(msg)), { reliable });
    }
    function handleDataMessage(msg, from) {
      if (msg.type === "vitals") updateVitals(msg.data);
      if (msg.type === "chat") {
        appendChat(from, msg.text, false);
        if (activeTab !== "chat") { chatUnread++; updateTabLabel("chat","💬","Chat", chatUnread); }
      }
      if (msg.type === "prescription") renderReceivedPrescription(msg.data);
    }

    
    function updateTileStatus(id, kind, isMuted) {
      const el = document.getElementById((kind==="audio"?"mic-":"cam-") + id);
      if (el) el.style.display = isMuted ? "inline-block" : "none";
    }

    // CHAT
    function sendChat() {
      const i = document.getElementById("chatInput"); const txt = i.value.trim(); if(!txt)return;
      appendChat(myIdentity, txt, true);
      broadcastData({ type:"chat", text:txt });
      i.value = "";
    }
    function appendChat(who, txt, isMe) {
      const div = document.createElement("div"); div.className = `chat-msg ${isMe?"mine":"other"}`;
      div.innerHTML = `<div class="sender">${who}</div><div>${txt}</div>`;
      const c = document.getElementById("chatMessages"); c.appendChild(div); c.scrollTop = c.scrollHeight;
    }

    // PRESCRIPTION & PDF
    function addMedRow() {
      const d = document.createElement("div"); d.className = "med-row"; d.style = "display:flex; gap:5px; margin-bottom:5px;";
      d.innerHTML = `<input class="med-name" placeholder="Name" style="flex:2">
                     <input class="med-dosage" placeholder="Dose" style="flex:1">
                     <input class="med-freq" placeholder="Freq" style="flex:1">
                     <button class="tb-btn tb-leave" style="min-width:auto; padding:0 8px;" onclick="this.parentElement.remove()">✕</button>`;
      document.getElementById("medList").appendChild(d);
    }
    function generatePDF(rx) {
      if (!rx) return;
      const iframe = document.createElement('iframe'); iframe.style.display = 'none'; document.body.appendChild(iframe);
      const doc = iframe.contentWindow.document; doc.open();
      doc.write(`
        <html><head><title>Prescription</title>
        <style>body{font-family:sans-serif;padding:40px;color:#333;}table{width:100%;border-collapse:collapse;margin-top:20px;}th,td{border:1px solid #ccc;padding:10px;text-align:left;}.header{text-align:center;border-bottom:2px solid #000;padding-bottom:10px;margin-bottom:30px;}h2,h3{color:#0056b3;}</style>
        </head><body>
          <div class="header"><h2>MediConnect Clinical Prescription</h2><p style="color:#666">Secure Telemedicine Platform</p></div>
          <p><b>Doctor:</b> ${rx.doctor}</p><p><b>Patient:</b> ${rx.patient_name}</p><p><b>Date:</b> ${rx.date}</p><p><b>Room:</b> ${rx.room}</p>
          <h3>Medications</h3><table><tr><th>Medication</th><th>Dosage</th><th>Frequency</th></tr>
          ${rx.medications.map(m => `<tr><td>${m.name}</td><td>${m.dosage}</td><td>${m.frequency}</td></tr>`).join('')}
          </table>
          ${rx.instructions ? `<h3>Instructions</h3><p>${rx.instructions}</p>` : ''}
          <div style="border-top:1px solid #ccc;padding-top:10px;margin-top:40px;"><p><i>Electronically generated</i></p></div>
        </body></html>
      `);
      doc.close();
      setTimeout(() => { iframe.contentWindow.focus(); iframe.contentWindow.print(); setTimeout(() => document.body.removeChild(iframe), 1000); }, 500);
    }
    async function sendPrescription() {
      const meds = [...document.querySelectorAll("#medList .med-row")].map(r => ({ name:r.querySelector(".med-name").value, dosage:r.querySelector(".med-dosage").value, frequency:r.querySelector(".med-freq").value })).filter(m => m.name.trim());
      if (!meds.length) return toast("Add medication.", "warning");
      const rx = { room: myRoomName, doctor: myIdentity, patient_name: document.getElementById("rxPatient").value || "Patient", date: document.getElementById("rxDate").value, medications: meds, instructions: document.getElementById("rxInstructions").value };
      await fetch("/prescription", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(rx) });
      broadcastData({ type:"prescription", data: rx }); toast("Sent", "success"); generatePDF(rx);
    }
    function renderReceivedPrescription(rx) {
      lastReceivedRx = rx;
      const d = document.getElementById("patientRxList");
      let h = `<div style="background:var(--bg-panel); padding:10px; border-radius:6px; border-left:3px solid var(--accent1); margin-top:10px;">
        <div style="font-size:12px;color:var(--text-2);margin-bottom:8px">From: Dr. ${rx.doctor} | Date: ${rx.date}</div>`;
      rx.medications.forEach(m => h += `<div><b>${m.name}</b> - ${m.dosage} (${m.frequency})</div>`);
      if (rx.instructions) h += `<div style="margin-top:8px; font-size:12px; color:var(--text-3)"><i>"${rx.instructions}"</i></div>`;
      h += `<button class="btn-primary" style="margin-top:10px; padding:6px;" onclick="generatePDF(lastReceivedRx)">📥 Download PDF</button></div>`;
      if(d.innerHTML.includes("No prescriptions")) d.innerHTML = h; else d.innerHTML = h + d.innerHTML;
      if(activeTab !== "pad") switchTab("pad");
    }

    // VITALS CANVAS
    const ecgCtx = document.getElementById("ecgCanvas").getContext("2d");
    const ppgCtx = document.getElementById("ppgCanvas").getContext("2d");
    
    const ecgData = [];
    const ppgData = [];
    const MAX_POINTS = 100;
    
    function drawWave(ctx, data, color) {
      const W = ctx.canvas.width, H = ctx.canvas.height;
      ctx.clearRect(0,0,W,H); ctx.beginPath(); ctx.strokeStyle = color; ctx.lineWidth = 2;
      ctx.shadowBlur = 8; ctx.shadowColor = color;
      
      if (data.length === 0) return;
      let minV = Math.min(...data), maxV = Math.max(...data);
      if(maxV - minV < 0.1) { minV -= 0.1; maxV += 0.1; }
      
      for (let i = 0; i < data.length; i++) {
        const x = (i / MAX_POINTS) * W;
        const y = H - ((data[i] - minV) / (maxV - minV)) * H;
        if (i===0) ctx.moveTo(x,y); else ctx.lineTo(x,y);
      }
      ctx.stroke();
    }
    
    function updateVitals(v) {
      if (v.ecg !== undefined) {
        ecgData.push(v.ecg);
        if (ecgData.length > MAX_POINTS) ecgData.shift();
        drawWave(ecgCtx, ecgData, "#00e676");
      }
      if (v.ppg !== undefined) {
        ppgData.push(v.ppg);
        if (ppgData.length > MAX_POINTS) ppgData.shift();
        drawWave(ppgCtx, ppgData, "#00d4ff");
      }
      document.getElementById("vHR").textContent = v.hr || "--";
      document.getElementById("vRR").textContent = v.rr || "--";
      document.getElementById("vBP").textContent = (v.bp_sys && v.bp_dia) ? (v.bp_sys + "/" + v.bp_dia) : "--";
      document.getElementById("mini-hr").textContent = v.hr || "--";
      document.getElementById("mini-rr").textContent = v.rr || "--";
      document.getElementById("mini-bp").textContent = (v.bp_sys && v.bp_dia) ? (v.bp_sys + "/" + v.bp_dia) : "--";
    }
    
    async function setProfile(p) {
      await fetch("/vitals/profile", { method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({ room:myRoomName, profile:p }) });
      toast(`Profile: ${p}`, "success");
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
    if req.is_host:
        admitted[req_id] = True
    else:
        if req.room not in waiting_room:
            waiting_room[req.room] = []
        waiting_room[req.room].append({"id": req_id, "name": req.name, "details": req.details})
        admitted[req_id] = False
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
    use_ssl   = os.path.isfile(cert_file) and os.path.isfile(key_file) and not is_cloud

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

    ssl_kwargs = {"ssl_certfile": cert_file, "ssl_keyfile": key_file} if use_ssl else {}
    uvicorn.run(app, host=HOST, port=PORT, **ssl_kwargs)
