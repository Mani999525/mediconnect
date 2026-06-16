# DEPLOY.md — Deploy MediConnect to Railway (Global Access)

## What You'll Get
A permanent public URL like:
```
https://mediconnect-production.up.railway.app
```
That works from **any device, any location, any network** — no Wi-Fi restrictions.

---

## Prerequisites
- A **GitHub account** (free) — [github.com](https://github.com)
- A **Railway account** (free) — [railway.app](https://railway.app) (sign in with GitHub)

---

## Step 1 — Push Code to GitHub

Open PowerShell in `c:\Users\mpall\OneDrive\Desktop\tele` and run:

```powershell
# Initialize git repo
git init
git add telemedicine_onefile.py requirements.txt Procfile runtime.txt Dockerfile .gitignore

# Commit
git commit -m "MediConnect telemedicine app"

# Create repo on GitHub first at https://github.com/new
# then run:
git remote add origin https://github.com/YOUR_USERNAME/mediconnect.git
git branch -M main
git push -u origin main
```

---

## Step 2 — Deploy on Railway

1. Go to **[railway.app](https://railway.app)** and sign in with GitHub
2. Click **"New Project"**
3. Click **"Deploy from GitHub repo"**
4. Select your `mediconnect` repository
5. Railway auto-detects Procfile and starts deploying (~2 minutes)

---

## Step 3 — Set Environment Variables on Railway

Railway project → click **"Variables"** tab → add these:

| Variable | Value |
|---|---|
| `LIVEKIT_API_KEY` | `APIreYMe9cqVtwG` |
| `LIVEKIT_API_SECRET` | `xjmYmIGvgQrKiriXIU0HOnQW1wk545Xt6eAoyd59kkR` |
| `LIVEKIT_URL` | `wss://telemedicine-xay9yqez.livekit.cloud` |

> Railway automatically sets PORT — do not add it manually.

---

## Step 4 — Get Your Public URL

Railway → your service → Settings tab → Domains → "Generate Domain"

You get: `https://mediconnect-production.up.railway.app`

---

## Step 5 — Test It

Open the URL on any device anywhere in the world.
Cameras and microphones work automatically — no warnings, no Wi-Fi restrictions.

---

## Future Updates

```powershell
git add telemedicine_onefile.py
git commit -m "Update: describe your change"
git push
```

Railway auto-redeploys in ~60 seconds.

---

## Optional: Custom Domain

Railway > Settings > Domains > Add Custom Domain
- Enter: app.yourhospital.com
- Add CNAME to your domain registrar
- Railway auto-provisions free SSL

---

## Architecture

```
Any Browser (anywhere)
        |
        v
https://mediconnect-production.up.railway.app
        |
        +-- FastAPI: serves UI + tokens + vitals
                |
                v
        wss://telemedicine-xay9yqez.livekit.cloud
                |
        HD Video + Audio (Doctor + Patient + Specialist)
        Works globally from any location
```
