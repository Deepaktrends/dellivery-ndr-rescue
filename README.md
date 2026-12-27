
# Dellivery NDR Rescue

AI-assisted Non-Delivery Report (NDR) recovery platform for Indian D2C brands.

Dellivery NDR Rescue connects a TMS sandbox, a FastAPI backend, a Gemini-powered conversation agent, a PostgreSQL database and a React operations console. It helps operators contact customers about failed deliveries, manage shipment-specific conversations and submit confirmed delivery-recovery operations.

## Live Deployment

| Component | URL |
|---|---|
| Operations Console | https://dellivery-ndr-rescued.netlify.app/ops |
| Customer Chat Entry | https://dellivery-ndr-rescued.netlify.app |
| Backend API | https://dellivery-ndr-rescue-mkt7.onrender.com |
| Backend Health | https://dellivery-ndr-rescue-mkt7.onrender.com/health |
| API Documentation | https://dellivery-ndr-rescue-mkt7.onrender.com/docs |
| GitHub Repository | https://github.com/Deepaktrends/dellivery-ndr-rescue |

The backend health endpoint has been checked and returned a healthy response. The deployed operations console successfully loaded the 2,000-record sandbox dataset.

## Main Features

- **NDR Operations Dashboard:** Displays shipment totals, contacted, resolved, rescued and rescheduled metrics, human queue and resolution time.
- **Shipment Search and Filtering:** Helps operators locate shipments by AWB, NDR ID, brand, status and other available fields.
- **Shipment-Specific Customer Chat:** Generates an expiring chat link associated with a selected shipment.
- **Gemini Integration:** Uses an AI provider for structured customer-intent processing.
- **Privacy Protection:** Redacts sensitive customer information before external AI processing.
- **Delivery Recovery Rules:** Validates proposed reattempt dates and requires customer confirmation before a TMS write-back.
- **TMS Write-back Protection:** Uses operation tracking and idempotency safeguards to reduce duplicate actions.
- **Human Handoff:** Allows an operator to take control of a conversation when automation should stop.
- **Conversation Audit Trail:** Displays conversation history, shipment timeline and TMS operation information.

## Technology Stack

| Layer | Technology |
|---|---|
| Frontend | React, Vite |
| Backend | Python, FastAPI |
| Database | PostgreSQL |
| Database hosting | Neon |
| AI provider | Google Gemini |
| AI integration | `google-genai` |
| External system | Dellivery TMS sandbox |
| Backend hosting | Render |
| Frontend hosting | Netlify |
| Testing | pytest |

## Project Structure

```text
dellivery-ndr-rescue/
│
├── backend/
│   ├── main.py
│   ├── chat_routes.py
│   ├── conversation_agent.py
│   ├── gemini_gateway.py
│   ├── database.py
│   ├── models.py
│   ├── tms_client.py
│   ├── ops_routes.py
│   ├── eval_routes.py
│   ├── pii.py
│   ├── pii_redactor.py
│   ├── leases.py
│   └── key_vault.py
│
├── frontend/
│   ├── src/
│   │   ├── App.jsx
│   │   ├── ChatPage.jsx
│   │   ├── OpsPage.jsx
│   │   ├── api.js
│   │   └── styles.css
│   └── package.json
│
├── docs/
│   └── discovery.md
│
├── migrations/
├── tests/
├── requirements.txt
└── README.md
```

## Local Development Setup

### Prerequisites

- Python 3.12 or compatible version
- Node.js and npm
- PostgreSQL database
- Access to the Dellivery TMS sandbox
- Gemini API key

### 1. Clone the Repository

```bash
git clone https://github.com/Deepaktrends/dellivery-ndr-rescue.git
cd dellivery-ndr-rescue
```

### 2. Set Up the Backend

On Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Create a `.env` file in the project root.

Add the required environment variables using your own credentials. The following are the main configuration names used by the project:

```env
DATABASE_URL=your_postgresql_connection_string

TMS_BASE_URL=your_tms_sandbox_url
TMS_TENANT_ID=your_tms_tenant_id
TMS_API_KEY=your_tms_api_key

AI_PROVIDER=gemini
AI_MODEL=your_configured_gemini_model
AI_API_KEY=your_gemini_api_key

ENABLE_EVAL_HOOKS=true
OPS_TENANT_ID=your_ops_tenant_id
```

Use the complete set of variables required by the existing backend configuration. Additional encryption or application settings may also be required.

**Never commit `.env` or put real credentials in this README, source code or frontend environment variables.**

For a fresh PostgreSQL database, initialize the required database schema using the SQL migration files in `migrations/` before running the application.

Start the backend:

```powershell
uvicorn backend.main:app --reload --port 8001
```

The local backend should be available at:

`http://127.0.0.1:8001`

Health check:

`http://127.0.0.1:8001/health`

### 3. Set Up the Frontend

Open another terminal:

```powershell
cd frontend
npm install
```

Create `frontend/.env.local` containing:

```env
VITE_API_BASE_URL=http://127.0.0.1:8001
```

Start the Vite development server:

```powershell
npm run dev
```

Open:

`http://localhost:5173/ops`

### 4. Run Tests

From the project root, with the Python virtual environment activated:

```powershell
python -m pytest tests -q
```

The project test suite covers backend foundation behaviour, privacy utilities and TMS client behaviour.

## Deployment Configuration

### Backend — Render

The backend is deployed as a Render Web Service.

- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn backend.main:app --host 0.0.0.0 --port $PORT`

Configure backend secrets and environment-specific settings in the Render dashboard. Do not upload `.env` to GitHub.

### Frontend — Netlify

The frontend is deployed from the `frontend` directory of the GitHub repository.

- Base directory: `frontend`
- Build command: `npm run build`
- Publish directory: `dist`
- Environment variable: `VITE_API_BASE_URL`

For the production deployment, `VITE_API_BASE_URL` points to:

`https://dellivery-ndr-rescue-mkt7.onrender.com`

After changing a Vite environment variable in Netlify, trigger a new deployment so the value is included in the frontend build.

## Known Limitations

- The current customer messaging channel is a simulated web chat, not a live WhatsApp Business API connection.
- The operations console is intended for the evaluator/demo environment and does not yet include a complete production authentication and role-based authorization system.
- Shipment chat links associate a conversation with a shipment but do not independently verify the identity of the person opening the link.
- Public deployments need production-grade rate limits, usage quotas and monitoring to protect AI API usage.
- The current Render free instance may spin down after inactivity, resulting in a delay on the first request.

## Documentation

See [`docs/discovery.md`](docs/discovery.md) for the problem analysis, system architecture, design decisions and production improvements.
