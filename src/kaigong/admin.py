from hashlib import sha256
import hmac
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from psycopg import errors
from pydantic import ValidationError

from kaigong.runtime import TOOLS
from kaigong.settings import AgentProfile
from kaigong.store import AgentUnavailable, ProjectUnavailable, RunLimitExceeded

router = APIRouter(prefix="/admin", include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
cookie = "kaigong_operator"
id_pattern = re.compile(r"[a-z][a-z0-9-]{0,62}")


def local_time(value, fmt="%m-%d %H:%M:%S"):
    return value.astimezone(ZoneInfo("Asia/Shanghai")).strftime(fmt) if value else "—"


def reason(error):
    return {
        "Agent execution failed.": "执行失败，旧版本未记录具体原因。",
        "Run exceeded its time limit.": "任务超时，请缩小任务范围或检查执行时限。",
        "The worker stopped before the run finished.": "执行进程失去响应，任务已过期。",
        "Worker shut down before finishing.": "执行期间服务已停止。",
    }.get(error, error)


templates.env.filters.update(local_time=local_time, reason=reason)


def model_from_form(form):
    model = form.get("model", "").strip()
    if model == "__custom__":
        model = field(form, "custom_model", 180)
    if len(model) > 180 or any(c.isspace() for c in model) or model.startswith("sk-"):
        raise ValueError("请填写模型 ID")
    return model or None


def render(request: Request, page: str, context: dict, status: int = 200):
    quota_url = os.getenv("KAIGONG_QUOTA_URL", "")
    context.update(
        default_model=os.getenv("KAIGONG_MODEL", ""),
        model_choices=list(dict.fromkeys(m.strip() for m in os.getenv("KAIGONG_ADMIN_MODELS", "").split(",") if m.strip())),
        quota_url=quota_url if quota_url.startswith("https://") else "",
        csrf=csrf(request) if page != "login.html" else "",
    )
    return templates.TemplateResponse(
        request=request, name=page, context=context, status_code=status,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            "Referrer-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
        },
    )


def csrf(request: Request) -> str:
    session = request.cookies.get(cookie, "")
    return hmac.new(request.app.state.admin_token.encode(), ("form:" + session).encode(), sha256).hexdigest()


async def operator(request: Request) -> bool:
    return await request.app.state.platform.check_admin_session(
        request.cookies.get(cookie, ""), request.app.state.admin_token,
    )


def check_origin(request: Request) -> None:
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "Cross-site form submission")
    origin = request.headers.get("origin")
    if origin and (urlsplit(origin).scheme, urlsplit(origin).netloc.lower()) != (
        request.url.scheme, request.url.netloc.lower(),
    ):
        raise HTTPException(403, "Cross-site form submission")


def field(data, name: str, maximum: int = 100) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum:
        raise ValueError("请检查必填字段和长度。")
    return value.strip()


def identifier(data, name: str) -> str:
    value = field(data, name, 63)
    if not id_pattern.fullmatch(value):
        raise ValueError("ID 必须以小写字母开头，只能使用小写字母、数字和短横线。")
    return value


async def dashboard(request: Request, *, message: str = "", new_key: str = "", status: int = 200):
    view = await request.app.state.platform.dashboard()
    selected_agent = next((row for row in view["agents"] if row["id"] == request.query_params.get("edit_agent")), {})
    selected_project = next((row for row in view["projects"] if row["id"] == request.query_params.get("edit_project")), {})
    if not selected_agent and not request.query_params.get("new_agent") and view["agents"]:
        selected_agent = view["agents"][0]
    return render(request, "dashboard.html", {
        **view, "message": message, "new_key": new_key, "stamp": secrets.token_hex(4),
        "tools": sorted(TOOLS), "selected_agent": selected_agent, "selected_project": selected_project,
    }, status)


