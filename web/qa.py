"""One person's side of the 智慧树 Q&A board: answering and asking jobs, AI-drafted questions, what today's
limits still allow, and the record of what went out (POSTS_FILE, which the site reads for 站内互答)."""
import json
import os
import random
import time
import zlib
from pathlib import Path

from core.auth import AuthenticationExpired
from zhs.qa import ANSWER_CAP, ASK_PACE, DAILY_ANSWERS, DAILY_ANSWERS_FULL, DAILY_QUESTIONS, QA_PACE, QUESTION_CAP, REFERENCE_ANSWERS, \
    MAX_QUESTION, QaBridge, _clean_question, answer_questions, publish_questions, qa_room, question_flaw, write_questions
from web.errors import HttpError, NeedsRetry
from web.platforms import _course_id

QA_POSTS = 300  # posts kept per account for the web list
PEER_ANSWERS = 5  # a question with 5 valid answers earns its asker the point; more from us adds nothing
PEER_DELAY = 30 * 60  # seconds a classmate's question waits before people here answer it
PEERS_MARKER = "qa-peers.on"  # present while the person takes part in 站内互答
DRAFT_TIMEOUT = 300  # reasoning models take one to two minutes to write a single question
POSTS_FILE = "zhs-qa-posts.json"  # next to the person's settings: what this account posted on the board


def _tally(done, count, failed):
    """A Q&A job's summary: what it did, and failures only when there were some."""
    return done % count + ("，失败 %d 条" % failed if failed else "")


def _qa_number(body, name, default, low, high):
    value = body.get(name)
    if value is None or value == "":
        return default
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise HttpError(400, "问答区参数 %s 必须是整数" % name)
    if not low <= value <= high:
        raise HttpError(400, "问答区参数 %s 要在 %d–%d 之间" % (name, low, high))
    return value


def _beijing_day(stamp):
    """The platform's day (Beijing time), whatever the server's time zone: daily limits and its morning update follow it."""
    return time.strftime("%Y-%m-%d", time.gmtime(stamp + 8 * 3600))


def answer_options(body):
    """问答区答题只让人选一次发几条（1–50）；挑哪些题、隔多久由 _Board 和 QA_PACE 决定。"""
    return {"limit": _qa_number(body, "limit", 10, 1, 50)}


def ask_texts(body):
    """要发布的提问：1–5 条，每条清理后按问答区规则检查（question_flaw），不重复。"""
    raw = body.get("texts")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        raise HttpError(400, "一次发布 1–5 条提问")
    texts = []
    for number, item in enumerate(raw, 1):
        text = _clean_question(item if isinstance(item, str) else "")
        flaw = question_flaw(text)
        if flaw:  # the board's own rules: it would be judged invalid or deleted, and the answers under it too
            raise HttpError(400, "第 %d 条%s" % (number, flaw))
        if text not in texts:
            texts.append(text)
    return texts


class _Board:
    """The Q&A board for one job. Picks questions nobody has answered first, then those with a few
    answers; remembers each post (question and text) so the web page can list what went out."""

    def __init__(self, bridge, record, peers=lambda: []):
        self.bridge, self.record, self.peers, self.asked = bridge, record, peers, {}

    def __enter__(self):
        self.bridge.__enter__()
        return self

    def __exit__(self, *exc):
        self.bridge.__exit__(*exc)

    def questions(self, max_answers=0, limit=10, **_):
        # Classmates on this site first: each of their questions that gets 5 valid answers earns its asker a point,
        # and it is a real question, not one of the floods the board is full of. Not right after it went up, though:
        # a ring of accounts answering each other within minutes is exactly what the board cleans out.
        now = time.time()
        found = [{"id": q["id"], "content": q["text"], "answers": q["ours"], "at": q["at"] * 1000, "peer": True,
                  "seen": q.get("replies") or []}
                 for q in self.peers() if q["ours"] < PEER_ANSWERS and now - q["at"] > PEER_DELAY][:limit]
        have = {q["id"] for q in found}
        found += [q for q in self.bridge.questions(max_answers=0, limit=limit) if q["id"] not in have]
        if len(found) < limit:
            # Most quiet threads on a busy board are floods or junk that answer_questions passes over;
            # an ordinary thread with a few answers still scores the same.
            have = {q["id"] for q in found}
            found += [q for q in self.bridge.questions(max_answers=5, limit=limit) if q["id"] not in have]
        self.asked.update((q["id"], q["content"]) for q in found)
        return found[:limit]

    def publish(self, question_id, text):
        answer_id = self.bridge.publish(question_id, text)
        if answer_id:
            self.record("answer", self.asked.get(question_id, ""), text, answer_id, qid=question_id)
        return answer_id

    def ask(self, text):
        question_id = self.bridge.ask(text)
        if question_id:
            self.record("ask", text, "", question_id)
        return question_id


