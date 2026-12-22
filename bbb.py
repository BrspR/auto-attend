"""
BigBlueButton in-room presence helpers, shared by lms_main and lms_nima.

After the bot joins the BBB session it runs hold_with_presence(), which:
  - enters the room as "Listen only" (dismisses the audio modal),
  - auto-answers attendance polls by picking the first option (with a small
    randomized human delay),
  - posts a plain "خسته نباشید" in the public chat ~2 min before the hold ends,
  - keeps the tab alive until hold_until_ts.

Polls and خسته نباشید can each be switched off, see switches.py.

hold_with_presence() returns why it stopped, so the caller can join again if the
session is still running: "done" (time is up), "ended", "kicked" or "error".

Selectors were checked against real in-room dumps of BBB 2.4 (what the university ran in
June 2026), against the BBB source for 2.7 and 3.x, and in a real meeting on a public
test server with the newest BBB (audio, chat, polls, end of meeting). Every hold saves a bbb_debug_* dump of the room, so
a changed layout can be inspected later.
"""
import asyncio
import logging
import random
import time
from pathlib import Path

import notify
import switches

logger = logging.getLogger(__name__)

KHASTE_TEXT = "خسته نباشید"          # plain, no emoji, by request
KHASTE_LEAD_SECS = 120               # send ~2 min before the hold ends
POLL_CHECK_SECS = 20                 # how often to look at the room
KHASTE_OTHERS = 3                    # ...or once this many others have said it

# --- selectors (multiple fallbacks; BBB versions differ) ---
_LISTEN_ONLY = (
    "[aria-label*='شنونده'], [aria-label*='فقط گوش'], "
    "button:has-text('فقط گوش'), button:has-text('شنونده'), "
    "[data-test='listenOnlyBtn'], [aria-label='Listen only'], "
    "button:has-text('Listen only')"
)
_IN_AUDIO = "[data-test='leaveAudio'], [data-test='leaveListenOnly']"
_POLL_CONTAINER = "[data-test='pollingContainer']"
_POLL_OPTION = "button[data-test='pollAnswerOption']"           # single choice
_POLL_CHECKBOX = "[data-test='optionsAnswers'] input"           # multiple choice (2.5+)
_POLL_SUBMIT = "[data-test='submitAnswersMultiple']"
_POLL_TYPED = "input[data-test='pollAnswerOption']"             # free text
# 2.x, then 3.x
_CHAT_MESSAGE = (
    "[data-test='chatUserMessageText'], "
    "[data-test='chatMessageItem'] [data-test='messageContent']"
)
# The room is gone: meeting ended / removed by the teacher / fatal error. The last one is
# Nima's room (lms_nima), shown when the class ends or another device takes over.
_DEAD = (
    "[data-test='meetingEndedModal'], [data-test='meetingEndedModalTitle'], "
    "[data-test='errorScreenMessage'], app-conflict-page"
)
_KICKED_TEXT = "حذف شد"
# BBB 2.4, 2.7, 3.x, and Nima
_DISCONNECTED_TEXTS = ["ارتباط قطع شد", "اتصال قطع شد", "سرور پاسخ نمی", "ارتباط شما قطع شد"]
# Is one of those texts visible anywhere except in the chat (where a student may type it)?
_DISCONNECTED_JS = """texts => {
  const chat = "[data-test='chatMessages'], [data-test='publicChat'], [data-test='chatMessageItem'], " +
               "[data-test='chatUserMessageText'], [id*='chat'], chat-panel, chat-set-panel";
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) {
    const el = walk.currentNode.parentElement;
    if (texts.some(t => walk.currentNode.data.includes(t)) && !el.closest(chat + ", script, style")
        && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return true;
  }
  return false;
}"""
# Something only the real client shows: used to confirm that a join worked.
_CLIENT = (
    "[data-test='audioModal'], [data-test='joinAudio'], [data-test='userListItemCurrent'], "
    "[data-test='chatButton'], #message-input, " + _IN_AUDIO
)
_DISCONNECT_CHECKS = 3               # give BBB's own reconnect ~1 min before giving up
_CHAT_INPUT = (
    "#message-input, [data-test='chatInput'], "
    "textarea[aria-label*='پیام'], textarea[placeholder*='پیام'], "
    "textarea[aria-label*='message'], textarea[placeholder*='message'], "
    "chat-panel input[maxlength='200']"  # Nima's room
)
# Opens the chat when it is closed: the newest BBB starts that way. First the sidebar
# button (4.x), then the public chat's entry in the list (all versions).
_CHAT_OPENERS = ("[data-test='messagesSidebarButton']", "[data-test='chatButton']")
_CHAT_SEND = "[data-test='sendMessageButton'], button[aria-label*='ارسال'], button[aria-label*='Send']"


