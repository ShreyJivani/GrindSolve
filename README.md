# GrindSolve

Codeforces Streak & Accountability Bot built with FastAPI, SQLAlchemy 2.x, Neon PostgreSQL, and `python-telegram-bot` (webhook mode), using IST (`Asia/Kolkata`) day boundaries.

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
