"""Crea ../fogguard.zip para subirlo a CloudShell, sin secretos ni API keys de Google."""
from __future__ import annotations

import fnmatch
import re
import sys
import zipfile
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
PATRON_KEY_GOOGLE = re.compile(rb"AIza[0-9A-Za-z_\-]{35}")

EXCLUIR = [
    ".git/*", ".vscode/*", ".idea/*",
    "secretos/*", "packaged.yaml", "*.zip", "*.env", ".env*",
    "firmware/fogguard_esp32/config.h", "cloud/dashboard/config.js",
    "fog/local/*", "fog/fog.env", "fog/certs/*", "fog/mosquitto/passwd",
    "*__pycache__*", "*.pyc", "*.pytest_cache*", "*.db", "*.db-wal", "*.db-shm",
    "*.DS_Store", "*Thumbs.db", "cloud/capa_sklearn/construida/*", "*.joblib",
    "CLAUDE.md", "fog_local/config/*", "fog_local/datos/*", "fog_local/venv/*",
]
TEXTO = {".sh", ".py", ".yml", ".yaml", ".conf", ".json", ".js", ".html", ".md", ".txt",
         ".example", ".ino", ".h", ".cnf", ".gitignore", ".gitattributes"}
NOMBRES_TEXTO = {"Dockerfile", "acl"}


def excluido(relativo: str) -> bool:
    return any(fnmatch.fnmatch(relativo, patron) for patron in EXCLUIR)


def es_texto(ruta: Path) -> bool:
    return ruta.suffix in TEXTO or ruta.name in NOMBRES_TEXTO or ruta.name.startswith(".git")


def main() -> int:
    salida = Path(sys.argv[1]) if len(sys.argv) > 1 else RAIZ.parent / "fogguard.zip"
    total = convertidos = 0
    archivos = [r for r in sorted(RAIZ.rglob("*"))
                if r.is_file() and not excluido(r.relative_to(RAIZ).as_posix())]
    # La key de Gemini solo va en SSM: si aparece en algún archivo, no se crea el zip
    con_key = [r.relative_to(RAIZ).as_posix() for r in archivos
               if PATRON_KEY_GOOGLE.search(r.read_bytes())]
    if con_key:
        print("ERROR: parece haber una API key de Google en: " + ", ".join(con_key), file=sys.stderr)
        print("Quítala: la key de Gemini va solo en SSM (la pide deploy.sh). No se creó el zip.",
              file=sys.stderr)
        return 1
    with zipfile.ZipFile(salida, "w", zipfile.ZIP_DEFLATED) as zf:
        for ruta in archivos:
            relativo = ruta.relative_to(RAIZ).as_posix()
            datos = ruta.read_bytes()
            # Con CRLF, bash fallaría en CloudShell con $'\r'
            if es_texto(ruta) and b"\r\n" in datos:
                datos = datos.replace(b"\r\n", b"\n")
                convertidos += 1
            info = zipfile.ZipInfo(f"fogguard/{relativo}")
            info.compress_type = zipfile.ZIP_DEFLATED
            # Permisos Unix dentro del zip: los .sh quedan ejecutables
            info.external_attr = (0o100755 if ruta.suffix == ".sh" else 0o100644) << 16
            zf.writestr(info, datos)
            total += 1
    print(f"{salida} creado: {total} archivos ({convertidos} convertidos de CRLF a LF).")
    print("En CloudShell: unzip -o fogguard.zip && cd fogguard && ./deploy.sh tu-correo@ejemplo.com")
    return 0


if __name__ == "__main__":
    sys.exit(main())
