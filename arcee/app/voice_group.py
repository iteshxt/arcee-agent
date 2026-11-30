# pyright: basic, reportMissingImports=false, reportMissingModuleSource=false
"""The app's Voice settings: the wake word, voice's first tier (decisions 0015, 0021).

"Listen for 'Hey Arcee'" downloads the small voice detector the first time (asked
first, with its size); arceed then keeps the mic open, and only the wake word model on
this computer hears it until "hey Arcee". The request after it goes to Groq's Whisper,
as the mic button's does. Voice match lets only enrolled voices wake Arcee.
"""

from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from arcee import voice_local, voice_match  # noqa: E402
from arcee.app.voice_picker import VoicePicker  # noqa: E402
from arcee.app.wake_training import VoiceEnrollDialog  # noqa: E402
from arcee.settings import load, save_listen, save_settings  # noqa: E402
from arcee.voice_local import MODELS, VoiceModel, installed  # noqa: E402
from arcee.voice_reply import SPEECH, fetch  # noqa: E402


async def set_wake_word(on: bool) -> None:
    """Listen for "hey Arcee" or stop, at once: arceed switches its listener and keeps
    the setting (D-Bus starts it to listen). When arceed cannot be reached, the setting
    alone is kept, for when it next starts."""
    from dbus_fast import BusType, Message, MessageFlag, MessageType
    from dbus_fast.aio import MessageBus
    from dbus_fast.errors import DBusError

    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
        try:
            reply = await bus.call(
                Message(
                    destination="me.iteshxt.Arcee.Agent",
                    path="/me/iteshxt/Arcee/Agent",
                    interface="me.iteshxt.Arcee.Agent",
                    member="SetWakeWord",
                    signature="b",
                    body=[on],
                    # Off: if arceed is not running, nothing listens; do not start it.
                    flags=MessageFlag.NONE if on else MessageFlag.NO_AUTOSTART,
                )
            )
        finally:
            bus.disconnect()
        if reply is not None and reply.message_type is MessageType.METHOD_RETURN:
            return
    except OSError, DBusError:
        pass
    save_listen(on)


async def _agent(member: str, signature: str, body: list[Any]) -> None:
    """Call arceed, starting it if needed; nothing when the session bus is not there."""
    from dbus_fast import BusType, Message
    from dbus_fast.aio import MessageBus
    from dbus_fast.errors import DBusError

    try:
        bus = await MessageBus(bus_type=BusType.SESSION).connect()
    except OSError, DBusError:
        return
    try:
        await bus.call(
            Message(
                destination="me.iteshxt.Arcee.Agent",
                path="/me/iteshxt/Arcee/Agent",
                interface="me.iteshxt.Arcee.Agent",
                member=member,
                signature=signature,
                body=body,
            )
        )
    finally:
        bus.disconnect()


Runner = Callable[..., Any]  # (work, done[, failed]), as Background.run


