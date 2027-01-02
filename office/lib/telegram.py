"""The Boss's window on a phone, through a Telegram bot of their own.

It shows the Boss's letters and sends back the requests the App sends, over the Boss's own connection.
Who may approve, who is woken and what a reply means stay with Core: nothing is decided here.
"""
import html
import json
import re
import secrets
import ssl
import threading
import urllib.error
import urllib.request
from contextlib import suppress

from lib.mail import letter_meta, letter_wakes
from storage import _atomic_config_write

API = "https://api.telegram.org"
POLL_SECONDS = 20
RETRY_SECONDS = 15
#: Telegram takes 4096 UTF-16 units; the heading, the need and the reference need some of them.
PART_UNITS = 3200
CONTACTS = "contacts"                  # The command that lists whom the Boss can write to.
CA_FILE = "/etc/ssl/cert.pem"          # macOS ships it; a Python of its own may come without certificates.


class TelegramError(Exception):
    def __init__(self, status, text):
        super().__init__(f"{status} {text}".strip())
        self.status = status


def call(token, method, *, wait=10, **fields):
    """One Bot API call. The address holds the key, so no error may carry it."""
    request = urllib.request.Request(f"{API}/bot{token}/{method}", json.dumps(fields).encode("utf-8"),
                                     {"Content-Type": "application/json"})
    context = ssl.create_default_context(cafile=CA_FILE) if API.startswith("https") else None
    try:
        with urllib.request.urlopen(request, timeout=wait, context=context) as answer:
            return json.load(answer)["result"]
    except urllib.error.HTTPError as exc:
        try:
            text = json.load(exc).get("description", "")
        except ValueError:
            text = ""
        raise TelegramError(exc.code, text) from None
    except (OSError, ValueError, KeyError) as exc:
        raise TelegramError(0, type(getattr(exc, "reason", exc)).__name__) from None


def split(text, units=PART_UNITS):
    """The text in parts Telegram accepts, cut at a line end where there is one."""
    parts = []
    while len(text.encode("utf-16-le")) // 2 > units:
        cut = text.encode("utf-16-le")[:units * 2].decode("utf-16-le", "ignore")
        end = cut.rfind("\n") + 1 or len(cut)
        parts.append(text[:end])
        text = text[end:]
    return [*parts, text]


