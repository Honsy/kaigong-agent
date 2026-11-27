from datetime import datetime
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from kaigong.settings import required_env


def main() -> None:
    origin = required_env("KAIGONG_URL").rstrip("/")
    parsed = urlsplit(origin)
    development = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if (parsed.scheme != "https" and not development) or parsed.path or parsed.username or parsed.query or parsed.fragment:
        raise ValueError("KAIGONG_URL must be an HTTPS origin or a loopback development origin")
    key = required_env("KAIGONG_PROJECT_KEY")
    agent_id = required_env("KAIGONG_SCHEDULE_AGENT_ID")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", agent_id):
        raise ValueError("Invalid KAIGONG_SCHEDULE_AGENT_ID")
    today = datetime.now(ZoneInfo(os.getenv("KAIGONG_SCHEDULE_TIMEZONE", "Asia/Shanghai"))).date()
    task = Path(required_env("KAIGONG_SCHEDULE_INPUT_FILE")).read_text(encoding="utf-8").strip()
    with httpx.Client(timeout=12, follow_redirects=False) as client:
        response = client.post(
            f"{origin}/api/v1/agents/{agent_id}/runs",
            headers={
                "Authorization": f"Bearer {key}",
                "Idempotency-Key": f"scheduled:{agent_id}:{today.isoformat()}",
            },
            json={"input": task},
        )
        response.raise_for_status()
        run = response.json()
    print(json.dumps({"id": run["id"], "agent_id": run["agent_id"], "status": run["status"]}))
