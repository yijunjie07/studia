"""回放: the platform a「适配上报」kept, played back to the real answering and study code.

A report keeps the whole questions of the papers that went wrong and the raw nodes of units the code didn't know
(core/observability/runs.py). An administrator replays them as a task of their own (Studia.start_replay): the real
runner (mooc/answer.py AnswerRunner, zhs/answer.py ZHSAnswerRunner, mooc/main.py AIMoocHandler, zjy/main.py ZjyHandler) runs against the
stand-ins below instead of a platform client. They answer reads from what was kept, take saves, hand-ins and study
records into memory and never send a request anywhere. Each offers only the calls its runner makes; anything else
is an AttributeError, which the runner reports like any other failure."""
import copy
import threading

from core.exam_errors import ExamError

USER_ID = "replay"
COURSE_ID = "replay"
CHAPTER_ID = "replay-chapter"
CATEGORY = {"作业": 1, "考试": 2, "测验": 3}
# Which platforms answer a kept paper with which parser's runner, and which study a kept unit.
ANSWER_PARSERS = {"mooc": ("mooc", "zyk"), "zhs.exam": ("zhs",), "zhs.shared": ("zhs",), "cx.work": ("cx",)}
STUDY_PARSERS = {"mooc.unit": ("mooc",), "zjy.unit": ("mooc",), "cx.unit": ("cx",)}


def answer_papers(platform, papers):
    """The kept papers a replay can answer on this platform, in order."""
    return [paper for paper in papers or ()
            if isinstance(paper, dict) and platform in ANSWER_PARSERS.get(paper.get("parser"), ())]


def study_nodes(platform, items):
    """The distinct unit nodes a report's items kept that a replay can study on this platform."""
    nodes, seen = [], set()
    for item in items or ():
        unit = (item.get("evidence") or {}).get("unit") if isinstance(item, dict) else None
        if not isinstance(unit, dict) or platform not in STUDY_PARSERS.get(unit.get("parser"), ()):
            continue
        data = unit.get("data")
        if not isinstance(data, dict):
            continue
        if unit.get("parser") == "zjy.unit":  # icve_course goes by this
            data = dict(data, _site="zjy")
        key = str(data.get("id") or data.get("jobid") or data.get("name") or len(nodes))
        if key not in seen:
            seen.add(key)
            nodes.append(data)
    return nodes


def no_download(_url):
    """Offline replay can only verify a duration present in the capture."""
    return 0


def no_wait(_seconds):
    """The pauses a runner keeps between platform requests: a stand-in needs none."""


def no_images(_images):
    """A question's pictures, which a replay doesn't fetch: the model answers without them, as when they won't load."""
    return None


