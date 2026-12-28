"""Collecte locale et statique sur des fichiers explicitement sélectionnés."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tomllib


MAX_BYTES = 128 * 1024
MAX_FILES = 20
MANIFESTS = {"package.json", "pyproject.toml", "cargo.toml", "composer.json", "go.mod"}
DOCUMENTS = {".md", ".mdx", ".rst", ".txt"}
ROUTE_EXTENSIONS = {".py", ".js", ".ts", ".rb", ".php"}
ROUTE_LOCATIONS = {"routes", "routers", "endpoints"}
PRIVATE_WORDS = {
    "secret", "secrets", "credential", "credentials", "private", "prive", "privee",
    "interne", "internal", "confidential", "confidentiel", "key", "keys", "password",
    "passwords", "dump", "dumps", "backup", "backups", "env",
}
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}"
    r"|(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,})"
    r"|(?:bearer\s+[A-Za-z0-9_.~-]{12,})"
    r"|(?:[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@)"
    r"|(?:\b(?:[a-z0-9]+[_-])*(?:api[_-]?key|access[_-]?token|private[_-]?key|"
    r"secret|credentials?|password|passwd|token)[\"']?\s*[:=]\s*\S+)",
    re.IGNORECASE,
)
ROUTE = re.compile(
    r"""(?:\.(?:get|post|put|patch|delete|route)\s*\(\s*["'](/[a-zA-Z0-9_/:.{}<>-]*)["'])"""
    r"""|(?:\.(?:MapGet|MapPost|MapPut|MapDelete)\s*\(\s*"(/[a-zA-Z0-9_/:.{}<>-]*)")""",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Excerpt:
    line: int
    text: str


@dataclass(frozen=True)
class Finding:
    path: str
    status: str
    digest: str | None = None
    excerpts: tuple[Excerpt, ...] = ()


class ScanError(ValueError):
    pass


def path_info(path: Path):
    info = path.lstat()
    reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & reparse_point:
        raise OSError("Lien ou jonction")
    return info


def check_parents(path: Path):
    for parent in reversed(path.parents):
        if not stat.S_ISDIR(path_info(parent).st_mode):
            raise OSError("Parent invalide")


def selected_root(value: str) -> Path:
    root = Path(value.strip())
    if not root.is_absolute() or root.drive.startswith("\\") or ".." in root.parts:
        raise ScanError("Saisissez un chemin absolu vers un dossier local.")
    try:
        check_parents(root)
        if not stat.S_ISDIR(path_info(root).st_mode):
            raise OSError("Dossier invalide")
    except (OSError, ValueError) as error:
        raise ScanError("Dossier local inaccessible, lien ou jonction détecté.") from error
    return root


def classify(value: str) -> tuple[tuple[str, ...], str | None]:
    parts = PureWindowsPath(value).parts
    if not parts or any(
        part in {".", ".."} or part.endswith((".", " ")) or len(part) > 100
        or re.search(r'[:\\/<>"|?*\x00-\x1f]', part)
        or part.startswith(".") or PureWindowsPath(part).is_reserved()
        or PRIVATE_WORDS.intersection(re.split(r"[^a-z0-9]+", part.casefold()))
        for part in parts
    ):
        return (), None

    lowered = tuple(part.casefold() for part in parts)
    name = lowered[-1]
    suffix = Path(name).suffix
    if len(parts) == 1 and name in MANIFESTS:
        return parts, "manifest"
    if suffix in DOCUMENTS and (
        lowered[0] == "docs" or (len(parts) == 1 and Path(name).stem == "readme")
    ):
        return parts, "documentation"
    if suffix in ROUTE_EXTENSIONS and (
        ROUTE_LOCATIONS.intersection(lowered[:-1]) or Path(name).stem in ROUTE_LOCATIONS
    ):
        return parts, "route"
    return parts, None


def read_file(path: Path) -> bytes:
    check_parents(path)
    before = path_info(path)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError("Fichier non admissible")
    if before.st_size > MAX_BYTES:
        raise OverflowError
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened):
            raise OSError("Fichier remplacé")
        data = stream.read(MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
    check_parents(path)
    if not os.path.samestat(after, path_info(path)) or opened.st_mtime_ns != after.st_mtime_ns:
        raise OSError("Fichier modifié pendant la lecture")
    if len(data) > MAX_BYTES:
        raise OverflowError
    return data


def collect_excerpts(content: str, kind: str) -> tuple[Excerpt, ...]:
    excerpts = []
    for number, line in enumerate(content.splitlines(), start=1):
        if kind == "route":
            route = ROUTE.search(line)
            if route:
                excerpts.append(Excerpt(number, f"Route déclarée {route.group(1) or route.group(2)}"))
        elif kind == "documentation":
            candidate = line.strip().lstrip("#-* ").strip()
            if len(candidate) >= 15 and candidate[0].isalnum():
                excerpts.append(Excerpt(number, candidate[:240]))
        if len(excerpts) >= 8:
            break
    return tuple(excerpts)


def manifest_excerpt(content: str, name: str) -> tuple[Excerpt, ...]:
    try:
        if name in {"package.json", "composer.json"}:
            project = json.loads(content)
        elif name == "pyproject.toml":
            project = tomllib.loads(content).get("project")
        elif name == "cargo.toml":
            project = tomllib.loads(content).get("package")
        else:
            return ()
    except ValueError:
        return ()
    if not isinstance(project, dict):
        return ()
    version = project.get("version")
    if isinstance(version, str) and re.fullmatch(r"v?\d+(?:\.\d+){0,3}(?:[-+][A-Za-z0-9.-]{1,25})?", version):
        match = re.search(r'''(?m)^[ \t]*["']?version["']?[ \t]*[:=][ \t]*["']'''
                          + re.escape(version) + r'''["']''', content)
        if match:
            return (Excerpt(content.count("\n", 0, match.start()) + 1, f"Version déclarée {version}"),)
    return ()


def inspect(root: Path, parts: tuple[str, ...], kind: str) -> Finding:
    name = "/".join(parts)
    try:
        data = read_file(root.joinpath(*parts))
        content = data.decode("utf-8-sig")
    except OverflowError:
        return Finding(name, "Taille maximale dépassée")
    except UnicodeError:
        return Finding(name, "Texte UTF-8 requis")
    except (OSError, ValueError):
        return Finding(name, "Fichier inaccessible, lien ou jonction")

    if "\x00" in content:
        return Finding(name, "Fichier binaire exclu")
    if SECRET.search(content):
        return Finding(name, "Secret potentiel détecté, fichier exclu")
    if kind == "manifest":
        excerpts = manifest_excerpt(content, name.casefold())
    else:
        excerpts = collect_excerpts(content, kind)
    return Finding(name, "Analysé", sha256(data).hexdigest(), excerpts)


def scan(root_value: str, paths: str) -> tuple[Path, list[Finding]]:
    root = selected_root(root_value)
    requested = list(dict.fromkeys(line.strip() for line in paths.splitlines() if line.strip()))
    if not 1 <= len(requested) <= MAX_FILES:
        raise ScanError(f"Sélectionnez de 1 à {MAX_FILES} fichiers, un par ligne.")
    findings = []
    seen = set()
    for position, value in enumerate(requested, start=1):
        parts, kind = classify(value)
        if not kind:
            findings.append(Finding(f"Sélection {position}", "Chemin hors liste d’autorisation"))
            continue
        key = os.path.normcase(os.path.join(*parts))
        if key in seen:
            continue
        seen.add(key)
        findings.append(inspect(root, parts, kind))
    return root, findings
