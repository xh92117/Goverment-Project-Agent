"""Debug the NDT Gateway with the normal authenticated project workflow."""
import argparse
import os
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env")
    os.environ.setdefault("AGENT_BASE_PROJECT_ROOT", str(root))
    os.environ.setdefault("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    os.environ.setdefault("AGENT_BASE_STRICT_USER_CONTEXT", "true")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=10086)
    args = parser.parse_args()
    uvicorn.run("app.gateway.app:app", host="127.0.0.1", port=args.port)
