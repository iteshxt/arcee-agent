# pyright: basic, reportMissingImports=false, reportMissingModuleSource=false
"""Enrolling a voice for voice match (decision 0021), as phone assistants do.

The person says "Hey Arcee" four times, each heard until they stop speaking; the
enroller moves on by itself, and shows whether the wake word model heard each one.
Their voiceprint (512 numbers, no audio) is kept under their name, and from then on
only enrolled voices wake Arcee. arceed stops listening meanwhile and takes up the new
voice when it is done.

`VoiceEnroller` is the widget, in first-run setup and in `VoiceEnrollDialog` (Voice
settings, to add someone or enrol again).
"""

from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from arcee import voice_local, voice_match  # noqa: E402
from arcee.settings import save_settings  # noqa: E402
from arcee.voice import VoiceError  # noqa: E402

Runner = Callable[..., Any]  # (work, done[, failed]) -> its future, as Background.run


def own_name() -> str:
    """The user's first name, as the system knows it ("me" when it does not)."""
    real = GLib.get_real_name() or ""
    first = real.split()[0] if real.strip() and real != "Unknown" else ""
    return first or "me"


def is_enrolled() -> bool:
    return bool(voice_match.load())


class VoiceEnroller(Gtk.Box):
    """The steps of enrolling one voice, with a Start (or Enrol again) button."""

    def __init__(
        self,
        run: Runner,
        name: str | Callable[[], str] = own_name,
        on_enrolled: Callable[[], None] = lambda: None,
        icon: bool = True,  # off where the page shows its own
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self._run = run
        self._name = name
        self._on_enrolled = on_enrolled
        self._session: Any = None  # the running enrolment, cancelled with `cancel()`
        self._icon = Gtk.Image(
            icon_name="audio-input-microphone-symbolic", pixel_size=56, visible=icon
        )
        self._heading = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self._heading.add_css_class("title-2")
        self._text = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=52)
        self._text.add_css_class("dim-label")
        self._level = Gtk.LevelBar(
            min_value=0, max_value=1, visible=False, margin_start=40, margin_end=40
        )
        self._steps = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER)
        self._dots: list[Gtk.Image] = []
        for _ in range(voice_match.SAMPLES):
            dot = Gtk.Image(icon_name="radio-symbolic", pixel_size=14)
            self._dots.append(dot)
            self._steps.append(dot)
        self._button = Gtk.Button(halign=Gtk.Align.CENTER, margin_top=6)
        self._button.add_css_class("pill")
        self._button.connect("clicked", lambda _b: self.start())
        for child in (
            self._icon,
            self._heading,
            self._text,
            self._level,
            self._steps,
            self._button,
        ):
            self.append(child)
        self._show_ready()

    def name(self) -> str:
        return (self._name() if callable(self._name) else self._name).strip() or "me"

    # --- what the user sees ---------------------------------------------------------

    def _icon_style(self, style: str) -> None:
        for css in ("dim-label", "accent", "success"):
            self._icon.remove_css_class(css)
        self._icon.add_css_class(style)

    def _show_dots(self, step: int) -> None:
        for n, dot in enumerate(self._dots):
            icon = "object-select-symbolic" if n < step else "radio-symbolic"
            dot.set_from_icon_name("radio-checked-symbolic" if n == step else icon)

    def _show_ready(self) -> None:
        self._icon.set_from_icon_name("audio-input-microphone-symbolic")
        self._icon_style("dim-label")
        self._heading.set_label("Voice match")
        self._text.set_label(
            "Say “Hey Arcee” four times, the way you naturally do, from where you usually "
            "sit. Then only enrolled voices wake Arcee: not the TV, not other people. "
            "Arcee keeps a voiceprint, never your recordings."
        )
        self._show_dots(-1)
        self._button.set_label("Start")
        self._button.add_css_class("suggested-action")
        self._button.set_visible(True)

    def _show_enrolled(self, person: voice_match.Person, heard: int) -> None:
        self._icon.set_from_icon_name("object-select-symbolic")
        self._icon_style("success")
        self._heading.set_label(f"Arcee knows {person.name}'s voice")
        missed = voice_match.SAMPLES - heard
        note = (
            ""
            if not missed
            else f" The wake word model missed {missed} of the {voice_match.SAMPLES}: say it "
            "a little more clearly, or nearer the mic, if it misses you often."
        )
        self._text.set_label(
            "Only enrolled voices wake Arcee now. Add others in Settings → Voice." + note
        )
        self._show_dots(len(self._dots))
        self._button.set_label("Enrol again")
        self._button.remove_css_class("suggested-action")
        self._button.set_visible(True)

    # Told from the enrolment, on the background thread.
    def _say(self, step: int, heading: str, text: str) -> None:
        def show() -> bool:
            self._heading.set_label(heading)
            self._text.set_label(text)
            self._show_dots(step)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(show)

    def _loudness(self, value: float) -> None:
        GLib.idle_add(lambda: self._level.set_value(min(1.0, value * 4)) and False)

    # --- enrolling ------------------------------------------------------------------

    async def _enroll(self) -> tuple[voice_match.Person, int]:
        import numpy as np

        from arcee import wake_model

        name = self.name()
        needed = [
            m for m in (*voice_local.MODELS, voice_match.SPEAKER) if not voice_local.installed(m)
        ]
        if needed:
            self._say(
                -1,
                "Getting ready",
                f"Downloading the voice match model ({sum(m.size_mb for m in needed)} MB)…",
            )
            for model in needed:
                await voice_local.download(model)
        vad = voice_local.make_vad()
        model = wake_model.WakeModel()
        await voice_local.hold_wake(True)
        try:
            phrases: list[list[float]] = []
            heard = 0
            for n in range(voice_match.SAMPLES):
                self._say(
                    n,
                    "Say “Hey Arcee”",
                    f"{n + 1} of {voice_match.SAMPLES}, your own way, then stop.",
                )
                phrase = await voice_local.record_phrase(self._loudness, vad=vad)
                _, top = wake_model.scan(np.array(phrase, np.float32) * 32767, model)
                heard += top["hey_arcee"] >= model.heads["hey_arcee"].threshold
                phrases.append(phrase)
            person = voice_match.Verifier().enroll(name, phrases)
            voices = voice_match.load()
            voices.people[name] = person
            voice_match.save(voices)
            save_settings(voice_match=True)
            return person, heard
        finally:
            await voice_local.hold_wake(False)  # arceed takes up the new voice

    def start(self) -> None:
        self._button.set_visible(False)
        self._level.set_visible(True)
        self._icon.set_from_icon_name("audio-input-microphone-symbolic")
        self._icon_style("accent")
        self._show_dots(0)
        self._session = self._run(self._enroll(), self._enrolled, self._failed)

    def cancel(self) -> None:
        if self._session is not None:
            self._session.cancel()  # its own `finally` lets arceed listen again
            self._session = None

    def _enrolled(self, result: tuple[voice_match.Person, int]) -> None:
        self._session = None
        self._level.set_visible(False)
        self._show_enrolled(*result)
        self._on_enrolled()

    def _failed(self, error: BaseException) -> None:
        self._session = None
        self._level.set_visible(False)
        self._icon.set_from_icon_name("audio-input-microphone-symbolic")
        self._icon_style("dim-label")
        self._heading.set_label("Not enrolled")
        reason = str(error) if isinstance(error, VoiceError) else f"something went wrong ({error})"
        self._text.set_label(f"{reason[:1].upper()}{reason[1:]}.")
        self._show_dots(-1)
        self._button.set_label("Try again")
        self._button.add_css_class("suggested-action")
        self._button.set_visible(True)


class VoiceEnrollDialog(Adw.Dialog):
    """Enrolling a voice from the Voice settings: whose, then the four phrases."""

    def __init__(self, run: Runner, on_enrolled: Callable[[], None], name: str = "") -> None:
        super().__init__(title="Voice match", content_width=460)
        self._entry = Adw.EntryRow(title="Whose voice", text=name or own_name())
        names = Adw.PreferencesGroup()
        names.add(self._entry)
        self._enroller = VoiceEnroller(run, self._entry.get_text, on_enrolled)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for child in (names, self._enroller):
            box.append(child)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(24 if side != "top" else 12)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self.connect("closed", lambda _d: self._enroller.cancel())