class MoocExams:
    """Stands in for mooc.exam_api.ExamAPI (and zyk's and zjy's) under AnswerRunner. Each kept paper is one exam
    with one open attempt and no time limit; handing it in closes that attempt."""

    def __init__(self, papers, course_name):
        self.user_id = USER_ID
        self.lock = threading.Lock()
        self.course = {"id": COURSE_ID, "courseId": COURSE_ID, "courseName": course_name}
        self.exams = {}  # exam id -> {"paper", "status": "0" open / "2" handed in, "answers"}
        for number, paper in enumerate(papers, 1):
            self.exams["replay-%d" % number] = {"paper": paper, "status": "0", "answers": None}

    def entries(self):
        """The papers as the task list gives them to the runner: (course, item, category)."""
        entries = []
        for exam_id, exam in self.exams.items():
            paper = exam["paper"]
            course = dict(self.course, _site=paper["site"]) if paper.get("site") else self.course
            item = {"id": exam_id, "name": paper.get("name") or "试卷"}
            entries.append((course, item, CATEGORY.get(paper.get("kind"), 1)))
        return entries

    def register(self, item):
        """The 职教云 runner registers each paper before opening it. Replays already have it."""
        self._exam(item["id"])

    def _exam(self, exam_id):
        exam = self.exams.get(str(exam_id))
        if exam is None:
            raise ExamError("回放里没有这份试卷")
        return exam

    def _task(self, exam_id):
        return "task-%s" % exam_id

    def records(self, exam_id):
        exam = self._exam(exam_id)
        with self.lock:
            return [{"id": self._task(exam_id), "status": exam["status"]}]

    def paper(self, exam_id):
        exam = self._exam(exam_id)
        paper = exam["paper"]
        with self.lock:
            handed_in = exam["status"] != "0"
        return {"id": exam_id, "name": paper.get("name") or "试卷", "tjzt": "1" if handed_in else "0",
                "questions": copy.deepcopy(paper["questions"]),
                "taskExamRecord": {"id": self._task(exam_id), "status": exam["status"], "userId": USER_ID}}

    def heartbeat(self, course, exam_id, task_id, seconds):
        return {"code": 200}

    def submit(self, payload):
        exam = self._exam(payload.get("examId"))
        with self.lock:
            if exam["status"] != "0" or str(payload.get("id")) != self._task(payload.get("examId")):
                raise ExamError("回放里这份试卷已经交过了")
            exam.update(status="2", answers=copy.deepcopy(payload.get("taskExamProblemRecordList")))
        return {"code": 200}

    def verify_submitted(self, exam_id, task_id):
        return any(r["status"] == "2" and r["id"] == str(task_id) for r in self.records(exam_id))

    def request(self, method, endpoint, **kwargs):
        # mooc.memory.learn reads a handed-in attempt's standard answers: a replay has none to teach.
        if method == "GET" and endpoint == "/course/exam/record/getInfo":
            return {"code": 200, "data": {"questions": []}}
        raise ExamError("回放不支持 %s %s" % (method, endpoint))


class MoocCourse:
    """Stands in for mooc.api.AIMoocApi under AIMoocHandler and mooc.main.course_units: one chapter holding the
    kept nodes; a study record marks its node learned."""
    ignored = 0  # kept nodes the study code rightly leaves alone (see CxCourse)

    def __init__(self, nodes, course_name):
        self.lock = threading.Lock()
        self.row = {"id": COURSE_ID, "courseId": COURSE_ID, "courseName": course_name, "studySpeed": 0}
        # A node without an id would be skipped as a duplicate (core.study.unique_resources).
        self.nodes = [dict(node, id=node.get("id") or "replay-%d" % number) for number, node in enumerate(nodes, 1)]
        self.done = []

    def study_design_list(self, course_info_id, course_id):
        return [{"id": CHAPTER_ID, "name": "回放"}]

    def get_cell_list(self, course_info_id, course_id, parent_id):
        return copy.deepcopy(self.nodes) if parent_id == CHAPTER_ID else []

    def study_record_list(self, course_info_id, course_id):
        with self.lock:
            return list(self.done)

    def study_record(self, course_id, course_info_id, parent_id, study_time, source_id, *counts):
        with self.lock:
            if source_id not in self.done:
                self.done.append(source_id)
        return {"code": 200, "msg": "操作成功"}

    def clone(self):
        return self

    def close(self):
        pass


class ZjyCourse(MoocCourse):
    """Stands in for zjy.api.ZjyApi under ZjyHandler and zjy.main.course_units: one chapter holding the kept nodes;
    a study record moves its node's progress."""

    def __init__(self, nodes, course_name):
        super().__init__(nodes, course_name)
        self.row.update(_site="zjy", courseInfoId=COURSE_ID, classId=COURSE_ID)
        self.records = {}  # node id -> its study record

    def study_nodes(self, course, parent_id=0, level=1):
        with self.lock:
            return [{"id": CHAPTER_ID, "name": "回放", "fileType": "父节点", "children": [
                dict(copy.deepcopy(node), children=[], speed=(self.records.get(node["id"]) or {}).get("speed", 0))
                for node in self.nodes]}]

    def cell_info(self, cell_id, class_id):
        node = next(node for node in self.nodes if node["id"] == cell_id)
        with self.lock:
            return dict(copy.deepcopy(node), studentStudyRecord=copy.deepcopy(self.records.get(cell_id)))

    def resource_args(self, short_url):
        return {}

    def study_record(self, record):
        with self.lock:
            speed = int(record["actualNum"] * 100 / record["totalNum"])
            self.records[record["sourceId"]] = dict(record, speed=speed)
        return {"code": 200, "msg": "操作成功"}