async def _dump(page, label: str, tag: str):
    try:
        safe = label.replace(" ", "_").replace("/", "_")[:30]
        base = Path(__file__).parent / f"bbb_debug_{safe}_{tag}"
        base.with_suffix(".html").write_text(await page.content(), encoding="utf-8")
        await page.screenshot(path=str(base.with_suffix(".png")), full_page=True)
        logger.info(f"[BBB/{label}] Saved debug dump: {base.name}.html/.png")
    except Exception as e:
        logger.warning(f"[BBB/{label}] dump failed: {e}")


async def wait_for_client(page, label: str, timeout_secs: float) -> bool:
    """After opening a join link: True once the BBB client is really up. In a lobby this
    is the moment the teacher admits us."""
    give_up = time.time() + timeout_secs
    while time.time() < give_up:
        if await page.locator(f"{_CLIENT}, {_LISTEN_ONLY}").count() > 0:
            return True
        if await _room_state(page, False) in ("ended", "kicked", "error"):
            return False
        await page.wait_for_timeout(1000)
    return False


async def enter_room(page, label: str) -> bool:
    """Dismiss the join-audio modal as Listen-only so the bot is fully in the room."""
    try:
        btn = page.locator(_LISTEN_ONLY).first
        await btn.wait_for(timeout=20000)
        await btn.click()
        await page.wait_for_timeout(2500)
        logger.info(f"[BBB/{label}] Entered room (Listen only)")
        return True
    except Exception:
        logger.info(f"[BBB/{label}] No audio modal (already in room, or different layout)")
        return False


async def answer_poll_if_present(page, label: str, answered: set, dumped_flag: dict, chat_id: str = None) -> bool:
    """If a poll is live and unanswered, click the first option after a human delay."""
    if not switches.is_on("poll", chat_id):
        return False
    try:
        container = page.locator(_POLL_CONTAINER).first
        if await container.count() == 0:
            answered.clear()   # poll closed — the next one may have the same text
            return False
        if not await container.is_visible():
            return False
    except Exception:
        return False

    # The poll's text is its fingerprint, so each poll is answered once.
    try:
        fingerprint = (await container.inner_text()).strip()[:200]
        single = container.locator(_POLL_OPTION)
        boxes = container.locator(_POLL_CHECKBOX)
        typed = container.locator(_POLL_TYPED)
        kind = ("multiple" if await boxes.count() else "typed" if await typed.count()
                else "single" if await single.count() else None)
    except Exception:
        return False
    if kind is None or fingerprint in answered:
        return False

    if not dumped_flag.get("poll"):
        await _dump(page, label, "poll")
        dumped_flag["poll"] = True

    if kind == "typed":   # needs a real answer — a made-up one is worse than none
        answered.add(fingerprint)
        logger.info(f"[BBB/{label}] Typed-answer poll — leaving it to the user")
        await notify.send_async(f"✍️ در «{label}» یه سؤال تشریحی پرسیده شد؛ خودت باید جواب بدی", chat_id=chat_id)
        return False

    delay = random.uniform(4, 12)  # look human, not instant
    logger.info(f"[BBB/{label}] Poll detected — answering option A in {delay:.0f}s")
    await asyncio.sleep(delay)
    if not switches.is_on("poll", chat_id):   # switched off while we waited
        return False
    try:
        if kind == "multiple":
            await boxes.first.check(force=True, timeout=5000)
            await container.locator(_POLL_SUBMIT).first.click(timeout=5000)
        else:
            await single.first.click(timeout=5000)
        answered.add(fingerprint)
        logger.info(f"[BBB/{label}] ✓ Answered poll (option A)")
        await notify.send_async(f"🗳️ به نظرسنجی «{label}» جواب داده شد (گزینه A)", chat_id=chat_id)
        return True
    except Exception as e:
        logger.warning(f"[BBB/{label}] poll click failed: {e}")
        return False


async def open_chat(page) -> bool:
    """Make the public chat visible (needed to read it as well as to write)."""
    box = page.locator(_CHAT_INPUT).first
    for opener in (None, *_CHAT_OPENERS):
        try:
            if opener:
                button = page.locator(opener).first
                if not await button.is_visible():
                    continue
                await button.click(timeout=3000)
                await page.wait_for_timeout(1500)
            if await box.is_visible():
                return True
        except Exception:
            pass   # e.g. covered by a dialog — the next check tries again
    return False


async def send_chat(page, label: str, text: str) -> bool:
    """Type a message into the public chat and send it."""
    try:
        await open_chat(page)
        box = page.locator(_CHAT_INPUT).first
        await box.wait_for(timeout=8000)
        await box.click()
        await box.fill(text)
        send_btn = page.locator(_CHAT_SEND).first
        if await send_btn.count() > 0:
            await send_btn.click()
        else:
            await box.press("Enter")
        logger.info(f"[BBB/{label}] ✓ Sent chat: {text!r}")
        return True
    except Exception as e:
        logger.warning(f"[BBB/{label}] chat send failed: {e}")
        return False


