"""
Fararoom (lmshome.aut.ac.ir) automation.

Since autumn 2026 the site is a Next.js app on top of a JSON API (/api/v1). The old
server-rendered /panel/myLesson page, its <form action="/join"> and the Moodle-SSO
redirect are gone. What the site itself does — and what we do here — is:

  login   GET  /auth/sso/login/?provider=cas   -> authorize_url (university CAS form)
          GET  /auth/session/                  -> 200 when logged in, 401 when not
  classes GET  /courses/offerings/my-terms/    -> which term is current
          GET  /courses/offerings/?term_code=X -> enrolled classes + weekly schedule
  live?   GET  /meetings/?offering=<id>        -> sessions of one class
          GET  /meetings/<id>/live-status/     -> {"running": bool}
  join    POST /meetings/<id>/join/            -> {"join_url": BigBlueButton URL}
                                                  409 not_started / not_running otherwise

Sessions whose provider is "nima" are held on lms.aut.ac.ir — see lms_nima.py.
"""
import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright, Playwright, Browser, BrowserContext, Page

import bbb
import config

logger = logging.getLogger(__name__)

CACHE_FILE = Path(__file__).parent / "cache" / "class_urls.json"
BASE_URL = "https://lmshome.aut.ac.ir"
API = "/api/v1"

# Launch flags that cut per-browser RAM and avoid the multi-browser /dev/shm
# crash — important when many user workers run headless Chromium at once.
CHROMIUM_ARGS = [
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--no-sandbox",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--renderer-process-limit=1",
    "--js-flags=--max-old-space-size=256",
]

# (username, password) -> cookies of a logged-in session (memory only, never on disk).
# The site's session lasts ~12h, so sweeps reuse it instead of hitting CAS each time.
_SESSIONS: dict[tuple, dict] = {}

REJOIN_WAIT_SECS = 30   # between the 6 tries to get back into a room that dropped us
QUICK_FAIL_SECS = 60    # a hold shorter than this means the room itself is broken...
MAX_QUICK_FAILS = 5     # ...so stop re-joining it after this many in a row
LOBBY_SECS = 15 * 60    # wait in the lobby this long when there is no class deadline
CLIENT_SECS = 60        # wait this long for the BBB client to load

# CAS answers a wrong username/password with this text. Retrying would only risk
# locking the account, so it stops the login loop.
_BAD_CREDENTIALS = "صحیح نیست"

# (username, password) -> logins in a row that CAS answered with its form again and no clear message
# (locked account, captcha, ...). Shared by both systems: it is the same CAS account.
_REFUSED: dict[tuple, int] = {}
MAX_REFUSED = 3


def login_refused(account: tuple) -> bool:
    """Count one refused login; True when it is time to stop trying."""
    _REFUSED[account] = _REFUSED.get(account, 0) + 1
    return _REFUSED[account] >= MAX_REFUSED


async def relaunch_if_dead(lms):
    """Single-user mode keeps one browser for weeks; start a new one if it crashed."""
    if lms._browser and not lms._browser.is_connected():
        logger.warning("Browser had crashed — starting a new one")
        try:
            await lms._pw.stop()
        except Exception:
            pass
        await lms.start()


def _norm(s: str) -> str:
    """
    Normalize Persian text for matching. The LMS renders class names with Arabic
    yeh (ي) / kaf (ك) and ZWNJ joiners, while config.py uses Persian yeh (ی) /
    kaf (ک) and plain spaces — unify them and treat ZWNJ as a space.
    """
    if not s:
        return ""
    s = s.replace("ي", "ی").replace("ك", "ک")
    for z in ("\u200c", "\u200d", "\u200e", "\u200f"):  # ZWNJ/ZWJ + bidi marks
        s = s.replace(z, " ")
    return " ".join(s.split())


def _load_cache() -> dict:
    if CACHE_FILE.exists():
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    return {}


def _save_cache(cache: dict):
    CACHE_FILE.parent.mkdir(exist_ok=True)
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_lesson_url(url: str) -> tuple[str, str, str] | None:
    """(term, course_code, group) from a myLesson URL, or None.
    New site: /myLesson/<term>/<code>/<group>. Old site: /myLesson/<code>/<group>/<term>.
    Course codes are 7 digits and terms 4, so the two can't be confused."""
    m = re.search(r"/myLesson/(\d+)/(\d+)/(\d+)", url or "")
    if not m:
        return None
    a, b, c = m.groups()
    term, code, group = (a, b, c) if len(a) == 4 else (c, a, b)
    return term, code, group.zfill(2)