class Telegram:
    def __init__(self, home, core, ask, log):
        self.path = home / "telegram.json"
        self.core = core
        self._ask = ask                # One request as the Boss, one frame back: what the App's socket does.
        self._log = log
        self._lock = threading.Lock()  # Guards the saved connection, which the App and the loop both change.
        self._stop = threading.Event()
        self._turn = threading.Lock()  # One loop at a time, so a letter being sent is never sent by the next loop too.
        self._error = ""
        try:
            self._saved = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):      # Not connected, or a file nobody can read: the Office still starts.
            self._saved = {}

    # ---------------------------------------------------------------- what the App sets and shows
    def start(self):
        if self._saved and not self._saved.get("paused"):
            self._stop = threading.Event()
            threading.Thread(target=self._run, args=(self._stop, self._saved), daemon=True).start()

    def stop(self):
        self._stop.set()

    def request(self, req, actor):
        """`telegram.set` {token} connects a bot, or disconnects when it is empty. `telegram.pause` {paused} rests a
        connection and keeps it. `telegram.status` reports."""
        error = self.core.CoreError
        if actor != self.core._request_user():
            raise error("unauthorized_attempt", "只有老板能设置 Telegram", en="Only the Boss can set up Telegram")
        if req["op"] == "telegram.status":
            return self.status()
        if req["op"] == "telegram.pause":
            return self._pause(req.get("paused"))
        if req["op"] != "telegram.set" or not isinstance(req.get("token"), str):
            raise error("invalid_request", "telegram.set 需要 token", en="telegram.set needs token", field="token")
        token = req["token"].strip()
        saved = {}
        if token:
            if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
                raise error("invalid_request", "机器人密钥格式不正确，应为：数字、冒号、字母数字",
                            en="Invalid bot key. Expected format: digits, a colon, then letters and digits", field="token")
            try:
                bot = call(token, "getMe", wait=6)
            except TelegramError as exc:
                if exc.status in (401, 404):
                    raise error("invalid_request", "Telegram 未接受该密钥，请重新复制",
                                en="Telegram did not accept this key. Copy it again", field="token") from None
                raise error("invalid_request", f"无法连接 Telegram：{exc}", en=f"Cannot reach Telegram: {exc}") from None
            saved = {"token": token, "bot": bot["username"], "pair": secrets.token_urlsafe(12)}
        with self._lock:
            self.stop()
            self._saved, self._error = saved, ""
            if saved:
                self._save()
            else:
                self.path.unlink(missing_ok=True)
            self.start()
        return self.status()

    def _pause(self, paused):
        error = self.core.CoreError
        if not isinstance(paused, bool):
            raise error("invalid_request", "telegram.pause 需要 paused：true 或 false",
                        en="telegram.pause needs paused: true or false", field="paused")
        with self._lock:
            if "chat" not in self._saved:
                raise error("conflict", "尚未连接 Telegram", en="Telegram is not connected yet")
            if paused != self._saved.get("paused", False):
                self.stop()
                self._saved["paused"], self._error = paused, ""
                self._save()
                self.start()
        return self.status()

    def status(self):
        saved = self._saved
        if not saved:
            return {"on": False}
        link = f"https://t.me/{saved['bot']}"
        return {"on": True, "bot": saved["bot"], "paired": "chat" in saved,
                "paused": saved.get("paused", False), "error": self._error,
                "link": link if "chat" in saved else f"{link}?start={saved['pair']}"}

    def _save(self):
        _atomic_config_write(self.path, json.dumps(self._saved).encode("utf-8"))

    def _remember(self, saved, **facts):
        """Keep a fact about this connection, unless the Boss has just replaced it."""
        with self._lock:
            if saved is self._saved:
                saved.update(facts)
                self._save()

    # ---------------------------------------------------------------- one loop: letters out, messages in
    def _run(self, stop, saved):
        # A pause lifted at once starts this loop while the one before may still be sending a letter it has not marked.
        while not self._turn.acquire(timeout=0.2):
            if stop.is_set():
                return
        try:
            self._loop(stop, saved)
        finally:
            self._turn.release()

    def _loop(self, stop, saved):
        offset, menu = 0, False
        while not stop.is_set():
            try:
                if not menu:
                    call(saved["token"], "setMyCommands",
                         commands=[{"command": CONTACTS, "description": self._text("contacts")}])
                    menu = True
                if "chat" in saved:
                    self._send_new(stop, saved)
                for update in call(saved["token"], "getUpdates", wait=POLL_SECONDS + 10, timeout=POLL_SECONDS,
                                   offset=offset, allowed_updates=["message", "callback_query"]):
                    if stop.is_set():
                        return
                    try:
                        self._take(stop, saved, update)
                    except Exception as exc:
                        if isinstance(exc, TelegramError) and exc.status != 400:
                            raise                           # The same message is taken again, under the same key.
                        self._log(f"telegram: a message was skipped: {type(exc).__name__}: {exc}")
                    offset = update["update_id"] + 1
                self._error = ""
            except Exception as exc:                        # The phone may fail; local delivery must not notice.
                reason = str(exc) if isinstance(exc, TelegramError) else type(exc).__name__
                if reason != self._error and not stop.is_set():
                    self._log(f"telegram: {reason}")
                    self._error = reason
                stop.wait(RETRY_SECONDS)

    def _text(self, key):
        return self.core.notice_text(self.core._request_user(), "telegram")[key]

    def _say(self, saved, text, ref="", buttons=(), *, title="", **more):
        """One message. Its last line is what it is about, so a reply to it needs no memory here."""
        text = html.escape(text)
        if title:
            text = f"<b>{html.escape(title)}</b>\n{text}"
        if ref:
            text += f"\n\n<code>{html.escape(ref)}</code>"
        if buttons:
            more["reply_markup"] = {"inline_keyboard": [[{"text": self._text(name), "callback_data": data}
                                                         for name, data in buttons]]}
        return call(saved["token"], more.pop("method", "sendMessage"), chat_id=saved["chat"], text=text,
                    parse_mode="HTML", link_preview_options={"is_disabled": True}, **more)

    def _send_new(self, stop, saved):
        core, boss = self.core, self.core._request_user()
        with core._txn(read_only=True) as conn:
            rows = conn.execute(
                "SELECT l.rowid AS seq, l.*, s.category, s.content_override_json, s.content_version"
                " FROM letters l JOIN letter_states s USING(letter_id) WHERE l.rowid>? AND s.box=?"
                " AND s.state='delivered' AND s.retracted_at IS NULL ORDER BY l.rowid LIMIT 20", (saved["seen"], boss)).fetchall()
            facts = core._mail_facts(conn, rows, box=boss, operator=boss)
            letters = [(row["seq"], row["letter_id"], core._shown_as(conn, row["from_actor"]),
                        core._letter_content(row, row), letter_wakes(row, row),
                        letter_meta(row["meta_json"]).get("system"), core._stop_alert(conn, row, facts, boss, boss)) for row in rows]
        for seq, letter_id, sender, content, wakes, system, stopped in letters:
            if stop.is_set():
                return
            ref, buttons, need = letter_id, (), content["need"]
            if stopped:                                      # A session stopped: the same two answers as in the App.
                # A button carries 64 bytes at most and a letter's id can be longer: its number in the ledger is sent.
                buttons = [(what, f"{what} #{seq}") for what in ("continue", "pause") if what == "continue" or stopped["works"]]
            if system == "request.pending":
                asked = next((r for r in self._as_boss("request.list", limit=100)["requests"] if r["can_decide"] and
                              core._request_notice_id("pending", r["request_ref"], boss, r["version"])[1] == letter_id), None)
                if asked:
                    ref, need = asked["request_ref"], ""
                    buttons = [(what, f"{what} {ref} {asked['version']}") for what in ("approve", "refuse")]
            body = content["body"] + (f"\n\n{self._text('need')}{need}" if wakes and need else "")
            parts = split(body)
            try:
                for i, part in enumerate(parts):
                    self._say(saved, part.strip("\n") if i else f"{sender}\n\n{part}".strip("\n"), ref,
                              buttons if i == len(parts) - 1 else (), title="" if i else content["subject"][:200],
                              disable_notification=not wakes or i > 0)
            except TelegramError as exc:
                if exc.status != 400:
                    raise
                self._log(f"telegram: {letter_id} not shown: {exc}")       # Sending it again would fail again.
            self._remember(saved, seen=seq)

    # ---------------------------------------------------------------- what the phone sends back
    def _as_boss(self, op, **fields):
        frame = self._ask({"op": op, **fields})
        if frame.get("ok"):
            return frame["result"]
        if frame.get("code") == "busy":
            raise TelegramError(0, "office busy")            # Nothing happened: the same message is taken again.
        english = self.core._locale_of(self.core._config(), self.core._request_user()) == "en"
        raise Refused(english and frame.get("message_en") or frame.get("message") or frame.get("code"))

    def _take(self, stop, saved, update):
        tap = update.get("callback_query")
        message = update.get("message") or (tap or {}).get("message")
        who = (tap or message or {}).get("from", {}).get("id")
        if "chat" not in saved:
            self._pair(stop, saved, message, who)
            return
        if who != saved["chat"] or not message or message["chat"]["id"] != saved["chat"]:
            return                                           # Anyone can find the bot. Only the paired account exists.
        key = f"telegram-{saved['bot']}-{update['update_id']}"
        try:
            if tap:
                with suppress(TelegramError):                # Only stops the button's spinner.
                    call(saved["token"], "answerCallbackQuery", callback_query_id=tap["id"])
                self._tapped(saved, tap["data"], message["message_id"], key)
            elif (message.get("text") or "").strip() == "/" + CONTACTS:
                self._contacts(saved)
            else:
                self._say(saved, self._written(message, key))
        except Refused as exc:
            self._say(saved, str(exc))

    def _pair(self, stop, saved, message, who):
        if (message or {}).get("text") != f"/start {saved['pair']}" or message["chat"]["id"] != who:
            return
        with self.core._txn(read_only=True) as conn:
            seen = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM letters").fetchone()[0]
        self._remember(saved, chat=who, seen=seen)
        self._say(saved, self._text("paired") + "\n\n" + self._text("help"))

    def _contacts(self, saved):
        """The positions on the App's Studio page, a message per project. Pressing one opens a reply to it."""
        self._list(saved, self._text("office"), self._as_boss("office.lookup", query="office.admin")["matches"], ())
        projects = self._as_boss("office.lookup", roster=True)["projects"]
        named, order = {project["project_ref"]: project for project in projects}, [project["project_ref"] for project in projects]
        def path(project):
            above = named.get(project.get("parent_project_ref"))
            return [*(path(above) if above else ()), project]
        # Each project is followed by those under it, named in full.
        for project in sorted(projects, key=lambda one: [order.index(level["project_ref"]) for level in path(one)]):
            managers = {contact["to"] for contact in project["managers"]}
            self._list(saved, " › ".join(level["name"] for level in path(project)), sorted(project["positions"], key=lambda c: c["to"] not in managers), managers)

    def _list(self, saved, title, contacts, managers):
        rows, text = [], self._text("pick")
        for contact in contacts:
            to = contact["to"]
            label = to + (" · " + self._text("manager") if to in managers else "") + (
                "" if contact["holder"] else " · " + self._text("vacant"))
            if len(to.encode("utf-8")) > 64:                 # More than a button can carry.
                text += "\n" + label
            else:
                rows.append([{"text": label, "callback_data": to}])
        if contacts:
            self._say(saved, text, title=title, reply_markup={"inline_keyboard": rows})

    def _tapped(self, saved, data, message_id, key):
        """Requests and alerts about a session are decided as in the App: press, add a reason if you like, confirm."""
        if data.startswith("@"):
            self._say(saved, self._text("write").format(to=data), data, reply_markup={"force_reply": True})
            return
        data = data.split(" ")
        step, ref = data[0], " ".join(data[1:2])
        if step in ("approve", "refuse", "continue", "pause"):
            named = "" if step in ("continue", "pause") else " " + ref       # A letter's number says nothing to a reader.
            self._say(saved, self._text("confirm_" + step).format(ref=ref), " ".join(data),
                      [("confirm", "confirm " + " ".join(data)), ("cancel", "cancel" + named)])
            return
        done = (self._decide(*data[1:3], " ".join(data[3:4]), "", key) if step == "confirm"
                else self._text("cancelled" if ref else "undecided").format(ref=ref))
        self._say(saved, done, method="editMessageText", message_id=message_id)

    def _decide(self, decision, ref, version, reason, key):
        if decision in ("continue", "pause"):
            if ref.startswith("#") and ref[1:].isdigit():
                with self.core._txn(read_only=True) as conn:
                    found = conn.execute("SELECT letter_id FROM letters WHERE rowid=?", (int(ref[1:]),)).fetchone()
                ref = found[0] if found else ref
            done = self._as_boss("coord.respond", item=ref, choice=decision, reason=reason, act_key=key)
            if decision == "continue":
                return self._text("continue_done")
            return " ".join(self._text(key).format(works=", ".join(refs)) for key, refs in (
                ("pause_done", done["works"]), ("pause_left", done["reviews"])) if refs)
        done = self._as_boss("request.decide", request_ref=ref, decision=decision, reason=reason,
                             expected_version=int(version), act_key=key)
        if not done.get("already_decided"):
            return self._text(done["state"]).format(ref=ref)
        boss = self.core._request_user()
        outcome = self.core.notice_text(boss, "request_outcomes")[done["state"]]
        return self.core.notice_text(boss, "request_settled")["body"].format(ref=ref, outcome=outcome)

    def _written(self, message, key):
        text = (message.get("text") or "").strip()
        if not text:
            return self._text("text_only")
        about = message.get("reply_to_message")
        if about:
            ref = (about.get("text") or "").rsplit("\n", 1)[-1].strip()
            if deciding := re.fullmatch(r"(approve|refuse) (\S+) (\d+)", ref):
                return self._decide(*deciding.groups(), text, key)
            if deciding := re.fullmatch(r"(continue|pause) (\S+)", ref):
                return self._decide(*deciding.groups(), "", text, key)
            if re.fullmatch(r"HR-\d+", ref):
                return self._text("use_buttons")
            if ref.startswith("@"):
                return self._new_letter(ref, text, key)
            letter = self._as_boss("letter.read", letter_id=ref, include_archived=True, limit=1)["letter"]
            with self.core._txn(read_only=True) as conn:     # An alert about a session: the words go to that session.
                row = conn.execute("SELECT * FROM letters WHERE letter_id=?", (ref,)).fetchone()
                session = self.core._session_alert_about(conn, row)
            if session:
                return self._new_letter(session, text, key)
            self._as_boss("letter.send", reply_to=ref, subject="Re: " + letter["subject"].removeprefix("Re: "), body=text,
                          intent="request", act_key=key)
            return self._text("sent")
        if to := re.match(r"(@\S+)\s+(.+)", text, re.DOTALL):
            return self._new_letter(to[1], to[2], key)
        return self._text("help")

    def _new_letter(self, to, text, key):
        first = text.split("\n", 1)[0].strip()[:200]
        self._as_boss("letter.send", to=to, subject=first[:60], body=text, need=first, intent="request", act_key=key)
        return self._text("sent")


class Refused(Exception):
    """Core said no; the words are for the Boss."""