def icve_course(nodes):
    """Which 智慧职教 site's stand-in studies these nodes; a report comes from one course, so from one site."""
    return ZjyCourse if any(node.get("_site") == "zjy" for node in nodes) else MoocCourse


class CxExams:
    """Stands in for cx.exam_api.CxExamAPI under AnswerRunner. Each kept paper is one chapter work with one open
    attempt and no time limit; handing it in closes that attempt. All reads come from what was kept."""

    def __init__(self, papers, course_name):
        self.lock = threading.Lock()
        self.course = {"id": COURSE_ID, "courseId": COURSE_ID, "clazzId": COURSE_ID, "cpi": USER_ID,
                       "courseName": course_name}
        self.works = {}  # work id -> {"paper", "submitted", "answers"}
        for number, paper in enumerate(papers, 1):
            self.works["replay-%d" % number] = {"paper": paper, "submitted": False, "answers": None}

    @property
    def user_id(self):
        return USER_ID

    def entries(self):
        """The papers as the task list gives them to the runner: (course, item, category)."""
        return [(self.course, {"id": work_id, "name": work["paper"].get("name") or "章节测验"}, 1)
                for work_id, work in self.works.items()]

    def _work(self, exam_id):
        work = self.works.get(str(exam_id))
        if work is None:
            raise ExamError("回放里没有这份试卷")
        return work

    def _task(self, exam_id):
        return "cx-work-%s" % exam_id

    def register(self, item):
        # The real adapter registers a catalog row before opening it; every kept paper is already here.
        self._work(item.get("id"))

    def records(self, exam_id):
        work = self._work(exam_id)
        with self.lock:
            return [{"id": self._task(exam_id), "status": "1"}] if work["submitted"] else []

    def paper(self, exam_id, task_id=None):
        from cx.questions import runner_questions

        work = self._work(exam_id)
        with self.lock:
            submitted = work["submitted"]
        return {"taskExamRecord": {"id": self._task(exam_id), "status": "1" if submitted else "0",
                                   "userId": USER_ID, "totalScore": 0},
                "questions": runner_questions(copy.deepcopy(work["paper"]["questions"]))}

    def heartbeat(self, course, exam_id, task_id, seconds):
        return {"status": True}

    def submit(self, payload, save_only=False):
        work = self._work(payload.get("examId"))
        with self.lock:
            if work["submitted"]:
                raise ExamError("回放里这份试卷已经交过了")
            work["answers"] = copy.deepcopy(payload.get("taskExamProblemRecordList"))
            work["submitted"] = not save_only
        return {"status": True}

    def verify_submitted(self, exam_id, task_id):
        work = self._work(exam_id)
        with self.lock:
            return work["submitted"] and str(task_id) == self._task(exam_id)


