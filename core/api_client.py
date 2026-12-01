import copy
import logging
import time

from core.log import Logger
from core.auth import AuthenticationExpired
from core.observability.events import record_upstream_failure
from core.util import create_session, parse_response

logger = Logger(__name__).get_log()


# 职教云 now and then answers a read with code 500 (内部服务器错误) or drops the connection, and the same read
# goes through a moment later. Reads change nothing, so the lists the pages depend on are asked again after
# these pauses; writes are never repeated.
READ_PAUSES = (0.5, 1.5)


class RequestRateLimited(RuntimeError):
    """The platform rejected the request budget; stop dispatching work."""


class BaseAPIClient:
    """Common platform HTTP operations, with bounded waits and no write retries."""

    def __init__(self, base_url):
        self.session = create_session()
        self.default_base_url = base_url
        self.access_token = None

    def set_auth_token(self, token):
        self.access_token = token
        self.session.headers.update({"Authorization": f"Bearer {token}"})

    def clone(self):
        """Copy authenticated state without invoking platform constructors/login."""
        client = copy.copy(self)
        client.session = create_session()
        try:
            for name in ('headers', 'cookies', 'params', 'proxies'):
                setattr(client.session, name, copy.deepcopy(getattr(self.session, name)))
            for name in ('auth', 'verify', 'cert', 'trust_env', 'max_redirects'):
                setattr(client.session, name, copy.deepcopy(getattr(self.session, name)))
            return client
        except BaseException:
            client.session.close()
            raise

    def close(self):
        self.session.close()

    def _request(self, method, endpoint, base_url=None, origin_response=False, **kwargs):
        response = None
        url = f"{base_url or self.default_base_url}{endpoint}"
        t0 = time.monotonic()
        try:
            response = getattr(self.session, method)(
                url,
                timeout=(10, 30), allow_redirects=False, **kwargs)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            if response.status_code == 429:
                record_upstream_failure(
                    logger,
                    platform="MOOC",
                    method=method,
                    url=url,
                    status=response.status_code,
                    elapsed_ms=elapsed_ms,
                )
                raise RequestRateLimited('平台请求过于频繁，请稍后重试')
            if response.status_code in (401, 403):
                record_upstream_failure(
                    logger,
                    platform="MOOC",
                    method=method,
                    url=url,
                    status=response.status_code,
                    elapsed_ms=elapsed_ms,
                )
                raise AuthenticationExpired('平台登录已过期或无权访问')
            if response.status_code != 200:
                record_upstream_failure(
                    logger,
                    platform="MOOC",
                    method=method,
                    url=url,
                    status=response.status_code,
                    elapsed_ms=elapsed_ms,
                    level=logging.ERROR,
                )
                return None
            data = response.json()
            if isinstance(data, dict) and str(data.get('code')) == '429':
                record_upstream_failure(
                    logger,
                    platform="MOOC",
                    method=method,
                    url=url,
                    status=response.status_code,
                    biz_code=data.get('code'),
                    message=data.get('msg'),
                    payload=data,
                    elapsed_ms=elapsed_ms,
                )
                raise RequestRateLimited('平台请求过于频繁，请稍后重试')
            if isinstance(data, dict) and str(data.get('code')) in ('401', '403'):
                record_upstream_failure(
                    logger,
                    platform="MOOC",
                    method=method,
                    url=url,
                    status=response.status_code,
                    biz_code=data.get('code'),
                    message=data.get('msg'),
                    payload=data,
                    elapsed_ms=elapsed_ms,
                )
                raise AuthenticationExpired('平台登录已过期或无权访问')
            if not origin_response and isinstance(data, dict) and 'code' in data and data['code'] != 200:
                record_upstream_failure(
                    logger,
                    platform="MOOC",
                    method=method,
                    url=url,
                    status=response.status_code,
                    biz_code=data.get('code'),
                    message=data.get('msg'),
                    payload=data,
                    elapsed_ms=elapsed_ms,
                    level=logging.ERROR,
                )
                return None
            return data if origin_response else parse_response(response, endpoint=endpoint)
        except (AuthenticationExpired, RequestRateLimited):
            raise
        except Exception as error:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            record_upstream_failure(
                logger,
                platform="MOOC",
                method=method,
                url=url,
                status=getattr(response, "status_code", None) if response is not None else None,
                message=type(error).__name__,
                elapsed_ms=elapsed_ms,
                level=logging.ERROR,
            )
            return None
        finally:
            if response is not None:
                response.close()

    def get(self, endpoint, params=None, base_url=None, origin_response=False):
        return self._request('get', endpoint, base_url, origin_response, params=params)

    def post(self, endpoint, json=None, data=None, base_url=None, origin_response=False):
        return self._request('post', endpoint, base_url, origin_response, json=json, data=data)

    def put(self, endpoint, json=None, data=None, base_url=None):
        return self._request('put', endpoint, base_url, json=json, data=data)

    def login(self):
        raise NotImplementedError('子类必须实现 login() 方法')
