"""Отказ YouTube «слишком много запросов» (429): без cookies аккаунта, перерыв вместо скорых повторов.

Субтитры: задание идёт на звук и Krisp, следующие задания YouTube субтитры не просят до конца перерыва.
Сведения о записи или скачивание: все задания YouTube ждут конца перерыва, задания с файлами идут дальше.
Время — подставные часы: `asyncio.sleep` службы двигает их, а не ждёт по-настоящему.
"""

import asyncio
import itertools
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest
from fakes import Fakes, synthetic_words

from media_transcribe.adapters import subtitles
from media_transcribe.adapters.store import SQLiteStore
from media_transcribe.app import service as service_mod
from media_transcribe.app.paths import Paths
from media_transcribe.app.ports import JSON, Job, Options
from media_transcribe.app.service import RetryPolicy, Service
from media_transcribe.core import cooldown
from media_transcribe.core import errors as E
from media_transcribe.core.errors import MTError, RateLimited
from media_transcribe.core.states import State

S = State
URL1 = "https://www.youtube.com/watch?v=AbCdEfGhI_1"
URL2 = "https://www.youtube.com/watch?v=AbCdEfGhI_2"
T0 = 1_800_000_000.0
ALL_BASE, ALL_CAP = cooldown.LIMITS[cooldown.ALL]
SUBS_BASE, SUBS_CAP = cooldown.LIMITS[cooldown.SUBS]
JSON_LINE = '{"id": "x", "title": "t", "formats": []}'
ERR_429 = "ERROR: [youtube] x: Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests"


class Env:
    def __init__(self, root: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
        self.t = [T0]
        self.paths = Paths(home=root / "home", out_root=root / "out")
        self.fakes = fakes
        self.store = SQLiteStore(self.paths.db)
        self.service = Service(
            self.store, fakes.ports, self.paths, clock=lambda: self.t[0], policy=RetryPolicy(base=0.001, cap=0.002)
        )
        self.events: list[tuple[str, JSON]] = []
        self.service.subscribe(lambda e, d: self.events.append((e, d)))
        real_sleep = asyncio.sleep

        async def virtual_sleep(seconds: float) -> None:
            self.t[0] += seconds
            await real_sleep(0)

        monkeypatch.setattr(service_mod.asyncio, "sleep", virtual_sleep)

    def add(self, target: str, **opts: object) -> Job:
        job, _ = asyncio.run(self.service.add(target, Options(**opts)))  # pyright: ignore[reportArgumentType]
        return job

    def drain(self) -> int:
        return asyncio.run(self.service.drain())

    def job(self, job_id: int) -> Job:
        job = self.store.get(job_id)
        assert job is not None
        return job

    def alerts(self) -> list[JSON]:
        return [d for e, d in self.events if e == "alert"]


def _started(env: Env, job_id: int, step: State) -> list[float]:
    return [datetime.fromisoformat(a.started).timestamp() for a in env.store.attempts(job_id) if a.step is step]


# --- ядро перерыва ---


def test_cooldown_grows_with_streak_and_caps() -> None:
    st: cooldown.State = {}
    st = cooldown.hit(st, cooldown.ALL, 0.0)
    assert st[cooldown.ALL] == {"until": ALL_BASE, "streak": 1.0}
    assert cooldown.hit(st, cooldown.ALL, 100.0) is st  # отказ внутри перерыва серию не растит
    st = cooldown.hit(st, cooldown.ALL, 20000.0)
    assert st[cooldown.ALL]["until"] == 20000.0 + 2 * ALL_BASE
    for _ in range(10):
        st = cooldown.hit(st, cooldown.ALL, st[cooldown.ALL]["until"])
    last = st[cooldown.ALL]
    nxt = cooldown.hit(st, cooldown.ALL, last["until"])
    assert nxt[cooldown.ALL]["until"] - last["until"] == ALL_CAP
    assert cooldown.clear(nxt, cooldown.ALL) == {}


def test_cooldown_all_covers_subtitles_and_parse_is_strict() -> None:
    st = cooldown.hit({}, cooldown.ALL, 0.0)
    assert cooldown.until(st, cooldown.SUBS, 10.0) == ALL_BASE
    assert cooldown.until(st, cooldown.SUBS, ALL_BASE) is None
    sub = cooldown.hit({}, cooldown.SUBS, 0.0)
    assert cooldown.until(sub, cooldown.ALL, 10.0) is None
    assert cooldown.parse(st) == st
    assert cooldown.parse({"youtube": {"until": "x", "streak": 1}, "other": 1}) == {}
    assert cooldown.parse(None) == {}
    assert cooldown.soonest({**st, **sub}, 10.0) == ALL_BASE
    assert cooldown.soonest(st, ALL_BASE + 1) is None
    assert sub[cooldown.SUBS]["until"] == SUBS_BASE


# --- вывод yt-dlp ---


def test_failure_429_is_rate_limited_and_reason_is_error_line() -> None:
    out = f"WARNING: что-то\n{ERR_429}\n" + JSON_LINE
    err = subtitles.failure(out, cookies_used=False)
    assert isinstance(err, RateLimited)
    assert err.code == E.NETWORK
    assert "HTTP Error 429" in err.message
    assert JSON_LINE not in err.message


def test_reason_skips_json_without_error_line() -> None:
    assert subtitles.reason("plain problem\n" + JSON_LINE) == "plain problem"
    assert subtitles.reason("") == "?"
    assert subtitles.failure("ERROR: HTTP Error 503\n" + JSON_LINE, False).code == E.NETWORK
    assert not isinstance(subtitles.failure("ERROR: HTTP Error 503", False), RateLimited)


def test_429_never_uses_account_cookies(tmp_path: Path) -> None:
    """Даже если YouTube вместе с 429 просит «Sign in to confirm», cookies аккаунта не подставляются."""
    calls: list[list[str]] = []
    out = f"ERROR: Sign in to confirm you’re not a bot. HTTP Error 429: Too Many Requests\n{JSON_LINE}"

    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, out, "")

    @contextmanager
    def cookies() -> Generator[Path]:
        raise AssertionError("cookies аккаунта запрошены на отказ 429")
        yield tmp_path / "c.txt"

    done, used = subtitles.fetch_with_login_fallback(URL1, tmp_path, False, run, cookies)
    assert not used and len(calls) == 1 and done.returncode == 1
    assert not subtitles.needs_login(out)
    assert subtitles.needs_login("ERROR: Sign in to confirm you’re not a bot")


