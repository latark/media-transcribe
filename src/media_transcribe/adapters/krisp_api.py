# Ответы ffprobe, Krisp, демона CDP и yt-dlp — JSON без схемы; код перенесён из expert-corpus без
# переписывания, поэтому строгий pyright не требует здесь типов у полей этих ответов (остальное — strict).
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Расшифровка через официальный Krisp Meeting API (https://meeting-api-docs.krisp.ai).

Перенесено из expert-corpus/krisp.py без изменения поведения (docs/architecture.md, «Порядок работ», шаг 2).

Ключ создаёт пользователь: Krisp → Settings → Integrations → Developer Tools → API → Create (право
Write). Лежит в Связке ключей, служба `KEYCHAIN_SERVICE` (`expert-corpus-krisp`, общий с expert-corpus);
на экран и в логи не выводится.

Поток: `POST /import` (язык, размер) → файл `PUT` по выданной ссылке → `GET /import/{id}/status` до
`ready` → `meeting_id` → `GET /meetings/{id}?fields=transcript` — фрагменты речи со временем начала и
конца. Экспорт `.md` из интерфейса склеивает речь одного спикера в блок на всю запись; фрагменты
API дают настоящие минуты.

`ready` у импорта значит лишь «встреча создана»: расшифровка идёт дальше, и до её конца API отдаёт
встречу со статусом `ready`, но с пустым списком фрагментов (документация обещает 409 — на деле
13.10.2026 был 200 и пусто). Поэтому ждём именно фрагменты.

Папок, меток и удаления в API нет (всего 7 методов, см. docs/krisp-api.md). В аккаунте есть и личные
встречи владельца, а ключ видит все. Поэтому два журнала (themis-0010):
- журнал импорта (`IMPORTS` и, если передан, журнал задания) — только события нашей загрузки: `import`,
  `ready` с ID созданной встречи, `failed`. Удалять можно только встречу из `ready` журнала импорта своего
  задания (`own_meetings`);
- журнал действий (`JOURNAL`) — `transcribed`, `fetched`, `trashed`. `corpus krisp fetch` пишет сюда любую
  встречу, в том числе личную; уборка этот журнал не читает.
Любой неожиданный ответ — ошибка с кодом и началом тела, без молчаливых пропусков.

Пути журналов — атрибуты модуля `JOURNAL` и `IMPORTS`, их читают в момент вызова. По умолчанию — журналы
данных expert-corpus (`state/krisp/` в `$EXPERT_CORPUS_DATA` или `~/projects/expert-corpus/data`): уборку
(`tools/krisp_trash.py`) запускают отдельно, и её событие `trashed` должно попасть туда, где его ищет
`corpus add`. Вызывающий может присвоить свои пути.

Только стандартная библиотека: модуль загружают `tools/krisp_*.py` под `python3 -I`.
"""

import bisect
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.errors import MediaError
from ..core.transcript import HALLUCINATIONS, clean_text
from .common import Log, ssl_context

type Meeting = dict[str, Any]


def _expert_corpus_data() -> Path:
    """Папка данных expert-corpus — как `config.DATA_DIR` там (переменная, новый путь, путь до 13.10.2026)."""
    if os.environ.get("EXPERT_CORPUS_DATA"):
        return Path(os.environ["EXPERT_CORPUS_DATA"]).expanduser()
    default = Path("~/projects/expert-corpus/data").expanduser()
    legacy = Path("~/projects/expert-corpus-data").expanduser()
    return default if default.exists() or not legacy.exists() else legacy


API = "https://meeting-api.krisp.ai/v1"
KEYCHAIN_SERVICE = "expert-corpus-krisp"  # служба Связки ключей с ключом Krisp (учётная запись token)
CTX = ssl_context()  # python.org-сборка не видит системные сертификаты
STATE_DIR = _expert_corpus_data() / "state" / "krisp"
JOURNAL = STATE_DIR / "journal.jsonl"  # действия: transcribed, fetched, trashed
IMPORTS = STATE_DIR / "imports.jsonl"  # наши загрузки: import, ready, failed
PARAGRAPH_SECONDS = 30  # соседние фрагменты одного спикера склеиваются примерно до полуминуты
PARAGRAPH_MAX_SECONDS = 60  # абзац по словам рвём и без конца предложения: ссылка не дальше минуты
SENTENCE_END = (".", "?", "!", "…")
# Фразы-сбои распознавания (HALLUCINATIONS) и их чистка (clean_text) живут в core/transcript.py: ими же
# пользуется transcript.md службы. Здесь — те же объекты, для lib и expert-corpus.


# Cloudflare перед API отвечает «error code: 1010» на подпись клиента Python-urllib по умолчанию
USER_AGENT = "expert-corpus/0.1 (+https://meeting-api-docs.krisp.ai)"


class KrispError(MediaError):
    """Ошибка API Krisp. `status` — код HTTP ответа (None — ответа не было или ошибка не HTTP), `network` —
    сеть или лимит запросов не дали ответа за все попытки. По ним служба выбирает код протокола
    (`core.retry.http_code`); текст ошибки прежний — его читает expert-corpus."""

    def __init__(self, message: str, *, status: int | None = None, network: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.network = network


KEY_TIMEOUT = 30  # `security` ждёт разблокировки Связки ключей без предела: без него шаг повис бы навсегда


def _key() -> str:
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", "token", "-w"],
            capture_output=True,
            text=True,
            check=False,
            timeout=KEY_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        # Связка заперта или ждёт ответа на окно доступа: нужен владелец (код NOT_LOGGED_IN — пауза очереди).
        raise KrispError(
            f"Связка ключей не отдала ключ Krisp за {KEY_TIMEOUT} с — откройте Связку ключей и разрешите доступ"
        ) from None
    key = r.stdout.strip()
    if r.returncode != 0 or not key:
        raise KrispError(f"нет ключа Krisp в Связке ключей (служба {KEYCHAIN_SERVICE}) — см. docs/krisp-api.md")
    if not key.startswith("krsp_"):  # частая ошибка: в буфере обмена при сохранении был не ключ
        raise KrispError("в Связке ключей лежит не ключ Krisp (ключ начинается на krsp_) — сохраните заново")
    return key


class Processing(KrispError):
    """409: встреча ещё обрабатывается."""


def _call(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(6):
        req = urllib.request.Request(
            API + path,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {_key()}", "Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, context=CTX, timeout=120) as r:
                text = r.read().decode()
                return json.loads(text) if text else {}
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode(errors="replace")
            # 429 — лимит 5 запросов/с на аккаунт; ACTION_IN_PROCESS — другой импорт ещё стартует
            if e.code == 429 or (e.code == 400 and "ACTION_IN_PROCESS" in detail):
                time.sleep(2**attempt)
                continue
            if e.code == 409:
                raise Processing(f"{method} {path}: 409 {detail}", status=409) from None
            raise KrispError(f"{method} {path}: {e.code} {detail}", status=e.code) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            # обрыв сети или TLS (13.10.2026: «UNEXPECTED_EOF_WHILE_READING» посреди долгого ожидания)
            if attempt == 5:
                raise KrispError(f"{method} {path}: сеть — {e}", network=True) from None
            time.sleep(2**attempt)
    raise KrispError(f"{method} {path}: не ответил после 6 попыток (лимит запросов или сеть)", network=True)


def call(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Запрос к официальному API: ключ из Связки, повторы на 429 и сети. Для адаптеров службы
    (`adapters/krisp.py`); ошибки — `KrispError` со `status`/`network`."""
    return _call(method, path, body)


def me() -> dict[str, Any]:
    return _call("GET", "/me")


def _journal(entry: dict[str, Any], *paths: Path) -> None:
    """Запись в журнал действий или, если переданы пути, в эти журналы."""
    entry = {"at": datetime.now(UTC).isoformat(timespec="seconds"), **entry}
    for path in paths or (JOURNAL,):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def import_file(  # noqa: PLR0913, PLR0917 — сигнатура из expert-corpus/krisp.py
    path: Path,
    title: str,
    language: str = "ru",
    wait_minutes: int = 120,
    log: Log = print,
    job_imports: Path | None = None,
) -> str:
    """Загрузить запись, дождаться расшифровки. Возвращает meeting_id.

    Отдельного «загрузка закончена» нет: сам PUT файла создаёт встречу и запускает расшифровку.
    События загрузки — в общий журнал импорта и в журнал задания `job_imports`: по нему уборка узнаёт,
    какие встречи создало именно это задание (themis-0010).
    """
    imports = (IMPORTS, job_imports) if job_imports else (IMPORTS,)
    size = path.stat().st_size
    if size > 1024**3:
        raise KrispError(f"файл больше 1 ГБ ({size} байт) — Krisp не примет")
    created = _call("POST", "/import", {"title": title, "language": language, "size": size})
    import_id, url = created.get("import_id"), created.get("url")
    if not import_id or not url:
        raise KrispError(f"POST /import: нет import_id или url в ответе: {str(created)[:200]}")
    _journal({"event": "import", "file": path.name, "size": size, "title": title, "import_id": import_id}, *imports)
    log(f"импорт {import_id}: загружаю {size // 1_000_000} МБ…")
    with path.open("rb") as f:
        req = urllib.request.Request(
            url, data=f, method="PUT", headers={"Content-Length": str(size), "User-Agent": USER_AGENT}
        )
        try:
            urllib.request.urlopen(req, context=CTX, timeout=3600).read()
        except urllib.error.HTTPError as e:
            raise KrispError(f"PUT файла: {e.code} {e.read()[:200].decode(errors='replace')}") from None
    log("файл загружен, жду расшифровку…")
    deadline = time.time() + wait_minutes * 60
    status: dict[str, Any] = {}
    while time.time() < deadline:
        status = _call("GET", f"/import/{import_id}/status")
        state = status.get("status")
        if state == "ready" and status.get("meeting_id"):
            _journal(
                {"event": "ready", "import_id": import_id, "meeting_id": status["meeting_id"], "title": title}, *imports
            )
            log(f"встреча {status['meeting_id']} создана, жду расшифровку…")
            wait_transcript(status["meeting_id"], max(1, int((deadline - time.time()) / 60)))
            return status["meeting_id"]
        if state not in ("uploading", "processing"):
            _journal(
                {"event": "failed", "import_id": import_id, "status": state, "error": status.get("error")}, *imports
            )
            raise KrispError(f"импорт {import_id}: статус {state!r} — {status.get('error') or str(status)[:200]}")
        time.sleep(15)
    raise KrispError(f"импорт {import_id}: за {wait_minutes} мин не готов (последний статус {status.get('status')!r})")


def wait_transcript(meeting_id: str, wait_minutes: int = 120) -> int:
    """Ждать, пока у встречи появятся фрагменты расшифровки. Возвращает их число."""
    deadline = time.time() + wait_minutes * 60
    while time.time() < deadline:
        try:
            meeting = _call("GET", f"/meetings/{meeting_id}?fields=transcript")
            count = len((meeting.get("transcript") or {}).get("segments") or [])
            if count:
                _journal({"event": "transcribed", "meeting_id": meeting_id, "segments": count})
                return count
        except Processing:
            pass
        time.sleep(30)
    raise KrispError(
        f"встреча {meeting_id}: за {wait_minutes} мин расшифровка не появилась — "
        f"позже `corpus krisp fetch {meeting_id} …`"
    )


def transcript_markdown(meeting: Meeting) -> str:
    """Фрагменты Krisp → текст в формате корпуса: «Спикер | ММ:СС», под ним абзац.

    Минуты у Krisp не переходят в часы, разбор корпуса это понимает («125:30»).
    """
    tr: dict[str, Any] = meeting.get("transcript") or {}
    speakers: dict[str, Any] = tr.get("speakers") or {}
    segments: list[dict[str, Any]] = tr.get("segments") or []
    if not segments:
        raise KrispError("в ответе нет фрагментов расшифровки (transcript.segments)")

    def name(idx: object) -> str:
        return _speaker_name(speakers, idx)

    out: list[str] = []
    current: object = None
    start = 0.0
    texts: list[str] = []
    for seg in segments:
        speaker, seg_start = seg.get("speaker"), float(seg.get("start") or 0)
        if texts and (speaker != current or seg_start - start >= PARAGRAPH_SECONDS):
            out.append(f"{name(current)} | {_mmss(start)}\n{' '.join(texts)}\n")
            texts = []
        if not texts:
            current, start = speaker, seg_start
        texts.append((seg.get("text") or "").strip())
    out.append(f"{name(current)} | {_mmss(start)}\n{' '.join(texts)}\n")
    return "\n".join(out)


def words_markdown(words: Sequence[Sequence[Any]], meeting: Meeting) -> str:
    """Слова со временем со страницы встречи → «Спикер | ММ:СС» + абзац.

    API отдаёт речь одного спикера одним фрагментом на всю запись (вебинар 12.10.2026: 21 448 слов —
    один фрагмент 0:00–2:18:13). Время каждого слова есть только на странице встречи
    (`[data-speech-time]`, снимает `tools/krisp_words.py`). Абзац закрываем на конце предложения, когда он
    набрал ~30 с, и принудительно через 60 с. Слово — пара `[секунда, слово]` или тройка
    `[секунда, слово, спикер]` (так пишет `tools/krisp_words.py`: `speakerIndex` реплики); спикер — из третьего
    поля, а без него (или при `null`) — из фрагмента API, куда попадает время слова.
    """
    tr: dict[str, Any] = meeting.get("transcript") or {}
    speakers: dict[str, Any] = tr.get("speakers") or {}
    segments: list[dict[str, Any]] = sorted(tr.get("segments") or [], key=lambda s: float(s.get("start") or 0))
    if not words:
        raise KrispError("нет слов со временем")
    starts = [float(s.get("start") or 0) for s in segments]

    def speaker_at(t: float) -> object:
        i = bisect.bisect_right(starts, t) - 1
        return segments[max(i, 0)].get("speaker") if segments else None

    out: list[str] = []
    current: object = None
    start = 0.0
    texts: list[str] = []
    for raw_t, raw_word, *rest in words:  # [секунда, слово] или [секунда, слово, спикер] (tools/krisp_words.py)
        t, word = float(raw_t), str(raw_word).strip()
        if not word:
            continue
        # Спикер слова со страницы точнее фрагмента API: API отдаёт речь спикера одним куском на всю запись
        speaker = rest[0] if rest and rest[0] is not None else speaker_at(t)
        if texts:
            age = t - start
            sentence_done = texts[-1].endswith(SENTENCE_END)
            if speaker != current or (sentence_done and age >= PARAGRAPH_SECONDS) or age >= PARAGRAPH_MAX_SECONDS:
                paragraph = clean_text(" ".join(texts))
                if paragraph:
                    out.append(f"{_speaker_name(speakers, current)} | {_mmss(start)}\n{paragraph}\n")
                texts = []
        if not texts:
            current, start = speaker, t
        texts.append(word)
    paragraph = clean_text(" ".join(texts))
    if paragraph:
        out.append(f"{_speaker_name(speakers, current)} | {_mmss(start)}\n{paragraph}\n")
    return "\n".join(out)


def _speaker_name(speakers: dict[str, Any], idx: object) -> str:
    s: dict[str, Any] = speakers.get(str(idx)) or {}
    full = " ".join(p for p in (s.get("first_name"), s.get("last_name")) if p)
    return full or f"Speaker {idx}"


def _mmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60:02d}:{s % 60:02d}"