class VoiceGroup(Adw.PreferencesGroup):
    def __init__(
        self,
        run: Runner,
        toast: Callable[[str], None],
        settings: Any,
        saved: Callable[[], None],
    ) -> None:
        super().__init__(
            title="Voice",
            description="Say “Hey Arcee”, or press the mic. The wake word is heard on this "
            "computer; only what you say after it goes to Groq to become text.",
        )
        self._run = run
        self._toast = toast
        self._settings = settings
        self._saved = saved

        self._listen = Adw.SwitchRow(
            title="Listen for “Hey Arcee”",
            subtitle="The mic stays open, but a small model on this computer is all that "
            "hears it until you say “Hey Arcee”. “Arcee stop” stops a task.",
            active=settings.listen,
        )
        self._listen.connect("notify::active", self._on_listen)
        self._progress = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=100, visible=False)
        self._listen.add_suffix(self._progress)
        self.add(self._listen)

        # Voice match (decision 0021): only enrolled voices wake Arcee.
        self._match = Adw.SwitchRow(
            title="Voice match",
            subtitle="Only the voices enrolled below wake Arcee: not the TV, not other people.",
            active=settings.voice_match,
        )
        self._match.connect("notify::active", self._on_match)
        self.add(self._match)
        self._people_rows: list[Adw.ActionRow] = []
        self._add = Adw.ButtonRow(title="Add a voice…", start_icon_name="list-add-symbolic")
        self._add.connect("activated", lambda _r: self._open_enroll())
        self.add(self._add)
        self._keep = Adw.SwitchRow(
            title="Keep the sound of wakes",
            subtitle="Each wake, and each one refused, kept on this computer for checking "
            "false wakes (arcee-cli wake-log). Off by default.",
            active=settings.keep_wakes,
        )
        self._keep.connect("notify::active", self._on_keep)
        self.add(self._keep)

        # Spoken replies (decision 0019): made on this computer, downloaded when turned on.
        self._aloud = Adw.SwitchRow(
            title="Answer aloud",
            subtitle="When you ask by voice, Arcee says its answer and its questions too, "
            "in a voice made on this computer. Closing the pill stops it.",
            active=settings.speak_replies and installed(SPEECH),
        )
        self._aloud.connect("notify::active", self._on_aloud)
        self._aloud_progress = Gtk.ProgressBar(
            valign=Gtk.Align.CENTER, width_request=100, visible=False
        )
        self._aloud.add_suffix(self._aloud_progress)
        self.add(self._aloud)
        # The voices, as their own group under this one (the window adds it).
        self.picker = VoicePicker(settings.voice, self._on_voice)
        self._show_voices()

    def refresh(self) -> None:
        """Show the settings as they are now (first-run setup may have changed them)."""
        saved = load()
        self._settings.listen = saved.listen  # the panel may have switched it
        self._settings.voice_match = saved.voice_match
        self._settings.keep_wakes = saved.keep_wakes
        self._listen.set_active(self._settings.listen)
        self._match.set_active(saved.voice_match)
        self._keep.set_active(saved.keep_wakes)
        self._settings.speak_replies = saved.speak_replies
        self._settings.voice = saved.voice
        self._aloud.set_active(saved.speak_replies and installed(SPEECH))
        self.picker.show(saved.voice)
        self._show_voices()

    def _show_voices(self) -> None:
        for row in self._people_rows:
            self.remove(row)
        self._people_rows = []
        voices = voice_match.load()
        for person in voices.people.values():
            row = Adw.ActionRow(
                title=person.name, subtitle=f"Wakes Arcee at {person.threshold:.2f} or closer"
            )
            row.add_prefix(Gtk.Image(icon_name="avatar-default-symbolic"))
            forget = Gtk.Button(
                icon_name="user-trash-symbolic",
                valign=Gtk.Align.CENTER,
                tooltip_text=f"Forget {person.name}'s voice",
            )
            forget.add_css_class("flat")
            forget.connect("clicked", lambda _b, name=person.name: self._forget(name))
            row.add_suffix(forget)
            self.remove(self._add)
            self.remove(self._keep)
            self.add(row)
            self.add(self._add)
            self.add(self._keep)
            self._people_rows.append(row)
        listening = self._settings.listen
        self._match.set_sensitive(listening)
        self._add.set_sensitive(listening)
        self._keep.set_sensitive(listening)
        for row in self._people_rows:
            row.set_sensitive(listening)
        if not voices and self._match.get_active():
            self._match.set_active(False)  # nobody to match: anyone wakes it
        self.picker.set_sensitive(installed(SPEECH))  # "read it out loud" needs it too

    def _open_enroll(self) -> None:
        VoiceEnrollDialog(self._run, self._enrolled).present(self.get_root())

    def _enrolled(self) -> None:
        self._settings.voice_match = True
        self._match.set_active(True)
        self._show_voices()

    def _forget(self, name: str) -> None:
        voice_match.forget(name)
        if not voice_match.load():
            self._settings.voice_match = False
            save_settings(voice_match=False)
        self._run(voice_local.hold_wake(False), lambda _none: None)  # arceed forgets it too
        self._show_voices()
        self._toast(f"Forgot {name}'s voice.")

    def _on_match(self, row: Adw.SwitchRow, _param: Any) -> None:
        on = row.get_active()
        if on == self._settings.voice_match:
            return
        if on and not voice_match.load():
            row.set_active(False)  # on once someone is enrolled
            self._open_enroll()
            return
        self._settings.voice_match = on
        save_settings(voice_match=on)
        self._run(voice_local.hold_wake(False), lambda _none: None)  # arceed takes it up

    def _on_keep(self, row: Adw.SwitchRow, _param: Any) -> None:
        on = row.get_active()
        if on != self._settings.keep_wakes:
            self._settings.keep_wakes = on
            save_settings(keep_wakes=on)
            self._run(voice_local.hold_wake(False), lambda _none: None)

    def _on_aloud(self, row: Adw.SwitchRow, _param: Any) -> None:
        on = row.get_active()
        if on and not installed(SPEECH):
            row.set_active(False)  # on once the voice is here
            self._confirm_voice()
            return
        if on != self._settings.speak_replies:
            self._settings.speak_replies = on
            save_settings(speak_replies=on)
        self.picker.set_sensitive(installed(SPEECH))

    def _on_voice(self, name: str) -> None:
        if name != self._settings.voice:
            self._settings.voice = name
            save_settings(voice=name)
        self._preview()

    def _preview(self) -> None:
        if installed(SPEECH):
            self._run(_agent("PreviewVoice", "s", [self._settings.voice]), lambda _none: None)

    def _confirm_voice(self) -> None:
        dialog = Adw.AlertDialog(
            heading=f"Download {SPEECH.size_mb} MB?",
            body="Arcee's voice (Kitten TTS, from Hugging Face), kept on this computer: "
            "answers are said here, nothing is sent anywhere to be said.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("download", "Download")
        dialog.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _d, r: r == "download" and self._fetch_voice())
        dialog.present(self.get_root())

    def _fetch_voice(self) -> None:
        self._aloud.set_sensitive(False)
        self._aloud_progress.set_visible(True)

        def progress(fraction: float) -> None:
            GLib.idle_add(lambda: self._aloud_progress.set_fraction(fraction) and False)

        def finished(_none: None) -> None:
            self._aloud.set_sensitive(True)
            self._aloud_progress.set_visible(False)
            self._aloud.set_active(True)  # now that the voice is here
            self._preview()

        def failed(error: BaseException) -> None:
            self._aloud.set_sensitive(True)
            self._aloud_progress.set_visible(False)
            self._toast(f"Could not download: {error}")

        self._run(fetch(progress), finished, failed)

    def _on_listen(self, row: Adw.SwitchRow, _param: Any) -> None:
        on = row.get_active()
        if on == self._settings.listen:
            return
        needed = [m for m in MODELS if not installed(m)]
        if on and needed:
            # On only once the models are here; until then the switch waits.
            row.set_active(False)
            self._confirm(needed)
            return
        self._settings.listen = on
        self._run(set_wake_word(on), lambda _none: None)  # at once, no restart
        self._show_voices()

    def _confirm(self, models: list[VoiceModel]) -> None:
        size = sum(m.size_mb for m in models)
        names = "\n".join(f"• {m.purpose} ({m.size_mb} MB)" for m in models)
        dialog = Adw.AlertDialog(
            heading=f"Download {size} MB?",
            body=f"From sherpa-onnx's releases on GitHub, kept on this computer:\n{names}",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("download", "Download")
        dialog.set_response_appearance("download", Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _d, r: r == "download" and self._fetch())
        dialog.present(self.get_root())

    def _fetch(self) -> None:
        self._listen.set_sensitive(False)
        self._progress.set_visible(True)

        def progress(fraction: float) -> None:
            GLib.idle_add(lambda: self._progress.set_fraction(fraction) and False)

        def finished(_none: None) -> None:
            self._listen.set_sensitive(True)
            self._progress.set_visible(False)
            self._listen.set_active(True)  # now that the models are here
            if not voice_match.load():
                self._open_enroll()  # as phones offer when the assistant is first turned on

        def failed(error: BaseException) -> None:
            self._listen.set_sensitive(True)
            self._progress.set_visible(False)
            self._toast(f"Could not download: {error}")

        self._run(voice_local.download_missing(progress), finished, failed)