# --- служба ---


def test_subtitles_429_goes_to_krisp_and_next_job_skips_subtitles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env(tmp_path, Fakes(subs=synthetic_words("subtitles")), monkeypatch)
    env.fakes.fail["subtitles"] = [RateLimited("площадка: слишком много запросов")]
    first = env.add(URL1)
    env.drain()
    assert env.job(first.id).state is S.DONE
    assert env.fakes.calls["subtitles"] == 1
    assert env.fakes.calls["upload"] == 1  # расшифровка по звуку
    alert = env.alerts()[-1]
    assert alert["title"] == "YouTube: слишком много запросов" and "субтитры не прошу" in str(alert["body"])
    # Второе задание в перерыве: субтитры не просит, сразу звук.
    second = env.add(URL2)
    env.drain()
    assert env.job(second.id).state is S.DONE
    assert env.fakes.calls["subtitles"] == 1
    assert env.fakes.calls["upload"] == 2
    # После перерыва — снова субтитры, удачный заход сбрасывает серию.
    env.t[0] += SUBS_BASE + 1
    third = env.add("https://www.youtube.com/watch?v=AbCdEfGhI_3")
    env.drain()
    assert env.job(third.id).state is S.DONE
    assert env.fakes.calls["subtitles"] == 2
    assert env.fakes.calls["upload"] == 2
    assert cooldown.SUBS not in cooldown.parse(env.store.queue_get("youtube_cooldown"))


def test_probe_429_holds_youtube_jobs_but_files_go_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, Fakes(), monkeypatch)
    env.fakes.fail["probe"] = [RateLimited("площадка: слишком много запросов")]
    yt1 = env.add(URL1)
    yt2 = env.add(URL2)
    f = tmp_path / "rec.mp3"
    f.write_bytes(b"synthetic")
    local = env.add(str(f))
    env.drain()
    for j in (yt1, yt2, local):
        assert env.job(j.id).state is S.DONE
    first_try, retry_at = _started(env, yt1.id, S.PROBING)
    assert retry_at - first_try >= ALL_BASE  # повтор — только после перерыва
    assert _started(env, yt2.id, S.PROBING)[0] >= T0 + ALL_BASE  # соседнее задание YouTube ждало
    assert _started(env, local.id, S.PROBING)[0] < T0 + ALL_BASE  # файл — без ожидания
    assert env.job(yt1.id).attempt == 0
    assert cooldown.ALL not in cooldown.parse(env.store.queue_get("youtube_cooldown"))  # удача сбросила серию
    assert any("задания YouTube ждут" in str(a["body"]) for a in env.alerts())


