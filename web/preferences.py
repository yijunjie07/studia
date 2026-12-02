"""One person's settings page: AI models, concurrency, answer pace and the issue-report switch."""
import ipaddress
import socket
from dataclasses import replace
from urllib.parse import urlsplit

from ai.client import AIClient, AIError
from core.ai_config import AIConfig
from core.settings import DEFAULT_PROFILE_ID, SettingsError
from web.errors import HttpError


def key_hint(key):
    key = key or ""
    return (key[:3] + "…" + key[-4:]) if len(key) > 10 else "已保存"


def resolve_host(host):
    return {info[4][0] for info in socket.getaddrinfo(host, None)}


def public_endpoint(base_url):
    """On a shared server a member's model URL must name a public service: not this machine, its LAN or the
    cloud metadata address, which members could otherwise probe through connection tests and read the answers."""
    try:
        addresses = resolve_host(urlsplit(base_url).hostname or "")
    except (OSError, UnicodeError):
        raise HttpError(400, "找不到这个 API 地址，请检查域名")
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise HttpError(400, "API 地址必须是公网上的服务，不能指向服务器本机或内网")


class Preferences:
    """Reads and saves the settings of one Studia's person. The site's rules come from that Studia:
    hosted mode locks the answer pace and issue reports, and keeps members' model URLs public."""

    def __init__(self, app):
        self.app = app

    def public(self):
        models = []
        for profile in self.app.store.ai_profiles():
            config, health = profile.config, self.app.store.ai_health(profile.config)
            models.append({"id": profile.id, "provider": config.provider_name, "model": config.model,
                           "base_url": config.base_url, "key_hint": key_hint(config.api_key), "active": profile.active,
                           "health": health.get("status") or "", "health_message": health.get("message") or "",
                           "deletable": profile.id != DEFAULT_PROFILE_ID})
        return {"models": models, "concurrency": self.app.store.concurrency(), "pace": self.app.answer_pace(),
                "pace_locked": self.app.pace_locked, "issue_report": self.app.issue_report(),
                "issue_report_locked": self.app.issue_report_locked}

    def _profile(self, profile_id):
        for profile in self.app.store.ai_profiles():
            if profile.id == profile_id:
                return profile
        raise HttpError(404, "没有找到这个模型")

    def _config(self, body, previous=None):
        key = str(body.get("api_key", "")).strip() or (previous.api_key if previous else "")
        try:
            config = AIConfig(str(body.get("base_url", "")), str(body.get("model", "")), key,
                              provider_name=str(body.get("provider_name", "")),
                              api_format=previous.api_format if previous else "auto")
        except ValueError as exc:
            raise HttpError(400, str(exc))
        if self.app.public_endpoints_only:
            public_endpoint(config.base_url)
        return config

    def add_model(self, body):
        try:
            profile_id = self.app.store.save_ai_profile(self._config(body))
            if body.get("activate", True):
                self.app.store.activate_ai_profile(profile_id)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {"id": profile_id}

    def update_model(self, profile_id, body):
        profile = self._profile(profile_id)
        try:
            self.app.store.save_ai_profile(self._config(body, profile.config), profile_id)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {"id": profile_id}

    def delete_model(self, profile_id):
        self._profile(profile_id)
        try:
            self.app.store.delete_ai_profile(profile_id)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {}

    def test_model(self, profile_id):
        config = self._profile(profile_id).config
        if self.app.public_endpoints_only and profile_id != DEFAULT_PROFILE_ID:  # the site's own model is the admin's choice
            public_endpoint(config.base_url)
        client = AIClient(replace(config))
        try:
            client.check_connection()
        except AIError as exc:
            self.app.store.save_ai_health(config, "error", str(exc))
            return {"health": "error", "message": str(exc)}
        finally:
            client.session.close()
        self.app.store.save_ai_health(client.config, "ok", previous_config=config)
        return {"health": "ok", "message": "连接正常"}

    def activate_model(self, body):
        try:
            self.app.store.activate_ai_profile(str(body.get("id", "")))
        except (KeyError, SettingsError, ValueError):
            raise HttpError(404, "没有找到这个模型")
        return {}

    def save_concurrency(self, body):
        try:
            self.app.store.save_concurrency(body.get("ai"), body.get("study"))
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {}

    def save_pace(self, body):
        if self.app.pace_locked:
            raise HttpError(403, "答题节奏由管理员在管理后台设置")
        try:
            self.app.store.save_answer_pace(body.get("pace"))
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {}

    def save_issue_report(self, body):
        if self.app.issue_report_locked:
            raise HttpError(403, "适配检查与上报开关由管理员在管理后台设置")
        enabled = (body or {}).get("enabled")
        if not isinstance(enabled, bool):
            raise HttpError(400, "开关参数不正确")
        try:
            self.app.store.save_issue_report(enabled)
        except SettingsError as exc:
            raise HttpError(400, str(exc))
        return {"issue_report": self.app.issue_report()}
