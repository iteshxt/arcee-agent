from pathlib import Path

from arcee.core.policy import Tier
from arcee.settings import Settings, load, save


def test_settings_round_trip_and_become_a_policy(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    save(Settings(core="local", confirm_all=True, always_ask=["browser.click"]), path)

    settings = load(path)
    policy = settings.policy()

    assert settings == Settings(core="local", confirm_all=True, always_ask=["browser.click"])
    assert policy.confirm_all
    assert policy.tier_overrides == {"browser.click": Tier.CONFIRM}


def test_missing_or_broken_settings_are_the_defaults(tmp_path: Path) -> None:
    broken = tmp_path / "settings.json"
    broken.write_text('{"core": "skynet", "confirm_all": "yes", "always_ask": 3')

    assert load(tmp_path / "none.json") == Settings()
    assert load(broken) == Settings()


def test_unknown_values_fall_back_one_by_one(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"core": "skynet", "confirm_all": "yes", "always_ask": ["fs.trash"]}')

    assert load(path) == Settings(core="groq", confirm_all=False, always_ask=["fs.trash"])


def test_arcee_remembers_it_turned_the_extension_on(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    save(Settings(extension_turned_on=True), path)

    assert load(path).extension_turned_on is True
    assert Settings().extension_turned_on is False


def test_memory_is_on_unless_turned_off(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    assert Settings().memory is True
    save(Settings(memory=False), path)
    assert load(path).memory is False
    path.write_text("{}")
    assert load(path).memory is True


def test_the_login_check_follows_the_listen_setting(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    def check(listen: bool) -> int:
        config = tmp_path / str(listen)
        save(Settings(listen=listen), config / "arcee" / "settings.json")
        env = {**os.environ, "XDG_CONFIG_HOME": str(config)}
        command = [sys.executable, "-m", "arcee.settings", "listening"]
        return subprocess.run(command, env=env, check=False).returncode

    assert check(True) == 0  # arceed starts at login
    assert check(False) == 1  # nothing starts


def test_listening_is_switched_alone(tmp_path: Path) -> None:
    from arcee.settings import save_listen

    path = tmp_path / "settings.json"
    save(Settings(memory=False, listen=True), path)
    save_listen(False, path)
    saved = load(path)
    assert not saved.listen
    assert saved.memory is False  # what the app holds is not touched


def test_voice_match_and_kept_wakes_are_off_until_switched_on_alone(tmp_path: Path) -> None:
    from arcee.settings import save_settings

    path = tmp_path / "settings.json"
    assert not load(path).voice_match  # no settings yet
    save(Settings(listen=True, core="local"), path)
    assert not load(path).voice_match  # saved before there was such a setting
    assert not load(path).keep_wakes
    save_settings(path, voice_match=True, keep_wakes=True)
    saved = load(path)
    assert saved.voice_match
    assert saved.keep_wakes
    assert saved.listen  # the rest as it was
    assert saved.core == "local"
