"""
End-to-end tests against a local fake of Fararoom + CAS + BigBlueButton + Nima.
Real headless Chromium, no internet, no real account:

    python -m unittest discover tests
"""
import asyncio
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).parent.parent))
import bbb
import config
import lms_main
import lms_nima
import notify
import scheduler
import sites
import switches
import users
import worker

NAME = "نام درس - گروه 02"
OLD_URL = "https://lmshome.aut.ac.ir/panel/myLesson/1234567/02/4042"

BBB_PAGE = """<body><button aria-label="تنها شنونده" onclick="this.remove();document.body.insertAdjacentHTML(
 'beforeend','<i data-test=leaveAudio>x</i>');say('audio')">تنها شنونده</button>
<textarea id="message-input"></textarea><button data-test="sendMessageButton"
 onclick="say('chat:'+document.getElementById('message-input').value)">send</button><div id=x></div>
<script>
function say(w){fetch('/say',{method:'POST',body:w})}
let last='';
setInterval(async()=>{const h=await (await fetch('/room')).text(); if(h!==last){last=h;x.innerHTML=h}},100)
</script></body>"""
POLL = """<div data-test="pollingContainer">حاضری <span data-test="optionsAnswers"><input type=checkbox
 onclick="say('ticked')"></span><button data-test="submitAnswersMultiple" onclick="say('voted')">ok</button></div>"""
ENDED = '<div data-test="meetingEndedModal">جلسه تمام شد</div>'
CHAT = '<div data-test="chatMessageItem"><p data-test="messageContent">%s</p></div>'
OFFLINE = '<div>اتصال قطع شد</div>'
LOBBY_PAGE = "<body>منتظر استاد<script>setTimeout(()=>location.reload(),1500)</script></body>"
KICKED = '<div data-test="meetingEndedModal">شما از جلسه حذف شدید</div>'

NIMA_PANEL = """<body><script>
const row=(n,s,id)=>`<tr><td><button name="join" onclick="window.open('/room/${id}')">ورود</button></td>
<td> ${n} </td><td>شنبه</td><td>۰۰:۰۰ - ۲۳:۵۹</td><td></td><td></td><td> ${s} </td></tr>`;
if(!localStorage.getItem('Meteor.loginToken')) document.body.innerHTML='<a href="/sso">ورود با سامانه یکپارچه</a>';
else{document.body.innerHTML='<app-users-panel-ongoing-meetings><p-table><table><tbody id=b></tbody></table></p-table></app-users-panel-ongoing-meetings>';
setTimeout(async()=>{const r=await (await fetch('/nima-rows')).json(); b.innerHTML=r.map(x=>row(...x)).join('')},300)}
</script></body>"""