class CxCourse:
    """Stands in for cx.api.CxApi under CxHandler: one chapter holding the kept cards. A video's status leaves
    one second to play, so the real reporting loop finishes on its first pass without waiting out the duration.
    Writes stay in memory, and the completion re-read sees the cards those writes marked."""

    def __init__(self, nodes, course_name):
        self.lock = threading.Lock()
        self.row = {"id": COURSE_ID, "courseId": COURSE_ID, "clazzId": COURSE_ID, "cpi": USER_ID,
                    "courseName": course_name}
        self.nodes = copy.deepcopy(nodes)
        self.done = set()
        self.writes = []
        from cx.rules import card_state
        # Kept cards the code now reads as page content, not task points (pictures in the chapter text): handled
        # by being left alone, so they never show up as units.
        self.ignored = sum(1 for node in self.nodes if card_state(node) == "excluded")

    def chapters(self, course):
        return [{"name": "回放", "chapters": [{"id": CHAPTER_ID, "name": "回放", "available": True}]}]

    def cards_for(self, course, chapter):
        with self.lock:
            done = set(self.done)
        cards = []
        for node in self.nodes:
            card = copy.deepcopy(node)
            if str(card.get("jobid")) in done:
                card["isPassed"] = True
            cards.append(card)
        return {"knowledgeid": chapter.get("id") or CHAPTER_ID, "ktoken": ""}, cards

    @staticmethod
    def _duration(card):
        # One second left: handle_video's first report already reaches the duration, so it never really waits.
        return int(card.get("playTime") or 0) // 1000 + 1

    def video_status(self, object_id, fid=None, dtype="Video"):
        card = next((c for c in self.nodes if c.get("objectId") == object_id), {})
        return {"status": "success", "dtoken": "replay-dtoken", "duration": self._duration(card)}

    def video_progress(self, course, job, dtoken, playing_time, dtype, isdrag, rt):
        with self.lock:
            self.writes.append({"jobid": job.get("jobid"), "playing_time": playing_time})
            if playing_time >= self._duration(job):
                self.done.add(str(job.get("jobid")))
            return {"isPassed": str(job.get("jobid")) in self.done}

    def _complete(self, job):
        with self.lock:
            self.done.add(str(job.get("jobid")))
        return {"status": True}

    def complete_document(self, course, job, knowledge, jtoken):
        return self._complete(job)

    def complete_read(self, course, job, knowledge, jtoken):
        return self._complete(job)

    def complete_book(self, course, job, knowledge, jtoken):
        return self._complete(job)

    def unit_passed(self, course, job):
        # The same re-read CxApi.unit_passed does, against the cards the writes marked.
        _, cards = self.cards_for(course, {"id": job.get("knowledgeid")})
        for card in cards:
            if str(card.get("jobid")) == str(job.get("jobid")) and card.get("type") == job.get("type"):
                return card.get("isPassed") is True
        return False