def test_repeated_probe_429_grows_pause_and_never_kills_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказы 429 подряд — не сбои задания: попытки не засчитываются, перерыв растёт, после него — успех."""
    env = Env(tmp_path, Fakes(), monkeypatch)
    env.fakes.fail["probe"] = [RateLimited(f"429 #{i}") for i in range(7)]  # больше потолка попыток (5)
    job = env.add(URL1)
    env.drain()
    assert env.job(job.id).state is S.DONE
    starts = _started(env, job.id, S.PROBING)
    assert len(starts) == 8
    gaps = [b - a for a, b in itertools.pairwise(starts)]
    assert gaps[0] >= ALL_BASE and gaps[1] >= 2 * ALL_BASE
    assert max(gaps) <= ALL_CAP + 1


def test_no_busy_wait_when_due_retry_is_held_by_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Обычный повтор задания YouTube созрел, но идёт перерыв: служба спит до конца перерыва, а не по 10 мс."""
    env = Env(tmp_path, Fakes(), monkeypatch)
    env.fakes.fail["probe"] = [MTError(E.NETWORK, "503"), RateLimited("429")]
    a = env.add(URL1)
    b = env.add(URL2)
    sleeps: list[float] = []
    inner = service_mod.asyncio.sleep

    async def counting(seconds: float) -> None:
        sleeps.append(seconds)
        await inner(seconds)

    monkeypatch.setattr(service_mod.asyncio, "sleep", counting)
    env.drain()
    assert env.job(a.id).state is S.DONE and env.job(b.id).state is S.DONE
    assert len(sleeps) <= 4, sleeps
    assert sum(sleeps) >= ALL_BASE


def test_drain_returns_when_only_paused_youtube_job_remains(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, Fakes(), monkeypatch)
    env.service._cool_save(cooldown.hit({}, cooldown.ALL, T0))  # pyright: ignore[reportPrivateUsage]
    job = env.add(URL1)
    env.service.pause(job.id)
    env.drain()
    assert env.t[0] == T0  # не ждал перерыва
    assert env.job(job.id).state is S.PAUSED


def test_non_youtube_rate_limit_is_plain_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, Fakes(), monkeypatch)
    env.fakes.fail["probe"] = [RateLimited("429")]
    job = env.add("https://rutube.ru/video/0123456789abcdef0123456789abcdef/")
    env.drain()
    assert env.job(job.id).state is S.DONE
    first_try, retry_at = _started(env, job.id, S.PROBING)
    assert retry_at - first_try < 60
    assert env.store.queue_get("youtube_cooldown") is None


def test_plain_network_error_on_youtube_does_not_cool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, Fakes(), monkeypatch)
    env.fakes.fail["probe"] = [MTError(E.NETWORK, "503")]
    job = env.add(URL1)
    env.drain()
    assert env.job(job.id).state is S.DONE
    assert env.store.queue_get("youtube_cooldown") is None


# --- бюджет роликов в час ---


def test_budget_until_core() -> None:
    starts = [float(i) for i in range(5)]
    assert cooldown.budget_until(starts, 10.0, per_hour=6) is None
    assert cooldown.budget_until(starts, 10.0, per_hour=5) == 0.0 + cooldown.HOUR
    assert cooldown.budget_until(starts, cooldown.HOUR + 0.5, per_hour=4) == 1.0 + cooldown.HOUR  # старейший вышел
    assert cooldown.recent([*starts, 99999.0], 10.0) == starts


def test_hourly_budget_holds_new_youtube_videos_not_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cooldown, "BUDGET_PER_HOUR", 2)
    env = Env(tmp_path, Fakes(), monkeypatch)
    jobs = [env.add(f"https://www.youtube.com/watch?v=AbCdEfGhI_{i}") for i in range(3)]
    f = tmp_path / "rec.mp3"
    f.write_bytes(b"synthetic")
    local = env.add(str(f))
    env.drain()
    assert all(env.job(j.id).state is S.DONE for j in [*jobs, local])
    probes = sorted(_started(env, j.id, S.PROBING)[0] for j in jobs)
    assert probes[1] < T0 + 60  # два ролика — сразу
    assert probes[2] >= probes[0] + cooldown.HOUR  # третий — когда первый вышел из часа
    assert _started(env, local.id, S.PROBING)[0] < T0 + 60  # файл бюджет не тратит
    assert len(env.store.queue_get("youtube_starts")) <= 2  # pyright: ignore[reportArgumentType]


def test_budget_survives_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, Fakes(), monkeypatch)
    env.store.queue_set("youtube_starts", [T0 - 10.0] * cooldown.BUDGET_PER_HOUR)
    job = env.add(URL1)
    env.drain()
    assert _started(env, job.id, S.PROBING)[0] >= T0 - 10.0 + cooldown.HOUR


def test_subtitles_cooldown_is_long(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(tmp_path, Fakes(subs=synthetic_words("subtitles")), monkeypatch)
    env.fakes.fail["subtitles"] = [RateLimited("429")]
    env.add(URL1)
    env.drain()
    env.t[0] += ALL_BASE + 1  # час прошёл, перерыв субтитров (2 ч) — ещё нет
    env.add(URL2)
    env.drain()
    assert env.fakes.calls["subtitles"] == 1
