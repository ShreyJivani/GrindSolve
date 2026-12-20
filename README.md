# GrindSolve

GrindSolve is a Telegram bot that checks your Codeforces account automatically, reminds you if you haven't solved a problem today, and helps you stay consistent. Built with FastAPI, PostgreSQL (Neon) and python-telegram-bot, with every day measured in IST.

## Local Setup (Windows PowerShell)

1. Create and activate a virtual environment (Python 3.11+):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
2. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
3. Create `.env` from `.env.example` and fill in your credentials (`TELEGRAM_BOT_TOKEN` and `DATABASE_URL` are required):
   ```powershell
   Copy-Item .env.example .env
   ```
4. Verify PostgreSQL connectivity and schema creation:
   ```powershell
   python scripts/check_db.py
   ```
5. Start the FastAPI server:
   ```powershell
   uvicorn app.main:app --reload
   ```
   Then verify `GET http://127.0.0.1:8000/health` returns `{"status":"ok"}`.
