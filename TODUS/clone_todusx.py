#!/usr/bin/env python3
"""
clone_todusx.py — Clona 'todus' en 'todusx' (mismo nivel que bot.py)
y le inyecta progress_callback en S3Client.put / _put_streaming.

Uso (desde cualquier cwd):
    python TODUS/clone_todusx.py

Resultado:
    TODUS/todusx/__init__.py
    TODUS/todusx/client.py        (parcheado)
    TODUS/todusx/constants.py
    TODUS/todusx/exceptions.py
    TODUS/todusx/progress.py
    TODUS/todusx/utils.py
    (+ cualquier otro .py que encuentre en el paquete original)
"""

import re
import shutil
import sys
import importlib
from pathlib import Path

SRC_PKG = "todus"
DST_PKG = "todusx"

# ⚠️ Ajustado: el clon se genera en el mismo directorio que este script
# (es decir, dentro de TODUS/), no en Path.cwd()
SCRIPT_DIR = Path(__file__).resolve().parent
DST_PATH   = SCRIPT_DIR / DST_PKG


# ──────────────────────────────────────────────────────────────────────
# 1) Localizar el paquete original (todus instalado en site-packages)
# ──────────────────────────────────────────────────────────────────────
def find_source_package() -> Path:
    try:
        mod = importlib.import_module(SRC_PKG)
    except ImportError as e:
        sys.exit(f"❌ No se pudo importar '{SRC_PKG}': {e}")
    p = Path(mod.__file__).resolve().parent
    if not (p / "__init__.py").exists():
        sys.exit(f"❌ {p} no parece un paquete Python")
    return p


# ──────────────────────────────────────────────────────────────────────
# 2) Copiar el árbol de archivos
# ──────────────────────────────────────────────────────────────────────
def copy_tree(src: Path, dst: Path):
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(
        src, dst,
        ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", "*.pyo", ".git", ".venv", "venv",
            "tests", "test_*.py", "*.egg-info",
        ),
    )


# ──────────────────────────────────────────────────────────────────────
# 3) Reescribir imports/identificadores 'todus' -> 'todusx'
# ──────────────────────────────────────────────────────────────────────
def rewrite_python(text: str) -> str:
    lines = []
    for line in text.splitlines(keepends=True):
        if "todus.cu" in line or "todus-client" in line or "ToDus" in line:
            line = re.sub(r"^(\s*from\s+)" + SRC_PKG + r"(\s)", r"\1" + DST_PKG + r"\2", line)
            line = re.sub(r"^(\s*import\s+)" + SRC_PKG + r"(\s*$)", r"\1" + DST_PKG + r"\2", line)
            line = re.sub(r"^(\s*from\s+\.)" + SRC_PKG + r"(\s)", r"\1" + DST_PKG + r"\2", line)
            lines.append(line)
            continue
        line = re.sub(r"(?<![\w.])" + SRC_PKG + r"(?![\w\-])", DST_PKG, line)
        lines.append(line)
    return "".join(lines)


def rewrite_all(dst: Path):
    for py in dst.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        new = rewrite_python(text)
        if new != text:
            py.write_text(new, encoding="utf-8")


# ──────────────────────────────────────────────────────────────────────
# 4) Parchear client.py con progress_callback
# ──────────────────────────────────────────────────────────────────────
PUT_OLD_SIG = '''    def put(
        self,
        local_path: str,
        key: str,
        content_type: Optional[str] = None,
        filename: Optional[str] = None,
        inline: bool = False,
        show_progress: bool = True,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Dict:'''

PUT_NEW_SIG = '''    def put(
        self,
        local_path: str,
        key: str,
        content_type: Optional[str] = None,
        filename: Optional[str] = None,
        inline: bool = False,
        show_progress: bool = True,
        extra_headers: Optional[Dict[str, str]] = None,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> Dict:'''

PUT_BODY_OLD = '''        start = time.time()

        try:
            if size < 10 * 1024 * 1024:  # < 10MB: leer todo
                with open(local_path, "rb") as f:
                    data = f.read()
                r = self._request("PUT", url, data=data, headers=headers)
            else:
                r = self._put_streaming(local_path, url, headers, size, show_progress)
        except ToDusError:
            raise'''

PUT_BODY_NEW = '''        start = time.time()

        try:
            if size < 10 * 1024 * 1024:  # < 10MB: leer todo
                if progress_callback:
                    progress_callback(0, size)
                with open(local_path, "rb") as f:
                    data = f.read()
                r = self._request("PUT", url, data=data, headers=headers)
                if progress_callback:
                    progress_callback(size, size)
            else:
                r = self._put_streaming(
                    local_path, url, headers, size, show_progress,
                    progress_callback=progress_callback,
                )
        except ToDusError:
            raise'''

STREAM_OLD_SIG = '''    def _put_streaming(
        self,
        local_path: str,
        url: str,
        headers: Dict[str, str],
        size: int,
        show_progress: bool,
    ) -> requests.Response:'''

STREAM_NEW_SIG = '''    def _put_streaming(
        self,
        local_path: str,
        url: str,
        headers: Dict[str, str],
        size: int,
        show_progress: bool,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> requests.Response:'''