class Site:
    def __init__(self):
        self.running, self.room, self.log = False, "", []
        self.bbb_pages = []          # served once each before the normal room page: (html, status)
        self.cas_reply = None        # what CAS says instead of a clear "wrong password"
        self.join_extra = {}
        self.nima_rows, self.nima_room = [["درس دیگر", "شروع نشده", "0"]], "<attendee-panel>x</attendee-panel>"
        now = datetime.now(tz=config.TIMEZONE)
        self.meeting = {
            "id": "m1", "offering": "o1", "provider": "", "status": "scheduled", "time_state": "window_open",
            "starts_at": now.isoformat(), "ends_at": (now + timedelta(hours=1)).isoformat()}
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def out(self, body, code=200, ctype="text/html; charset=utf-8", **headers):
                body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.end_headers()
                self.wfile.write(body)

            def api(self, data, code=200):
                self.out({"data": data} if code == 200 else {"error": data}, code, "application/json")

            def do_GET(self):
                u, authed = urlparse(self.path), "sid=1" in (self.headers.get("Cookie") or "")
                p = u.path.removeprefix("/api/v1")
                if p == "/auth/sso/login/":
                    return self.api({"authorize_url": f"{site.cas}/cas/login?service=main"})
                if p == "/cas/login":
                    return self.out('<form method=post><input name=username><input type=password name=password>'
                                    '<button type=submit>ok</button></form>')
                if p == "/callback/main":
                    return self.out("ok", Set_Cookie="sid=1; Path=/")
                if p == "/sso":
                    return self.out("", 302, Location=f"{site.cas}/cas/login?service=nima")
                if p == "/callback/nima":   # the token arrives late, like the real OAuth callback
                    return self.out("<script>setTimeout(()=>localStorage.setItem('Meteor.loginToken','t'),1500)</script>")
                if p == "/users-panel/announcements-list":
                    return self.out(NIMA_PANEL)
                if p == "/nima-rows":
                    return self.out(site.nima_rows, ctype="application/json")
                if p.startswith("/room/"):
                    return self.out(site.nima_room)
                if p == "/room":
                    return self.out(site.room)
                if p == "/html5client/join":
                    return self.out(*(site.bbb_pages.pop(0) if site.bbb_pages else (BBB_PAGE,)))
                if not authed:
                    return self.api({"code": "unauthorized"}, 401)
                if p == "/auth/session/":
                    return self.api({"ok": True})
                if p == "/courses/offerings/my-terms/":
                    return self.api({"results": [{"code": "4042", "is_current": False}, {"code": "4051", "is_current": True}]})
                if p == "/courses/offerings/":
                    return self.api({"results": [
                        {"id": i, "term_code": t, "status": "active", "group_label": "02", "group_number": 2,
                         "course_definition": {"code": "1234567", "title_fa": "نام\u200cدرس"},
                         "schedules": [{"day_of_week": 5, "start_time": "13:30:00", "end_time": "15:00:00"}]}
                        for i, t in (("o1", "4051"), ("o0", "4042"))]})
                if p == "/meetings/":
                    return self.api([site.meeting] if parse_qs(u.query)["offering"] == ["o1"] else [])
                if p == "/meetings/m1/live-status/":
                    return self.api({"running": site.running, "provider": "scalelite"})
                self.out("not found", 404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                u = urlparse(self.path)
                if u.path == "/cas/login":
                    site.log.append("password")
                    if site.cas_reply:
                        return self.out(site.cas_reply)
                    if parse_qs(body).get("password") != ["good"]:
                        return self.out("اطلاعات وارد شده صحیح نیست", 401)
                    return self.out("", 302, Location=f"{site.base}/callback/{parse_qs(u.query)['service'][0]}")
                if u.path == "/say":
                    site.log.append(body)
                    return self.out("")
                if u.path == "/api/v1/meetings/m1/join/":
                    site.log.append("join")
                    if not site.running:
                        return self.api({"code": "not_started"}, 409)
                    return self.api({"join_url": f"{site.cas}/html5client/join?sessionToken=x", **site.join_extra})
                self.out("", 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = self.server.server_port
        self.base, self.cas = f"http://127.0.0.1:{port}", f"http://localhost:{port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


async def until(cond, secs=20):
    end = time.time() + secs
    while not cond():
        assert time.time() < end, "condition not reached in time"
        await asyncio.sleep(0.05)


async def stop(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.site = s = Site()
        self.addCleanup(s.close)
        lms_main._SESSIONS.clear()
        lms_nima._SESSIONS.clear()
        lms_main._REFUSED.clear()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        async def nothing(*a, **k): return True
        self.sent = []
        async def record(text, chat_id=None): self.sent.append(text)
        for target, name, value in (
            (lms_main, "BASE_URL", s.base), (lms_nima, "BASE_URL", s.base), (lms_nima, "CAS_HOST", "localhost"),
            (lms_nima, "PANEL_URL", s.base + "/users-panel/announcements-list"),
            (lms_main, "REJOIN_WAIT_SECS", 0.2), (lms_nima, "REJOIN_WAIT_SECS", 0.2),
            (bbb, "POLL_CHECK_SECS", 0.2), (bbb.random, "uniform", lambda a, b: 0),
            (switches, "FILE", Path(tmp.name) / "switches.json"),
            (sites, "FILE", Path(tmp.name) / "sites.json"), (scheduler, "RETRY_INTERVAL_MINUTES", 0),
            (bbb, "__file__", tmp.name + "/bbb.py"),   # screenshots
            (bbb, "_dump", nothing), (bbb.notify, "send_photo_async", nothing), (bbb.notify, "send_async", record),
        ):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def open(self, cls, password="good"):
        lms = cls("u", password)
        await lms.start()
        self.addAsyncCleanup(lms.stop)
        return lms


class Fararoom(Base):
    @property
    def url(self):
        return self.site.base + "/panel/myLesson/4051/1234567/02"

    async def test_wrong_password_is_tried_once(self):
        lms = await self.open(lms_main.LMSMain, "bad")
        self.assertFalse(await lms.attend_class(NAME, [], self.site.base + "/panel/myLesson/4051/1234567/02",
                                                deadline=time.time() + 60))
        self.assertTrue(lms.bad_credentials)
        self.assertEqual(self.site.log, ["password"])

    async def test_cached_session_needs_the_password(self):
        self.site.nima_rows = [[NAME, "در حال برگزاری", 1]]
        for cls in (lms_main.LMSMain, lms_nima.LMSNima):
            for password, ok in (("good", True), ("bad", False)):
                lms = await self.open(cls, password)
                ctx, page = await lms._new_page()
                self.assertEqual(await lms._login_page(page), ok, (cls, password))
                await ctx.close()

    async def test_class_list_and_not_started(self):
        lms = await self.open(lms_main.LMSMain)
        lessons = await lms.list_all_lessons()
        self.assertEqual(lessons, [{"name": NAME, "url": self.site.base + "/panel/myLesson/4051/1234567/02",
                                    "days": [5], "start": "13:30", "end": "15:00"}])
        lessons.append({"name": "old", "url": OLD_URL})
        self.assertEqual(set((await lms.check_live_many(lessons)).values()), {False})
        self.assertFalse(await lms.attend_class(NAME, [], lessons[0]["url"]))
        self.assertEqual(self.site.log, ["password"])   # one login, no join request

    async def test_whole_class(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        url = s.base + "/panel/myLesson/4051/1234567/02"
        s.running = True
        self.assertTrue(await lms.check_live(url))
        self.assertTrue(await lms.attend_class(NAME, [], url))
        hold = asyncio.create_task(lms.attend_and_hold(NAME, [], url, time.time() + 600))
        await until(lambda: "audio" in s.log)
        self.assertEqual(s.log.count("join"), 1)        # the hold keeps the room we joined
        s.room = POLL
        await until(lambda: "voted" in s.log)
        s.room = CHAT % "خسته نباشید استاد" * 2
        await asyncio.sleep(1)
        self.assertNotIn("chat:خسته نباشید", s.log)      # two are not enough
        s.room = CHAT % "خسته نباشید استاد" * 3
        await until(lambda: "chat:خسته نباشید" in s.log)
        s.room = ENDED                                   # dropped, but the class goes on
        await until(lambda: s.log.count("join") >= 2)
        s.room = ""
        await until(lambda: s.log.count("audio") >= 2)
        s.running, s.room = False, ENDED                 # really over
        self.assertEqual(await asyncio.wait_for(hold, 20), "ended")
        self.assertEqual((s.log.count("ticked"), s.log.count("voted")), (1, 1))
        self.assertEqual(s.log.count("chat:خسته نباشید"), 1)

    async def test_switches(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        s.running, s.room = True, POLL + CHAT % "خسته نباشید استاد" * 3
        switches.set_on("poll", False, "7")
        switches.set_on("khaste", False, "7")
        hold = asyncio.create_task(lms.attend_and_hold(NAME, [], self.url, time.time() + 600, chat_id="7"))
        await until(lambda: "audio" in s.log)
        await asyncio.sleep(3)
        self.assertNotIn("voted", s.log)
        self.assertNotIn("chat:خسته نباشید", s.log)
        switches.command("/poll on", "7")                # from Bale, in the middle of the class
        await until(lambda: "voted" in s.log)
        await asyncio.sleep(1)
        self.assertNotIn("chat:خسته نباشید", s.log)
        switches.command("/khaste", "7")
        await until(lambda: "chat:خسته نباشید" in s.log)
        await stop(hold)

    async def test_refused_logins_are_capped(self):
        self.site.cas_reply = "<form method=post><input name=username><input type=password><button type=submit></form>"
        lms = await self.open(lms_main.LMSMain)
        lms.timeout_scale = 0.1
        self.assertFalse(await lms.attend_class(NAME, [], self.url, deadline=time.time() + 100))
        self.assertTrue(lms.bad_credentials)
        self.assertEqual(self.site.log, ["password"] * lms_main.MAX_REFUSED)

    async def test_broken_room_is_not_attendance(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        s.running, s.bbb_pages = True, [("Bad Gateway", 502)]
        self.assertFalse(await lms.attend_class(NAME, [], self.url))
        self.assertEqual(lms._joined, {})
        self.assertTrue(await lms.attend_class(NAME, [], self.url))

    async def test_lobby(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        s.running, s.join_extra, s.bbb_pages = True, {"entry_mode": "lobby"}, [(LOBBY_PAGE,)] * 2
        start = time.time()
        self.assertTrue(await lms.attend_class(NAME, [], self.url))
        self.assertGreater(time.time() - start, 3)       # only after the teacher let us in

    async def test_disconnect_text_in_chat_is_ignored(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        s.running, s.room = True, CHAT % "استاد اتصال قطع شد"
        hold = asyncio.create_task(lms.attend_and_hold(NAME, [], self.url, time.time() + 600))
        await until(lambda: "audio" in s.log)
        await asyncio.sleep(3)
        self.assertEqual(s.log.count("join"), 1)
        s.room = OFFLINE                                 # the same words from BBB itself
        await until(lambda: s.log.count("join") == 2)
        await stop(hold)

    async def test_crash_after_scheduled_end(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        s.running = True
        self.assertTrue(await lms.attend_class(NAME, [], self.url))
        page = lms._joined[self.url][1]
        hold = asyncio.create_task(lms.attend_and_hold(NAME, [], self.url, time.time() + 600))
        await until(lambda: "audio" in s.log)
        s.meeting["ends_at"] = (datetime.now(tz=config.TIMEZONE) - timedelta(minutes=20)).isoformat()
        try:
            await page.goto("chrome://crash", timeout=3000)
        except Exception:
            pass
        await until(lambda: s.log.count("audio") == 2, 30)
        self.assertFalse(hold.done())
        await stop(hold)

    async def test_goodbye_before_the_end(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        s.running = True
        s.meeting["ends_at"] = (datetime.now(tz=config.TIMEZONE) + timedelta(seconds=126)).isoformat()
        hold = asyncio.create_task(lms.attend_and_hold(NAME, [], self.url, time.time() + 600))
        await until(lambda: "audio" in s.log)
        self.assertNotIn("chat:خسته نباشید", s.log)
        await until(lambda: "chat:خسته نباشید" in s.log)
        await stop(hold)

    async def test_removed_by_teacher_stays_out(self):
        s, lms = self.site, await self.open(lms_main.LMSMain)
        url, s.running, s.room = s.base + "/panel/myLesson/4051/1234567/02", True, KICKED
        self.assertEqual(await lms.attend_and_hold(NAME, [], url, time.time() + 600), "kicked")
        self.assertEqual(s.log.count("join"), 1)


class Nima(Base):
    async def test_join_and_end(self):
        s, nima = self.site, await self.open(lms_nima.LMSNima)
        s.nima_rows = [["تدریس یار نام درس - گروه 02 - استاد", "در حال برگزاری", 1],
                       ["درس دیگر - گروه 01 - استاد", "شروع نشده", 2],
                       ["نام درس - گروه 02 - استاد", "در حال برگزاری", 3]]
        live = await nima.find_live([NAME, "درس دیگر - گروه 01", "نام درس"])
        self.assertEqual(list(live), [NAME])
        self.assertTrue(await nima.attend_class(NAME, [NAME]))
        ctx, room, end_ts = nima._joined[NAME]
        self.assertTrue(room.url.endswith("/room/3"))
        self.assertEqual(datetime.fromtimestamp(end_ts, config.TIMEZONE).strftime("%H:%M"), "23:59")
        hold = asyncio.create_task(nima.attend_and_hold(NAME, [NAME], time.time() + 600))
        await room.evaluate("document.body.innerHTML='<app-conflict-page>جلسه به پایان رسید</app-conflict-page>'")
        await asyncio.wait_for(hold, 40)
        self.assertEqual(s.log.count("password"), 1)     # session is reused

    async def test_present_on_another_device(self):
        s, nima = self.site, await self.open(lms_nima.LMSNima)
        s.nima_rows = [[NAME, "در حال برگزاری", "warn/3"]]
        s.nima_room = "<app-conflict-page><button>ورود</button></app-conflict-page>"
        self.assertFalse(await nima.attend_class(NAME, [NAME]))
        self.assertEqual(nima.present_elsewhere, {NAME})

    async def test_connection_lost(self):
        s, nima = self.site, await self.open(lms_nima.LMSNima)
        s.nima_rows = [[NAME, "در حال برگزاری", 3]]
        s.nima_room = "<attendee-panel>x</attendee-panel><p style='display:none'>ارتباط شما قطع شد</p>"
        self.assertTrue(await nima.attend_class(NAME, [NAME]))
        room = nima._joined[NAME][1]
        with mock.patch.object(bbb, "enter_room", lambda *a: asyncio.sleep(0)):
            hold = asyncio.create_task(nima.attend_and_hold(NAME, [NAME], time.time() + 600))
            await asyncio.sleep(2)
            self.assertFalse(room.is_closed())           # the hidden text is always there
            await room.evaluate("document.querySelector('p').style.display='block'")
            await until(room.is_closed)
            await until(lambda: len(nima._browser.contexts) == 1 and len(nima._browser.contexts[0].pages) == 2)
            await stop(hold)

    async def test_wrong_password(self):
        nima = await self.open(lms_nima.LMSNima, "bad")
        self.assertFalse(await nima.attend_class(NAME, [NAME]))
        self.assertTrue(nima.bad_credentials)
        self.assertEqual(self.site.log, ["password"])


class Worker(Base):
    async def test_sweep_after_new_term(self):
        s = self.site
        with tempfile.TemporaryDirectory() as d, mock.patch.object(users, "USER_DIR", Path(d)), \
                mock.patch.object(worker, "append_user_log", lambda *a: None):
            (Path(d) / "7.json").write_text(json.dumps(
                {"classes": [{"name": "old", "url": OLD_URL, "lms": "main"}], "setup_done": True}))
            w = worker.UserWorker("7", "u", "good")
            w._load_classes()
            s.running = True
            await w._check_cycle()
            self.assertEqual([c["name"] for c in users.get_classes("7")], [NAME])
            await until(lambda: any("حاضری ثبت شد" in t for t in self.sent))
            await until(lambda: "audio" in s.log)
            await w._check_cycle()                       # already in the room: no second join
            self.assertEqual(s.log.count("join"), 1)
            s.running, s.room = False, ENDED
            await until(lambda: not w._hold_tasks)
            self.assertEqual(w.held, {})                 # free to catch the next session


    async def test_lms_first_then_lmshome_for_the_rest(self):
        looked = []

        def fake(site):
            class Fake:
                bad_credentials = False
                def __init__(self, *_): pass
                async def start(self): pass
                async def stop(self): pass
                async def list_all_lessons(self): return []

                async def find_live(self, names):
                    looked.append((site, names))
                    return {"a": "a"}

                async def check_live_many(self, lessons):
                    looked.append((site, [l["name"] for l in lessons]))
                    return {}
            return Fake

        w = worker.UserWorker("7", "u", "good")
        w.main_classes = [{"name": n, "url": n} for n in "ab"]
        with mock.patch.object(worker, "LMSNima", fake("nima")), mock.patch.object(worker, "LMSMain", fake("main")), \
                mock.patch.object(w, "_track", lambda coro: coro.close()):
            await w._check_cycle()
        self.assertEqual(looked, [("nima", ["a", "b"]), ("main", ["b"])])

    async def test_rejected_password_stops_the_worker(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(users, "USER_DIR", Path(d)), \
                mock.patch.object(worker, "append_user_log", lambda *a: None), \
                mock.patch.object(worker, "DAY_START_HOUR", 0), mock.patch.object(worker, "DAY_END_HOUR", 24):
            (Path(d) / "7.json").write_text(json.dumps(
                {"classes": [{"name": NAME, "url": OLD_URL, "lms": "main"}], "setup_done": True}))
            await asyncio.wait_for(worker.UserWorker("7", "u", "bad").run(), 30)   # returns at once
        self.assertEqual(self.site.log, ["password"])
        self.assertTrue(any("قبول نکرد" in t for t in self.sent))


class Scheduler(Base):
    async def test_stays_past_the_scheduled_end(self):
        s = self.site
        s.running = True
        main_lms, nima = await self.open(lms_main.LMSMain), await self.open(lms_nima.LMSNima)
        past = (datetime.now(tz=config.TIMEZONE) - timedelta(minutes=1)).strftime("%H:%M")
        cls = {"name": NAME, "keywords": [NAME], "end": past}
        sites.remember(NAME, "main")
        with mock.patch.object(lms_main, "_load_cache", lambda: {NAME: s.base + "/panel/myLesson/4051/1234567/02"}):
            job = asyncio.create_task(scheduler.attend_job(main_lms, nima, cls, initial_wait_minutes=0))
            await until(lambda: "audio" in s.log)
            await asyncio.sleep(2)
            self.assertFalse(job.done())
            s.running, s.room = False, ENDED
            await asyncio.wait_for(job, 30)
        self.assertEqual(sum("✅" in t for t in self.sent), 1)
        self.assertFalse(any("❌" in t for t in self.sent))

    async def test_which_site_is_looked_at(self):
        looked = []

        class Fake:
            bad_credentials, present_elsewhere = False, ()

            def __init__(self, site): self.site = site

            async def attend_class(self, *_):
                looked.append(self.site)
                return self.site == "main"

            async def attend_and_hold(self, *_): return "kicked"

        cls = {"name": NAME, "keywords": [NAME], "end": "23:59"}
        for expected in (["nima", "nima", "main"], ["main"]):     # unknown, then remembered
            looked.clear()
            await scheduler.attend_job(Fake("main"), Fake("nima"), cls, initial_wait_minutes=0)
            self.assertEqual(looked, expected)
        self.assertEqual([sites.pick(NAME, n) for n in range(1, 7)], ["main", "main", "nima"] * 2)


class Startup(unittest.IsolatedAsyncioTestCase):
    async def _start(self, in_progress):
        ran = []

        async def job(*_a, **_k):
            ran.append("class")

        async def health(*_a):
            ran.append("health")

        with mock.patch.object(scheduler, "CLASSES", [{"name": "x"}]), \
                mock.patch.object(scheduler, "_is_class_in_progress", return_value=(in_progress, 0)), \
                mock.patch.object(scheduler, "attend_job", job), \
                mock.patch.object(scheduler, "_startup_login_health", health):
            scheduler._start_now(None, None)
            await asyncio.sleep(0)
        return ran

    async def test_login_check_never_runs_next_to_a_class(self):
        """Two logins at once made the check fail and send a false password alarm."""
        self.assertEqual(await self._start(True), ["class"])
        self.assertEqual(await self._start(False), ["health"])

    async def test_only_a_rejected_password_is_reported(self):
        class Fake:
            def __init__(self, bad): self.bad_credentials = bad
            async def _new_page(self): return mock.AsyncMock(), None
            async def _login_page(self, _): return False

        for bad, messages in ((False, 0), (True, 1)):
            sent = mock.AsyncMock()
            with mock.patch.object(notify, "send_async", sent):
                await scheduler._startup_login_health(Fake(bad), Fake(bad))
            self.assertEqual(sent.await_count, messages)


class Messages(unittest.IsolatedAsyncioTestCase):
    async def _receivers(self, owner, tokens, bind=None):
        got = []

        def api(method, params, timeout=15):
            if method == "getUpdates":       # a stranger wrote to the bot last
                return {"result": [{"message": {"chat": {"id": 666}}}]}
            got.append(params["chat_id"])
            return {"ok": True}

        async def go():
            if bind:
                notify.bind_chat(bind)
            await notify.send_async("x")

        with mock.patch.object(notify, "_api", api), mock.patch.object(users, "VALID_TOKENS", tokens), \
                mock.patch.object(users, "_load_invites", lambda: {"t": {"used_by": "1"}}), \
                mock.patch.dict("os.environ", {"BALE_BOT_TOKEN": "x", "BALE_CHAT_ID": owner}):
            await asyncio.create_task(go())
        return got

    async def test_only_the_right_person_gets_them(self):
        self.assertEqual(await self._receivers("1", {"t"}), ["1"])
        self.assertEqual(await self._receivers("", {"t"}), [])          # never the last person who wrote
        self.assertEqual(await self._receivers("2", {"t"}), [])         # no token, no messages
        self.assertEqual(await self._receivers("2", set()), ["2"])      # bot without tokens
        self.assertEqual(await self._receivers("1", {"t"}, bind="5"), ["5"])   # a user's own worker


class Switches(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (mock.patch.object(switches, "FILE", Path(tmp.name) / "s.json"),
                  mock.patch.object(users, "USER_DIR", Path(tmp.name) / "users"),
                  mock.patch.dict(switches.defaults), mock.patch.dict("os.environ", {"BALE_CHAT_ID": "1"})):
            p.start()
            self.addCleanup(p.stop)

    async def test_bale(self):
        import commands
        self.assertIn("خاموش", await commands.dispatch("/poll off", 1, None))   # owner, not registered
        self.assertEqual((switches.is_on("poll"), switches.is_on("khaste")), (False, True))
        await commands.dispatch("/poll", 1, None)                               # alone = flip
        self.assertTrue(switches.is_on("poll"))
        await commands.dispatch("/khaste خاموش", 1, None)
        await commands.dispatch("/khaste maybe", 1, None)                       # not understood: no change
        self.assertFalse(switches.is_on("khaste"))
        self.assertEqual(await commands.dispatch("/poll off", 2, None), commands.HELP_UNAUTHED)
        self.assertTrue(switches.is_on("poll", 2))
        users._save_user(3, {"setup_done": True})                               # a registered user
        await commands.dispatch("/poll off", 3, None)
        self.assertEqual((switches.is_on("poll", 3), switches.is_on("poll")), (False, True))

    async def test_start_flags(self):
        import main
        flags = types.SimpleNamespace(poll=False, khaste=None)
        switches.set_on("poll", True, 3)
        main.apply_switches(flags, serve=True)
        self.assertEqual((switches.is_on("poll", 3), switches.is_on("poll", 4)), (True, False))
        switches.set_on("poll", True)
        main.apply_switches(flags, serve=False)
        self.assertEqual((switches.is_on("poll"), switches.is_on("khaste")), (False, True))


class Pure(unittest.TestCase):
    def test_lesson_url(self):
        new = ("4051", "1234567", "02")
        self.assertEqual(lms_main.parse_lesson_url("https://x/panel/myLesson/4051/1234567/2"), new)
        self.assertEqual(lms_main.parse_lesson_url("https://x/panel/myLesson/1234567/02/4051"), new)
        self.assertIsNone(lms_main.parse_lesson_url(""))

    def test_match_row(self):
        rows = ["تدریس یار نام درس - گروه 01", "نام درس - گروه 02"]
        self.assertEqual(lms_nima.match_row(rows, ["نام درس"]), 1)
        self.assertEqual(lms_nima.match_row(rows, ["تدريس‌يار نام درس"]), 0)
        self.assertIsNone(lms_nima.match_row(rows[:1], ["نام درس"]))
        self.assertIsNone(lms_nima.match_row(rows, ["درس دیگر", ""]))


if __name__ == "__main__":
    unittest.main()