class ZhsExams:
    """Stands in for zhs.api.ZHSApi under ZHSAnswerRunner. A 智慧课程 paper (parser zhs.exam) becomes homework when
    it was read with pictures allowed (as homework is), else an exam; a 共享课 paper (zhs.shared) keeps its kind.
    Every paper is open with one attempt; the platform grades nothing, so homework reads back no right answers."""

    def __init__(self, papers, course_name):
        self.lock = threading.Lock()
        self.course_name = course_name
        self.papers = {}  # number -> {"paper", "kind", "saved": {question id: answer}, "submitted": bool}
        for number, paper in enumerate(papers, 1):
            if paper.get("parser") == "zhs.shared":
                kind = "shared_exam" if paper.get("kind") == "考试" else "shared_homework"
            else:
                kind = "ai_homework" if paper.get("allow_images") else "ai_exam"
            self.papers[number] = {"paper": paper, "kind": kind, "saved": {}, "submitted": False}

    def _course(self, kind):
        if kind.startswith("shared"):
            return {"courseName": self.course_name, "zhs": {"kind": "shared", "recruitId": COURSE_ID, "courseId": COURSE_ID}}
        return {"courseName": self.course_name, "zhs": {"kind": "ai", "courseId": COURSE_ID, "classId": COURSE_ID}}

    def _item(self, number):
        entry = self.papers[number]
        name, kind = entry["paper"].get("name") or "试卷", entry["kind"]
        if kind == "shared_homework":
            return {"id": "shw-%d-%d" % (number, number), "name": name,
                    "zhs": {"kind": kind, "recruitId": COURSE_ID, "courseId": COURSE_ID, "stuExamId": number, "examId": number}}
        if kind == "shared_exam":
            return {"id": "sex-%d-%d" % (number, number), "name": name,
                    "zhs": {"kind": kind, "recruitId": COURSE_ID, "courseId": COURSE_ID, "stuExamId": number, "examId": number}}
        return {"id": "%s-%d" % (kind, number), "name": name,
                "zhs": {"kind": kind, "courseId": COURSE_ID, "classId": COURSE_ID, "knowledgeId": number,
                        "examTestId": number, "paperId": number, "examPaperId": number, "taskId": number,
                        "userId": USER_ID}}

    def entries(self):
        return [(self._course(entry["kind"]), self._item(number), 2 if entry["kind"] in ("ai_exam", "shared_exam") else 1)
                for number, entry in self.papers.items()]

    def _entry(self, number):
        entry = self.papers.get(int(number))
        if entry is None:
            raise ExamError("回放里没有这份试卷")
        return entry

    def _questions(self, number):
        # A question too big to keep is one the replay doesn't have: an empty one, which no parser reads.
        return [copy.deepcopy(q) if isinstance(q, dict) else {} for q in self._entry(number)["paper"]["questions"]]

    def _save(self, number, question_id, answer):
        entry = self._entry(number)
        with self.lock:
            if entry["submitted"]:
                raise ExamError("回放里这份试卷已经交过了")
            entry["saved"][str(question_id)] = answer

    def _submit(self, number):
        entry = self._entry(number)
        with self.lock:
            if entry["submitted"]:
                raise ExamError("回放里这份试卷已经交过了")
            entry["submitted"] = True

    # ---- 智慧课程 homework and exams (zhs.exam)

    def exam_open(self, payload):
        return {}

    def ai_exam_pull_paper(self, course_id, class_id, exam_test_id):
        return {}

    def exam_sheet(self, exam_test_id, exam_paper_id, *, all_parts):
        return [{"questionId": index, "version": 1} for index in range(len(self._questions(exam_test_id)))]

    def exam_question(self, exam_test_id, exam_paper_id, question_id, version):
        questions = self._questions(exam_test_id)
        return questions[question_id] if 0 <= question_id < len(questions) else None

    def exam_save_answer(self, payload):
        self._save(payload["examTestId"], payload["questionId"], payload.get("answer"))
        return {}

    def exam_save_batch(self, payload):
        for answer in payload.get("answerList") or ():
            self._save(payload["examTestId"], answer["questionId"], answer.get("answer"))
        return {}

    def exam_heartbeat(self, exam_test_id, exam_paper_id, seconds):
        return {}

    def exam_submit(self, payload, *, expect_body=True):
        self._submit(payload["examTestId"])
        return {}

    def ai_exam_detail(self, payload):
        return {}  # answers not open: "成绩以平台为准"

    # ---- 共享课 homework and exams (zhs.shared)

    def shared_exam_sso(self):
        return None

    def shared_school_id(self):
        return COURSE_ID

    def _rows(self, kind, flag):
        if flag != 1:
            return []
        return [{"id": number, "examId": number, "examName": entry["paper"].get("name") or "试卷", "courseId": COURSE_ID,
                 "state": 4 if entry["submitted"] and kind == "shared_homework" else 3 if entry["submitted"] else 1,
                 "studentStartTime": "2026-01-01 00:00:00", "faStudentExamRemainCount": 1, "backNum": 0}
                for number, entry in self.papers.items() if entry["kind"] == kind]

    def shared_homework_list(self, recruit_id, course_id, flag):
        return self._rows("shared_homework", flag)

    def shared_exam_list(self, recruit_id, course_id, flag):
        return self._rows("shared_exam", flag)

    def shared_answer_lock(self, exam_id, recruit_id):
        return 1  # go ahead

    def _sheet(self, exam_id):
        return {"examBase": {"workExamParts": [{"questionDtos": self._questions(exam_id)}]}}

    def shared_do_homework(self, recruit_id, exam_id, stu_exam_id, school_id, course_id):
        return self._sheet(exam_id)

    def shared_do_exam(self, recruit_id, exam_id, stu_exam_id, school_id, course_id):
        return self._sheet(exam_id)

    def shared_save_answer(self, answer_item, recruit_id, *, exam, captcha_vision=None):
        self._save(answer_item["examId"], answer_item.get("eid"), answer_item.get("answer"))
        return {"rt": {"statu": 1}}

    def shared_submit_homework(self, recruit_id, exam_id, stu_exam_id, count):
        self._submit(exam_id)
        return {}

    def shared_submit_exam(self, recruit_id, exam_id, stu_exam_id, count):
        self._submit(exam_id)
        return {"statu": 1}

    def shared_look_homework(self, recruit_id, stu_exam_id, exam_id, school_id, course_id):
        return {}  # nothing graded to learn from
