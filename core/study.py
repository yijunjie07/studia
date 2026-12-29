"""Bounded resource work; only the coordinator updates course observations."""
import copy
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from core.api_client import RequestRateLimited
from core.auth import AuthenticationExpired
from core.reporting import Reporter, child_thread_name


def check_study_response(response, *, parsed=False):
    """Accept legacy message acknowledgements, but never an explicit failure code."""
    if not isinstance(response, dict):
        raise RuntimeError('平台未确认学习记录保存成功（响应类型：%s）' % type(response).__name__)
    code = response.get('code')
    msg = str(response.get('msg') or response.get('message') or '').strip()[:120]
    if str(code) == '429':
        raise RequestRateLimited('平台请求过于频繁，请稍后重试')
    if str(code) in ('401', '403'):
        raise AuthenticationExpired('平台登录已过期或无权访问')
    if code is not None and str(code) != '200':
        detail = 'code=%s%s' % (code, '，' + msg if msg else '')
        raise RuntimeError('平台未确认学习记录保存成功（%s）' % detail)
    if code is None and not (response.get('msg') or (parsed and response)):
        raise RuntimeError('平台未确认学习记录保存成功（无 code/msg）')


def first_resource(node, seen):
    """Use the same resource identity in course grids and the work queue."""
    raw_id = node.get('id')
    if type(raw_id) not in (int, str):
        return False
    key = str(raw_id).strip()
    if not key or key in seen:
        return False
    seen.add(key)
    return True


def unique_resources(resources):
    seen = set()
    for args in resources:
        if first_resource(args[0], seen):
            yield args


def _close_worker_client(handler, client):
    try:
        client.close()
    except Exception as error:
        # Cleanup must not replace the original request failure.
        handler.logging.error('关闭学习连接失败: %s', error)


def _resource_worker(handler, args, client):
    worker = copy.copy(handler)
    worker.progress = Reporter()
    worker._course_failed = False
    worker._course_processed = False
    if hasattr(handler, 'study_record_list'):
        worker.study_record_list = tuple(handler.study_record_list)
    worker.client = client
    try:
        if handler.cancel_event.is_set():
            return 'cancelled'
        return worker.handle_resource(*args)
    except BaseException:
        handler.cancel_event.set()
        raise
    finally:
        _close_worker_client(handler, worker.client)


def course_status(handler):
    if handler._course_failed:
        return 'error'
    if handler._course_pending:
        return 'partial'
    return 'success' if handler._course_processed else 'skipped'


def run_resources(handler, resources, course_name='课程'):
    # Discover the complete deduplicated workload before dispatching any writes.
    discovered = []
    for args in unique_resources(resources):
        if handler.cancel_event.is_set():
            handler._course_failed = True
            return
        discovered.append(args)
    if handler.cancel_event.is_set():
        handler._course_failed = True
        return
    total = len(discovered)
    resources = iter(discovered)
    completed = 0
    counts = {'success': 0, 'skipped': 0, 'error': 0}
    handler.progress.resources(f'{course_name} · 正在处理资源', 0, total)

    def observe(node, status):
        nonlocal completed
        if status == 'cancelled':
            handler._course_failed = True
            return
        completed += 1
        if status == 'pending':
            handler._course_pending = True
            status = 'skipped'
        counts[status] += 1
        handler._course_failed |= status == 'error'
        handler._course_processed |= status == 'success'
        name = node.get('name', '资源')
        done = status == 'success' or str(node.get('id')).strip() in getattr(handler, 'study_record_list', ())
        handler.progress.unit(node.get('id'), name, 'done' if done else 'failed' if status == 'error' else status)
        summary = f"成功 {counts['success']} · 跳过 {counts['skipped']} · 失败 {counts['error']}"
        handler.progress.resources(f'{course_name} · {name} · {summary}', completed, total)

    if handler.max_workers == 1:
        for args in resources:
            if handler.cancel_event.is_set():
                handler._course_failed = True
                break
            handler.progress.unit(args[0].get('id'), args[0].get('name', '资源'), 'running')
            try:
                status = handler.handle_resource(*args)
            except BaseException as error:
                handler.cancel_event.set()
                observe(args[0], 'error' if isinstance(error, Exception) else 'cancelled')
                raise
            observe(args[0], status)
        return

    pool = ThreadPoolExecutor(max_workers=handler.max_workers, thread_name_prefix=child_thread_name('study'))
    pending = {}

    def collect(future, node):
        try:
            status = future.result()
        except BaseException as error:
            observe(node, 'error' if isinstance(error, Exception) else 'cancelled')
            if isinstance(error, (AuthenticationExpired, RequestRateLimited)) or not isinstance(error, Exception):
                handler.cancel_event.set()
                return error
            handler.logging.error(
                'MOOC · 课程「%s」· 资源「%s」（类型：%s，ID：%s）处理失败：%s',
                course_name, node.get('name', '未知资源'), node.get('fileType', '未知类型'),
                node.get('id', ''), error,
            )
        else:
            observe(node, status)
        return None

    original_error = None
    try:
        exhausted = False
        while pending or not exhausted:
            while not exhausted and not handler.cancel_event.is_set() and len(pending) < handler.max_workers:
                try:
                    args = next(resources)
                except StopIteration:
                    exhausted = True
                    break
                # Snapshot authentication only on the coordinator.
                client = handler.client.clone()
                try:
                    future = pool.submit(_resource_worker, handler, args, client)
                except BaseException:
                    _close_worker_client(handler, client)
                    raise
                pending[future] = (args[0], client)
                handler.progress.unit(args[0].get('id'), args[0].get('name', '资源'), 'running')
            if not pending:
                break
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            fatal = None
            for future in done:
                node, _ = pending.pop(future)
                error = collect(future, node)
                if fatal is None:
                    fatal = error
            if fatal is not None:
                raise fatal
            if handler.cancel_event.is_set():
                handler._course_failed = True
                break
    except BaseException as error:
        original_error = error
        handler.cancel_event.set()
        raise
    finally:
        for future, (_, client) in pending.items():
            if future.cancel():
                _close_worker_client(handler, client)
        pool.shutdown(wait=True)
        # Requests already in flight may finish after cancellation. Report their
        # actual outcomes on this coordinator without masking the original error.
        drain_error = None
        for future, (node, _) in pending.items():
            if not future.cancelled():
                error = collect(future, node)
                if drain_error is None:
                    drain_error = error
        if original_error is None and drain_error is not None:
            raise drain_error
