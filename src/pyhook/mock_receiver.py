"""A fake customer endpoint for local runs and tests. Its behaviour can be changed while it runs.

Run it with `uvicorn pyhook.mock_receiver:app --port 9000`.
"""

import asyncio
from typing import Any

from fastapi import FastAPI, Request, Response

from pyhook.config import logs

app = FastAPI(title="PyHook mock receiver")

behaviour = {"status_code": 200, "delay_seconds": 0.0}
received: list[dict[str, Any]] = []


@app.post("/webhook/{name}")
async def receive_webhook(name: str, request: Request) -> Response:
    body = await request.body()
    received.append({"name": name, "headers": dict(request.headers), "body": body.decode()})
    logs.info(
        "webhook_received",
        name=name,
        webhook_id=request.headers.get("webhook-id"),
        signature=request.headers.get("webhook-signature"),
        responding_with=behaviour["status_code"],
    )
    await asyncio.sleep(behaviour["delay_seconds"])
    return Response(status_code=int(behaviour["status_code"]))


@app.put("/behaviour")
async def set_behaviour(status_code: int = 200, delay_seconds: float = 0.0) -> dict[str, float]:
    behaviour["status_code"] = status_code
    behaviour["delay_seconds"] = delay_seconds
    return behaviour


@app.get("/received")
async def list_received() -> list[dict[str, Any]]:
    return received


@app.delete("/received", status_code=204)
async def clear_received() -> None:
    received.clear()
