"""
Per-user attendance worker for the multi-user (--serve) mode.

Each enabled user gets one UserWorker task. It binds its own Bale chat_id (so every
notification routes to that user via notify's context var), then uses the user's
SELECTED classes (from /setup) to check for live sessions.

Resource model: browsers are on-demand, NOT always-on. A global semaphore caps how
many users check concurrently, and each user's whole Fararoom sweep shares ONE
login/context. Presence holds (staying in the room for the whole class) are NEVER
skipped or capped — being visibly present in the BBB room for the full class is the
whole point, so the box must simply be sized for the worst-case overlap.

Teachers use both systems, sometimes for the same course, so every sweep looks for each
class on Nima first, then on Fararoom (BigBlueButton).
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta

import config
import notify
import state
import users
from commands import append_user_log
from lms_main import LMSMain, parse_lesson_url
from lms_nima import LMSNima

logger = logging.getLogger(__name__)

CHECK_INTERVAL = 600          # seconds between live-session checks per user (10 min)
DAY_START_HOUR = 7
DAY_END_HOUR = 22
HOLD_SECS = config.MAX_STAY_MINUTES * 60

# Cap concurrent check-browsers across ALL users so the box doesn't get swamped.
_check_sem = asyncio.Semaphore(3)

class UserWorker:
    def __init__(self, chat_id, username: str, password: str):
        self.chat_id = str(chat_id)
        self.username = username
        self.password = password
        self.main_classes: list[dict] = []   # [{name, url}] — Fararoom
        self.nima_classes: list[dict] = []   # [{name}] — Nima
        self.held: dict[str, float] = {}     # lesson_url -> hold_until_ts
        self.nima_held: dict[str, float] = {}  # nima_name -> hold_until_ts
        self._term_checked = None            # date of the last new-semester check
        self.running = True
        self._wake = asyncio.Event()         # set to end the pause between sweeps
        self._hold_tasks: set = set()        # live hold tasks, cancelled on /stop

    def shutdown(self):
        """Stop the check loop AND cancel any in-flight presence holds."""
        self.running = False
        self._wake.set()
        for t in list(self._hold_tasks):
            t.cancel()

    def _track(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._hold_tasks.add(task)
        task.add_done_callback(self._hold_tasks.discard)
        return task

    def _load_classes(self):
        """Reload this user's classes from their own user_data/<chat_id>.json."""
        cls_list = users.get_classes(self.chat_id)
        self.main_classes = [
            {
                "name":  c["name"],
                "url":   c["url"],
                "days":  c.get("days"),
                "start": c.get("start"),
                "end":   c.get("end"),
            }
            for c in cls_list if c.get("lms") == "main" and c.get("url")
        ]
        self.nima_classes = [
            {
                "name":  c["name"],
                "days":  c.get("days"),
                "start": c.get("start"),
                "end":   c.get("end"),
            }
            for c in cls_list if c.get("lms") == "nima"
        ]

    def _sleep_until_next(self) -> float:
        """Always poll every CHECK_INTERVAL (10 min).

        We do NOT trust a scraped class timeline to decide when a class is live —
        the only reliable signal is whether the join button is present on the
        /panel/myLesson page, which we re-check every 10 minutes all day. Nima
        attendance is still gated by its own window inside _check_cycle.
        """
        return CHECK_INTERVAL

    def _in_nima_window(self, nima_cls: dict) -> bool:
        """Return True if now is within this Nima class's scheduled window.
        If no schedule is stored, always returns True (old behaviour).
        """
        days = nima_cls.get("days")
        start = nima_cls.get("start")
        if not days or not start:
            return True
        now = datetime.now(tz=config.TIMEZONE)
        if now.weekday() not in days:
            return False
        sh, sm = map(int, start.split(":"))
        end_str = nima_cls.get("end") or f"{sh+2}:{sm:02d}"
        eh, em = map(int, end_str.split(":"))
        window_start = now.replace(hour=sh, minute=sm, second=0, microsecond=0) - timedelta(minutes=5)
        window_end   = now.replace(hour=eh, minute=em, second=0, microsecond=0) + timedelta(minutes=10)
        return window_start <= now <= window_end

    # ---- one Nima + Fararoom sweep ----
    async def _sync_term(self, lms: LMSMain):
        """Once a day: when a new semester has started, replace last term's classes with
        this term's (their old URLs can never go live again)."""
        today = datetime.now(tz=config.TIMEZONE).date()
        if self._term_checked == today:
            return
        lessons = await lms.list_all_lessons()
        if not lessons:
            return   # login/API problem or nothing enrolled yet — try again next sweep
        self._term_checked = today
        term = parse_lesson_url(lessons[0]["url"])[0]
        stored = [parse_lesson_url(c["url"]) for c in self.main_classes]
        if not stored or any(p and p[0] == term for p in stored):
            return
        users.set_classes(self.chat_id, [{**l, "lms": "main"} for l in lessons])
        self._load_classes()
        logger.info(f"[user {self.chat_id}] new term {term}: {len(lessons)} classes loaded")
        append_user_log(self.chat_id, f"📚 ترم جدید: {len(lessons)} کلاس جایگزین شد")
        names = "\n".join(f"  • {l['name']}" for l in lessons)
        await notify.send_async(
            f"📚 ترم جدید شروع شده؛ کلاس‌های این ترم جایگزین شدن:\n{names}\n\nبرای تغییر: /setup",
            chat_id=self.chat_id)

    async def _reject_credentials(self):
        """CAS refused the password: stop, instead of retrying until the account locks."""
        if not self.running:
            return
        self.running = False
        self._wake.set()
        append_user_log(self.chat_id, "❌ دانشگاه یوزر/رمز رو قبول نکرد — ربات متوقف شد")
        await notify.send_async("❌ دانشگاه یوزر یا رمزت رو قبول نکرد؛ ربات متوقف شد. رمزت عوض شده؟",
                                chat_id=self.chat_id)

    async def _check_cycle(self):
        now = time.time()
        # --- lms.aut.ac.ir (Nima) first, most classes are there. One page shows every started
        # session; classes the user added by hand are matched by name in their time window. ---
        wanted = {l["name"]: (self.held, l["url"]) for l in self.main_classes}
        for c in self.nima_classes:
            if self._in_nima_window(c):
                wanted.setdefault(c["name"], (self.nima_held, c["name"]))
        wanted = {n: (held, key) for n, (held, key) in wanted.items() if held.get(key, 0) <= now}
        if wanted:
            started: dict[str, str] = {}
            async with _check_sem:
                nima = LMSNima(self.username, self.password)
                try:
                    await nima.start()
                    started = await nima.find_live(list(wanted))
                except Exception as e:
                    logger.warning(f"[user {self.chat_id}] nima sweep error: {e}")
                finally:
                    await nima.stop()
            if nima.bad_credentials:
                await self._reject_credentials()
                return
            for name in started:
                self._spawn_nima_hold(name, *wanted[name])

        # --- then lmshome.aut.ac.ir (Fararoom) for the rest: ONE login/context for the sweep ---
        live: dict[str, bool] = {}
        async with _check_sem:
            lms = LMSMain(self.username, self.password)
            try:
                await lms.start()
                await self._sync_term(lms)
                to_check = [l for l in self.main_classes if self.held.get(l["url"], 0) <= now]
                if not lms.bad_credentials:
                    live = await lms.check_live_many(to_check)
            except Exception as e:
                logger.warning(f"[user {self.chat_id}] fararoom sweep error: {e}")
            finally:
                await lms.stop()
        if lms.bad_credentials:
            await self._reject_credentials()
            return
        for lesson in self.main_classes:
            if live.get(lesson["url"]):
                self._spawn_main_hold(lesson)

    def _spawn_main_hold(self, lesson: dict):
        name, url = lesson["name"], lesson["url"]
        # Optimistic marker so the next sweep skips this class; CLEARED on failure
        # below so a transient join error retries next cycle instead of silently
        # missing the class for 2 hours.
        self.held[url] = time.time() + HOLD_SECS

        async def _hold():
            lms = LMSMain(self.username, self.password)
            ok = False
            deadline = time.time() + HOLD_SECS   # keep retrying login until class end
            try:
                await lms.start()
                try:
                    ok = await lms.attend_class(name, [], lesson_url=url, deadline=deadline)
                except Exception as e:
                    logger.warning(f"[user {self.chat_id}] join {name} error: {e}")
                if not ok:
                    if lms.bad_credentials:
                        await self._reject_credentials()
                    self.held.pop(url, None)  # let the next check cycle retry
                    state.set_status(name, "failed", chat_id=self.chat_id)
                    append_user_log(self.chat_id, f"⚠️ ورود به {name} نشد — دوباره تلاش می‌کنم")
                    return
                if not self.running:
                    self.held.pop(url, None)
                    return
                state.set_status(name, "attended", chat_id=self.chat_id)
                append_user_log(self.chat_id, f"✅ حاضری ثبت شد: {name}")
                await notify.send_async(f"✅ حاضری ثبت شد: {name}", chat_id=self.chat_id)
                # Presence hold (stay in room + polls + خسته نباشید) — ALWAYS runs;
                # being present for the whole class is non-negotiable.
                try:
                    reason = await lms.attend_and_hold(name, [], url, time.time() + HOLD_SECS, chat_id=self.chat_id)
                except Exception as e:
                    reason = "error"
                    logger.warning(f"[user {self.chat_id}] hold {name} error: {e}")
                # Out of the room: let the next sweep look again (teacher re-opened it, or
                # we crashed) — unless the teacher removed us on purpose.
                if reason != "kicked":
                    self.held.pop(url, None)
            finally:
                try:
                    await lms.stop()
                except Exception:
                    pass

        self._track(_hold())

    def _spawn_nima_hold(self, name: str, held: dict, key: str):
        held[key] = time.time() + HOLD_SECS

        async def _hold():
            nima = LMSNima(self.username, self.password)
            try:
                await nima.start()
                if not await nima.attend_class(name, [name]):
                    if nima.bad_credentials:
                        await self._reject_credentials()
                    elif name in nima.present_elsewhere:
                        append_user_log(self.chat_id, f"👤 خودت سر کلاس {name} هستی — وارد نشدم")
                    else:
                        state.set_status(name, "failed", chat_id=self.chat_id)
                        append_user_log(self.chat_id, f"⚠️ ورود به {name} (نیما) نشد — دوباره تلاش می‌کنم")
                    return
                state.set_status(name, "attended", chat_id=self.chat_id)
                append_user_log(self.chat_id, f"✅ حاضری نیما ثبت شد: {name}")
                await notify.send_async(f"✅ حاضری نیما ثبت شد: {name}", chat_id=self.chat_id)
                await nima.attend_and_hold(name, [name], time.time() + HOLD_SECS, chat_id=self.chat_id)
            except Exception as e:
                logger.warning(f"[user {self.chat_id}] nima hold {name} error: {e}")
            finally:
                held.pop(key, None)   # let the next sweep look again
                try:
                    await nima.stop()
                except Exception:
                    pass

        self._track(_hold())

    # ---- main loop ----
    async def run(self):
        notify.bind_chat(self.chat_id)   # all notify in this task → this user

        # Check if setup is done
        if not users.is_setup_done(self.chat_id):
            await notify.send_async("⚠️ هنوز کلاس‌هاتو مشخص نکردی. /setup رو بزن.", chat_id=self.chat_id)
            return

        self._load_classes()
        total = len(self.main_classes) + len(self.nima_classes)
        if total == 0:
            await notify.send_async("⚠️ هیچ کلاسی انتخاب نشده. /setup رو بزن.", chat_id=self.chat_id)
            return

        await notify.send_async(
            f"🟢 حاضری خودکار روشن شد.\n"
            f"📚 {len(self.main_classes)} فراروم + {len(self.nima_classes)} نیما\n"
            f"سر هر کلاس برات حاضری می‌زنم و خبرت می‌کنم.",
            chat_id=self.chat_id
        )
        append_user_log(self.chat_id, f"🟢 ربات روشن شد — {total} کلاس")

        while self.running:
            # Reload from user_data/<chat_id>.json each cycle so freshly scraped
            # schedules are picked up without restarting the worker.
            self._load_classes()
            now = datetime.now(tz=config.TIMEZONE)
            if DAY_START_HOUR <= now.hour < DAY_END_HOUR:
                try:
                    await self._check_cycle()
                except Exception as e:
                    logger.warning(f"[user {self.chat_id}] check cycle error: {e}")
            try:
                await asyncio.wait_for(self._wake.wait(), self._sleep_until_next())
            except asyncio.TimeoutError:
                pass
