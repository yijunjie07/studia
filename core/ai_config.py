"""A model endpoint as people configure it, and the built-in provider.

The built-in provider's key is not shipped with the code: set STUDIA_DEFAULT_API_KEY to enable it."""
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass
class AIConfig:
    base_url: str
    model: str
    api_key: str = field(repr=False)
    timeout: int = 120
    provider_name: str = ""
    api_format: str = "auto"

    def __post_init__(self):
        self.base_url = self.base_url.strip().rstrip("/")
        self.provider_name = self.provider_name.strip()
        self.model = self.model.strip()
        self.api_key = self.api_key.strip()
        if self.api_format not in ("auto", "chat_completions", "responses"):
            raise ValueError("接口格式无效")
        url = urlsplit(self.base_url)
        local = url.hostname in ("localhost", "127.0.0.1", "::1")
        if (url.scheme != "https" and not (url.scheme == "http" and local)) or not url.hostname:
            raise ValueError("API URL 必须使用 HTTPS；本机服务可用 HTTP")
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("API URL 不应包含账号、密钥、查询参数或片段")
        if not self.model or not self.api_key:
            raise ValueError("Model 和 API Key 不能为空")
        for api_format, suffix in (("chat_completions", "/chat/completions"), ("responses", "/responses")):
            if self.base_url.endswith(suffix):
                if self.api_format == "auto":
                    self.api_format = api_format
                elif self.api_format != api_format:
                    raise ValueError("完整接口地址与所选接口格式不一致")

    @property
    def endpoint(self):
        suffix = "/responses" if self.api_format == "responses" else "/chat/completions"
        if self.base_url.endswith(suffix):
            return self.base_url
        return self.base_url + suffix


DEFAULT_PROFILE_ID = "builtin-default"
DEFAULT_PROVIDER_NAME = "默认供应商"
DEFAULT_KEY_ENV = "STUDIA_DEFAULT_API_KEY"


def default_config():
    """The built-in provider, or None when no key is configured."""
    key = os.environ.get(DEFAULT_KEY_ENV, "").strip()
    if not key:
        return None
    return AIConfig(
        base_url="https://mochif.com/v1",
        model="gemini-3.8-flash",
        api_format="chat_completions",
        provider_name=DEFAULT_PROVIDER_NAME,
        api_key=key,
    )