def fetch(meeting_id: str) -> Meeting:
    meeting = _call("GET", f"/meetings/{meeting_id}?fields=title,duration,language,transcript")
    _journal(
        {
            "event": "fetched",
            "meeting_id": meeting_id,
            "segments": len((meeting.get("transcript") or {}).get("segments") or []),
        }
    )
    return meeting


OWN_PREFIX = "corpus:"  # так expert-corpus (`add.py`, `corpus krisp import`) называет встречу при загрузке


def own_meetings(journal: Path) -> set[str]:
    """ID встреч, которые создал импорт по журналу импорта `journal`: только их можно удалять из Krisp.

    Журнал передаётся явно — журнал импорта своего задания (themis-0010); по умолчанию ничего не читаем.
    Своя — только та, что появилась из нашего импорта: событие `ready` с названием загрузки на `corpus:`.
    Другие события с ID (`fetched`, `transcribed`, `trashed`) не в счёт, даже если журнал перепутали
    с журналом действий: `corpus krisp fetch` пишет их для любой встречи, в том числе личной. Название —
    то, что мы дали при загрузке, а не нынешнее: Krisp переименовывает встречу по содержанию.
    """
    if not journal.exists():
        return set()
    own: set[str] = set()
    with journal.open(encoding="utf-8") as f:
        for line in f:
            entry: dict[str, Any] = json.loads(line) if line.strip() else {}
            if (
                entry.get("event") == "ready"
                and entry.get("meeting_id")
                and str(entry.get("title") or "").startswith(OWN_PREFIX)
            ):
                own.add(entry["meeting_id"])
    return own


def trashed_meetings(journal: Path | None = None) -> set[str]:
    """ID встреч, которые уборка (`tools/krisp_trash.py`) убрала в корзину, — события `trashed` журнала
    действий. По ним повторный `corpus add` узнаёт, что посредник уже убрал встречи задания (themis-0011)."""
    journal = journal or JOURNAL
    if not journal.exists():
        return set()
    out: set[str] = set()
    with journal.open(encoding="utf-8") as f:
        for line in f:
            try:
                entry: dict[str, Any] = json.loads(line) if line.strip() else {}
            except json.JSONDecodeError:
                continue
            if entry.get("event") == "trashed" and entry.get("meeting_id"):
                out.add(entry["meeting_id"])
    return out


__all__ = [
    "HALLUCINATIONS",
    "KrispError",
    "call",
    "clean_text",
    "fetch",
    "import_file",
    "me",
    "own_meetings",
    "transcript_markdown",
    "trashed_meetings",
    "wait_transcript",
    "words_markdown",
]
