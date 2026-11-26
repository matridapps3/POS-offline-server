from fastapi import FastAPI
from .routes.status import router
import uvicorn

app = FastAPI()
app.include_router(router)

def startServer():
    uvicorn.run(app)

if __name__ == "__main__":
    startServer()