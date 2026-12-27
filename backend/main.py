from fastapi import FastAPI

app = FastAPI(
    title="Dellivery NDR Rescue",
    description="AI-powered delivery recovery system",
    version="1.0.0"
)


@app.get("/")
def home():
    return {
        "message": "Dellivery NDR Rescue API is running!"
    }


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "service": "dellivery-backend"
    }