@router.get("/login", response_class=HTMLResponse)
async def login(request: Request):
    return render(request, "login.html", {"error": ""})


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request):
    check_origin(request)
    async with request.form() as form:
        token = form.get("token")
        if not isinstance(token, str) or not secrets.compare_digest(
            token.encode(), request.app.state.admin_token.encode(),
        ):
            return render(request, "login.html", {"error": "管理密钥不正确。"}, 401)
    session = await request.app.state.platform.open_admin_session(request.app.state.admin_token)
    response = RedirectResponse(request.scope.get("root_path", "") + "/admin/", status_code=303)
    response.set_cookie(
        cookie, session, max_age=8 * 3600, httponly=True, secure=request.app.state.secure_cookie,
        samesite="strict", path=request.scope.get("root_path", "") + "/admin",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/", response_class=HTMLResponse)
async def home(request: Request):
    if not await operator(request):
        return RedirectResponse(request.scope.get("root_path", "") + "/admin/login", status_code=303)
    return await dashboard(request)


@router.post("/action", response_class=HTMLResponse)
async def action(request: Request):
    if not await operator(request):
        raise HTTPException(401, "Sign in first")
    check_origin(request)
    platform = request.app.state.platform
    async with request.form() as form:
        proof = form.get("csrf")
        if not isinstance(proof, str) or not secrets.compare_digest(proof.encode(), csrf(request).encode()):
            raise HTTPException(403, "Invalid form token")
        name = form.get("action")
        root = request.scope.get("root_path", "") + "/admin/"
        dest = "?saved=1#projects"
        try:
            if name == "logout":
                await platform.close_admin_session(request.cookies[cookie])
                response = RedirectResponse(request.scope.get("root_path", "") + "/admin/login", status_code=303)
                response.delete_cookie(cookie, path=request.scope.get("root_path", "") + "/admin")
                return response
            if name == "save_agent":
                agent_id = identifier(form, "agent_id")
                tools = form.getlist("tools")
                if set(tools) - TOOLS.keys():
                    raise ValueError("请选择已注册的工具。")
                profile = AgentProfile(
                    instructions=field(form, "instructions", 16000),
                    model=model_from_form(form),
                    tools=tools,
                    max_turns=int(field(form, "max_turns", 2)),
                    output=form.get("output") or "text",
                )
                await platform.save_agent(agent_id, field(form, "name"), profile, form.get("enabled") == "on")
                dest = f"?edit_agent={agent_id}&saved=1#agents"
            elif name == "save_project":
                project_id = identifier(form, "project_id")
                limit = int(field(form, "daily_run_limit", 6))
                if not 1 <= limit <= 100000:
                    raise ValueError("24 小时任务上限必须在 1 到 100000 之间。")
                await platform.save_project(project_id, field(form, "name"), limit, form.get("enabled") == "on")
                dest = f"?edit_project={project_id}&saved=1#projects"
            elif name == "grant":
                await platform.grant(
                    identifier(form, "project_id"), identifier(form, "agent_id"), form.get("grant") == "yes",
                )
            elif name == "create_key":
                key = await platform.create_key(identifier(form, "project_id"), field(form, "name"))
                return await dashboard(request, message="密钥已创建。请复制到服务端配置。", new_key=key)
            elif name == "revoke_key":
                await platform.revoke_key(UUID(field(form, "key_id", 36)))
            elif name == "run":
                run = await request.app.state.store.create(
                    {"project_id": identifier(form, "project_id"), "id": None},
                    identifier(form, "agent_id"), field(form, "input", 32000), None,
                )
                dest = f"runs/{run['id']}"
            else:
                raise ValueError("请选择操作。")
        except (AttributeError, ValueError, ValidationError):
            return await dashboard(request, message="提交内容无效，请检查各字段。", status=422)
        except (errors.ForeignKeyViolation, AgentUnavailable, ProjectUnavailable):
            return await dashboard(request, message="项目或 Agent 尚未启用，或者项目未获授权。", status=409)
        except RunLimitExceeded:
            return await dashboard(request, message="项目已达到 24 小时任务上限。", status=429)
    return RedirectResponse(root + dest, status_code=303)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_detail(run_id: UUID, request: Request):
    if not await operator(request):
        return RedirectResponse(request.scope.get("root_path", "") + "/admin/login", status_code=303)
    run = await request.app.state.platform.run_detail(run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    return render(request, "run.html", {"run": run})
