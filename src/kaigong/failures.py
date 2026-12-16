"""Safe diagnostics for the management UI and project API. Never forward upstream bodies."""
from agents.exceptions import MaxTurnsExceeded
from openai import APIConnectionError, APIStatusError, APITimeoutError
from pydantic import ValidationError


def describe_failure(error: Exception) -> str:
    if isinstance(error, APITimeoutError):
        return "模型响应超时。请稍后重试，或选择响应更快的模型。"
    if isinstance(error, APIConnectionError):
        return "无法连接模型服务。请检查服务地址和网络。"
    if isinstance(error, APIStatusError):
        status = error.status_code
        body = error.body if isinstance(error.body, dict) else {}
        detail = body.get("error") if isinstance(body.get("error"), dict) else body
        codes = {str(detail.get(k, "")).lower() for k in ("code", "type")}
        prefix = f"HTTP {status} · "
        if codes & {"insufficient_quota", "allocationquota.freetieronly", "allocationquota.freetieronly."}:
            return prefix + "模型额度不足，请核对剩余额度或切换模型。"
        if codes & {"invalid_parameter_error", "invalidparameter", "invalid_request_error"}:
            return prefix + "模型拒绝请求，请核对模型 ID、接口类型和工具调用支持。"
        return prefix + {
            400: "模型请求参数无效，请检查模型、工具和输出设置。",
            401: "模型认证失败，请检查 Worker 的 API 密钥。",
            403: "模型服务拒绝访问，请检查模型授权和额度。",
            404: "未找到模型或接口，请核对模型 ID 和服务地址。",
            429: "模型请求受到限流，请稍后重试。",
        }.get(status, "模型服务返回错误，请检查服务状态。")
    if isinstance(error, MaxTurnsExceeded):
        return "已达到最大轮数。请精简任务，或适当提高轮数上限。"
    if isinstance(error, ValidationError):
        return "数据格式校验失败，请检查 Agent 配置和模型输出的 JSON 结构。"
    if isinstance(error, ValueError):
        return {
            "No official source could be verified.": "未成功读取官方来源，请检查来源网址和访问权限。",
            "No successful catalog lookup recorded.": "目录查重未完成，请检查开物录搜索服务。",
            "All candidates rejected": "所有候选均未通过核验，请查看任务详情中的驳回原因。",
            "At most 12 candidates are allowed per run": "输出超限，每次最多 12 条候选。",
        }.get(str(error), "任务数据校验失败，请检查候选内容和工具返回结果。")
    return "执行异常，请根据任务 ID 查询 Worker 日志。"
