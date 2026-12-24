"""Krisp для службы: порты `Transcriber`, `Cleaner` и `KrispOps` (docs/architecture.md, «Krisp»; ADR 0002, 0003).

- Загрузка, статус, список, текст — официальный Meeting API (`krisp_api.call`); время слов и корзина — мост
  (`bridge.Bridge`: `krisp.tree`, `krisp.trash`).
- **Журнал загрузок** службы — `<MT_HOME>/krisp-imports.jsonl` (`ImportJournal`), по строке на событие:
  `intent` (до `POST /import`: имя, размер, язык), `import` (после ответа: `import_id`), `ready` (`meeting_id`),
  `seen` (шаг слов: имя, источник, приложение и длительность встречи по `krisp.tree`), `failed`, `abandoned`
  (брошенный импорт), `trashed`, `probe` (тестовая встреча пробы, `adapters/krisp_probe.py`: уборка её не
  трогает). Запись — append + fsync, недописанная последняя строка (падение посреди записи) пропускается.
- **Своя встреча** — только `ready` с именем на `mt: ` и с `intent` того же имени раньше в журнале. Только её
  служба читает словами и убирает; чужую (личную встречу владельца) — `NOT_ALLOWED`, мост не зовётся.
- **Сбой между `intent` и `import`** (служба упала, сеть оборвалась после отправки `POST /import`): встреча могла
  создаться. Перед новой загрузкой — поиск по точному имени `mt: <ключ> (<дата>)` в `GET /meetings?q=…`
  (`ownership=mine`); нашлась — она и есть наша (`ready`, `source: list`), нет — загрузка заново. Krisp
  переименовывает встречу по содержанию после расшифровки, поэтому поздний поиск может не найти её — тогда
  загрузка повторится, а первая встреча останется в Krisp (не наша по журналу, уборка её не тронет).
- **Импорт без `ready`** в журнале: статус импорта; `processing`/`ready` — ждём его, `uploading`/`failed` —
  импорт брошен (`abandoned`), загрузка заново.
- **Ожидание** — без частого опроса: шаг `core.retry.poll_delay` 30 с → 60 → 120 → 240 → 5 мин; отмена и пауза
  задания прерывают его не позже чем через секунду.
- **Язык** загрузки — от службы, один на все куски задания (`core/language.py`); пишется в `intent`.
- **Корзина** — только `krisp.trash` моста (`DELETE /v2/meetings/<id>` сайта, как «Move to trash»). Перед ней —
  сверка по свежему `krisp.tree`: ручная загрузка, длительность как у куска; мосту — текущее имя встречи
  (`KrispCleaner`). «Навсегда» и очистку корзины этот модуль не вызывает никогда (тест-страж
  `tests/test_krisp_steps.py`).
- Ошибки — `MTError` с кодом протокола (`adapters/errors.py`): 403 на `POST /import` — `KRISP_NO_SPACE`, сеть
  и 429 — `NETWORK`, нет ключа или 401 — `NOT_LOGGED_IN`, ответ не той формы — `SHAPE`.
- Ключ — Связка ключей, служба `media-transcribe-krisp` (`krisp_api`); на экран и в журнал не попадает.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Final, cast

from ..app.ports import JSON, StepContext
from ..core import chunks, krisp_space, krisp_tree, retry
from ..core import errors as E
from ..core.errors import MTError, StepInterrupted
from . import bridge as bridge_mod
from . import krisp_api
from .bridge import Bridge
from .common import net_reason
from .errors import translated

OWN_PREFIX: Final = chunks.MEETING_PREFIX  # имя встречи службы: `mt: <ключ> (<дата>)` (core/chunks.py, `meeting_name`)
MAX_BYTES: Final = 1024**3  # POST /import принимает до 1 ГБ
UPLOAD_WAIT: Final = 6 * 3600.0  # 13.10.2026 очередь Krisp держала расшифровку 72 мин; 6 ч — с запасом
TRANSCRIPT_WAIT: Final = 6 * 3600.0
STATUSES: Final = frozenset({"uploading", "processing", "ready", "failed"})
LIST_PAGE: Final = 100

type Api = Callable[[str, str, JSON | None], JSON]
type Put = Callable[[str, Path, int, Callable[[int], None], Callable[[], bool]], None]
type Sleep = Callable[[float], None]
type Clock = Callable[[], float]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --- журнал загрузок ---


@dataclass(frozen=True, slots=True)
class NameState:
    """Где остановилась загрузка с этим именем по журналу."""

    phase: str  # none | intent | import | ready
    import_id: str | None = None
    meeting_id: str | None = None


class ImportJournal:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, entry: JSON) -> None:
        line = json.dumps({"at": _now(), **entry}, ensure_ascii=False) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())

    def entries(self) -> Iterator[JSON]:
        if not self.path.is_file():
            return
        with self._lock:
            text = self.path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue  # недописанная строка после падения
            if isinstance(entry, dict):
                yield cast(JSON, entry)

    def state(self, name: str) -> NameState:
        st = NameState("none")
        for e in self.entries():
            if e.get("name") != name:
                continue
            ev = e.get("event")
            if ev == "intent":
                st = NameState("intent")
            elif ev == "import" and isinstance(e.get("import_id"), str):
                st = NameState("import", import_id=str(e["import_id"]))
            elif ev == "ready" and isinstance(e.get("meeting_id"), str):
                st = NameState("ready", import_id=st.import_id, meeting_id=str(e["meeting_id"]))
            elif ev in ("failed", "abandoned"):
                st = NameState("none")
        return st

    def own(self) -> dict[str, str]:
        """Свои встречи: id → имя при загрузке. Только `ready` с именем на `mt: ` после `intent` того же имени."""
        intents: set[str] = set()
        own: dict[str, str] = {}
        for e in self.entries():
            name = e.get("name")
            if not isinstance(name, str) or not name.startswith(OWN_PREFIX):
                continue
            if e.get("event") == "intent":
                intents.add(name)
            elif e.get("event") == "ready" and name in intents and isinstance(e.get("meeting_id"), str):
                own[str(e["meeting_id"])] = name
        return own

    def probes(self) -> set[str]:
        """Тестовые встречи пробы (`probe`, `media-transcribe krisp probe --create`): уборка их не трогает."""
        return {
            str(e["meeting_id"])
            for e in self.entries()
            if e.get("event") == "probe" and isinstance(e.get("meeting_id"), str)
        }

    def trashed(self) -> set[str]:
        return {
            str(e["meeting_id"])
            for e in self.entries()
            if e.get("event") == "trashed" and isinstance(e.get("meeting_id"), str)
        }


# --- общее ---


def _api_default(method: str, path: str, body: JSON | None) -> JSON:
    return krisp_api.call(method, path, body)


class _Reader:
    """Файл для PUT кусками с ходом загрузки. Задание поставили на паузу или отменили (`cancelled()`) —
    следующий кусок не читается: `StepInterrupted` обрывает загрузку, а не ждёт конца гигабайта."""

    def __init__(self, f: IO[bytes], report: Callable[[int], None], cancelled: Callable[[], bool]) -> None:
        self._f = f
        self._report = report
        self._cancelled = cancelled
        self._done = 0

    def read(self, n: int = -1) -> bytes:
        if self._cancelled():
            raise StepInterrupted("PUT файла в Krisp: задание на паузе или отменено")
        chunk = self._f.read(1 << 20 if n < 0 else n)
        self._done += len(chunk)
        self._report(self._done)
        return chunk


def _never() -> bool:
    return False


def put_file(
    url: str, path: Path, size: int, report: Callable[[int], None], cancelled: Callable[[], bool] = _never
) -> None:
    """PUT файла по выданной Krisp ссылке S3; `cancelled()` проверяется перед каждым куском."""
    if not url.startswith("https://"):
        raise MTError(E.SHAPE, "POST /import: ссылка загрузки не https")
    with path.open("rb") as f:
        req = urllib.request.Request(
            url,
            data=cast(Any, _Reader(f, report, cancelled)),
            method="PUT",
            headers={"Content-Length": str(size), "User-Agent": krisp_api.USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, context=krisp_api.CTX, timeout=3600) as r:
                r.read()
        except urllib.error.HTTPError as exc:
            raise MTError(retry.http_code(exc.code), f"PUT файла в Krisp: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise MTError(E.NETWORK, f"PUT файла в Krisp: сеть — {net_reason(exc)}") from None


def _shape(msg: str) -> MTError:
    return MTError(E.SHAPE, f"Krisp API: {msg}")


def _meeting_id(v: object, where: str) -> str:
    if not isinstance(v, str) or not krisp_tree.MEETING_ID.fullmatch(v):
        raise _shape(f"{where}: id встречи — не 32 шестнадцатеричных знака")
    return v


class _StillProcessing(Exception):  # сигнал «ждём дальше», не ошибка
    """409 от API: встреча ещё обрабатывается."""


class _Waiter:
    """Паузы с отменой: спим кусками до секунды и проверяем ctx.cancelled()."""

    def __init__(self, sleep: Sleep, clock: Clock) -> None:
        self.sleep = sleep
        self.clock = clock

    def pause(self, seconds: float, ctx: StepContext) -> None:
        end = self.clock() + seconds
        while (left := end - self.clock()) > 0:
            if ctx.cancelled():
                raise StepInterrupted("ожидание Krisp: задание на паузе или отменено")
            self.sleep(min(left, 1.0))


# --- Transcriber ---


def _configured() -> bool:
    return bridge_mod.installed(bridge_mod.socket_dir()) and krisp_api.configured()


class KrispTranscriber:
    """Порт `Transcriber`: загрузка (официальный API), ожидание текста, слова (мост)."""

    def __init__(  # noqa: PLR0913 — зависимости, все именованные после *
        self,
        journal: ImportJournal,
        bridge: Bridge,
        *,
        api: Api = _api_default,
        put: Put = put_file,
        sleep: Sleep = time.sleep,
        clock: Clock = time.time,
        ready: Callable[[], bool] | None = None,
    ) -> None:
        self.journal = journal
        self.bridge = bridge
        self.api = api
        self._ready = ready or _configured
        self.put = put
        self.wait_ = _Waiter(sleep, clock)
        self.clock = clock

    def _call(
        self,
        method: str,
        path: str,
        body: JSON | None = None,
        *,
        import_call: bool = False,
        processing_ok: bool = False,
    ) -> JSON:
        with translated(import_call=import_call):
            try:
                res = self.api(method, path, body)
            except krisp_api.Processing:
                if processing_ok:
                    raise _StillProcessing from None
                raise
        if not isinstance(res, dict):  # pyright: ignore[reportUnnecessaryIsInstance] — ответ сети, а не тип
            raise _shape(f"{method} {path.split('?', maxsplit=1)[0]}: ответ — не объект")
        return res

    def configured(self) -> bool:
        """Krisp подключён: ключ в Связке есть и мост на этой машине ставили (без него нет слов и уборки)."""
        return self._ready()

    # загрузка

    def upload(self, audio: Path, name: str, language: str, ctx: StepContext) -> str:
        if not name.startswith(OWN_PREFIX):
            raise MTError(E.BAD_REQUEST, f"имя встречи службы начинается на «{OWN_PREFIX}»")
        st = self.journal.state(name)
        if st.phase == "ready" and st.meeting_id:
            return st.meeting_id
        if st.phase == "import" and st.import_id:
            status = self._status(st.import_id)
            if status.get("status") in ("processing", "ready"):
                return self._until_ready(st.import_id, name, ctx)
            self.journal.append({"event": "abandoned", "name": name, "import_id": st.import_id,
                                 "status": status.get("status")})  # fmt: skip
        elif st.phase == "intent":
            found = self.find(name)
            if found:
                self.journal.append({"event": "ready", "name": name, "meeting_id": found, "source": "list"})
                return found
        return self._fresh(audio, name, language, ctx)

    def _fresh(self, audio: Path, name: str, language: str, ctx: StepContext) -> str:
        size = audio.stat().st_size
        if size == 0 or size > MAX_BYTES:
            raise MTError(E.BAD_REQUEST, f"звук {size} байт: Krisp принимает от 1 байта до 1 ГБ")
        self.journal.append({"event": "intent", "name": name, "file": audio.name, "size": size, "language": language})
        created = self._call("POST", "/import", {"title": name, "language": language, "size": size}, import_call=True)
        import_id, url = created.get("import_id"), created.get("url")
        if not isinstance(import_id, str) or not import_id or not isinstance(url, str) or not url:
            raise _shape("POST /import: нет import_id или url")
        self.journal.append({"event": "import", "name": name, "import_id": import_id})
        ctx.progress(0.0, "Загружаю в Krisp")
        self.put(url, audio, size, lambda done: ctx.progress(done / size), ctx.cancelled)
        ctx.progress(None, "Krisp принимает файл")
        return self._until_ready(import_id, name, ctx)

    def _status(self, import_id: str) -> JSON:
        st = self._call("GET", f"/import/{urllib.parse.quote(import_id, safe='')}/status")
        if st.get("status") not in STATUSES:
            raise _shape(f"статус импорта {str(st.get('status'))[:40]!r} неизвестен")
        return st

    def _until_ready(self, import_id: str, name: str, ctx: StepContext) -> str:
        deadline = self.clock() + UPLOAD_WAIT
        n = 0
        while True:
            st = self._status(import_id)
            state = st.get("status")
            if state == "ready" and st.get("meeting_id"):
                mid = _meeting_id(st.get("meeting_id"), "статус импорта")
                self.journal.append({"event": "ready", "name": name, "import_id": import_id, "meeting_id": mid})
                return mid
            if state == "failed":
                self.journal.append({"event": "failed", "name": name, "import_id": import_id,
                                     "error": str(st.get("error") or "")[:300]})  # fmt: skip
                raise MTError(E.INTERNAL, f"Krisp не принял запись: {str(st.get('error') or 'failed')[:200]}")
            if self.clock() >= deadline:
                raise MTError(E.NETWORK, f"импорт {import_id}: за {UPLOAD_WAIT / 3600:g} ч не готов ({state})")
            self.wait_.pause(retry.poll_delay(n), ctx)
            n += 1

    def find(self, name: str) -> str | None:
        """Своя встреча по точному имени в официальном списке (новые первыми); None — не нашлась."""
        q = urllib.parse.urlencode({"q": name, "limit": LIST_PAGE, "ownership": "mine"})
        res = self._call("GET", f"/meetings?{q}")
        rows = res.get("meetings")
        if not isinstance(rows, list):
            raise _shape("GET /meetings: нет списка meetings")
        for raw in cast(list[object], rows):
            if not isinstance(raw, dict):
                raise _shape("GET /meetings: строка — не объект")
            row = cast(JSON, raw)
            if row.get("title") == name:
                return _meeting_id(row.get("id"), "GET /meetings")
        return None

    # ожидание текста

    def wait(self, meeting_id: str, ctx: StepContext) -> None:
        _meeting_id(meeting_id, "wait")
        deadline = self.clock() + TRANSCRIPT_WAIT
        n = 0
        while True:
            try:
                meeting = self._call("GET", f"/meetings/{meeting_id}?fields=transcript", processing_ok=True)
            except _StillProcessing:
                pass  # 409 — встреча ещё обрабатывается
            else:
                tr = meeting.get("transcript")
                if tr is not None and not isinstance(tr, dict):
                    raise _shape("GET /meetings/{id}: transcript — не объект")
                segments = cast(JSON, tr or {}).get("segments")
                if segments is not None and not isinstance(segments, list):
                    raise _shape("GET /meetings/{id}: transcript.segments — не список")
                if segments:
                    return
            if self.clock() >= deadline:
                raise MTError(E.NETWORK, f"встреча {meeting_id}: за {TRANSCRIPT_WAIT / 3600:g} ч текста нет")
            self.wait_.pause(retry.poll_delay(n), ctx)
            n += 1

    # слова

    def words(self, meeting_id: str, ctx: StepContext) -> JSON:
        own = self.journal.own()
        if meeting_id not in own:
            raise MTError(E.NOT_ALLOWED, f"встреча {meeting_id} не из журнала загрузок службы — не читаю")
        tree = self.bridge.krisp_tree(meeting_id)
        words = krisp_tree.words_json(tree, meeting_id)
        # Что Krisp говорит о встрече сейчас — в журнал: имя (Krisp переименовывает после расшифровки), источник,
        # длительность. Уборка сверяет их заново, а журнал объясняет владельцу, что было.
        self.journal.append({"event": "seen", "name": own[meeting_id], "meeting_id": meeting_id,
                             **_seen(krisp_tree.facts(tree))})  # fmt: skip
        return words


# --- Cleaner ---


def _seen(f: JSON) -> JSON:
    """Сведения `krisp_tree.facts` для журнала: имя Krisp — отдельным полем, имя журнала остаётся `name`."""
    return {"krisp_name": f["name"], "meeting_source": f["meeting_source"], "app_name": f["app_name"],
            "duration": f["duration"]}  # fmt: skip


class KrispCleaner:
    """Порт `Cleaner`: только своя встреча и только в корзину (мост `krisp.trash`).

    Порядок: id — из своего журнала (`ready` после `intent` того же имени), иначе `NOT_ALLOWED` без моста; уже
    убрана по журналу — ничего. Затем снова `krisp.tree` по этому id: ручная загрузка и длительность совпадает с
    куском (`krisp_tree.own_upload`), иначе `NOT_ALLOWED` — встреча не тронута. Мосту — имя, которое у встречи
    сейчас: Krisp переименовывает её после расшифровки, а мост сверяет текущее имя (до 05.12.2026 служба
    передавала имя из журнала, и переименованная встреча оставалась в Krisp с `NOT_ALLOWED`). Встречи уже нет
    (`krisp.tree` — `UNAVAILABLE`) — отметка `trashed` с `gone`, мост не зовётся."""

    def __init__(self, journal: ImportJournal, bridge: Bridge) -> None:
        self.journal = journal
        self.bridge = bridge

    def trash(self, meeting_id: str, seconds: float | None, ctx: StepContext) -> None:
        own = self.journal.own()
        name = own.get(meeting_id)
        if name is None:
            raise MTError(E.NOT_ALLOWED, f"встреча {meeting_id} не из журнала загрузок службы — в корзину не убираю")
        if meeting_id in self.journal.probes():
            raise MTError(E.NOT_ALLOWED, f"встреча {meeting_id} — тестовая встреча пробы, в корзину не убираю")
        if meeting_id in self.journal.trashed():
            return
        try:
            tree = self.bridge.krisp_tree(meeting_id)
        except MTError as err:
            if err.code != E.UNAVAILABLE:
                raise
            self.journal.append({"event": "trashed", "name": name, "meeting_id": meeting_id, "gone": True,
                                 "already": False, "hard_delete_at": None})  # fmt: skip
            return
        seen = krisp_tree.own_upload(meeting_id, tree, seconds)
        res = self.bridge.krisp_trash(meeting_id, str(seen["name"]))
        self.journal.append(
            {
                "event": "trashed",
                "name": name,
                "meeting_id": meeting_id,
                **_seen(seen),
                "unit": seen["unit"],
                "seconds": seconds,
                "gone": bool(res.get("gone")),
                "already": bool(res.get("already")),
                "hard_delete_at": res.get("hard_delete_at"),
            }
        )


# --- проба и место ---


class KrispOps:
    """Порт `KrispOps`: ежедневная проба моста и место в хранилище."""

    def __init__(self, bridge: Bridge, *, list_limit: int = LIST_PAGE, max_pages: int = 200) -> None:
        self.bridge = bridge
        self.list_limit = list_limit
        self.max_pages = max_pages

    def probe(self, meeting_id: str) -> JSON:
        """`krisp.tree` тестовой встречи: форма ответа та и слова есть. Иначе — `SHAPE` (или код моста)."""
        _meeting_id(meeting_id, "тестовая встреча")
        words = krisp_tree.words_json(self.bridge.krisp_tree(meeting_id), meeting_id)
        n = len(cast(list[object], words["words"]))
        if n == 0:
            raise MTError(E.SHAPE, "проба Krisp: у тестовой встречи пустая расшифровка — сайт поменял API?")
        return {"ok": True, "words": n}

    def space(self, limit_bytes: int | None) -> JSON:
        """Сумма `storage_size` по внутреннему списку встреч (мост `krisp.list`, страницами)."""
        rows: list[object] = []
        for page in range(1, self.max_pages + 1):
            res = self.bridge.call("krisp.list", {"page": page, "limit": self.list_limit})
            if not isinstance(res, dict) or not isinstance(cast(JSON, res).get("rows"), list):
                raise MTError(E.SHAPE, "мост krisp.list: нет rows")
            batch = cast(list[object], cast(JSON, res)["rows"])
            rows.extend(batch)
            if len(batch) < self.list_limit:
                break
        else:
            raise MTError(E.SHAPE, f"мост krisp.list: больше {self.max_pages} страниц")
        return krisp_space.summarize(rows, limit_bytes)


def from_home(home: Path, bridge: Bridge | None = None) -> tuple[KrispTranscriber, KrispCleaner, KrispOps]:
    """Сборка для `serve`: журнал в корне службы, один мост на все три порта."""
    b = bridge or Bridge()
    journal = ImportJournal(home / "krisp-imports.jsonl")
    return KrispTranscriber(journal, b), KrispCleaner(journal, b), KrispOps(b)


__all__ = ["OWN_PREFIX", "ImportJournal", "KrispCleaner", "KrispOps", "KrispTranscriber", "from_home"]
