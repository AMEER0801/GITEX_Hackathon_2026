# /// script
# requires-python = ">=3.12"
# dependencies = ["fastapi>=0.115", "uvicorn>=0.30", "boto3>=1.40"]
# ///
"""WasteNot demo UI: a thin server that relays the browser to the deployed AgentCore runtime.

AWS credentials stay on this server; the browser only talks to /api/*.
Run: uv run frontend/server.py   then open http://127.0.0.1:8787
"""
import json
import os
import urllib.request
import uuid
from pathlib import Path

import boto3
from botocore.config import Config
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

REGION = os.environ.get("AWS_REGION", "us-west-2")
RUNTIME_NAME = os.environ.get("WASTENOT_RUNTIME_NAME", "WasteNotAgent")
STATIC = Path(__file__).parent / "static"

# The agent can take a minute or more on a multi-step rescue; do not retry a half-run rescue.
agentcore = boto3.client("bedrock-agentcore", region_name=REGION,
                         config=Config(read_timeout=300, connect_timeout=10, retries={"max_attempts": 1}))
control = boto3.client("bedrock-agentcore-control", region_name=REGION)
_runtime_arn = os.environ.get("WASTENOT_RUNTIME_ARN")
# Set to the `agentcore dev` address (for example http://127.0.0.1:8090) to use a local agent.
LOCAL_URL = os.environ.get("WASTENOT_LOCAL_URL", "").rstrip("/")


def runtime_arn() -> str:
    """Use WASTENOT_RUNTIME_ARN, or find the deployed runtime by name."""
    global _runtime_arn
    if not _runtime_arn:
        for page in control.get_paginator("list_agent_runtimes").paginate():
            for rt in page.get("agentRuntimes", []):
                if rt["agentRuntimeName"].endswith(RUNTIME_NAME):
                    _runtime_arn = rt["agentRuntimeArn"]
        if not _runtime_arn:
            raise HTTPException(503, f"No AgentCore runtime named *{RUNTIME_NAME} in {REGION}")
    return _runtime_arn


class ChatRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=4000)
    actor_id: str = Field(default="DON-01", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    session_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{33,100}$")


app = FastAPI(title="WasteNot demo")


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _relay_local(req: "ChatRequest", session_id: str):
    """Relay to `agentcore dev` (WASTENOT_LOCAL_URL) to test agent changes before deploying."""
    yield _sse({"type": "session", "session_id": session_id})
    body = json.dumps({"prompt": req.prompt, "actor_id": req.actor_id, "stream": True}).encode()
    request = urllib.request.Request(f"{LOCAL_URL}/invocations", data=body, headers={
        "Content-Type": "application/json", "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id})
    try:
        with urllib.request.urlopen(request, timeout=300) as resp:
            for line in resp:
                if line.startswith(b"data: "):
                    yield line.decode("utf-8").rstrip("\n") + "\n\n"
    except Exception as e:
        yield _sse({"type": "error", "message": f"{type(e).__name__}: {e}"})


@app.get("/api/health")
def health():
    if LOCAL_URL:
        return {"runtime": f"local {LOCAL_URL}", "region": REGION}
    return {"runtime": runtime_arn().split("/")[-1], "region": REGION}


@app.post("/api/chat")
def chat(req: ChatRequest):
    session_id = req.session_id or str(uuid.uuid4())
    arn = runtime_arn()

    if LOCAL_URL:
        return StreamingResponse(_relay_local(req, session_id), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def relay():
        yield _sse({"type": "session", "session_id": session_id})
        try:
            resp = agentcore.invoke_agent_runtime(
                agentRuntimeArn=arn, runtimeSessionId=session_id, contentType="application/json",
                payload=json.dumps({"prompt": req.prompt, "actor_id": req.actor_id, "stream": True}).encode(),
            )
            body = resp["response"]
            if "text/event-stream" in resp.get("contentType", ""):
                for line in body.iter_lines(chunk_size=256):
                    if line.startswith(b"data: "):
                        yield line.decode("utf-8") + "\n\n"
            else:
                # An older runtime without streaming returns the final answer as JSON.
                answer = json.loads(body.read().decode("utf-8") or '""')
                yield _sse({"type": "text", "data": answer if isinstance(answer, str) else json.dumps(answer)})
                yield _sse({"type": "done"})
        except Exception as e:  # surface the failure in the UI instead of a silent hang
            yield _sse({"type": "error", "message": f"{type(e).__name__}: {e}"})

    return StreamingResponse(relay(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8787")))