class Qa:
    """The Q&A board of one Studia's person. Sign-in, course lists and the AI model come from that Studia."""

    def __init__(self, app):
        self.app = app

    def _board(self, platform, row):
        """Open the course's Q&A board, wrapped so what gets posted is remembered for the web list."""
        z = row.get("zhs") or {}
        # 共享课带 recruitId；智慧课程只有 classId，问答区 URL 需要两者之一。
        course_id, recruit_id = z.get("courseId"), z.get("recruitId") or z.get("classId")
        if not course_id or not recruit_id:
            raise HttpError(400, "这门课没有可作答的问答区（缺少课程或班级 ID）")
        record = lambda kind, question, text, post_id, qid=None: self._record_post(
            course_id, kind, question, text, post_id, qid=qid, recruit=recruit_id)
        return _Board(QaBridge(self.app.client(platform).access_token, course_id=course_id, recruit_id=recruit_id), record,
                      peers=lambda: self.app.peers(course_id, recruit_id) if self.sharing() else [])

    def _pace(self, job, pace=None):
        return lambda _interval: job["cancel"].wait(random.uniform(*(pace or QA_PACE)))  # wakes at once on stop

    def answer(self, platform, row, options, job):
        """问答区：取题目 → AI 写回答 → 发布。只在平台返回 200 后计数。"""
        ai = self.app._ai("请先在设置里添加 AI 模型")
        limit = options["limit"]

        def event(kind, name, status=""):
            if kind == "begin":
                self.app.progress_event(job, "begin", "问答区答题", total=limit, unit="条")
            elif kind == "result":
                self.app.progress_event(job, "result", name, status=status)

        try:
            with self._board(platform, row) as board:
                stats = answer_questions(board, ai, max_answers=0, limit=limit, interval=1,
                                         state_path=str(Path(self.app.store.path).parent / "zhs-qa-answers.json"),
                                         should_stop=job["cancel"].is_set, on_event=event, sleep=self._pace(job),
                                         voice=zlib.crc32((self.app.owner or "local").encode()))  # one person, one voice
            return _tally("回答了 %d 条提问", stats["answered"], stats["failed"])
        except AuthenticationExpired:
            # 问答区每次进站都靠登录中心的票据认人，它比业务登录短命；被跳到登录页不等于整个登录失效。
            # 只停下这个任务，不删登录：真过期了，学习任务会照常发现。
            raise NeedsRetry(self.app.board_refused(platform)) from None
        finally:
            ai.session.close()

    def ask(self, platform, row, texts, job):
        """问答区提问：把用户确认过的提问逐条发布。"""
        def event(kind, name, status=""):
            if kind == "begin":
                self.app.progress_event(job, "begin", "问答区提问", total=len(texts), unit="条")
            elif kind == "result":
                self.app.progress_event(job, "result", name, status=status)

        try:
            with self._board(platform, row) as board:
                stats = publish_questions(board, texts, interval=1, should_stop=job["cancel"].is_set,
                                          on_event=event, sleep=self._pace(job, ASK_PACE))
            return _tally("发布了 %d 条提问", stats["published"], stats["failed"])
        except AuthenticationExpired:
            raise NeedsRetry(self.app.board_refused(platform)) from None

    def room(self, platform, row):
        """How many questions and answers this course can still take: what is left under the caps that score
        and today's share of the daily limit. The platform counts yesterday's posts by this morning; today's
        come from our own record."""
        z = row.get("zhs") or {}
        today = _beijing_day(time.time())
        posted = {"ask": 0, "answer": 0}
        for post in self._posts():
            if str(post.get("course")) == str(z.get("courseId")) and _beijing_day(post.get("at") or 0) == today:
                posted[post.get("kind")] = posted.get(post.get("kind"), 0) + 1
        try:
            counts = self.app.courses.cached(platform, ("earned", _course_id(platform.id, row)), False,
                                  lambda: self.app.client(platform).score_earned(z["courseId"], z["recruitId"]))["qa"]
        except Exception:  # without the score the daily limit still holds
            counts = {}
        counts = counts if isinstance(counts, dict) else {}
        number = lambda value: value if isinstance(value, (int, float)) else 0
        valid_questions = number(counts.get("questions"))
        valid_answers = number(counts.get("answers"))
        room = {
            "ask": qa_room(valid_questions, posted["ask"], QUESTION_CAP, DAILY_QUESTIONS),
            "answer": qa_room(valid_answers, posted["answer"], ANSWER_CAP, DAILY_ANSWERS, after_cap=DAILY_ANSWERS_FULL),
        }
        why = {
            "ask": ("提问数量分已达上限（含今日待统计）；有效提问获得 5 个有效回答仍可加分"
                    if valid_questions + posted["ask"] >= QUESTION_CAP else "今天问满了，明天再来"),
            "answer": ("回答数量分已满，今天额外 %d 条已答满，明天再来" % DAILY_ANSWERS_FULL
                       if valid_answers >= ANSWER_CAP else "今天答满了，明天再来"),
        }
        return dict(room, posted=posted, why=why)

    def draft(self, pid, body):
        """AI drafts new questions for one course, picking up threads its board has barely answered.
        Nothing is posted: the person reads and edits them, then starts an "ask" job."""
        platform = self.app.platform(pid)
        course_id = str(body.get("course", ""))
        row = self.app.courses.find_row(platform, course_id)
        if not self.app.courses.features(platform, row)["qa"]:
            raise HttpError(400, "这门课的考核里没有问答互动分，不用刷问答区")
        # The page asks for one question at a time and shows each as it comes; the ones it already has
        # lead the reference list, so the model steers away from them and a repeat is dropped.
        have = [str(text)[:MAX_QUESTION] for text in body.get("have") or [] if isinstance(text, str)][:5] \
            if isinstance(body.get("have"), list) else []
        ai = self.app._ai("请先在设置里添加 AI 模型", timeout=DRAFT_TIMEOUT)
        try:
            try:
                reference = self.app.courses.cached(platform, ("qa_reference", course_id), False, lambda: self._reference(platform, row))
            except AuthenticationExpired:
                raise HttpError(409, self.app.board_refused(platform)) from None
            try:
                units = self.app.courses.cached(platform, ("units", course_id), False, lambda: platform.spec["units"](self.app.client(platform), row))
            except Exception:  # without the lesson list the model asks about the course as a whole
                units = []
            topics = [unit["name"] for chapter in units for unit in chapter.get("units", [])]
            return {"questions": write_questions(ai, have + reference, 1, course_name=row.get("courseName") or "这门课",
                                                 topics=topics)}
        finally:
            ai.session.close()

    def _reference(self, platform, row):
        with self._board(platform, row) as board:
            return [item["content"] for item in board.bridge.questions(max_answers=REFERENCE_ANSWERS, limit=30)]

    def posts(self, pid, course_id):
        platform = self.app.platform(pid)
        row = self.app.courses.find_row(platform, course_id)
        z = row.get("zhs") or {}
        recruit = z.get("recruitId") or z.get("classId")
        mine = [p for p in self._posts() if str(p.get("course")) == str(z.get("courseId"))
                and (not p.get("recruit") or str(p["recruit"]) == str(recruit))]
        return {"posts": mine[-50:][::-1], "room": self.room(platform, row), "peers": self.sharing()}

    # 站内互答 is opt-in both ways: answer classmates' questions first, and let them answer mine. A marker file next
    # to the person's records, so the site (Hub.peer_questions) can see who takes part without opening their settings.
    def _peers_marker(self):
        return Path(self.app.store.path).parent / PEERS_MARKER

    def sharing(self):
        return self._peers_marker().exists()

    def set_peers(self, pid, body):
        self.app.platform(pid)
        marker = self._peers_marker()
        if body.get("on") is True:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        else:
            marker.unlink(missing_ok=True)
        return {"peers": self.sharing()}

    def _posts_path(self):
        return Path(self.app.store.path).parent / POSTS_FILE

    def _posts(self):
        try:
            data = json.loads(self._posts_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _record_post(self, course_id, kind, question, text, post_id, qid=None, recruit=None):
        with self.app.lock:
            posts = self._posts()
            # recruit and qid let other people on the site find this class's questions and count who answered them.
            posts.append({"course": course_id, "recruit": recruit, "kind": kind, "question": question, "text": text,
                          "id": post_id, "qid": qid, "at": time.time()})
            path = self._posts_path()
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(posts[-QA_POSTS:], ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, path)