STREAM_OLD_GEN = '''        class _StreamGen:
            def __init__(self, fileobj, bar):
                self._f = fileobj
                self._bar = bar
                self._chunk = chunk_size
            def read(self, size=-1):
                chunk = self._f.read(self._chunk if size == -1 else size)
                if chunk and self._bar:
                    self._bar.update(len(chunk))
                return chunk
            def __iter__(self):
                while True:
                    chunk = self._f.read(self._chunk)
                    if not chunk:
                        break
                    if self._bar:
                        self._bar.update(len(chunk))
                    yield chunk
            def __getattr__(self, name):
                return getattr(self._f, name)
            def close(self):
                self._f.close()

        try:
            with open(local_path, "rb") as f:
                wrapper = _StreamGen(f, bar)
                r = self._request("PUT", url, data=wrapper, headers=headers)
        finally:
            if bar:
                bar.close()
        return r'''

STREAM_NEW_GEN = '''        sent = {"n": 0}

        def _emit(nbytes: int):
            sent["n"] += nbytes
            if bar:
                bar.update(nbytes)
            if progress_callback:
                try:
                    progress_callback(sent["n"], size)
                except Exception:
                    pass

        class _StreamGen:
            def __init__(self, fileobj, bar):
                self._f = fileobj
                self._bar = bar
                self._chunk = chunk_size
            def read(self, size=-1):
                chunk = self._f.read(self._chunk if size == -1 else size)
                if chunk:
                    _emit(len(chunk))
                return chunk
            def __iter__(self):
                while True:
                    chunk = self._f.read(self._chunk)
                    if not chunk:
                        break
                    _emit(len(chunk))
                    yield chunk
            def __getattr__(self, name):
                return getattr(self._f, name)
            def close(self):
                self._f.close()

        try:
            with open(local_path, "rb") as f:
                wrapper = _StreamGen(f, bar)
                r = self._request("PUT", url, data=wrapper, headers=headers)
        finally:
            if bar:
                bar.close()
        return r'''


def patch_client(dst: Path):
    client_path = dst / "client.py"
    if not client_path.exists():
        sys.exit("❌ No se encontró client.py en el paquete copiado")
    text = client_path.read_text(encoding="utf-8")

    # 4.1) Importar Callable
    if "from typing import" in text and "Callable" not in text.split("from typing import", 1)[1].split("\n", 1)[0]:
        text = re.sub(
            r"(from typing import [^\n]+)",
            lambda m: m.group(1) + ", Callable" if "Callable" not in m.group(1) else m.group(1),
            text, count=1,
        )
    else:
        if "Callable" not in text:
            text = text.replace(
                "from typing import Optional, Iterator, Dict, List, BinaryIO",
                "from typing import Optional, Iterator, Dict, List, BinaryIO, Callable",
                1,
            )

    # 4.2) Firma de put
    if PUT_OLD_SIG not in text:
        sys.exit("❌ No se encontró la firma de put() esperada; abortando")
    text = text.replace(PUT_OLD_SIG, PUT_NEW_SIG, 1)

    # 4.3) Cuerpo de put
    if PUT_BODY_OLD not in text:
        sys.exit("❌ No se encontró el cuerpo de put() esperado; abortando")
    text = text.replace(PUT_BODY_OLD, PUT_BODY_NEW, 1)

    # 4.4) Firma de _put_streaming
    if STREAM_OLD_SIG not in text:
        sys.exit("❌ No se encontró la firma de _put_streaming() esperada; abortando")
    text = text.replace(STREAM_OLD_SIG, STREAM_NEW_SIG, 1)

    # 4.5) Generador con callback
    if STREAM_OLD_GEN not in text:
        sys.exit("❌ No se encontró el generador _StreamGen esperado; abortando")
    text = text.replace(STREAM_OLD_GEN, STREAM_NEW_GEN, 1)

    client_path.write_text(text, encoding="utf-8")
    print(f"   ✅ client.py parcheado ({client_path})")


# ──────────────────────────────────────────────────────────────────────
# 5) __init__.py: exportar todo
# ──────────────────────────────────────────────────────────────────────
def write_init(dst: Path):
    init = dst / "__init__.py"
    init.write_text(
        '"""todusx — clon parcheado de todus con progress_callback."""\n'
        "from .client import S3Client\n"
        "from .exceptions import ToDusError\n"
        "__all__ = ['S3Client', 'ToDusError']\n",
        encoding="utf-8",
    )
    print("   ✅ __init__.py reescrito")


# ──────────────────────────────────────────────────────────────────────
# main
# ──────────────────────────────────────────────────────────────────────
def main():
    print(f"🔍 Localizando paquete '{SRC_PKG}'...")
    src = find_source_package()
    print(f"   → {src}")

    print(f"📦 Copiando a '{DST_PATH}'...")
    copy_tree(src, DST_PATH)

    print("🔧 Reescribiendo identificadores...")
    rewrite_all(DST_PATH)

    print("🩹 Parcheando client.py (progress_callback)...")
    patch_client(DST_PATH)

    print("🧾 Generando __init__.py...")
    write_init(DST_PATH)

    print("\n✅ Listo. Ahora usa:")
    print(f"    from {DST_PKG} import S3Client")
    print(f"    from {DST_PKG}.exceptions import ToDusError")


if __name__ == "__main__":
    main()