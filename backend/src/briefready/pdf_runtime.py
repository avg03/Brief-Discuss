"""Use installed Windows font/native runtimes without changing system configuration."""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import shutil
import tempfile
from threading import RLock
from xml.sax.saxutils import escape

_WINDOWS_RENDER_LOCK = RLock()
_FONT_DIRECTORY: tempfile.TemporaryDirectory | None = None


@contextmanager
def pdf_runtime():
    global _FONT_DIRECTORY
    if os.name != "nt":
        yield
        return
    # Fontconfig reads process environment. Serialize Windows renders while setting it.
    with _WINDOWS_RENDER_LOCK, ExitStack() as stack:
        paths = [Path(value) for value in os.getenv("WEASYPRINT_DLL_DIRECTORIES", "").split(";") if value]
        tesseract = shutil.which("tesseract")
        if tesseract:
            paths.append(Path(tesseract).parent)
        for path in paths:
            if path.is_dir():
                stack.enter_context(os.add_dll_directory(str(path.resolve())))
        previous_config = os.environ.get("FONTCONFIG_FILE")
        if not previous_config:
            # Fontconfig may retain paths beyond a render. Keep this temporary config alive
            # for the process lifetime, rather than deleting it under native cached objects.
            _FONT_DIRECTORY = tempfile.TemporaryDirectory(prefix="briefready-fonts-")
            directory = Path(_FONT_DIRECTORY.name)
            fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
            cache = directory / "cache"
            cache.mkdir()
            config = directory / "fonts.conf"
            config.write_text('<?xml version="1.0"?><!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">'
                              f'<fontconfig><dir>{escape(fonts.as_posix())}</dir>'
                              f'<cachedir>{escape(cache.as_posix())}</cachedir></fontconfig>', encoding="utf-8")
            os.environ["FONTCONFIG_FILE"] = config.as_posix()
        yield