async def _room_state(page, was_inside: bool) -> str | None:
    """"ended", "kicked" or "error" if the room is gone, "offline" if BBB says it lost
    the connection, None if all is well."""
    if page.is_closed():
        return "error"
    try:
        dead = page.locator(_DEAD).first
        if await dead.count() > 0 and await dead.is_visible():
            if await page.locator("[data-test='errorScreenMessage']").count() > 0:
                return "error"
            return "kicked" if _KICKED_TEXT in await page.locator("body").inner_text() else "ended"
        # After the end screen BBB sends the browser back to the LMS.
        if (was_inside and "/html5client" not in page.url) or "/room/forbidden" in page.url:
            return "ended"
        if await page.evaluate(_DISCONNECTED_JS, _DISCONNECTED_TEXTS):
            return "offline"
    except Exception:
        return "error"   # page crashed
    return None


async def hold_with_presence(page, label: str, hold_until_ts: float, *, chat_id: str = None,
                             send_khaste: bool = True, class_end_ts: float | None = None,
                             progress: dict | None = None) -> str:
    """
    Stay in the room until hold_until_ts: keep alive, auto-answer attendance polls, and
    post خسته نباشید ~2 min before class_end_ts (default: hold_until_ts), or as soon as
    others do. Returns "done", or why the room went away early (see module docstring).

    progress: pass the same dict again after a rejoin, so nothing is sent twice.
    """
    progress = progress if progress is not None else {}
    await enter_room(page, label)

    answered: set = set()
    dumped = {"poll": False}
    khaste_target = min(class_end_ts or hold_until_ts, hold_until_ts) - KHASTE_LEAD_SECS

    if not progress.get("announced"):
        progress["announced"] = True
        await _dump(page, label, "inroom")
        # Proof screenshot to Bale (best-effort).
        try:
            shot = Path(__file__).parent / f"bbb_shot_{label.replace(' ', '_').replace('/', '_')[:20]}.png"
            await page.screenshot(path=str(shot))
            await notify.send_photo_async(str(shot), caption=f"📸 وارد کلاس شد: {label}", chat_id=chat_id)
        except Exception as e:
            logger.warning(f"[BBB/{label}] proof screenshot failed: {e}")

    remaining = hold_until_ts - time.time()
    logger.info(f"[BBB/{label}] Presence hold for up to {remaining/60:.1f} min "
                f"(poll: {switches.is_on('poll', chat_id)}, khaste: {switches.is_on('khaste', chat_id)})")

    was_inside = False
    offline_checks = 0
    while time.time() < hold_until_ts:
        was_inside = was_inside or "/html5client" in page.url
        gone = await _room_state(page, was_inside)
        offline_checks = offline_checks + 1 if gone == "offline" else 0
        if gone == "offline":
            gone = "error" if offline_checks >= _DISCONNECT_CHECKS else None
        if gone:
            logger.info(f"[BBB/{label}] Room is gone: {gone}")
            return gone

        # The audio dialog can show up late (slow server, or after waiting in the lobby).
        try:
            if (await page.locator(_IN_AUDIO).count() == 0
                    and await page.locator(_LISTEN_ONLY).first.is_visible()):
                await enter_room(page, label)
        except Exception:
            pass

        try:
            await answer_poll_if_present(page, label, answered, dumped, chat_id=chat_id)
        except Exception as e:
            logger.warning(f"[BBB/{label}] poll-check error: {e}")

        if (send_khaste and switches.is_on("khaste", chat_id)
                and not progress.get("khaste") and progress.get("khaste_tries", 0) < 5):
            time_trigger = time.time() >= khaste_target
            others = 0
            try:
                await open_chat(page)
                others = await page.locator(_CHAT_MESSAGE).filter(has_text="خسته نباش").count()
            except Exception as e:
                logger.warning(f"[BBB/{label}] failed to read chat messages: {e}")

            if time_trigger or others >= KHASTE_OTHERS:
                progress["khaste_tries"] = progress.get("khaste_tries", 0) + 1   # chat may be locked
                if await send_chat(page, label, KHASTE_TEXT):
                    progress["khaste"] = True
                    trigger_type = "زمان کلاس" if time_trigger else f"چت دیگران ({others} پیام)"
                    await notify.send_async(f"💬 «خسته نباشید» در «{label}» ارسال شد (محرک: {trigger_type})", chat_id=chat_id)

        await asyncio.sleep(min(POLL_CHECK_SECS, max(1.0, hold_until_ts - time.time())))

    logger.info(f"[BBB/{label}] ✓ Presence hold complete")
    return "done"
