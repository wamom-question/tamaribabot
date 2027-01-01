"""discord.py / aiosqlite が未インストールの環境でも純粋関数のテストが回るよう、
最低限のスタブを用意する。インストール済みの環境では実物を使う。
"""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _install_discord_stub():
    discord = types.ModuleType("discord")

    class _Color:
        @staticmethod
        def blue():
            return 0x3498DB

        @staticmethod
        def gold():
            return 0xF1C40F

    class _Embed:
        def __init__(self, *args, **kwargs):
            pass

        def add_field(self, *args, **kwargs):
            pass

        def set_footer(self, *args, **kwargs):
            pass

    class _View:
        def __init__(self, *args, **kwargs):
            pass

    def _button(*args, **kwargs):
        def decorator(func):
            return func

        return decorator

    discord.Color = _Color
    discord.Embed = _Embed
    discord.ButtonStyle = types.SimpleNamespace(
        primary=1, secondary=2, success=3, danger=4
    )
    discord.Interaction = object
    discord.TextChannel = object
    discord.Thread = object
    discord.ui = types.SimpleNamespace(View=_View, button=_button, Button=object)

    commands = types.ModuleType("discord.ext.commands")

    class _Cog:
        @staticmethod
        def listener():
            def decorator(func):
                return func

            return decorator

    def _passthrough_decorator(*args, **kwargs):
        def decorator(func):
            return func

        return decorator

    commands.Cog = _Cog
    commands.Bot = object
    commands.Context = object
    commands.command = _passthrough_decorator
    commands.has_permissions = _passthrough_decorator

    ext = types.ModuleType("discord.ext")
    ext.commands = commands
    discord.ext = ext

    sys.modules["discord"] = discord
    sys.modules["discord.ext"] = ext
    sys.modules["discord.ext.commands"] = commands


try:
    import discord  # noqa: F401
except ImportError:
    _install_discord_stub()

try:
    import aiosqlite  # noqa: F401
except ImportError:
    _aiosqlite = types.ModuleType("aiosqlite")
    _aiosqlite.connect = None
    sys.modules["aiosqlite"] = _aiosqlite
