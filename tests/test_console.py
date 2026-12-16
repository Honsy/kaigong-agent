import json
from datetime import datetime
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

import httpx
from openai import APIStatusError
from kaigong.admin import model_from_form
from kaigong.discovery import validate_findings
from kaigong.failures import describe_failure


class ConsoleTests(unittest.TestCase):
    def test_models(self):
        self.assertIsNone(model_from_form({"model": ""}))
        self.assertEqual(model_from_form({"model": "custom/provider"}), "custom/provider")
        self.assertEqual(model_from_form({"model": "__custom__", "custom_model": " test "}), "test")
        with self.assertRaises(ValueError):
            model_from_form({"model": "__custom__"})

    def test_quota_redaction(self):
        response = httpx.Response(403, request=httpx.Request("POST", "https://example.org"))
        error = APIStatusError("private", response=response, body={"error": {"code": "insufficient_quota", "message": "private"}})
        result = describe_failure(error)
        self.assertIn("额度不足", result)
        self.assertNotIn("private", result)

    def test_verification(self):
        item = dict(kind="new", name="Test", official_url="https://example.org/",
                    evidence_urls=["https://example.org/news"], category_slug="draw",
                    published_on=str(datetime.now(ZoneInfo("Asia/Shanghai")).date()),
                    summary="a"*20, body="b"*90)
        state = SimpleNamespace(read_urls={item["official_url"], *item["evidence_urls"]},
                                looked_up=True, categories=["draw"], catalog_items={})
        bad = dict(item, evidence_urls=["https://example.org/other"])
        ok, rejected = validate_findings(json.dumps([bad, {}, item, item]), state)
        self.assertEqual(len(ok), 1)
        self.assertEqual([r["index"] for r in rejected], [1, 2, 4])
        self.assertIn("证据", rejected[0]["reason"])
        self.assertEqual(validate_findings("[]", state), ([], []))
        self.assertFalse(validate_findings(json.dumps([bad]), state)[0])
        with self.assertRaises(ValueError):
            validate_findings(json.dumps([item]*13), state)
        state.looked_up = False
        with self.assertRaises(ValueError):
            validate_findings(json.dumps([item]), state)


class Pages(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from unittest.mock import AsyncMock
        from uuid import uuid4
        from kaigong.admin import cookie, router
        self.app = app = FastAPI(root_path="/agent")
        app.include_router(router)
        app.state.admin_token = "test" * 8
        app.state.platform = platform = AsyncMock()
        platform.check_admin_session.return_value = True
        self.run_id = uuid4()
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        platform.dashboard.return_value = {
            "agents": [dict(id="a", name="Test", profile=dict(model="test-1",instructions="test"), enabled=True, revision=1)],
            "projects": [dict(id="p", name="Test", enabled=True, daily_run_limit=10, agents=["a"])],
            "keys": [], "audit": [],
            "runs": [dict(id=self.run_id, agent="a",status="failed", created_at=now,error="Agent execution failed.")],
        }
        platform.run_detail.return_value = dict(
            id=self.run_id, agent_id="a", status="failed", created_at=now, input="<script>",
            events=[dict(kind="finding_rejected", created_at=now, reason="未读取", name="<img>", position="2")])
        self.client = TestClient(app,base_url="https://testserver")
        self.client.cookies.set(cookie, "mock")

    def test_pages(self):
        import re
        self.assertIn("管理密钥", self.client.get("/agent/admin/login").text)
        html = self.client.get("/agent/admin/?edit_agent=a").text
        self.assertIn('value="test-1"', html)
        self.assertIn('action="/agent/admin/action', html)
        self.assertIn('旧版本未记录', html)
        self.assertIn('新建 Agent', self.client.get("/agent/admin/?new_agent=1").text)
        page = self.client.get(f"/agent/admin/runs/{self.run_id}").text
        self.assertIn("&lt;img&gt;", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("未读取",page)
        data=dict(action="save_agent",agent_id="a",name="Agent",instructions="test",model="test-1",max_turns="4")
        self.assertEqual(self.client.post("/agent/admin/action", data=data).status_code,403)
        data["csrf"] = re.search(r'name="csrf" value="([^"]+)"',html)[1]
        result=self.client.post("/agent/admin/action",data=data,follow_redirects=False)
        self.assertEqual(result.headers['location'], '/agent/admin/?edit_agent=a&saved=1#agents')
        self.assertEqual(self.app.state.platform.save_agent.await_args.args[2].model, 'test-1')
