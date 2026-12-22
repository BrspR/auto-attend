"""
Nima (lms.aut.ac.ir) automation — an Angular/Meteor app with its own meeting room
(not BigBlueButton).

The panel page lists today's sessions in <app-users-panel-ongoing-meetings>. A row has a
<button name="join"> while the session is "not started" or "in progress" (وضعیت column).
The button opens /room/<id> in a new tab, which ends up in one of three states:

  in the room           <attendee-panel> is rendered
  /room/warn/<id>       this account is already in the room from another device
  /room/forbidden       refused
"""
import asyncio
import logging
import re
import time
from datetime import datetime
from urllib.parse import urlparse

from playwright.async_api import async_playwright, Playwright, Browser, BrowserContext, Page

import bbb
import config
from lms_main import (
    CHROMIUM_ARGS, MAX_QUICK_FAILS, QUICK_FAIL_SECS, REJOIN_WAIT_SECS,
    _BAD_CREDENTIALS, _REFUSED, _norm, login_refused, relaunch_if_dead,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://lms.aut.ac.ir"
PANEL_URL = f"{BASE_URL}/users-panel/announcements-list"
CAS_HOST = "accounts.aut.ac.ir"

_MEETINGS = "app-users-panel-ongoing-meetings"
_SSO_BUTTON = "a:has-text('سامانه یکپارچه'), button:has-text('سامانه یکپارچه')"
_IN_ROOM = "attendee-panel"
_NOT_STARTED = "شروع نشده"
# A class and its TA session / lab differ only by these leading words.
_VARIANTS = ("تدریس یار", "آزمایشگاه", "کارگاه")

# (username, password) -> cookies + localStorage of a logged-in session (memory only).
_SESSIONS: dict[tuple, dict] = {}


def match_row(rows: list[str], keywords: list[str]) -> int | None:
    """Index of the row that belongs to this class, or None. Rows look like
    '<title> - گروه 02 - <teacher>'. A row that starts with a keyword wins; a keyword
    elsewhere in the row counts only if the row isn't the TA/lab variant of the class
    ('نام درس' must not pick 'تدریس یار نام درس')."""
    rows = [_norm(r) for r in rows]
    kws = sorted((k for k in map(_norm, keywords) if k), key=len, reverse=True)
    for kw in kws:
        for i, row in enumerate(rows):
            if row.startswith(kw):
                return i
    for kw in kws:
        for i, row in enumerate(rows):
            if kw in row and not row.startswith(_VARIANTS):
                return i
    return None


def _end_ts(hours: str) -> float | None:
    """'10:00 - 12:00' (maybe in Persian digits) -> timestamp of today's 12:00."""
    m = re.search(r"\d+:\d+\s*-\s*(\d+):(\d+)", hours.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")))
    if not m:
        return None
    now = datetime.now(tz=config.TIMEZONE)
    return now.replace(hour=int(m[1]) % 24, minute=int(m[2]), second=0, microsecond=0).timestamp()


class LMSNima:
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
        # classes whose room already had this account in it, from another device
        self.present_elsewhere: set[str] = set()
        # class -> (context, room tab, class end) of a room attend_class already entered
        self._joined: dict[str, tuple[BrowserContext, Page, float | None]] = {}

    def _t(self, ms: int) -> int:
        """Scale a timeout (ms) by the current retry multiplier."""
        return int(ms * self.timeout_scale)

    async def start(self):
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        logger.info("Nima browser started")

    async def stop(self):
        self._joined.clear()
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        logger.info("Nima browser stopped")

    async def _new_page(self) -> tuple[BrowserContext, Page]:
        await relaunch_if_dead(self)
        ctx = await self._browser.new_context(
            locale="fa-IR", storage_state=_SESSIONS.get(self._account))

        # Optimize memory/CPU by blocking images, fonts, and media. On the context, so
        # the room's new tab is covered too.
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

    # ---- login ----
    async def _open_panel(self, page: Page) -> bool:
        """Open the panel. True once the sessions table is rendered, False if the app
        sent us to the login page instead."""
        await page.goto(PANEL_URL, wait_until="domcontentloaded", timeout=self._t(30000))
        table = page.locator(f"{_MEETINGS} p-table").first
        await table.or_(page.locator(_SSO_BUTTON).first).first.wait_for(timeout=self._t(30000))
        return await table.count() > 0

    async def _login_page(self, page: Page) -> bool:
        """One login attempt. Leaves `page` on the panel when it returns True."""
        self.bad_credentials = False
        try:
            if await self._open_panel(page):
                logger.info("Nima: already logged in")
                return True

            logger.info("Nima: logging in via SSO")
            await page.locator(_SSO_BUTTON).first.click(no_wait_after=True)
            token_js = f"location.origin === '{BASE_URL}' && !!localStorage.getItem('Meteor.loginToken')"

            # Wait for the CAS form, or straight for the token if CAS already knows us.
            give_up = time.time() + self._t(45000) / 1000
            submitted = False
            while time.time() < give_up:
                await page.wait_for_timeout(1000)
                try:
                    if urlparse(page.url).hostname == CAS_HOST:
                        if not submitted:
                            await page.locator("input[name='username']").first.fill(self.username)
                            await page.locator("input[type='password']").first.fill(self.password)
                            await page.locator("button[type='submit'], input[type='submit']").first.click(no_wait_after=True)
                            submitted = True
                        elif _BAD_CREDENTIALS in _norm(await page.locator("body").inner_text(timeout=2000)):
                            self.bad_credentials = True
                            logger.error("Nima login FAILED — CAS rejected the username/password")
                            return False
                    # Don't touch the page before the token exists: navigating earlier
                    # aborts the OAuth callback (that was the old "login FAILED" bug).
                    elif await page.evaluate(token_js):
                        break
                except Exception:
                    continue  # mid-redirect
            else:
                logger.error(f"Nima login FAILED — stuck on {urlparse(page.url).hostname}")
                if submitted and urlparse(page.url).hostname == CAS_HOST and login_refused(self._account):
                    self.bad_credentials = True
                return False

            await page.wait_for_timeout(2000)
            if await self._open_panel(page):
                _SESSIONS[self._account] = await page.context.storage_state()
                _REFUSED.pop(self._account, None)
                logger.info("Nima login successful")
                return True
        except Exception as e:
            logger.error(f"Nima login error: {e}")
            return False
        logger.error("Nima login FAILED — panel did not open")
        return False

    # ---- sessions ----
    async def _started_sessions(self, page: Page) -> list[tuple]:
        """[(course name, join button, class end)] of the sessions that have started.
        `page` must be on the panel. Rows arrive a moment after the table itself."""
        rows = page.locator(f"{_MEETINGS} tr:has(button[name='join'])")
        try:
            await rows.first.wait_for(timeout=self._t(6000))
        except Exception:
            return []
        await page.wait_for_timeout(1000)
        out = []
        for i in range(await rows.count()):
            # columns: button | course | date | hours | real start | real end | status
            cells = [_norm(t) for t in await rows.nth(i).locator("td").all_inner_texts()]
            if len(cells) >= 4 and cells[-1] != _NOT_STARTED:
                out.append((cells[1], rows.nth(i).locator("button[name='join']"), _end_ts(cells[3])))
        return out

    async def find_live(self, names: list[str]) -> dict[str, str]:
        """{class: session row} for the classes that have a started session, with ONE page
        load. Two names of the same session (one typed by hand) give it once."""
        ctx, page = await self._new_page()
        try:
            if not await self._login_page(page):
                return {}
            rows = [name for name, _, _ in await self._started_sessions(page)]
            if rows:
                logger.info(f"[Nima] {len(rows)} session(s) in progress")
            found: dict[int, str] = {}
            for name in names:
                i = match_row(rows, [name])
                if i is not None:
                    found.setdefault(i, name)
            return {name: rows[i] for i, name in found.items()}
        finally:
            await ctx.close()

    async def discover_all_urls(self, classes: list[dict]) -> dict[str, str]:
        """Nima has no per-class URL: sessions are found on the panel when they start."""
        for cls in classes:
            logger.info(f"[Nima] {cls['name']}: no URL needed — found on the panel when it starts")
        return {}

    async def _join(self, page: Page, class_name: str, keywords: list[str]) -> tuple | None:
        """Join this class's session from the panel. Returns (room tab, class end) or None."""
        self.present_elsewhere.discard(class_name)
        sessions = await self._started_sessions(page)
        i = match_row([name for name, _, _ in sessions], keywords or [class_name])
        if i is None:
            logger.info(f"[Nima] No started session for '{class_name}'")
            return None

        _, button, end_ts = sessions[i]
        async with page.context.expect_page(timeout=self._t(15000)) as opened:
            await button.click()
        room = await opened.value
        give_up = time.time() + self._t(60000) / 1000
        while time.time() < give_up:
            path = urlparse(room.url).path
            if "/room/warn" in path:
                # Someone (you, on your own device) is already in this class with this
                # account. Entering here would kick that session out, so we don't.
                self.present_elsewhere.add(class_name)
                logger.info(f"[Nima] '{class_name}': already present from another device — leaving it alone")
                break
            if "/forbidden" in path:
                logger.warning(f"[Nima] '{class_name}': room refused us")
                break
            if await room.locator(_IN_ROOM).count() > 0:
                logger.info(f"[Nima] ✓ In the room: '{class_name}'")
                return room, end_ts
            await room.wait_for_timeout(1000)
        else:
            logger.warning(f"[Nima] '{class_name}': room did not load")
        await room.close()
        return None

    async def attend_class(self, class_name: str, keywords: list[str]) -> bool:
        """Join the class and stay in it (attend_and_hold takes over the open room).
        True only when we are really inside the room."""
        ctx = None
        try:
            ctx, page = await self._new_page()
            if await self._login_page(page):
                joined = await self._join(page, class_name, keywords)
                if joined:
                    self._joined[class_name] = (ctx, *joined)
                    return True
        except Exception as e:
            logger.error(f"[Nima] Error: {e}")
        if ctx:
            await ctx.close()
        return False

    async def attend_and_hold(
        self,
        class_name: str,
        keywords: list[str],
        hold_until_ts: float,
        keepalive_interval: int = 600,
        chat_id: str = None,
    ) -> str:
        """Stay in the room until the session ends (at most until hold_until_ts), going
        back in if we get dropped. Returns "done", "ended" or "error"."""
        progress: dict = {}
        quick_fails = 0
        while True:
            if class_name not in self._joined:
                for attempt in range(6):   # try to get (back) in for ~3 minutes
                    if attempt or quick_fails:
                        await asyncio.sleep(REJOIN_WAIT_SECS if attempt or quick_fails > 1 else 2)
                    if time.time() >= hold_until_ts:
                        return "done"
                    if await self.attend_class(class_name, keywords):
                        break
                    if self.bad_credentials:
                        return "error"
                else:
                    logger.info(f"[Nima] '{class_name}' is over — leaving")
                    return "ended"
            ctx, room, end_ts = self._joined.pop(class_name)
            entered = time.time()
            try:
                reason = await bbb.hold_with_presence(room, class_name, hold_until_ts, chat_id=chat_id,
                                                      class_end_ts=end_ts, progress=progress)
                if reason == "done":
                    return reason
                # This page appears when the teacher ends the class, or when the same
                # account joins from another device. Either way we must not re-enter.
                if not room.is_closed() and await room.locator("app-conflict-page").count() > 0:
                    logger.info(f"[Nima] '{class_name}': ended, or taken over by another device")
                    return "ended"
            except Exception as e:
                logger.warning(f"[Nima] '{class_name}': room error: {e}")
            finally:
                await ctx.close()
            quick_fails = quick_fails + 1 if time.time() - entered < QUICK_FAIL_SECS else 1
            if quick_fails >= MAX_QUICK_FAILS:
                logger.warning(f"[Nima] '{class_name}': the room keeps failing — leaving it for now")
                return "error"
