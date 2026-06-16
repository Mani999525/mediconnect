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


# ── Pydantic models ──────────────────────────────────────────────────────────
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
  <meta charset="utf-8">
  <title>MediConnect — Telemedicine Platform</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="Premium telemedicine platform with live vitals, multi-party video, and host controls.">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&display=swap" rel="stylesheet">
  <script src="https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js"></script>
  <style>
    /* ════════════════════════════════════════════════
       DESIGN TOKENS
    ════════════════════════════════════════════════ */
    :root {
      --bg-deepest: #020912;
      --bg-deep:    #040d1a;
      --bg-mid:     #071426;
      --bg-panel:   rgba(7,20,38,0.85);
      --glass:      rgba(255,255,255,0.04);
      --glass-border: rgba(255,255,255,0.08);
      --accent:     #00d4ff;
      --accent2:    #7c3aed;
      --success:    #00e676;
      --warning:    #ffab40;
      --danger:     #ff5252;
      --doctor:     #38bdf8;
      --patient:    #fb923c;
      --specialist: #a78bfa;
      --text-1:     #e8f4ff;
      --text-2:     #8fabc7;
      --text-3:     #4a6580;
      --radius:     14px;
      --radius-sm:  8px;
      --shadow:     0 8px 32px rgba(0,0,0,0.5);
    }

    /* ════════════════════════════════════════════════
       RESET & BASE
    ════════════════════════════════════════════════ */
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    html, body { height: 100%; overflow: hidden; }
    body {
      font-family: 'Inter', sans-serif;
      background: var(--bg-deepest);
      color: var(--text-1);
      font-size: 14px;
    }
    button {
      cursor: pointer; border: none; font-family: 'Inter', sans-serif;
      font-size: 13px; font-weight: 600; transition: all .18s ease;
      border-radius: var(--radius-sm);
    }
    input, select, textarea {
      font-family: 'Inter', sans-serif; font-size: 13px;
      background: rgba(255,255,255,0.06); color: var(--text-1);
      border: 1px solid var(--glass-border); border-radius: var(--radius-sm);
      padding: 9px 12px; outline: none; transition: border .2s;
    }
    input:focus, select:focus, textarea:focus {
      border-color: var(--accent); box-shadow: 0 0 0 3px rgba(0,212,255,0.12);
    }
    select option { background: var(--bg-mid); }
    ::-webkit-scrollbar { width: 5px; height: 5px; }
    ::-webkit-scrollbar-track { background: transparent; }
    ::-webkit-scrollbar-thumb { background: var(--text-3); border-radius: 99px; }

    /* ════════════════════════════════════════════════
       LANDING SCREEN
    ════════════════════════════════════════════════ */
    #landing {
      position: fixed; inset: 0; z-index: 9999;
      background: radial-gradient(ellipse at 30% 20%, rgba(0,212,255,0.12) 0%, transparent 60%),
                  radial-gradient(ellipse at 80% 80%, rgba(124,58,237,0.15) 0%, transparent 55%),
                  var(--bg-deepest);
      display: flex; align-items: center; justify-content: center;
      transition: opacity .5s ease;
    }
    #landing.fade-out { opacity: 0; pointer-events: none; }

    .landing-card {
      background: rgba(7,20,38,0.9);
      border: 1px solid var(--glass-border);
      border-radius: 24px;
      padding: 48px 48px 40px;
      width: 420px;
      backdrop-filter: blur(24px);
      box-shadow: 0 32px 80px rgba(0,0,0,0.6), 0 0 0 1px rgba(0,212,255,0.08);
      animation: cardIn .6s cubic-bezier(.22,1,.36,1);
    }
    @keyframes cardIn {
      from { opacity:0; transform: translateY(24px) scale(0.97); }
      to   { opacity:1; transform: translateY(0) scale(1); }
    }

    .logo-wrap {
      display: flex; align-items: center; gap: 12px; margin-bottom: 8px;
    }
    .logo-icon {
      width: 48px; height: 48px; border-radius: 14px;
      background: linear-gradient(135deg, #00d4ff, #7c3aed);
      display: flex; align-items: center; justify-content: center;
      font-size: 24px; box-shadow: 0 4px 20px rgba(0,212,255,0.4);
      animation: pulse-logo 2.5s ease-in-out infinite;
    }
    @keyframes pulse-logo {
      0%,100% { box-shadow: 0 4px 20px rgba(0,212,255,0.4); }
      50%      { box-shadow: 0 4px 32px rgba(0,212,255,0.7); }
    }
    .logo-name { font-size: 24px; font-weight: 800; color: var(--text-1); }
    .logo-sub  { font-size: 12px; color: var(--text-2); margin-bottom: 36px; }

    .field-group { display: flex; flex-direction: column; gap: 12px; margin-bottom: 24px; }
    .field-label { font-size: 11px; font-weight: 600; color: var(--text-2); letter-spacing: .6px; text-transform: uppercase; margin-bottom: 4px; }
    .field-wrap  { display: flex; flex-direction: column; gap: 4px; }

    .role-grid { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 8px; }
    .role-card {
      border: 1.5px solid var(--glass-border);
      border-radius: 10px; padding: 12px 8px; text-align: center;
      cursor: pointer; transition: all .2s; background: var(--glass);
    }
    .role-card:hover { border-color: var(--accent); background: rgba(0,212,255,0.05); }
    .role-card.selected { border-color: var(--accent); background: rgba(0,212,255,0.10); box-shadow: 0 0 16px rgba(0,212,255,0.2); }
    .role-card .icon { font-size: 22px; margin-bottom: 4px; }
    .role-card .name { font-size: 11px; font-weight: 600; color: var(--text-2); }
    .role-card.selected .name { color: var(--accent); }

    .btn-join-main {
      width: 100%; padding: 14px; border-radius: 12px;
      background: linear-gradient(135deg, #00d4ff, #0099cc);
      color: #fff; font-size: 15px; font-weight: 700;
      box-shadow: 0 4px 20px rgba(0,212,255,0.35);
      transition: all .2s;
    }
    .btn-join-main:hover { transform: translateY(-1px); box-shadow: 0 8px 28px rgba(0,212,255,0.5); }
    .btn-join-main:active { transform: translateY(0); }

    .join-hint { text-align: center; margin-top: 12px; font-size: 11px; color: var(--text-3); }

    /* ════════════════════════════════════════════════
       MAIN APP LAYOUT
    ════════════════════════════════════════════════ */
    #app { display: none; height: 100vh; overflow: hidden; flex-direction: column; }
    #app.visible { display: flex; }

    /* Top bar */
    .topbar {
      background: rgba(4,13,26,0.97);
      border-bottom: 1px solid var(--glass-border);
      padding: 10px 20px;
      display: flex; align-items: center; gap: 12px;
      flex-shrink: 0; z-index: 10;
      backdrop-filter: blur(12px);
    }
    .topbar-logo { display: flex; align-items: center; gap: 8px; }
    .topbar-logo .icon { width: 32px; height: 32px; border-radius: 9px; background: linear-gradient(135deg,#00d4ff,#7c3aed); display:flex; align-items:center; justify-content:center; font-size:16px; }
    .topbar-logo .name { font-size: 15px; font-weight: 700; color: var(--text-1); }
    .topbar-sep { width: 1px; height: 24px; background: var(--glass-border); }
    .room-pill { background: rgba(0,212,255,0.1); border: 1px solid rgba(0,212,255,0.25); border-radius: 20px; padding: 4px 12px; font-size: 12px; color: var(--accent); font-weight: 600; }
    .role-pill { border-radius: 20px; padding: 4px 12px; font-size: 11px; font-weight: 700; letter-spacing: .4px; text-transform: uppercase; }
    .role-pill.doctor     { background: rgba(56,189,248,0.15); color: var(--doctor); border: 1px solid rgba(56,189,248,0.3); }
    .role-pill.patient    { background: rgba(251,146,60,0.15);  color: var(--patient); border: 1px solid rgba(251,146,60,0.3); }
    .role-pill.specialist { background: rgba(167,139,250,0.15); color: var(--specialist); border: 1px solid rgba(167,139,250,0.3); }
    .session-timer { font-size: 13px; font-weight: 600; color: var(--text-2); font-variant-numeric: tabular-nums; }
    .rec-badge { display:flex; align-items:center; gap:5px; font-size:11px; font-weight:600; color:#ff5252; }
    .rec-dot   { width:8px; height:8px; border-radius:50%; background:#ff5252; animation: blink 1s infinite; }
    @keyframes blink { 0%,100%{opacity:1} 50%{opacity:.2} }
    .topbar-spacer { flex: 1; }
    .conn-quality { display:flex; align-items:center; gap:4px; font-size:11px; color:var(--text-3); }
    .conn-bars { display:flex; align-items:flex-end; gap:2px; height:14px; }
    .conn-bars span { width:3px; border-radius:2px; background: var(--success); transition: opacity .3s; }
    .conn-bars span:nth-child(1) { height:4px; }
    .conn-bars span:nth-child(2) { height:7px; }
    .conn-bars span:nth-child(3) { height:10px; }
    .conn-bars span:nth-child(4) { height:14px; }

    /* Main body */
    .main-body { flex:1; display:grid; grid-template-columns: 1fr 360px; overflow:hidden; }

    /* ════════════════════════════════════════════════
       TOOLBAR
    ════════════════════════════════════════════════ */
    .left-col { display:flex; flex-direction:column; overflow:hidden; }
    .toolbar {
      background: rgba(4,13,26,0.95);
      border-bottom: 1px solid var(--glass-border);
      padding: 10px 16px;
      display: flex; align-items: center; gap: 8px; flex-shrink: 0;
      flex-wrap: wrap;
    }
    .tb-btn {
      display: flex; align-items: center; gap: 6px;
      padding: 9px 14px; border-radius: 10px;
      font-size: 12px; font-weight: 600; color: var(--text-1);
      background: var(--glass); border: 1px solid var(--glass-border);
    }
    .tb-btn:hover { background: rgba(255,255,255,0.08); border-color: rgba(255,255,255,0.14); }
    .tb-btn.active-mic  { background: rgba(0,230,118,0.12); border-color: rgba(0,230,118,0.3); color: var(--success); }
    .tb-btn.muted-mic   { background: rgba(255,82,82,0.12);  border-color: rgba(255,82,82,0.3);  color: var(--danger); }
    .tb-btn.active-cam  { background: rgba(0,230,118,0.12); border-color: rgba(0,230,118,0.3); color: var(--success); }
    .tb-btn.off-cam     { background: rgba(255,82,82,0.12);  border-color: rgba(255,82,82,0.3);  color: var(--danger); }
    .tb-btn.sharing     { background: rgba(124,58,237,0.2); border-color: rgba(124,58,237,0.4); color: #a78bfa; }
    .tb-btn.recording   { background: rgba(255,82,82,0.15); border-color: rgba(255,82,82,0.4); color: var(--danger); }
    .tb-leave {
      margin-left: auto; background: rgba(255,82,82,0.15); border: 1px solid rgba(255,82,82,0.35);
      color: var(--danger); padding: 9px 18px; border-radius: 10px; font-weight: 700; font-size: 12px;
    }
    .tb-leave:hover { background: rgba(255,82,82,0.3); }
    .tb-sep { width:1px; height:28px; background: var(--glass-border); margin: 0 2px; }
    .layout-sel { background: var(--glass); border: 1px solid var(--glass-border); color: var(--text-1); font-size: 12px; padding: 8px 10px; border-radius: 10px; }

    /* ════════════════════════════════════════════════
       VIDEO GRID
    ════════════════════════════════════════════════ */
    .video-section { flex:1; overflow:hidden; background: var(--bg-deepest); position: relative; }
    .grid-container {
      width:100%; height:100%; display:grid; gap:6px; padding:10px;
      background: #020912;
    }

    .participant-tile {
      position: relative; border-radius: 16px; overflow: hidden;
      background: var(--bg-mid);
      border: 2px solid transparent;
      transition: border-color .25s, box-shadow .25s;
      cursor: default;
    }
    .participant-tile.speaking {
      border-color: var(--success);
      box-shadow: 0 0 0 3px rgba(0,230,118,0.25), inset 0 0 40px rgba(0,230,118,0.04);
    }
    .participant-tile.pinned    { border-color: var(--warning); }
    .participant-tile video     { width:100%; height:100%; object-fit:cover; display:block; }
    .tile-avatar {
      width:100%; height:100%; display:flex; align-items:center; justify-content:center;
      flex-direction: column; gap: 8px;
    }
    .tile-avatar .initials {
      width: 70px; height: 70px; border-radius: 50%; font-size: 28px; font-weight: 700;
      display: flex; align-items: center; justify-content: center;
      background: linear-gradient(135deg, rgba(0,212,255,0.2), rgba(124,58,237,0.2));
      border: 2px solid var(--glass-border); color: var(--text-1);
    }
    .tile-avatar .av-name { font-size: 12px; color: var(--text-2); font-weight: 500; }

    .tile-label {
      position: absolute; bottom: 8px; left: 8px;
      background: rgba(2,9,18,0.8); backdrop-filter: blur(8px);
      padding: 4px 10px; border-radius: 8px;
      font-size: 12px; font-weight: 600; display: flex; align-items: center; gap: 6px;
      border: 1px solid rgba(255,255,255,0.07);
    }
    .role-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink:0; }

    .tile-quality {
      position: absolute; top: 8px; left: 8px;
      background: rgba(2,9,18,0.75); border-radius: 6px; padding: 3px 6px;
      display: flex; align-items: flex-end; gap: 2px; height: 22px;
    }
    .tile-quality span { width:3px; border-radius:2px; background: var(--success); }
    .tile-quality span:nth-child(1){height:5px;}
    .tile-quality span:nth-child(2){height:8px;}
    .tile-quality span:nth-child(3){height:11px;}
    .tile-quality span:nth-child(4){height:14px;}

    .tile-actions {
      position: absolute; top: 8px; right: 8px;
      display: none; flex-direction: column; gap: 4px;
    }
    .participant-tile:hover .tile-actions { display: flex; }
    .tile-btn {
      background: rgba(2,9,18,0.85); backdrop-filter: blur(6px);
      color: var(--text-1); border: 1px solid var(--glass-border);
      border-radius: 7px; padding: 5px 9px; font-size: 11px; font-weight: 600;
      cursor: pointer; transition: all .15s;
    }
    .tile-btn:hover { background: rgba(0,212,255,0.15); border-color: var(--accent); color: var(--accent); }

    /* Status bar */
    .statusbar {
      background: rgba(4,13,26,0.95); border-top: 1px solid var(--glass-border);
      padding: 6px 16px; display: flex; align-items: center; gap: 12px;
      font-size: 11px; color: var(--text-3); flex-shrink: 0;
      font-weight: 500;
    }
    .statusbar span { display:flex; align-items:center; gap:4px; }
    .status-dot { width:6px; height:6px; border-radius:50%; background: var(--success); }

    /* ════════════════════════════════════════════════
       RIGHT PANEL
    ════════════════════════════════════════════════ */
    .right-col {
      background: var(--bg-deep);
      border-left: 1px solid var(--glass-border);
      display: flex; flex-direction: column; overflow: hidden;
    }

    /* Tabs */
    .panel-tabs {
      display: grid; grid-template-columns: repeat(4, 1fr);
      background: rgba(4,13,26,0.95);
      border-bottom: 1px solid var(--glass-border);
      flex-shrink: 0;
    }
    .tab-btn {
      padding: 10px 4px; font-size: 10px; font-weight: 600;
      color: var(--text-3); text-align: center; background: none;
      border: none; border-bottom: 2px solid transparent;
      cursor: pointer; transition: all .2s; letter-spacing: .3px;
      display: flex; flex-direction: column; align-items: center; gap: 3px;
    }
    .tab-btn .tab-icon { font-size: 16px; }
    .tab-btn:hover { color: var(--text-2); }
    .tab-btn.active { color: var(--accent); border-bottom-color: var(--accent); }

    .tab-pane { display: none; flex-direction: column; flex: 1; overflow-y: auto; }
    .tab-pane.active { display: flex; }

    .panel-body { flex: 1; overflow-y: auto; }
    .section { padding: 14px 16px; border-bottom: 1px solid rgba(255,255,255,0.04); }
    .section-title {
      font-size: 11px; font-weight: 700; color: var(--text-2);
      letter-spacing: .7px; text-transform: uppercase; margin-bottom: 12px;
      display: flex; align-items: center; gap: 6px;
    }

    /* ── Participants tab ── */
    .participant-row {
      display: flex; align-items: center; gap: 8px;
      padding: 8px 0; border-bottom: 1px solid rgba(255,255,255,0.03);
    }
    .participant-row:last-child { border-bottom: none; }
    .p-avatar { width: 32px; height: 32px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 13px; font-weight: 700; flex-shrink: 0; }
    .p-info { flex: 1; min-width: 0; }
    .p-name-row { font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .p-subrole { font-size: 10px; color: var(--text-3); margin-top: 1px; }
    .p-controls { display: flex; gap: 4px; }
    .p-ctrl-btn { background: var(--glass); border: 1px solid var(--glass-border); color: var(--text-2); border-radius: 6px; padding: 4px 7px; font-size: 11px; }
    .p-ctrl-btn:hover { background: rgba(255,82,82,0.12); border-color: rgba(255,82,82,0.3); color: var(--danger); }
    .p-ctrl-btn.grant { color: var(--success); }
    .p-ctrl-btn.grant:hover { background: rgba(0,230,118,0.12); border-color: rgba(0,230,118,0.3); }
    .host-badge { background: rgba(0,212,255,0.12); border: 1px solid rgba(0,212,255,0.25); border-radius: 5px; padding: 2px 6px; font-size: 9px; font-weight: 700; color: var(--accent); }
    .lock-btn { background: rgba(255,171,64,0.1); border: 1px solid rgba(255,171,64,0.25); color: var(--warning); border-radius: 8px; padding: 7px 14px; font-size: 12px; font-weight: 600; width: 100%; margin-top: 8px; }
    .mute-all-btn { background: rgba(255,82,82,0.1); border: 1px solid rgba(255,82,82,0.25); color: var(--danger); border-radius: 8px; padding: 7px 14px; font-size: 12px; font-weight: 600; width: 100%; margin-top: 6px; }

    /* ── Vitals tab ── */
    .vitals-canvas-wrap { position: relative; margin-bottom: 8px; }
    canvas {
      display: block; width: 100%; border-radius: 10px;
      background: #010609; image-rendering: pixelated;
    }
    .canvas-label {
      position: absolute; top: 6px; left: 8px;
      font-size: 9px; font-weight: 700; letter-spacing: .8px;
      text-transform: uppercase; color: var(--text-3);
    }
    .metrics-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .metric-card {
      background: var(--glass); border: 1px solid var(--glass-border);
      border-radius: 12px; padding: 12px; text-align: center;
      transition: border-color .2s;
    }
    .metric-card.alert { border-color: rgba(255,82,82,0.5); background: rgba(255,82,82,0.06); }
    .metric-card .m-label { font-size: 10px; color: var(--text-3); font-weight: 600; letter-spacing: .4px; text-transform: uppercase; }
    .metric-card .m-val   { font-size: 22px; font-weight: 800; margin: 4px 0 2px; color: var(--text-1); font-variant-numeric: tabular-nums; }
    .metric-card .m-unit  { font-size: 10px; color: var(--text-3); }
    .metric-card .m-trend { font-size: 10px; margin-top: 4px; font-weight: 600; }
    .trend-ok   { color: var(--success); }
    .trend-warn { color: var(--warning); }
    .trend-bad  { color: var(--danger); }
    .sparkline  { width: 100%; height: 28px; display: block; margin-top: 4px; }

    .alert-banner {
      background: rgba(255,82,82,0.12); border: 1px solid rgba(255,82,82,0.35);
      border-radius: 10px; padding: 10px 14px;
      display: flex; align-items: center; gap: 8px;
      font-size: 12px; color: #ff8a80; font-weight: 600;
      margin-bottom: 10px; display: none;
      animation: shake .4s ease;
    }
    @keyframes shake {
      0%,100%{transform:translateX(0)}25%{transform:translateX(-4px)}75%{transform:translateX(4px)}
    }
    .alert-banner.show { display: flex; }

    .profile-selector { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-top: 8px; }
    .prof-btn {
      background: var(--glass); border: 1px solid var(--glass-border);
      border-radius: 8px; padding: 7px 6px; font-size: 10px; font-weight: 600;
      color: var(--text-2); text-align: center; cursor: pointer; transition: all .18s;
    }
    .prof-btn:hover { border-color: var(--accent); color: var(--accent); }
    .prof-btn.active { border-color: var(--accent); color: var(--accent); background: rgba(0,212,255,0.1); }

    /* ── Patient Input tab ── */
    .rx-card {
      background: var(--glass); border: 1px solid var(--glass-border);
      border-radius: 12px; padding: 14px; margin-bottom: 10px;
    }
    .rx-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
    .rx-title { font-size: 13px; font-weight: 700; color: var(--accent); }
    .rx-field { margin-bottom: 8px; }
    .rx-field label { display: block; font-size: 10px; font-weight: 600; color: var(--text-3); margin-bottom: 4px; text-transform: uppercase; letter-spacing: .4px; }
    .rx-field input, .rx-field textarea { width: 100%; }
    .rx-field textarea { resize: vertical; min-height: 56px; }
    .med-row { display: grid; grid-template-columns: 1fr 80px 90px; gap: 6px; margin-bottom: 6px; align-items: center; }
    .med-row input { width: 100%; }
    .add-med-btn { background: rgba(0,212,255,0.1); border: 1px solid rgba(0,212,255,0.25); color: var(--accent); border-radius: 8px; padding: 6px 12px; font-size: 11px; font-weight: 600; }
    .add-med-btn:hover { background: rgba(0,212,255,0.2); }
    .remove-med-btn { background: rgba(255,82,82,0.1); border: none; color: var(--danger); border-radius: 6px; padding: 4px 7px; font-size: 11px; }
    .send-rx-btn {
      width: 100%; padding: 11px; background: linear-gradient(135deg, #00d4ff, #0099cc);
      color: #fff; border-radius: 10px; font-size: 13px; font-weight: 700;
      box-shadow: 0 4px 16px rgba(0,212,255,0.3); margin-top: 8px;
    }
    .send-rx-btn:hover { transform: translateY(-1px); box-shadow: 0 6px 24px rgba(0,212,255,0.45); }

    /* Received prescription (patient view) */
    .rx-received {
      background: rgba(0,230,118,0.05); border: 1px solid rgba(0,230,118,0.2);
      border-radius: 12px; padding: 14px; margin-bottom: 10px;
    }
    .rx-received-title { font-size: 12px; font-weight: 700; color: var(--success); margin-bottom: 8px; }
    .rx-med-item { background: rgba(0,230,118,0.04); border-radius: 8px; padding: 8px 10px; margin-bottom: 5px; font-size: 12px; }
    .rx-med-name { font-weight: 700; color: var(--text-1); }
    .rx-med-detail { color: var(--text-2); font-size: 11px; margin-top: 2px; }
    .ack-btn {
      width: 100%; padding: 10px; background: rgba(0,230,118,0.15); border: 1px solid rgba(0,230,118,0.35);
      color: var(--success); border-radius: 10px; font-size: 13px; font-weight: 700; margin-top: 8px;
    }
    .ack-btn:hover { background: rgba(0,230,118,0.25); }

    /* Questionnaire */
    .q-card {
      background: var(--glass); border: 1px solid var(--glass-border);
      border-radius: 12px; padding: 14px; margin-bottom: 10px;
    }
    .q-title { font-size: 13px; font-weight: 700; color: var(--specialist); margin-bottom: 10px; }
    .q-question { margin-bottom: 10px; }
    .q-question label { font-size: 12px; color: var(--text-1); font-weight: 500; display: block; margin-bottom: 5px; }
    .q-answer { width: 100%; }
    .q-templates { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-bottom: 10px; }
    .q-tmpl-btn { background: var(--glass); border: 1px solid var(--glass-border); border-radius: 8px; padding: 6px 8px; font-size: 10px; color: var(--text-2); font-weight: 600; cursor: pointer; transition: all .18s; }
    .q-tmpl-btn:hover { border-color: var(--specialist); color: var(--specialist); }
    .q-item-row { display: flex; gap: 6px; margin-bottom: 6px; align-items: center; }
    .q-item-row input { flex: 1; }
    .submit-q-btn {
      width: 100%; padding: 10px; background: linear-gradient(135deg, #7c3aed, #5b21b6);
      color: #fff; border-radius: 10px; font-size: 13px; font-weight: 700;
      box-shadow: 0 4px 16px rgba(124,58,237,0.35); margin-top: 4px;
    }

    /* ── Chat tab ── */
    .chat-messages { flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 8px; }
    .chat-msg {
      max-width: 88%; padding: 8px 12px; border-radius: 12px;
      font-size: 12px; line-height: 1.5; animation: msgIn .2s ease;
    }
    @keyframes msgIn { from { opacity:0; transform: translateY(6px); } to { opacity:1; transform:none; } }
    .chat-msg.mine { align-self: flex-end; background: rgba(0,212,255,0.15); border: 1px solid rgba(0,212,255,0.25); border-radius: 12px 12px 4px 12px; }
    .chat-msg.theirs { align-self: flex-start; background: var(--glass); border: 1px solid var(--glass-border); border-radius: 12px 12px 12px 4px; }
    .chat-msg .msg-who { font-size: 10px; font-weight: 700; color: var(--text-3); margin-bottom: 3px; }
    .chat-msg.mine .msg-who { color: var(--accent); }
    .chat-msg .msg-text { color: var(--text-1); }
    .chat-msg .msg-time { font-size: 9px; color: var(--text-3); margin-top: 3px; text-align: right; }
    .chat-input-area {
      padding: 12px; border-top: 1px solid var(--glass-border);
      display: flex; gap: 8px; flex-shrink: 0;
    }
    .chat-input-area input { flex: 1; }
    .chat-send-btn { background: var(--accent); color: var(--bg-deepest); border-radius: 9px; padding: 9px 14px; font-size: 12px; font-weight: 700; }
    .chat-send-btn:hover { background: #00b8d9; }

    /* ════════════════════════════════════════════════
       ANIMATIONS & MISC
    ════════════════════════════════════════════════ */
    .fade-in { animation: fadeIn .3s ease; }
    @keyframes fadeIn { from{opacity:0;transform:translateY(8px)} to{opacity:1;transform:none} }

    .doctor-only   { display: none; }
    .doctor-only.visible { display: block; }
    .doctor-only-grid.visible { display: grid; }
    .doctor-only-flex.visible { display: flex; }

    /* Notification toast */
    .toast-container { position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%); z-index: 99999; display: flex; flex-direction: column; gap: 8px; align-items: center; }
    .toast {
      background: rgba(7,20,38,0.95); border: 1px solid var(--glass-border);
      backdrop-filter: blur(16px); border-radius: 12px; padding: 10px 20px;
      font-size: 13px; font-weight: 600; color: var(--text-1);
      box-shadow: var(--shadow); animation: toastIn .3s ease;
      max-width: 340px; text-align: center;
    }
    @keyframes toastIn { from{opacity:0;transform:translateY(16px)} to{opacity:1;transform:none} }
    .toast.success { border-color: rgba(0,230,118,0.4); color: var(--success); }
    .toast.warning { border-color: rgba(255,171,64,0.4); color: var(--warning); }
    .toast.danger  { border-color: rgba(255,82,82,0.4);  color: var(--danger); }

    /* Responsive */
    @media (max-width: 900px) {
      .main-body { grid-template-columns: 1fr; grid-template-rows: 1fr 40vh; }
      .right-col { border-left: none; border-top: 1px solid var(--glass-border); }
    }
  </style>
</head>
<body>

<!-- ═══════════════════ LANDING ═══════════════════ -->
<div id="landing">
  <div class="landing-card">
    <div class="logo-wrap">
      <div class="logo-icon">🏥</div>
      <span class="logo-name">MediConnect</span>
    </div>
    <div class="logo-sub">Secure Telemedicine Platform — HD Video · Live Vitals · Host Controls</div>

    <div class="field-group">
      <div class="field-wrap">
        <div class="field-label">Session Room ID</div>
        <input id="l-room" value="room-1" placeholder="Enter room ID…">
      </div>
      <div class="field-wrap">
        <div class="field-label">Your Display Name</div>
        <input id="l-name" value="Dr. Sharma" placeholder="Full name…">
      </div>
      <div class="field-wrap">
        <div class="field-label">Join As</div>
        <div class="role-grid">
          <div class="role-card selected" data-role="doctor" onclick="selectRole(this)">
            <div class="icon">👨‍⚕️</div>
            <div class="name">Doctor</div>
          </div>
          <div class="role-card" data-role="patient" onclick="selectRole(this)">
            <div class="icon">🧑</div>
            <div class="name">Patient</div>
          </div>
          <div class="role-card" data-role="specialist" onclick="selectRole(this)">
            <div class="icon">🔬</div>
            <div class="name">Specialist</div>
          </div>
        </div>
      </div>
    </div>

    <button class="btn-join-main" onclick="joinRoom()">🚀 Join Session</button>
    <div class="join-hint">Your session is end-to-end encrypted via LiveKit</div>
  </div>
</div>

<!-- ═══════════════════ MAIN APP ═══════════════════ -->
<div id="app">

  <!-- TOP BAR -->
  <div class="topbar">
    <div class="topbar-logo">
      <div class="icon">🏥</div>
      <span class="name">MediConnect</span>
    </div>
    <div class="topbar-sep"></div>
    <span class="room-pill" id="roomPill">—</span>
    <span class="role-pill" id="rolePill"></span>
    <div class="topbar-sep"></div>
    <span class="session-timer" id="sessionTimer">00:00</span>
    <span id="recBadge" class="rec-badge" style="display:none"><span class="rec-dot"></span> REC</span>
    <div class="topbar-spacer"></div>
    <div class="conn-quality">
      <div class="conn-bars"><span></span><span></span><span></span><span></span></div>
      <span id="connLabel">Connected</span>
    </div>
  </div>

  <!-- MAIN BODY -->
  <div class="main-body">

    <!-- LEFT: VIDEO + TOOLBAR -->
    <div class="left-col">
      <div class="toolbar">
        <button class="tb-btn active-mic" id="btnMic" onclick="toggleMic()"><span>🎤</span> Mic On</button>
        <button class="tb-btn active-cam" id="btnCam" onclick="toggleCam()"><span>📷</span> Cam On</button>
        <div class="tb-sep"></div>
        <button class="tb-btn" id="btnShare" onclick="toggleScreen()"><span>🖥</span> Share Screen</button>
        <button class="tb-btn" id="btnRecord" onclick="toggleRecord()"><span>⏺</span> Record</button>
        <div class="tb-sep"></div>
        <select class="layout-sel" id="layoutSelect" onchange="applyLayout(this.value)">
          <option value="auto">Auto Grid</option>
          <option value="spotlight">Spotlight</option>
          <option value="sidebar">Sidebar</option>
        </select>
        <button class="tb-leave" onclick="leaveRoom()">Leave ✕</button>
      </div>

      <div class="video-section">
        <div id="gridContainer" class="grid-container"></div>
      </div>

      <div class="statusbar">
        <span><span class="status-dot"></span> Live</span>
        <span id="sbParticipants">0 Participants</span>
        <span id="sbRoom">—</span>
        <span id="sbStatus">Ready</span>
      </div>
    </div>

    <!-- RIGHT: TABBED PANEL -->
    <div class="right-col">
      <div class="panel-tabs">
        <button class="tab-btn active" onclick="switchTab('participants')" id="tab-participants">
          <span class="tab-icon">👥</span>Participants
        </button>
        <button class="tab-btn" onclick="switchTab('vitals')" id="tab-vitals">
          <span class="tab-icon">❤️</span>Vitals
        </button>
        <button class="tab-btn" onclick="switchTab('inputs')" id="tab-inputs">
          <span class="tab-icon">📋</span>Patient&nbsp;Pad
        </button>
        <button class="tab-btn" onclick="switchTab('chat')" id="tab-chat">
          <span class="tab-icon">💬</span>Chat
        </button>
      </div>

      <!-- ─── TAB: PARTICIPANTS ─── -->
      <div class="tab-pane active" id="pane-participants">
        <div class="section">
          <div class="section-title">👥 In Session (<span id="pCount">0</span>)</div>
          <div id="participantList"></div>
        </div>
        <!-- Doctor-only host controls -->
        <div class="section doctor-only" id="hostControlsSection">
          <div class="section-title">🎛️ Host Controls</div>
          <button class="mute-all-btn" onclick="muteAll()">🔇 Mute All Participants</button>
          <button class="lock-btn" onclick="toggleLockRoom()">🔒 Lock Room</button>
        </div>
      </div>

      <!-- ─── TAB: VITALS ─── -->
      <div class="tab-pane" id="pane-vitals">
        <div class="section">
          <div id="alertBanner" class="alert-banner">
            ⚠️ <span id="alertText">Abnormal reading detected</span>
          </div>

          <div class="section-title">📈 ECG Waveform</div>
          <div class="vitals-canvas-wrap">
            <canvas id="ecgCanvas" width="700" height="80"></canvas>
            <div class="canvas-label">ECG</div>
          </div>

          <div class="section-title">🫀 PPG / Pulse</div>
          <div class="vitals-canvas-wrap">
            <canvas id="ppgCanvas" width="700" height="60"></canvas>
            <div class="canvas-label">PPG</div>
          </div>

          <div class="metrics-grid" style="margin-top:10px">
            <div class="metric-card" id="mc-hr">
              <div class="m-label">Heart Rate</div>
              <div class="m-val" id="vHR">--</div>
              <div class="m-unit">bpm</div>
              <div class="m-trend" id="tHR">—</div>
              <canvas class="sparkline" id="spHR" width="120" height="28"></canvas>
            </div>
            <div class="metric-card" id="mc-spo2">
              <div class="m-label">SpO₂</div>
              <div class="m-val" id="vSpO2">--</div>
              <div class="m-unit">%</div>
              <div class="m-trend" id="tSpO2">—</div>
              <canvas class="sparkline" id="spSpO2" width="120" height="28"></canvas>
            </div>
            <div class="metric-card" id="mc-temp">
              <div class="m-label">Temperature</div>
              <div class="m-val" id="vTemp">--</div>
              <div class="m-unit">°C</div>
              <div class="m-trend" id="tTemp">—</div>
            </div>
            <div class="metric-card" id="mc-bp">
              <div class="m-label">Blood Pressure</div>
              <div class="m-val" id="vBP">--</div>
              <div class="m-unit">mmHg</div>
              <div class="m-trend" id="tBP">—</div>
            </div>
            <div class="metric-card" id="mc-rr">
              <div class="m-label">Resp. Rate</div>
              <div class="m-val" id="vRR">--</div>
              <div class="m-unit">br/min</div>
              <div class="m-trend" id="tRR">—</div>
            </div>
            <div class="metric-card" id="mc-glucose">
              <div class="m-label">Glucose</div>
              <div class="m-val" id="vGlucose">--</div>
              <div class="m-unit">mg/dL</div>
              <div class="m-trend" id="tGlucose">—</div>
            </div>
          </div>

          <!-- Doctor-only: patient profile selector -->
          <div class="doctor-only" id="profileSection" style="margin-top:14px">
            <div class="section-title" style="margin-bottom:6px">🩺 Simulate Patient Condition</div>
            <div class="profile-selector doctor-only-grid">
              <button class="prof-btn active" onclick="setProfile('normal')">✅ Normal</button>
              <button class="prof-btn" onclick="setProfile('tachycardia')">💓 Tachycardia</button>
              <button class="prof-btn" onclick="setProfile('bradycardia')">🐢 Bradycardia</button>
              <button class="prof-btn" onclick="setProfile('hypoxic')">💨 Hypoxic</button>
              <button class="prof-btn" onclick="setProfile('hypertensive')" style="grid-column:1/-1">📈 Hypertensive</button>
            </div>
          </div>
        </div>
      </div>

      <!-- ─── TAB: PATIENT INPUT PAD ─── -->
      <div class="tab-pane" id="pane-inputs">
        <div class="section">

          <!-- DOCTOR VIEW: Write Prescription -->
          <div class="doctor-only" id="rxWriteSection">
            <div class="section-title">💊 Prescription Pad</div>
            <div class="rx-card">
              <div class="rx-field">
                <label>Patient Name</label>
                <input id="rxPatient" placeholder="Patient full name…">
              </div>
              <div class="rx-field">
                <label>Date</label>
                <input id="rxDate" type="date">
              </div>
              <div class="rx-field">
                <label>Medications</label>
                <div id="medList"></div>
                <button class="add-med-btn" onclick="addMedRow()" style="margin-top:4px">+ Add Medication</button>
              </div>
              <div class="rx-field">
                <label>Instructions & Notes</label>
                <textarea id="rxInstructions" placeholder="General instructions for patient…"></textarea>
              </div>
              <button class="send-rx-btn" onclick="sendPrescription()">📤 Send Prescription to Patient</button>
            </div>

            <!-- Questionnaire builder -->
            <div class="section-title" style="margin-top:6px">📝 Send Questionnaire</div>
            <div class="q-card">
              <div class="q-title">Symptom Questionnaire</div>
              <div class="q-templates">
                <button class="q-tmpl-btn" onclick="loadQTemplate('general')">General Checkup</button>
                <button class="q-tmpl-btn" onclick="loadQTemplate('cardiac')">Cardiac</button>
                <button class="q-tmpl-btn" onclick="loadQTemplate('respiratory')">Respiratory</button>
                <button class="q-tmpl-btn" onclick="loadQTemplate('diabetes')">Diabetes</button>
              </div>
              <div id="qBuilderList"></div>
              <button class="add-med-btn" onclick="addQRow()" style="margin-top:4px">+ Add Question</button>
              <button class="submit-q-btn" onclick="sendQuestionnaire()">📨 Send Questionnaire</button>
            </div>
          </div>

          <!-- PATIENT / SPECIALIST VIEW: Read Prescription + Answer Questionnaire -->
          <div id="rxReadSection" style="display:none">
            <div class="section-title">💊 Your Prescription</div>
            <div id="rxDisplay">
              <div style="color:var(--text-3);font-size:12px;text-align:center;padding:20px">Waiting for doctor to send prescription…</div>
            </div>

            <div class="section-title" style="margin-top:10px">📝 Questionnaire</div>
            <div id="qDisplay">
              <div style="color:var(--text-3);font-size:12px;text-align:center;padding:12px">Waiting for questionnaire…</div>
            </div>
          </div>
        </div>
      </div>

      <!-- ─── TAB: CHAT ─── -->
      <div class="tab-pane" id="pane-chat" style="display:none; flex-direction:column;">
        <div class="chat-messages" id="chatMessages"></div>
        <div class="chat-input-area">
          <input id="chatInput" placeholder="Type a message… (Enter to send)" onkeydown="if(event.key==='Enter')sendChat()">
          <button class="chat-send-btn" onclick="sendChat()">➤</button>
        </div>
      </div>

    </div><!-- /right-col -->
  </div><!-- /main-body -->
</div><!-- /app -->

<!-- TOAST CONTAINER -->
<div class="toast-container" id="toastContainer"></div>

<script>
// ══════════════════════════════════════════════════════════
//  STATE
// ══════════════════════════════════════════════════════════
let room       = null;
let joining    = false;
let micEnabled = true;
let camEnabled = true;
let screenSharing = false;
let recording  = false;
let pinnedId   = null;
let myIdentity = "";
let myRole     = "";
let myRoomName = "";
let roomLocked = false;
let sessionStart = null;
let sessionTimerInterval = null;
let currentProfile = "normal";
let chatUnread = 0;
let activeTab  = "participants";

const participants = new Map();  // identity → { role, audioEl }

// Vitals history
let ecgData    = Array(280).fill(0);
let ppgData    = Array(280).fill(70);
let hrHistory  = Array(20).fill(null);
let spo2History= Array(20).fill(null);
let lastVitals = {};

const ROLE_COLORS = { doctor:"#38bdf8", patient:"#fb923c", specialist:"#a78bfa" };
const ROLE_BG     = { doctor:"rgba(56,189,248,0.12)", patient:"rgba(251,146,60,0.12)", specialist:"rgba(167,139,250,0.12)" };

// Canvas refs
const ecgCanvas = document.getElementById("ecgCanvas");
const ppgCanvas = document.getElementById("ppgCanvas");
const ecgCtx    = ecgCanvas.getContext("2d");
const ppgCtx    = ppgCanvas.getContext("2d");

// Audio context for alerts
let audioCtx = null;
function getAudioCtx() { if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)(); return audioCtx; }
function playAlert() {
  try {
    const ctx = getAudioCtx();
    const osc = ctx.createOscillator(); const gain = ctx.createGain();
    osc.connect(gain); gain.connect(ctx.destination);
    osc.frequency.setValueAtTime(880, ctx.currentTime);
    osc.frequency.setValueAtTime(660, ctx.currentTime + 0.15);
    gain.gain.setValueAtTime(0.12, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.4);
    osc.start(ctx.currentTime); osc.stop(ctx.currentTime + 0.4);
  } catch(e) {}
}

// ══════════════════════════════════════════════════════════
//  LANDING
// ══════════════════════════════════════════════════════════
function selectRole(el) {
  document.querySelectorAll(".role-card").forEach(c => c.classList.remove("selected"));
  el.classList.add("selected");
}

// ══════════════════════════════════════════════════════════
//  TABS
// ══════════════════════════════════════════════════════════
function switchTab(name) {
  activeTab = name;
  document.querySelectorAll(".tab-btn").forEach(b => b.classList.remove("active"));
  document.querySelectorAll(".tab-pane").forEach(p => p.classList.remove("active"));
  document.getElementById("tab-" + name).classList.add("active");
  const pane = document.getElementById("pane-" + name);
  pane.classList.add("active");
  if (name === "chat") { chatUnread = 0; updateTabLabel("chat","💬","Chat"); }
  // fix display for chat pane
  if (name === "chat") { pane.style.display = "flex"; } else { pane.style.display = ""; }
}
function updateTabLabel(tab, icon, label, badge) {
  const btn = document.getElementById("tab-" + tab);
  btn.innerHTML = `<span class="tab-icon">${icon}</span>${label}${badge ? `<span style="background:var(--danger);border-radius:9px;padding:1px 5px;font-size:9px;margin-left:3px;color:#fff">${badge}</span>` : ""}`;
}

// ══════════════════════════════════════════════════════════
//  TOASTS
// ══════════════════════════════════════════════════════════
function toast(msg, type="info", duration=3500) {
  const c = document.getElementById("toastContainer");
  const t = document.createElement("div");
  t.className = `toast ${type}`;
  t.textContent = msg;
  c.appendChild(t);
  setTimeout(() => { t.style.opacity = "0"; t.style.transition = "opacity .4s"; setTimeout(() => t.remove(), 400); }, duration);
}

// ══════════════════════════════════════════════════════════
//  PARTICIPANT TILES
// ══════════════════════════════════════════════════════════
function createTile(identity, role, isLocal) {
  const tile = document.createElement("div");
  tile.className = "participant-tile fade-in";
  tile.id = "tile-" + identity;
  tile.dataset.identity = identity;

  // Avatar
  const av = document.createElement("div");
  av.className = "tile-avatar";
  const initDiv = document.createElement("div");
  initDiv.className = "initials";
  initDiv.style.background = `linear-gradient(135deg, ${ROLE_BG[role]||"rgba(0,212,255,0.1)"}, rgba(124,58,237,0.15))`;
  initDiv.textContent = (identity.charAt(0) || "?").toUpperCase();
  const nameDiv = document.createElement("div");
  nameDiv.className = "av-name";
  nameDiv.textContent = identity + (isLocal ? " (You)" : "");
  av.appendChild(initDiv); av.appendChild(nameDiv);
  tile.appendChild(av);

  // Signal quality indicator
  const qual = document.createElement("div");
  qual.className = "tile-quality";
  for (let i = 0; i < 4; i++) { const s = document.createElement("span"); qual.appendChild(s); }
  tile.appendChild(qual);

  // Label
  const label = document.createElement("div");
  label.className = "tile-label";
  const dot = document.createElement("span");
  dot.className = "role-dot";
  dot.style.background = ROLE_COLORS[role] || "#64748b";
  label.appendChild(dot);
  label.appendChild(document.createTextNode(` ${identity}${isLocal?" (You)":""}  `));
  const rb = document.createElement("span");
  rb.style.cssText = `font-size:9px;font-weight:700;color:${ROLE_COLORS[role]||"#64748b"};text-transform:uppercase;letter-spacing:.4px;`;
  rb.textContent = role;
  label.appendChild(rb);
  tile.appendChild(label);

  // Tile actions (hover)
  if (!isLocal || myRole === "doctor") {
    const acts = document.createElement("div");
    acts.className = "tile-actions";
    if (!isLocal) {
      acts.innerHTML = `
        <button class="tile-btn" onclick="pinParticipant('${identity}')">📌 Pin</button>
        <button class="tile-btn" onclick="muteRemoteAudio('${identity}')">🔇 Mute</button>
        ${myRole === "doctor" ? `<button class="tile-btn" onclick="grantShare('${identity}')">🖥 Grant Share</button>` : ""}
        ${myRole === "doctor" ? `<button class="tile-btn" onclick="kickParticipant('${identity}')" style="color:var(--danger)">✕ Remove</button>` : ""}
      `;
    }
    tile.appendChild(acts);
  }

  return tile;
}

function addParticipantTile(identity, role, isLocal) {
  const grid = document.getElementById("gridContainer");
  if (document.getElementById("tile-" + identity)) return;
  const tile = createTile(identity, role, isLocal);
  grid.appendChild(tile);
  participants.set(identity, { role, audioEl: null });
  updateGrid(); updateParticipantList();
}

function removeTile(identity) {
  const tile = document.getElementById("tile-" + identity);
  if (tile) { tile.style.opacity="0"; tile.style.transform="scale(0.9)"; tile.style.transition="all .3s"; setTimeout(()=>tile.remove(),300); }
  const info = participants.get(identity);
  if (info?.audioEl) info.audioEl.remove();
  participants.delete(identity);
  updateGrid(); updateParticipantList();
}

function attachVideoToTile(identity, track) {
  const tile = document.getElementById("tile-" + identity);
  if (!tile) return;
  tile.querySelectorAll("video").forEach(v=>v.remove());
  const v = track.attach();
  v.autoplay = true; v.playsInline = true;
  if (identity === myIdentity) v.muted = true;
  v.style.cssText = "width:100%;height:100%;object-fit:cover;display:block;border-radius:14px;";
  tile.insertBefore(v, tile.firstChild);
}
function detachVideoFromTile(identity) {
  const tile = document.getElementById("tile-" + identity);
  if (tile) tile.querySelectorAll("video").forEach(v=>v.remove());
}

// ══════════════════════════════════════════════════════════
//  GRID LAYOUT
// ══════════════════════════════════════════════════════════
function updateGrid() {
  applyLayout(document.getElementById("layoutSelect").value);
  document.getElementById("sbParticipants").textContent = participants.size + " Participant" + (participants.size!==1?"s":"");
}

function applyLayout(mode) {
  const grid = document.getElementById("gridContainer");
  const n = Math.max(participants.size, 1);
  const tiles = [...grid.querySelectorAll(".participant-tile")];

  if (mode === "auto") {
    const cols = n<=1?1:n<=4?2:n<=9?3:4;
    grid.style.gridTemplateColumns = `repeat(${cols},1fr)`;
    grid.style.gridTemplateRows    = "";
    tiles.forEach(t => { t.style.gridColumn=""; t.style.gridRow=""; t.style.height=""; });
  } else if (mode === "spotlight") {
    const pinned = pinnedId ? grid.querySelector("#tile-"+pinnedId) : tiles[0];
    const rest   = tiles.filter(t => t !== pinned);
    const rCount = Math.max(rest.length, 1);
    grid.style.gridTemplateColumns = `repeat(${rCount},1fr)`;
    grid.style.gridTemplateRows    = "1fr 130px";
    if (pinned) { pinned.style.gridColumn=`1/-1`; pinned.style.gridRow="1"; pinned.style.height=""; }
    rest.forEach(t => { t.style.gridRow="2"; t.style.height="130px"; });
  } else if (mode === "sidebar") {
    grid.style.gridTemplateColumns = `2fr repeat(${Math.max(n-1,1)},1fr)`;
    grid.style.gridTemplateRows    = "";
    tiles.forEach((t,i) => { t.style.gridColumn=""; t.style.gridRow=""; t.style.height=""; });
  }
}

// ══════════════════════════════════════════════════════════
//  PARTICIPANT LIST (right panel)
// ══════════════════════════════════════════════════════════
function updateParticipantList() {
  const list = document.getElementById("participantList");
  document.getElementById("pCount").textContent = participants.size;
  list.innerHTML = "";

  participants.forEach((info, identity) => {
    const row = document.createElement("div");
    row.className = "participant-row";
    const color = ROLE_COLORS[info.role] || "#64748b";
    const isHost = identity === myIdentity && myRole === "doctor";
    const isMe   = identity === myIdentity;

    const avDiv = document.createElement("div");
    avDiv.className = "p-avatar";
    avDiv.style.cssText = `background:${ROLE_BG[info.role]||"rgba(255,255,255,0.05)"};color:${color};border:1px solid ${color}33;`;
    avDiv.textContent = (identity.charAt(0)||"?").toUpperCase();

    const infoDiv = document.createElement("div");
    infoDiv.className = "p-info";
    infoDiv.innerHTML = `<div class="p-name-row">${identity}${isMe?" (You)":""} ${isHost?'<span class="host-badge">HOST</span>':""}</div>
                         <div class="p-subrole">${info.role}</div>`;

    row.appendChild(avDiv);
    row.appendChild(infoDiv);

    // Host controls (doctor sees controls for remote participants)
    if (myRole === "doctor" && !isMe) {
      const ctrls = document.createElement("div");
      ctrls.className = "p-controls";
      ctrls.innerHTML = `
        <button class="p-ctrl-btn" title="Mute audio" onclick="muteRemoteAudio('${identity}')">🔇</button>
        <button class="p-ctrl-btn grant" title="Grant screen share" onclick="grantShare('${identity}')">🖥</button>
        <button class="p-ctrl-btn" title="Remove from room" onclick="kickParticipant('${identity}')">✕</button>`;
      row.appendChild(ctrls);
    }

    list.appendChild(row);
  });
}

// ══════════════════════════════════════════════════════════
//  HOST CONTROL ACTIONS
// ══════════════════════════════════════════════════════════
function muteRemoteAudio(identity) {
  const info = participants.get(identity);
  if (info?.audioEl) {
    info.audioEl.muted = !info.audioEl.muted;
    toast(`${info.audioEl.muted ? "Muted":"Unmuted"} audio from ${identity}`, info.audioEl.muted?"warning":"success");
  } else {
    toast(`Sending mute signal to ${identity}`, "warning");
    broadcastData({ type:"host_cmd", cmd:"mute", target: identity });
  }
}

function kickParticipant(identity) {
  toast(`Removing ${identity} from session…`, "danger");
  broadcastData({ type:"host_cmd", cmd:"kick", target: identity });
}

function grantShare(identity) {
  toast(`✅ Screen share granted to ${identity}`, "success");
  broadcastData({ type:"host_cmd", cmd:"grant_share", target: identity });
}

function muteAll() {
  participants.forEach((info, identity) => {
    if (identity !== myIdentity && info.audioEl) info.audioEl.muted = true;
  });
  broadcastData({ type:"host_cmd", cmd:"mute_all" });
  toast("🔇 All participants muted", "warning");
}

function toggleLockRoom() {
  roomLocked = !roomLocked;
  toast(roomLocked ? "🔒 Room locked — no new participants" : "🔓 Room unlocked", roomLocked ? "warning" : "success");
  broadcastData({ type:"host_cmd", cmd: roomLocked ? "lock" : "unlock" });
}

function pinParticipant(identity) {
  const prev = document.getElementById("tile-" + pinnedId);
  if (prev) prev.classList.remove("pinned");
  pinnedId = (pinnedId === identity) ? null : identity;
  const tile = document.getElementById("tile-" + pinnedId);
  if (tile) tile.classList.add("pinned");
  document.getElementById("layoutSelect").value = pinnedId ? "spotlight" : "auto";
  updateGrid();
  toast(pinnedId ? `📌 Pinned ${identity}` : "Unpinned", "info");
}

// ══════════════════════════════════════════════════════════
//  ACTIVE SPEAKERS
// ══════════════════════════════════════════════════════════
function highlightSpeakers(speakers) {
  document.querySelectorAll(".participant-tile").forEach(t => t.classList.remove("speaking"));
  speakers.forEach(p => {
    const tile = document.getElementById("tile-" + p.identity);
    if (tile) tile.classList.add("speaking");
  });
}

// ══════════════════════════════════════════════════════════
//  JOIN / LEAVE
// ══════════════════════════════════════════════════════════
async function joinRoom() {
  if (joining || room) { toast("Already connected.", "warning"); return; }
  if (typeof LivekitClient === "undefined") { toast("LiveKit SDK not loaded.", "danger"); return; }

  joining    = true;
  myIdentity = document.getElementById("l-name").value.trim() || ("user-" + Math.random().toString(36).slice(2,6));
  myRoomName = document.getElementById("l-room").value.trim() || "room-1";
  myRole     = document.querySelector(".role-card.selected")?.dataset.role || "patient";

  // Transition to app
  const landing = document.getElementById("landing");
  landing.classList.add("fade-out");
  setTimeout(() => { landing.style.display="none"; }, 500);
  const app = document.getElementById("app");
  app.classList.add("visible");

  // Configure UI for role
  configureRoleUI();

  // Update top bar
  document.getElementById("roomPill").textContent = "Room: " + myRoomName;
  document.getElementById("sbRoom").textContent   = myRoomName;
  const rp = document.getElementById("rolePill");
  rp.className = `role-pill ${myRole}`;
  rp.textContent = myRole;

  // Set today's date in prescription pad
  document.getElementById("rxDate").valueAsDate = new Date();
  addMedRow();
  addQRow();

  // Fetch token
  let data;
  try {
    const res = await fetch("/token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ room: myRoomName, identity: myIdentity, role: myRole })
    });
    data = await res.json();
    if (!res.ok) throw new Error(data.error || res.statusText);
  } catch (e) {
    toast("Token error: " + e.message, "danger");
    joining = false; return;
  }

  room = new LivekitClient.Room({
    adaptiveStream: true,
    dynacast: true,
    videoCaptureDefaults: { resolution: LivekitClient.VideoPresets.h720.resolution },
  });

  // Events
  room.on(LivekitClient.RoomEvent.ParticipantConnected, (p) => {
    const role = tryParseRole(p.metadata);
    addParticipantTile(p.identity, role, false);
    toast(`✅ ${p.identity} joined as ${role}`, "success");
    p.trackPublications.forEach(pub => { if (pub.track) onTrackSubscribed(pub.track, pub, p); });
  });

  room.on(LivekitClient.RoomEvent.ParticipantDisconnected, (p) => {
    removeTile(p.identity);
    toast(`${p.identity} left the session`, "warning");
  });

  room.on(LivekitClient.RoomEvent.TrackSubscribed, onTrackSubscribed);
  room.on(LivekitClient.RoomEvent.TrackUnsubscribed, onTrackUnsubscribed);
  room.on(LivekitClient.RoomEvent.ActiveSpeakersChanged, highlightSpeakers);

  room.on(LivekitClient.RoomEvent.DataReceived, (payload, participant) => {
    try {
      const msg = JSON.parse(new TextDecoder().decode(payload));
      handleDataMessage(msg, participant?.identity || "?");
    } catch(e) {}
  });

  room.on(LivekitClient.RoomEvent.Disconnected, () => {
    toast("Disconnected from room", "danger");
    cleanupRoom();
  });

  // Connect
  await room.connect(data.url, data.token);
  toast(`🔗 Connected to ${myRoomName}`, "success");

  addParticipantTile(myIdentity, myRole, true);

  await room.localParticipant.setCameraEnabled(true);
  await room.localParticipant.setMicrophoneEnabled(true);
  micEnabled = true; camEnabled = true;
  syncControls();

  room.localParticipant.videoTrackPublications.forEach(pub => {
    if (pub.track) attachVideoToTile(myIdentity, pub.track);
  });

  room.remoteParticipants.forEach((p) => {
    const role = tryParseRole(p.metadata);
    addParticipantTile(p.identity, role, false);
    p.trackPublications.forEach(pub => {
      if (pub.track && pub.isSubscribed) onTrackSubscribed(pub.track, pub, p);
    });
  });

  joining = false;

  // Start session timer
  sessionStart = Date.now();
  sessionTimerInterval = setInterval(updateSessionTimer, 1000);

  // Vitals
  if (myRole === "patient") startBroadcastingVitals();
  else startLocalVitals();
}

async function leaveRoom(silent=false) {
  if (room) { try { await room.disconnect(); } catch(e) {} }
  cleanupRoom();
  if (!silent) {
    document.getElementById("app").classList.remove("visible");
    document.getElementById("landing").style.display = "";
    document.getElementById("landing").classList.remove("fade-out");
    toast("You have left the session", "info");
  }
}

function cleanupRoom() {
  room = null; joining = false; micEnabled=true; camEnabled=true;
  screenSharing=false; recording=false;
  if (sessionTimerInterval) { clearInterval(sessionTimerInterval); sessionTimerInterval=null; }
  document.getElementById("gridContainer").innerHTML = "";
  participants.clear();
  updateParticipantList();
  document.getElementById("recBadge").style.display="none";
  syncControls();
}

function onTrackSubscribed(track, publication, participant) {
  if (track.kind === "video") attachVideoToTile(participant.identity, track);
  if (track.kind === "audio") {
    const el = track.attach();
    el.autoplay = true;
    document.body.appendChild(el);
    const info = participants.get(participant.identity);
    if (info) info.audioEl = el;
  }
}
function onTrackUnsubscribed(track, publication, participant) {
  if (track.kind === "video") detachVideoFromTile(participant.identity);
  if (track.kind === "audio") track.detach().forEach(el=>el.remove());
}
function tryParseRole(meta) {
  try { return JSON.parse(meta)?.role || "?"; } catch(e) { return meta || "?"; }
}

// ══════════════════════════════════════════════════════════
//  MIC / CAM / SCREEN / RECORD
// ══════════════════════════════════════════════════════════
async function toggleMic() {
  if (!room) { toast("Join a session first.", "warning"); return; }
  micEnabled = !micEnabled;
  await room.localParticipant.setMicrophoneEnabled(micEnabled);
  syncControls();
  toast(micEnabled ? "🎤 Microphone on" : "🔇 Microphone off", micEnabled?"success":"warning");
}

async function toggleCam() {
  if (!room) { toast("Join a session first.", "warning"); return; }
  camEnabled = !camEnabled;
  await room.localParticipant.setCameraEnabled(camEnabled);
  if (camEnabled) {
    room.localParticipant.videoTrackPublications.forEach(pub => {
      if (pub.track && pub.source === LivekitClient.Track.Source.Camera)
        attachVideoToTile(myIdentity, pub.track);
    });
  } else { detachVideoFromTile(myIdentity); }
  syncControls();
  toast(camEnabled ? "📷 Camera on" : "📷 Camera off", camEnabled?"success":"warning");
}

async function toggleScreen() {
  if (!room) { toast("Join a session first.", "warning"); return; }
  if (!screenSharing) {
    try {
      await room.localParticipant.setScreenShareEnabled(true);
      screenSharing = true;
      toast("🖥 Screen sharing started", "success");
    } catch(e) { toast("Screen share denied: " + e.message, "danger"); }
  } else {
    await room.localParticipant.setScreenShareEnabled(false);
    screenSharing = false;
    toast("🖥 Screen sharing stopped", "info");
  }
  syncControls();
}

function toggleRecord() {
  recording = !recording;
  document.getElementById("recBadge").style.display = recording ? "flex" : "none";
  syncControls();
  toast(recording ? "⏺ Recording started" : "⏹ Recording stopped", recording?"danger":"info");
}

function syncControls() {
  const mic = document.getElementById("btnMic");
  mic.className = "tb-btn " + (micEnabled ? "active-mic" : "muted-mic");
  mic.innerHTML = micEnabled ? "<span>🎤</span> Mic On" : "<span>🔇</span> Mic Off";

  const cam = document.getElementById("btnCam");
  cam.className = "tb-btn " + (camEnabled ? "active-cam" : "off-cam");
  cam.innerHTML = camEnabled ? "<span>📷</span> Cam On" : "<span>📷</span> Cam Off";

  const share = document.getElementById("btnShare");
  share.className = "tb-btn " + (screenSharing ? "sharing" : "");
  share.innerHTML = screenSharing ? "<span>🖥</span> Stop Sharing" : "<span>🖥</span> Share Screen";

  const rec = document.getElementById("btnRecord");
  rec.className = "tb-btn " + (recording ? "recording" : "");
  rec.innerHTML = recording ? "<span>⏹</span> Stop Rec" : "<span>⏺</span> Record";
}

// ══════════════════════════════════════════════════════════
//  SESSION TIMER
// ══════════════════════════════════════════════════════════
function updateSessionTimer() {
  if (!sessionStart) return;
  const s = Math.floor((Date.now() - sessionStart) / 1000);
  const mm = String(Math.floor(s/60)).padStart(2,"0");
  const ss = String(s % 60).padStart(2,"0");
  document.getElementById("sessionTimer").textContent = mm + ":" + ss;
}

// ══════════════════════════════════════════════════════════
//  VITALS — SSE + CANVAS
// ══════════════════════════════════════════════════════════
let vitalsESS = null;
let lastAlertTime = 0;

function startBroadcastingVitals() {
  if (vitalsESS) vitalsESS.close();
  vitalsESS = new EventSource(`/vitals?room=${encodeURIComponent(myRoomName)}`);
  vitalsESS.onmessage = (event) => {
    const v = JSON.parse(event.data);
    updateVitals(v);
    if (room) broadcastData({ type:"vitals", data: v }, false);
  };
  vitalsESS.onerror = () => { if(vitalsESS) vitalsESS.close(); setTimeout(startBroadcastingVitals, 3000); };
}

function startLocalVitals() {
  if (vitalsESS) vitalsESS.close();
  vitalsESS = new EventSource(`/vitals?room=${encodeURIComponent(myRoomName)}`);
  vitalsESS.onmessage = (event) => updateVitals(JSON.parse(event.data));
  vitalsESS.onerror = () => { if(vitalsESS) vitalsESS.close(); setTimeout(startLocalVitals, 3000); };
}

function drawWave(ctx, data, color, glowColor, minV, maxV) {
  const W = ctx.canvas.width, H = ctx.canvas.height;
  ctx.clearRect(0, 0, W, H);

  // Glow
  ctx.shadowBlur  = 8;
  ctx.shadowColor = glowColor;
  ctx.beginPath();
  ctx.strokeStyle = color;
  ctx.lineWidth   = 1.6;
  for (let i = 0; i < data.length; i++) {
    const x = i * (W / (data.length - 1));
    const v = Math.max(minV, Math.min(maxV, data[i]));
    const y = H - ((v - minV) / (maxV - minV)) * (H * 0.85) - H * 0.075;
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
  }
  ctx.stroke();
  ctx.shadowBlur = 0;
}

function drawSparkline(canvasId, data, color) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const valid = data.filter(v => v != null);
  if (valid.length < 2) return;
  const min = Math.min(...valid) - 1, max = Math.max(...valid) + 1;
  ctx.beginPath();
  ctx.strokeStyle = color; ctx.lineWidth = 1.5;
  valid.forEach((v, i) => {
    const x = i * (W / (valid.length - 1));
    const y = H - ((v - min) / (max - min)) * H;
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
  });
  ctx.stroke();
}

function trendInfo(cur, prev, okLow, okHigh) {
  if (prev == null || cur == null) return ["—", "trend-ok"];
  if (cur > okHigh)  return [`↑ ${cur > okHigh*1.1 ? "Critical":"High"}`, "trend-bad"];
  if (cur < okLow)   return [`↓ ${cur < okLow*0.9  ? "Critical":"Low"}`,  "trend-bad"];
  return cur > prev ? ["↑ Rising", "trend-warn"] : cur < prev ? ["↓ Falling", "trend-warn"] : ["→ Stable", "trend-ok"];
}

function updateVitals(v) {
  ecgData.push(v.ecg); ecgData.shift();
  ppgData.push(v.ppg); ppgData.shift();
  hrHistory.push(v.hr);   hrHistory.shift();
  spo2History.push(v.spo2); spo2History.shift();

  drawWave(ecgCtx, ecgData, "#00e676", "#00e676", -1.5, 2.0);
  drawWave(ppgCtx, ppgData, "#00d4ff", "#00d4ff",  40,  130);
  drawSparkline("spHR",   hrHistory,   "#00e676");
  drawSparkline("spSpO2", spo2History, "#00d4ff");

  const set = (valId, trendId, cardId, val, prev, okL, okH, unit="") => {
    const el = document.getElementById(valId);
    if (el) el.textContent = val != null ? val : "--";
    const [tr, tc] = trendInfo(val, prev, okL, okH);
    const te = document.getElementById(trendId);
    if (te) { te.textContent = tr; te.className = "m-trend " + tc; }
    const card = document.getElementById(cardId);
    if (card) {
      card.classList.toggle("alert", tc === "trend-bad");
    }
  };

  set("vHR",      "tHR",      "mc-hr",      v.hr,      lastVitals.hr,      60, 100);
  set("vSpO2",    "tSpO2",    "mc-spo2",    v.spo2,    lastVitals.spo2,    94, 100);
  set("vTemp",    "tTemp",    "mc-temp",    v.temp,    lastVitals.temp,    36, 37.5);
  set("vBP",      "tBP",      "mc-bp",      v.bp_sys,  lastVitals.bp_sys, 90, 135);
  set("vRR",      "tRR",      "mc-rr",      v.rr,      lastVitals.rr,     12, 20);
  set("vGlucose", "tGlucose", "mc-glucose", v.glucose, lastVitals.glucose, 70, 110);

  document.getElementById("vBP").textContent = (v.bp_sys||"--") + "/" + (v.bp_dia||"--");

  // Alert
  const alerting = v.hr<50||v.hr>110 || v.spo2<94 || v.temp>38.5 || v.bp_sys>160;
  const ab = document.getElementById("alertBanner");
  ab.classList.toggle("show", alerting);
  if (alerting) {
    const reasons = [];
    if (v.hr<50||v.hr>110) reasons.push(`HR: ${v.hr} bpm`);
    if (v.spo2<94)         reasons.push(`SpO₂: ${v.spo2}%`);
    if (v.temp>38.5)       reasons.push(`Temp: ${v.temp}°C`);
    if (v.bp_sys>160)      reasons.push(`BP: ${v.bp_sys}/${v.bp_dia}`);
    document.getElementById("alertText").textContent = "Abnormal: " + reasons.join(" · ");
    if (Date.now() - lastAlertTime > 10000) { playAlert(); lastAlertTime = Date.now(); }
  }

  lastVitals = v;
}

// ══════════════════════════════════════════════════════════
//  VITALS PROFILE (doctor sets patient condition)
// ══════════════════════════════════════════════════════════
async function setProfile(name) {
  currentProfile = name;
  document.querySelectorAll(".prof-btn").forEach(b => b.classList.remove("active"));
  document.querySelector(`.prof-btn[onclick="setProfile('${name}')"]`)?.classList.add("active");
  try {
    await fetch("/vitals/profile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ room: myRoomName, profile: name })
    });
    toast(`🩺 Patient profile set: ${name}`, "success");
  } catch(e) {}
}

// ══════════════════════════════════════════════════════════
//  PRESCRIPTION PAD
// ══════════════════════════════════════════════════════════
function addMedRow(name="", dosage="", frequency="") {
  const list = document.getElementById("medList");
  const row  = document.createElement("div");
  row.className = "med-row";
  row.innerHTML = `
    <input class="med-name" placeholder="Medication name" value="${name}">
    <input class="med-dosage" placeholder="Dosage" value="${dosage}">
    <input class="med-freq" placeholder="Frequency" value="${frequency}">
    <button class="remove-med-btn" onclick="this.parentElement.remove()">✕</button>`;
  list.appendChild(row);
}

async function sendPrescription() {
  if (!room) { toast("Join a session first.", "warning"); return; }
  const meds = [...document.querySelectorAll("#medList .med-row")].map(r => ({
    name: r.querySelector(".med-name").value,
    dosage: r.querySelector(".med-dosage").value,
    frequency: r.querySelector(".med-freq").value,
  })).filter(m => m.name.trim());

  if (!meds.length) { toast("Add at least one medication.", "warning"); return; }

  const rx = {
    room: myRoomName,
    doctor: myIdentity,
    patient_name: document.getElementById("rxPatient").value || "Patient",
    date: document.getElementById("rxDate").value || new Date().toLocaleDateString(),
    medications: meds,
    instructions: document.getElementById("rxInstructions").value,
  };

  await fetch("/prescription", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(rx) });
  broadcastData({ type:"prescription", data: rx });
  toast("📤 Prescription sent to patient", "success");
}

function renderReceivedPrescription(rx) {
  const div = document.getElementById("rxDisplay");
  div.innerHTML = `
    <div class="rx-received fade-in">
      <div class="rx-received-title">💊 Prescription from Dr. ${rx.doctor}</div>
      <div style="font-size:11px;color:var(--text-3);margin-bottom:10px">Patient: ${rx.patient_name} · Date: ${rx.date}</div>
      ${rx.medications.map(m=>`
        <div class="rx-med-item">
          <div class="rx-med-name">${m.name}</div>
          <div class="rx-med-detail">Dosage: ${m.dosage} · Frequency: ${m.frequency}</div>
        </div>`).join("")}
      ${rx.instructions ? `<div style="margin-top:8px;font-size:11px;color:var(--text-2);background:var(--glass);padding:8px;border-radius:8px">${rx.instructions}</div>`:""}
      <button class="ack-btn" onclick="acknowledgeRx(this)">✅ Acknowledge & Understood</button>
    </div>`;
  // Switch to inputs tab and notify
  if (myRole === "patient") {
    switchTab("inputs");
    toast("💊 New prescription received from doctor", "success");
  }
}

function acknowledgeRx(btn) {
  btn.textContent = "✅ Acknowledged";
  btn.disabled = true;
  broadcastData({ type:"rx_ack", patient: myIdentity });
  toast("Prescription acknowledged", "success");
}

// ══════════════════════════════════════════════════════════
//  QUESTIONNAIRE
// ══════════════════════════════════════════════════════════
const Q_TEMPLATES = {
  general: ["Do you have any fever?","Rate your pain level (0–10)","Do you have headache or dizziness?","Any recent allergic reactions?","How many hours of sleep per night?"],
  cardiac: ["Do you feel chest pain or pressure?","Any shortness of breath at rest?","Do you experience palpitations?","Any swelling in feet or ankles?","Family history of heart disease?"],
  respiratory: ["Do you have a persistent cough?","Any wheezing or breathlessness?","Rate your breathing difficulty (0–10)","Do you use an inhaler?","Any recent respiratory infection?"],
  diabetes: ["What is your fasting glucose level?","Do you feel excessive thirst?","Any numbness in hands/feet?","Are you on insulin therapy?","Do you check glucose regularly?"],
};

function loadQTemplate(name) {
  document.getElementById("qBuilderList").innerHTML = "";
  (Q_TEMPLATES[name] || []).forEach(q => addQRow(q));
  toast(`Loaded ${name} questionnaire template`, "info");
}

function addQRow(text="") {
  const list = document.getElementById("qBuilderList");
  const row  = document.createElement("div");
  row.className = "q-item-row";
  row.innerHTML = `
    <input class="q-question-text" placeholder="Enter question…" value="${text}">
    <button class="remove-med-btn" onclick="this.parentElement.remove()">✕</button>`;
  list.appendChild(row);
}

async function sendQuestionnaire() {
  if (!room) { toast("Join a session first.", "warning"); return; }
  const questions = [...document.querySelectorAll(".q-question-text")].map(i=>i.value).filter(q=>q.trim());
  if (!questions.length) { toast("Add at least one question.", "warning"); return; }

  const q = { room: myRoomName, doctor: myIdentity, questions };
  await fetch("/questionnaire", { method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(q) });
  broadcastData({ type:"questionnaire", data: q });
  toast("📨 Questionnaire sent to patient", "success");
}

function renderQuestionnaire(q) {
  const div = document.getElementById("qDisplay");
  div.innerHTML = `
    <div class="q-card fade-in">
      <div class="q-title">📝 Questionnaire from ${q.doctor}</div>
      ${q.questions.map((qText,i)=>`
        <div class="q-question">
          <label>${i+1}. ${qText}</label>
          <input class="q-answer" data-idx="${i}" placeholder="Your answer…">
        </div>`).join("")}
      <button class="submit-q-btn" onclick="submitAnswers(${JSON.stringify(q.questions).replace(/</g,'&lt;')})">📬 Submit Answers</button>
    </div>`;
  if (myRole === "patient") {
    switchTab("inputs");
    toast("📝 New questionnaire received", "success");
  }
}

function submitAnswers(questions) {
  const answers = [...document.querySelectorAll(".q-answer")].map(i=>i.value);
  broadcastData({ type:"q_answers", patient: myIdentity, questions, answers });
  toast("✅ Answers submitted to doctor", "success");
  document.querySelector(".submit-q-btn").textContent = "✅ Submitted";
  document.querySelector(".submit-q-btn").disabled = true;
}

// ══════════════════════════════════════════════════════════
//  DATA CHANNEL (broadcast + receive)
// ══════════════════════════════════════════════════════════
function broadcastData(obj, reliable=true) {
  if (!room) return;
  const payload = new TextEncoder().encode(JSON.stringify(obj));
  room.localParticipant.publishData(payload, { reliable });
}

function handleDataMessage(msg, from) {
  switch (msg.type) {
    case "vitals":
      updateVitals(msg.data);
      break;
    case "chat":
      appendChat(from, msg.text, false);
      if (activeTab !== "chat") {
        chatUnread++;
        updateTabLabel("chat","💬","Chat", chatUnread);
      }
      break;
    case "prescription":
      renderReceivedPrescription(msg.data);
      break;
    case "questionnaire":
      renderQuestionnaire(msg.data);
      break;
    case "q_answers":
      if (myRole === "doctor") {
        toast(`📬 ${msg.patient} submitted questionnaire answers`, "success");
        showAnswersForDoctor(msg);
      }
      break;
    case "rx_ack":
      if (myRole === "doctor") toast(`✅ ${msg.patient} acknowledged the prescription`, "success");
      break;
    case "host_cmd":
      handleHostCommand(msg);
      break;
  }
}

function handleHostCommand(msg) {
  if (msg.cmd === "mute" && msg.target === myIdentity) {
    if (room && micEnabled) {
      micEnabled = false;
      room.localParticipant.setMicrophoneEnabled(false);
      syncControls();
      toast("🔇 Host muted your microphone", "warning");
    }
  } else if (msg.cmd === "mute_all" && msg.target !== myIdentity) {
    if (room && micEnabled) {
      micEnabled = false;
      room.localParticipant.setMicrophoneEnabled(false);
      syncControls();
      toast("🔇 Host muted all participants", "warning");
    }
  } else if (msg.cmd === "kick" && msg.target === myIdentity) {
    leaveRoom();
    toast("You were removed from the session by the host.", "danger");
  } else if (msg.cmd === "grant_share" && msg.target === myIdentity) {
    toast("🖥 Host granted you screen share permission", "success");
  }
}

function showAnswersForDoctor(msg) {
  const pane = document.getElementById("qDisplay");
  if (!pane) return;
  let html = `<div class="q-card fade-in"><div class="q-title">📬 Answers from ${msg.patient}</div>`;
  (msg.questions||[]).forEach((q,i) => {
    html += `<div class="q-question"><label>${i+1}. ${q}</label><div style="background:var(--glass);border-radius:8px;padding:7px 10px;font-size:12px;color:var(--text-1);margin-top:4px">${msg.answers[i]||"—"}</div></div>`;
  });
  html += "</div>";
  document.getElementById("qDisplay").innerHTML = html;
  switchTab("inputs");
}

// ══════════════════════════════════════════════════════════
//  CHAT
// ══════════════════════════════════════════════════════════
function appendChat(who, text, isMe=false) {
  const box = document.getElementById("chatMessages");
  const msg = document.createElement("div");
  msg.className = "chat-msg " + (isMe ? "mine" : "theirs");
  const now = new Date();
  const time = now.getHours().toString().padStart(2,"0")+":"+now.getMinutes().toString().padStart(2,"0");
  msg.innerHTML = `<div class="msg-who">${who}</div><div class="msg-text">${escapeHtml(text)}</div><div class="msg-time">${time}</div>`;
  box.appendChild(msg);
  box.scrollTop = box.scrollHeight;
}

function sendChat() {
  const input = document.getElementById("chatInput");
  const text  = input.value.trim();
  if (!text || !room) return;
  appendChat(myIdentity + " (You)", text, true);
  broadcastData({ type:"chat", text }, true);
  input.value = "";
}

function escapeHtml(t) {
  return t.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
}

// ══════════════════════════════════════════════════════════
//  ROLE UI CONFIGURATION
// ══════════════════════════════════════════════════════════
function configureRoleUI() {
  const isDoctor = myRole === "doctor";

  // Show/hide doctor-only elements
  document.querySelectorAll(".doctor-only").forEach(el => el.classList.toggle("visible", isDoctor));
  document.querySelectorAll(".doctor-only-grid").forEach(el => { if(isDoctor) el.style.display="grid"; });
  document.querySelectorAll(".doctor-only-flex").forEach(el => { if(isDoctor) el.style.display="flex"; });

  // Show prescription write/read sections
  document.getElementById("rxWriteSection").style.display  = isDoctor ? "block" : "none";
  document.getElementById("rxReadSection").style.display   = isDoctor ? "none"  : "block";
  document.getElementById("hostControlsSection").style.display = isDoctor ? "block":"none";
  document.getElementById("profileSection").style.display = isDoctor ? "block":"none";
}

// ══════════════════════════════════════════════════════════
//  BOOT
// ══════════════════════════════════════════════════════════
// Pre-draw empty canvases
drawWave(ecgCtx, ecgData, "#00e676", "#00e676", -1.5, 2.0);
drawWave(ppgCtx, ppgData, "#00d4ff", "#00d4ff", 40, 130);

// Set tab-chat pane to flex when active
document.getElementById("pane-chat").style.display = "none";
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
        t = 0.0
        while True:
            sample = generate_vital_sample(t, room)
            yield f"data: {json.dumps(sample)}\n\n"
            t += 0.08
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

    print("\n" + "="*55)
    print("  MediConnect Telemedicine Server")
    print("="*55)
    if is_cloud:
        print("  Running on CLOUD — HTTPS provided by platform")
        print(f"  PORT : {PORT}")
    else:
        print(f"  This PC       : http://localhost:{PORT}")
        print(f"  Other devices : http://{lan_ip}:{PORT}")
        print()
        print("  NOTE: For cross-location access deploy to Railway.")
        print("  See DEPLOY.md for instructions.")
    print("="*55 + "\n")

    uvicorn.run(app, host=HOST, port=PORT)