"""Run the service on this machine for testing, next to a kyc checkout:

    python scripts/dev.py            # http://127.0.0.1:8100/docs, token: dev

Development mode only: a random signing key, the token "dev", Swagger on.
Never use this to serve anything real.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
KYC = Path(os.environ.get("KYC_CHECKOUT", HERE.parent / "kyc"))

os.environ.setdefault("ENGINE_DEV", "true")
os.environ.setdefault("ENGINE_DOCS", "true")
os.environ.setdefault("KYC_MODELS_DIR", str(KYC / "models"))
sys.path[:0] = [str(HERE), str(KYC)]
os.chdir(HERE)

import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("engine_service.app:app", host="127.0.0.1", port=int(os.environ.get("PORT", "8100")))
