"""重放与裁判的模型调用：只走 lib.llm_entry（priority='background'）。

默认不被任何 dry-run 路径使用。预算触线（BudgetPaused）时向上抛出，由调用方保存断点后退出（EX_TEMPFAIL=75）。
连接参数来自环境变量（名字见 config/utility.json 的 model_env / judge_env），代码里不放任何地址或密钥。
"""
from __future__ import annotations

import json
import os
import urllib.request

from . import http_identity  # noqa: F401  (默认 User-Agent；网关会以 403/1010 拒绝 Python-urllib)
from .llm_entry import BACKGROUND, BudgetPaused, call_model, chat_completions_url  # noqa: F401

EX_TEMPFAIL = 75


class ModelNotConfigured(RuntimeError):
    pass


class ChatExecutor:
    """一次一问的聊天调用器。opener 仅供测试注入。"""

    def __init__(self, base_url: str, api_key: str, model: str, *, caller: str, timeout: float = 180, opener=None,
                 max_tokens: int = 1500):
        self.base_url, self.api_key, self.model = base_url, api_key, model
        self.caller, self.timeout, self.opener, self.max_tokens = caller, timeout, opener, max_tokens

    @classmethod
    def from_env(cls, env_names: dict, *, caller: str, timeout: float = 180, opener=None):
        vals = {k: os.environ.get(v, "") for k, v in env_names.items()}
        if not all(vals.get(k) for k in ("base_url", "api_key", "model")):
            raise ModelNotConfigured("需要设置环境变量：" + ", ".join(env_names.values()))
        return cls(vals["base_url"], vals["api_key"], vals["model"], caller=caller, timeout=timeout, opener=opener)

    def complete(self, prompt: str) -> dict:
        body = json.dumps({"model": self.model, "messages": [{"role": "user", "content": prompt}],
                           "max_tokens": self.max_tokens, "temperature": 0}, ensure_ascii=False).encode()
        request = urllib.request.Request(chat_completions_url(self.base_url), data=body, method="POST",
                                         headers={"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"})
        with call_model(request, timeout=self.timeout, caller=self.caller, priority=BACKGROUND, opener=self.opener) as resp:
            data = json.loads(resp.read())
        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        usage = data.get("usage") or {}
        return {"text": str(text), "tokens": int(usage.get("total_tokens") or 0)}

    def __call__(self, prompt: str) -> str:
        return self.complete(prompt)["text"]
