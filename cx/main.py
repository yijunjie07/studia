"""Read-only course projection.  This handler never starts study or answer work."""
from core.observability.findings import make_finding
from core.observability.redact import fixture
from cx.decode import course_id
from cx.rules import KINDS, card_state


class CxHandler:
    def __init__(self, client):
        self.client = client
        self.findings = []  # Kept on the handler so web.server._run_handler can collect them during study.

    def _finding(self, name, card):
        self.findings.append(make_finding(
            "unknown_type", name=name, kind=str(card.get("type") or "unknown"),
            detail="只读目录中的任务类型或字段尚不支持",
            evidence={"stage": "read_units", "title": name,
                      "unit": {"parser": "cx.unit", "data": card}, "snapshot": fixture(card)},
        ))

    def course_units(self, course):
        """Discover units and findings on this instance; future study must reuse this same entry point."""
        chapter_data = self.client.chapters(course)
        groups = []
        for chapter_group in chapter_data:
            units = []
            for chapter in chapter_group.get("chapters", []):
                if not chapter.get("id"):
                    continue
                _, cards = self.client.cards_for(course, chapter)
                for card in cards:
                    prop = card.get("property") if isinstance(card.get("property"), dict) else {}
                    if not card.get("jobid") and prop.get("_jobid"):
                        card = dict(card, jobid=str(prop["_jobid"]))
                    name = str(card.get("name") or prop.get("name") or "未命名任务")
                    state = card_state(card)
                    if state == "excluded":
                        continue
                    if not card.get("jobid"):
                        self._finding(name, card)
                        continue
                    if state == "unknown":
                        self._finding(name, card)
                    if not chapter.get("available", True):
                        state = "skipped"
                    units.append({
                        "id": str(card["jobid"]), "name": name,
                        "kind": KINDS.get(card.get("type"), "unknown"),
                        "state": "skipped" if state == "unknown" else state,
                    })
            groups.append({"name": chapter_group.get("name") or "章节", "units": units})
        return groups

    def resources(self, course):
        """Read-only catalog projection; it cannot execute a task."""
        for group in self.course_units(course):
            for unit in group["units"]:
                yield {"args": {
                    "id": course_id(course), "name": course.get("courseName", ""),
                    "res_name": unit["name"], "res_type": unit["kind"], "res_state": unit["state"],
                }}


def course_rows(client):
    return [{
        "id": course_id(row), "courseName": row["courseName"], "teacher": row.get("teacher", ""),
        "studySpeed": row.get("studySpeed"), "courseId": row["courseId"],
        "clazzId": row["clazzId"], "cpi": row.get("cpi", ""),
    } for row in client.my_course_list()]
