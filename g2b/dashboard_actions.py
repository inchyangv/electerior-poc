"""대시보드의 사람 검토·수동 송부 기록. 외부 발송 함수는 호출하지 않는다."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from . import cases, config, letter, pipeline, review, scope, send


class ActionError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class _JoinedTransaction:
    """Store 내부 with db가 요청 전체의 트랜잭션을 먼저 커밋하지 않게 한다."""

    def __init__(self, connection):
        self.connection = connection

    def __getattr__(self, key):
        return getattr(self.connection, key)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def write_store(path: Path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        store = cases.Store.__new__(cases.Store)
        store.path, store.db = path, _JoinedTransaction(connection)
        yield store
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def document_hashes(data: Path, nid: str) -> dict:
    from .dashboard import DRAFTS, allowed_file

    files = {}
    for name in sorted(DRAFTS):
        try:
            path = allowed_file(data, f"letters/{nid}/{name}")
        except FileNotFoundError:
            continue
        files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def revision(store, case: dict, finding: dict, data: Path) -> str:
    """시각이 같은 연속 변경도 이력 ID·근거·문서 내용으로 구분한다."""
    files = document_hashes(data, case["nid"])
    history = store.db.execute("SELECT MAX(id) FROM history WHERE nid=?", (case["nid"],)).fetchone()[0]
    payload = {"case": case, "finding": finding, "history": history, "files": files}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def available(case: dict) -> list[str]:
    if case["status"] == "검토대기":
        return ["approve", "reject", "unhold" if case.get("held") else "hold"]
    if case["status"] == "승인":
        return ["sent"]
    if case["status"] in (*cases.ACTIVE, "종결"):
        return ["reply", "filed"]
    return []


def _text(payload: dict, name: str, limit: int, *, required=False) -> str:
    value = payload.get(name, "")
    if not isinstance(value, str) or len(value) > limit or "\0" in value:
        raise ActionError("입력 값의 형식 또는 길이를 확인해 주세요.")
    value = value.strip()
    if required and not value:
        raise ActionError({"reason": "사유 또는 회신 내용을 입력해 주세요.",
                           "via": "실제 송부·접수 경로를 입력해 주세요."}[name])
    return value


def perform(data: Path, nid: str, payload: dict, *, cfg: config.Config | None = None) -> dict:
    from .dashboard import NID, read_json

    if not NID.fullmatch(nid):
        raise FileNotFoundError
    fields = {"action", "revision", "reason", "via", "reference", "confirmed"}
    if not isinstance(payload, dict) or set(payload) - fields:
        raise ActionError("지원하지 않는 요청 형식입니다.")
    action = payload.get("action")
    if action not in ("approve", "reject", "hold", "unhold", "sent", "reply", "filed"):
        raise ActionError("지원하지 않는 작업입니다.")
    expected = payload.get("revision")
    if not isinstance(expected, str) or len(expected) != 64:
        raise ActionError("공고 상세를 다시 열고 변경해 주세요.", 409)
    reason = _text(payload, "reason", 2000, required=action in ("reject", "reply"))
    via = _text(payload, "via", 100, required=action in ("sent", "filed"))
    reference = _text(payload, "reference", 300)
    if action in ("approve", "sent") and payload.get("confirmed") is not True:
        raise ActionError("원문 검토 또는 실제 송부 여부를 확인해 주세요.")
    if not (data / "cases.db").is_file():
        raise FileNotFoundError
    try:
        # 일일 실행과 파일 교체가 겹치지 않도록 같은 잠금을 쓴다.
        with pipeline.run_lock(data / "run.lock"):
            snap: dict = {}
            try:
                with write_store(data / "cases.db") as store:
                    case = store.get(nid)
                    finding = read_json(data / "findings_g2b.json").get(nid) or {}
                    frozen = case and case.get("scope_kind") and case["status"] in (*cases.ACTIVE, "종결")
                    if not case or case.get("scope_excluded") or not (scope.included(finding) or frozen):
                        raise ActionError("현재 직접생산 운영 범위에 있는 사건만 변경할 수 있습니다.", 409)
                    if revision(store, case, finding, data) != expected:
                        raise ActionError("화면을 연 뒤 근거·공문 또는 처리 상태가 바뀌었습니다. 최신 내용을 다시 확인해 주세요.", 409)
                    if action not in available(case):
                        raise ActionError("현재 상태에서는 이 작업을 처리할 수 없습니다. 최신 내용을 다시 확인해 주세요.", 409)
                    folder = data / "letters" / nid
                    if folder.resolve() != data.resolve() / "letters" / nid:
                        raise ActionError("공문 폴더가 운영 데이터 밖의 경로를 가리킵니다.", 409)
                    if action == "approve":
                        # 임의 데이터 경로에서 운영 공문을 덮어쓰지 않는다.
                        if letter.OUT.resolve() != (data / "letters").resolve():
                            raise ActionError("공문 저장 경로가 운영 데이터와 다릅니다.", 409)
                        pre = case.get("kind") == "사전규격 의견"
                        if pre and "opinion.txt" not in document_hashes(data, nid):
                            raise ActionError("검토할 사전규격 의견 초안이 없습니다.", 409)
                        cfg = cfg if cfg is not None else config.load()
                        _snapshot_letters(folder, data, snap)
                        review.approve(store, nid, reviewer="local-dashboard", reason=reason, cfg=cfg, findings={nid: finding},
                                       stamp=False)
                        store.set(nid, scope_kind=scope.assess(finding)["kind"])
                        approved_files = document_hashes(data, nid)
                        if pre:
                            store.set(nid, letter_sha=approved_files["opinion.txt"])
                        store._hist(nid, "승인", "승인", "승인 문서 확인", "review:local-dashboard",
                                    "승인한 공문·검토 자료의 내용을 기록했습니다.", detail={"files": approved_files})
                    elif action == "reject":
                        store.reject(nid, reviewer="local-dashboard", reason=reason)
                    elif action == "hold":
                        store.hold(nid, reviewer="local-dashboard", reason=reason)
                    elif action == "unhold":
                        store.unhold(nid, reviewer="local-dashboard", reason=reason)
                    elif action == "sent":
                        stamps = [h for h in store.history(nid) if h["action"] == "승인 문서 확인"]
                        if stamps:
                            approved_files = json.loads(stamps[-1]["detail"])["files"]
                            unchanged = bool(approved_files) and document_hashes(data, nid) == approved_files
                        else:
                            unchanged = bool(case.get("letter_sha")) and send.letter_sha(nid, folder) == case["letter_sha"]
                        if not unchanged:
                            raise ActionError("승인된 공문의 내용이 바뀌었거나 승인 문서를 확인할 수 없습니다. 공문과 승인 기록을 다시 확인해 주세요.", 409)
                        store.mark_sent(nid, actor="human:local-dashboard", via=via, note=reason)
                    elif action == "reply":
                        store.reply(nid, actor="human:local-dashboard", note=reason, reference=reference)
                    elif action == "filed":
                        store.filed(nid, actor="human:local-dashboard", via=via, ref=reference)
                    case = store.get(nid)
            except BaseException:
                # DB 는 되돌아가므로, 승인 중 다시 만든 공문 파일도 승인 전 내용으로 되돌린다(잠금을 쥔 채로).
                _restore_letters(snap)
                raise
            finally:
                _drop_snapshot(snap)
    except pipeline.Locked as exc:
        raise ActionError("자동 실행 또는 다른 변경이 진행 중입니다. 완료된 뒤 다시 확인해 주세요.", 409) from exc
    except cases.TransitionError as exc:
        raise ActionError(str(exc), 409) from exc
    labels = {"approve": "승인", "reject": "기각", "hold": "보류", "unhold": "보류 해제",
              "sent": "수동 송부", "reply": "기관 회신", "filed": "공식 접수"}
    return {"nid": nid, "status": case["status"], "message": f"{labels[action]} 기록을 저장했습니다."}


def _snapshot_letters(folder: Path, data: Path, snap: dict) -> None:
    """승인 전 공문 폴더 사본(data/.approve-backup-*). 폴더가 없으면 없었다는 사실만 기록한다."""
    import shutil
    import tempfile

    snap["folder"] = folder
    snap["existed"] = folder.is_dir()
    if snap["existed"]:
        tmp = Path(tempfile.mkdtemp(prefix=".approve-backup-", dir=data))
        shutil.copytree(folder, tmp / "letters", symlinks=True)
        snap["copy"] = tmp


def _restore_letters(snap: dict) -> None:
    import shutil

    folder = snap.get("folder")
    if folder is None:
        return
    if folder.exists():
        shutil.rmtree(folder)
    if snap.get("existed") and snap.get("copy"):
        shutil.copytree(snap["copy"] / "letters", folder, symlinks=True)


def _drop_snapshot(snap: dict) -> None:
    import shutil

    if snap.get("copy"):
        shutil.rmtree(snap["copy"], ignore_errors=True)