def _lesson_from_offering(off: dict) -> dict:
    """One API course offering -> the {name, url, days, start, end} dict we store."""
    course = off["course_definition"]
    group = str(off.get("group_label") or off.get("group_number") or "").zfill(2)
    slots = off.get("schedules") or []
    return {
        "name": f"{_norm(course['title_fa'])} - گروه {group}",
        "url": f"{BASE_URL}/panel/myLesson/{off['term_code']}/{course['code']}/{group}",
        # The API numbers days like Python does: Mon=0 ... Sun=6
        "days": sorted({s["day_of_week"] for s in slots}) or None,
        "start": slots[0]["start_time"][:5] if slots else None,
        "end": slots[0]["end_time"][:5] if slots else None,
    }


class LMSMain:
    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        # Cache key. The password is part of it, so a cached session can never let in
        # someone who only knows the username.
        self._account = (username, password)
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self.timeout_scale = 1.0  # bumped by the scheduler on each failed retry
        self.bad_credentials = False
        # lesson_url -> (context, page, meeting) of a room we already joined in
        # attend_class, so attend_and_hold stays in it instead of joining twice.
        self._joined: dict[str, tuple[BrowserContext, Page, dict]] = {}

    def _t(self, ms: int) -> int:
        """Scale a timeout (ms) by the current retry multiplier."""
        return int(ms * self.timeout_scale)

    async def start(self):
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        logger.info("Browser started")

    async def stop(self):
        self._joined.clear()
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        logger.info("Browser stopped")

    async def _new_page(self) -> tuple[BrowserContext, Page]:
        await relaunch_if_dead(self)
        ctx = await self._browser.new_context(
            locale="fa-IR", storage_state=_SESSIONS.get(self._account))
        # Optimize memory/CPU by blocking images, fonts, and media
        async def block_assets(route):
            if route.request.resource_type in ("image", "font", "media"):
                await route.abort()
            else:
                await route.continue_()
        await ctx.route("**/*", block_assets)

        # Scaled defaults so even calls without an explicit timeout grow on retries
        ctx.set_default_timeout(self._t(30000))
        ctx.set_default_navigation_timeout(self._t(40000))
        return ctx, await ctx.new_page()

    # ---- JSON API ----
    async def _api(self, ctx: BrowserContext, path: str, body: dict | None = None):
        """Call /api/v1<path> with the context's cookies (POST when body is given).
        Returns (http_status, data) — on an error, data is the {"code", ...} dict."""
        headers = {
            "Accept": "application/json",
            "X-Requested-With": "FararoomLMS",
            "X-Fararoom-Client": "web",
        }
        url = f"{BASE_URL}{API}{path}"
        if body is None:
            resp = await ctx.request.get(url, headers=headers, timeout=self._t(30000))
        else:
            headers["Referer"] = f"{BASE_URL}/panel/dashboard"
            headers["Origin"] = BASE_URL
            for c in await ctx.cookies(BASE_URL):
                if c["name"] == "csrftoken":
                    headers["X-CSRFToken"] = c["value"]
            resp = await ctx.request.post(url, headers=headers, data=body, timeout=self._t(30000))
        try:
            payload = await resp.json()
        except Exception:
            payload = {}
        if not resp.ok:
            return resp.status, (payload.get("error") if isinstance(payload, dict) else None) or {}
        # Most endpoints wrap in {"data": ...}; paginated ones may not.
        if isinstance(payload, dict) and "data" in payload:
            payload = payload["data"]
        return resp.status, payload

    async def _api_list(self, ctx: BrowserContext, path: str) -> list:
        """GET a list endpoint, whether it is a plain list or {"results": [...]}."""
        status, data = await self._api(ctx, path)
        if status != 200:
            raise RuntimeError(f"GET {path.split('?')[0]} -> {status} {data.get('code', '')}")
        return data if isinstance(data, list) else data.get("results", [])

    # ---- login ----
    async def _login_once(self, page: Page) -> bool:
        """One login attempt through the university CAS. True only when the API
        itself says we have a session."""
        ctx = page.context
        try:
            status, _ = await self._api(ctx, "/auth/session/")
            if status == 200:
                logger.info("Already logged in to main LMS")
                return True

            logger.info("Logging into main LMS via CAS...")
            status, data = await self._api(ctx, "/auth/sso/login/?provider=cas&next=/panel/dashboard")
            if status != 200 or not data.get("authorize_url"):
                logger.error(f"Login error: SSO start returned {status}")
                return False
            await page.goto(data["authorize_url"], wait_until="domcontentloaded", timeout=self._t(40000))

            # CAS skips the form when it already knows us (its own SSO cookie).
            if "/cas/login" in page.url:
                await page.locator("input[name='username']").first.fill(self.username)
                await page.locator("input[type='password']").first.fill(self.password)
                await page.locator("button[type='submit'], input[type='submit']").first.click(no_wait_after=True)

            # The ticket callback sets the session cookie; ask the API until it does.
            give_up = time.time() + self._t(30000) / 1000
            while time.time() < give_up:
                await page.wait_for_timeout(1000)
                if "/cas/login" in page.url:
                    try:
                        text = await page.locator("body").inner_text(timeout=2000)
                    except Exception:
                        text = ""
                    if _BAD_CREDENTIALS in _norm(text):
                        self.bad_credentials = True
                        logger.error("Login FAILED — CAS rejected the username/password")
                        return False
                    continue
                status, _ = await self._api(ctx, "/auth/session/")
                if status == 200:
                    _SESSIONS[self._account] = await ctx.storage_state()
                    _REFUSED.pop(self._account, None)
                    logger.info("Login successful")
                    return True
        except Exception as e:
            logger.error(f"Login error: {e}")
            return False
        logger.error(f"Login FAILED — stuck at {page.url.split('?')[0]}")
        if "/cas/login" in page.url and login_refused(self._account):
            self.bad_credentials = True
            logger.error(f"CAS refused {MAX_REFUSED} logins in a row — not trying again")
        return False

    async def _login_page(self, page: Page, deadline: float | None = None) -> bool:
        """Log in via CAS, retrying until we are in. Each failed attempt multiplies
        the timeout by config.TIMEOUT_GROWTH (1.5x, capped at MAX_TIMEOUT_SCALE).

        deadline: a time.time() value (e.g. the class end). When given, there is
        NO cap on attempts — we keep logging in until we are in or the deadline
        passes. When None (routine 10-min liveness check) we do a single attempt so
        the sweep cannot hang — the next cycle is the retry. A rejected password
        always stops the loop: repeating it could lock the account.
        """
        attempt = 0
        self.bad_credentials = False
        while True:
            attempt += 1
            if await self._login_once(page):
                self.timeout_scale = 1.0   # reset for subsequent page ops
                return True
            if self.bad_credentials:
                return False
            self.timeout_scale = min(
                config.MAX_TIMEOUT_SCALE,
                self.timeout_scale * config.TIMEOUT_GROWTH,
            )
            if deadline is None:
                return False
            if time.time() >= deadline:
                logger.warning(f"[login] gave up after {attempt} attempts — class deadline passed")
                return False
            logger.info(f"[login] attempt {attempt} failed — retrying with timeout x{self.timeout_scale:.2f}")
            await asyncio.sleep(3)

    # ---- classes ----
    async def _current_offerings(self, ctx: BrowserContext) -> list[dict]:
        """Raw offerings of the current term (the API returns every past term too)."""
        terms = await self._api_list(ctx, "/courses/offerings/my-terms/")
        current = [t["code"] for t in terms if t.get("is_current")] or [max(t["code"] for t in terms)]
        term = current[0]
        rows = await self._api_list(ctx, f"/courses/offerings/?term_code={term}&page_size=200")
        return [o for o in rows if o.get("term_code") == term and o.get("status") != "archived"]

    async def list_all_lessons(self) -> list[dict]:
        """Every class of the current term as [{name, url, days, start, end}].
        Empty list if login or the API fails."""
        ctx, page = await self._new_page()
        try:
            if not await self._login_page(page):
                return []
            return [_lesson_from_offering(o) for o in await self._current_offerings(ctx)]
        except Exception as e:
            logger.warning(f"Class list failed: {e}")
            return []
        finally:
            await ctx.close()

    async def discover_all_urls(self, classes: list[dict]) -> dict[str, str]:
        """Match config.py classes to this term's classes by keyword (longest keyword
        wins) and save their URLs to the cache. URLs of past terms are dropped."""
        lessons = await self.list_all_lessons()
        if not lessons:
            logger.error("Cannot discover URLs — login failed or no classes this term")
            return {}

        found: dict[str, str] = {}
        remaining = {cls["name"]: cls for cls in classes}
        for lesson in lessons:
            text = _norm(lesson["name"])
            best_name, best_len = None, 0
            for name, cls in remaining.items():
                for kw in map(_norm, cls["keywords"]):
                    if kw and kw in text and len(kw) > best_len:
                        best_name, best_len = name, len(kw)
            if best_name:
                found[best_name] = lesson["url"]
                del remaining[best_name]
                logger.info(f"✓ {best_name}: {lesson['url']}")

        term = parse_lesson_url(lessons[0]["url"])[0]
        cache = {n: u for n, u in _load_cache().items() if (parse_lesson_url(u) or ("",))[0] == term}
        cache.update(found)
        _save_cache(cache)
        for name in remaining:
            logger.warning(f"✗ {name}: not in this term's class list — update config.py")
        return found

    async def scrape_class_schedules(self, lessons: list[dict]) -> list[dict]:
        """Copy of lessons with days/start/end filled in from the class list."""
        known = {parse_lesson_url(l["url"]): l for l in await self.list_all_lessons()}
        out = []
        for lesson in lessons:
            match = known.get(parse_lesson_url(lesson.get("url") or "")) or {}
            out.append({**lesson, **{k: match[k] for k in ("days", "start", "end") if match.get(k) is not None}})
        return out

    # ---- live detection ----
    async def _is_running(self, ctx: BrowserContext, meeting: dict) -> bool:
        code, live = await self._api(ctx, f"/meetings/{meeting['id']}/live-status/")
        return bool(code == 200 and live.get("running") and live.get("provider") != "nima")

    async def _live_meeting(self, ctx: BrowserContext, offering_id: str) -> dict | None:
        """The session of this class that is running right now, or None.
        Mirrors the class page: anything marked running, plus today's scheduled ones,
        is confirmed through /live-status/ (the list itself lags behind)."""
        now = datetime.now(tz=config.TIMEZONE)
        for m in await self._api_list(ctx, f"/meetings/?offering={offering_id}"):
            status = (m.get("status") or "").lower()
            if status in ("ended", "cancelled") or m.get("provider") == "nima":
                continue
            marked = status in ("running", "creating") or (m.get("time_state") or "") == "claimed_running"
            if not marked:
                starts = datetime.fromisoformat(m["starts_at"]).astimezone(config.TIMEZONE)
                ends = datetime.fromisoformat(m["ends_at"])
                if starts.date() != now.date() or now > ends + timedelta(minutes=5):
                    continue
            if await self._is_running(ctx, m):
                return m
        return None

    async def _offering_ids(self, ctx: BrowserContext) -> dict[tuple, str]:
        """(term, code, group) -> offering id, for the current term."""
        return {parse_lesson_url(_lesson_from_offering(o)["url"]): o["id"]
                for o in await self._current_offerings(ctx)}

    async def check_live_many(self, lessons: list[dict]) -> dict[str, bool]:
        """Check several lessons ({name, url}) with ONE login. Returns {url: is_live}."""
        out: dict[str, bool] = {}
        if not lessons:
            return out
        ctx, page = await self._new_page()
        try:
            if not await self._login_page(page):
                return out
            ids = await self._offering_ids(ctx)
            for lesson in lessons:
                url = lesson["url"]
                offering = ids.get(parse_lesson_url(url))
                try:
                    out[url] = bool(offering and await self._live_meeting(ctx, offering))
                except Exception as e:
                    logger.warning(f"[{lesson.get('name', url)}] live-check error: {e}")
                    out[url] = False
            return out
        finally:
            await ctx.close()

    async def check_live(self, lesson_url: str) -> bool:
        """True if this lesson has a running session (does not join)."""
        return (await self.check_live_many([{"url": lesson_url}])).get(lesson_url, False)

    # ---- joining ----
    async def _join(self, page: Page, lesson_url: str, class_name: str, deadline: float | None = None,
                    last: dict | None = None) -> dict | None:
        """Join this class's running session in `page`. Returns the meeting, or None
        unless the room is really open in front of us.
        last: the meeting we were just in — checked first, because a class that runs
        over its time is no longer recognizable in the list."""
        ctx = page.context
        if last and await self._is_running(ctx, last):
            meeting = last
        else:
            offering = (await self._offering_ids(ctx)).get(parse_lesson_url(lesson_url))
            if not offering:
                logger.error(f"[{class_name}] Not in this term's class list: {lesson_url}")
                return None
            meeting = await self._live_meeting(ctx, offering)
        if not meeting:
            logger.info(f"[{class_name}] No running session")
            return None

        status, data = await self._api(ctx, f"/meetings/{meeting['id']}/join/", {"language": "fa"})
        join_url = str(data.get("join_url") or "")
        if status != 200 or not join_url:
            logger.warning(f"[{class_name}] Join refused: {status} {data.get('code', '')}")
            return None
        parsed = urlparse(join_url)
        if parsed.netloc == urlparse(BASE_URL).netloc and "/bigbluebutton/api/join" not in parsed.path:
            logger.warning(f"[{class_name}] The live room rejected the join")  # same test the site does
            return None
        wait_secs = self._t(CLIENT_SECS)
        if data.get("entry_mode") == "lobby" or data.get("guest_status") == "wait":
            logger.info(f"[{class_name}] Lobby is on — waiting there for the teacher to admit us")
            wait_secs = max(wait_secs, deadline - time.time() if deadline else LOBBY_SECS)

        # Never log page.url in full: it carries a personal BBB session token.
        resp = await page.goto(join_url, wait_until="domcontentloaded", timeout=self._t(40000))
        if (resp and resp.status >= 400) or "<returncode>FAILED" in await page.content():
            logger.warning(f"[{class_name}] BigBlueButton refused the join link")
            return None
        if not await bbb.wait_for_client(page, class_name, wait_secs):
            logger.warning(f"[{class_name}] The room did not open")
            return None
        logger.info(f"[{class_name}] ✓ Joined room on {urlparse(page.url).netloc}")
        return meeting

    async def attend_class(self, class_name: str, keywords: list[str], lesson_url: str | None = None,
                           deadline: float | None = None) -> bool:
        """Join the running session and stay in it (attend_and_hold takes over the
        open page). False if nothing is running or joining failed.
        deadline: see _login_page."""
        lesson_url = lesson_url or _load_cache().get(class_name)
        if not lesson_url:
            logger.error(f"[{class_name}] No URL in cache — run --discover first")
            return False

        ctx = None
        try:
            ctx, page = await self._new_page()
            if await self._login_page(page, deadline=deadline):
                meeting = await self._join(page, lesson_url, class_name, deadline)
                if meeting:
                    self._joined[lesson_url] = (ctx, page, meeting)
                    return True
        except Exception as e:
            logger.error(f"[{class_name}] Error: {e}")
        if ctx:
            await ctx.close()
        return False

    async def attend_and_hold(
        self,
        class_name: str,
        keywords: list[str],
        class_url: str | None,
        hold_until_ts: float,
        keepalive_interval: int = 600,
        chat_id: str = None,
    ) -> str:
        """Stay in the room until the session ends (at most until hold_until_ts).
        If we get dropped while the session is still running, join again.
        Returns "done", "ended", "kicked" or "error".

        chat_id: explicit Bale chat ID so notifications route to the correct user."""
        lesson_url = class_url or _load_cache().get(class_name)
        if lesson_url not in self._joined:
            if not await self.attend_class(class_name, keywords, lesson_url, deadline=hold_until_ts):
                return "error"
        ctx, page, meeting = self._joined.pop(lesson_url)
        end_ts = datetime.fromisoformat(meeting["ends_at"]).timestamp()
        progress: dict = {}
        quick_fails = 0
        try:
            while True:
                entered = time.time()
                reason = await bbb.hold_with_presence(page, class_name, hold_until_ts, chat_id=chat_id,
                                                      class_end_ts=end_ts, progress=progress)
                if reason in ("done", "kicked"):   # removed by the teacher: don't push back in
                    return reason
                # The room closed or we were dropped. If the session is still running
                # (or is re-opened within ~3 minutes) go back in, on a fresh tab: the old
                # one may have crashed.
                quick_fails = quick_fails + 1 if time.time() - entered < QUICK_FAIL_SECS else 0
                if quick_fails >= MAX_QUICK_FAILS:
                    logger.warning(f"[{class_name}] The room keeps failing — leaving it for now")
                    return "error"
                for attempt in range(6):
                    # First drop: straight back in. After that, give the room some time.
                    await asyncio.sleep(REJOIN_WAIT_SECS if attempt or quick_fails > 1 else 2)
                    if time.time() >= hold_until_ts:
                        return "done"
                    try:
                        await page.close()
                        page = await ctx.new_page()
                        if await self._login_page(page):
                            joined = await self._join(page, lesson_url, class_name, hold_until_ts, last=meeting)
                            if joined:
                                meeting = joined
                                break
                    except Exception as e:
                        logger.warning(f"[{class_name}] rejoin error: {e}")
                else:
                    logger.info(f"[{class_name}] Session is over — leaving")
                    return "ended"
        finally:
            await ctx.close()
