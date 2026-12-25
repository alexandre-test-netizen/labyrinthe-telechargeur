from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

QUALITY_OPTIONS: dict[str, int | None] = {
    "Meilleure disponible": None,
    "4K (2160p)": 2160,
    "2K (1440p)": 1440,
    "Full HD (1080p)": 1080,
    "HD (720p)": 720,
    "SD (480p)": 480,
    "Basse (360p)": 360,
}

FORMAT_OPTIONS: list[str] = ["MKV", "MP4"]

SUBTITLE_MODES: list[str] = [
    "Aucun",
    "Intégrés dans la vidéo",
    "Fichier .srt séparé",
    "Intégrés + .srt séparé",
]

SUBTITLE_LANG_OPTIONS: dict[str, str] = {
    "Français (fr)": "fr.*",
    "Anglais (en)": "en.*",
    "Français + Anglais": "fr.*,en.*",
    "Espagnol (es)": "es.*",
    "Allemand (de)": "de.*",
    "Langue de la vidéo": "__VIDEO_LANG__",
    "Toutes disponibles": "all,-live_chat",
}

PLAYLIST_MODES: list[str] = ["Vidéo seule", "Playlist complète"]

COOKIE_BROWSERS: list[str] = [
    "Aucun",
    "firefox",
    "brave",
    "chrome",
    "edge",
    "chromium",
    "opera",
    "vivaldi",
]

ProgressCallback = Callable[[float, str], None]


class CancelledError(Exception):
    """Levée lorsque l'utilisateur annule le téléchargement."""


@dataclass
class VideoInfo:
    url: str
    title: str
    duration: float | None
    is_playlist: bool
    entry_count: int
    available_qualities: list[str] = field(default_factory=list)
    max_height: int = 0
    manual_sub_langs: list[str] = field(default_factory=list)
    auto_sub_langs: list[str] = field(default_factory=list)
    video_lang: str | None = None
    drm_only: bool = False


@dataclass
class DownloadResult:
    files: list[Path]
    primary_file: Path | None
    subtitles_warning: str | None = None


def app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_config_path() -> Path:
    primary = app_base_dir() / "config.json"
    try:
        app_base_dir().mkdir(parents=True, exist_ok=True)
        probe = app_base_dir() / ".write_test.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return primary
    except OSError:
        if sys.platform == "win32":
            base = (
                Path(os.environ.get("APPDATA") or Path.home())
                / "LabyrintheTelechargeur"
            )
        else:
            base = Path.home() / ".config" / "labyrinthe-telechargeur"
        base.mkdir(parents=True, exist_ok=True)
        return base / "config.json"


def get_default_downloads_dir() -> Path:
    if sys.platform == "win32":
        try:
            import winreg

            key_path = (
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            )
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                raw, _ = winreg.QueryValueEx(
                    key, "{374DE290-123F-4565-9164-39C4925E467B}"
                )
                expanded = Path(os.path.expandvars(str(raw)))
                if expanded.is_dir():
                    return expanded
        except Exception:
            pass
    else:
        user_dirs = Path.home() / ".config" / "user-dirs.dirs"
        if user_dirs.is_file():
            try:
                content = user_dirs.read_text(encoding="utf-8", errors="ignore")
                match = re.search(r'^XDG_DOWNLOAD_DIR="?([^"\n]+)"?', content, re.M)
                if match:
                    raw = match.group(1).replace("$HOME", str(Path.home()))
                    candidate = Path(raw)
                    if candidate.is_dir():
                        return candidate
            except Exception:
                pass
        for name in ("Téléchargements", "Downloads"):
            candidate = Path.home() / name
            if candidate.is_dir():
                return candidate

    fallback = Path.home() / "Downloads"
    return fallback if fallback.is_dir() else Path.home()


def default_settings() -> dict:
    return {
        "quality": "Meilleure disponible",
        "output_format": "MKV",
        "subtitle_mode": "Aucun",
        "subtitle_lang": "Français (fr)",
        "include_auto_subs": True,
        "playlist_mode": "Vidéo seule",
        "output_dir": str(get_default_downloads_dir()),
        "cookies_browser": "Aucun",
        "translator_path": "",
    }


def load_settings() -> dict:
    settings = default_settings()
    cfg_path = get_config_path()
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                settings.update({k: v for k, v in loaded.items() if k in settings})
        except Exception:
            pass

    if settings["quality"] not in QUALITY_OPTIONS:
        settings["quality"] = "Meilleure disponible"
    if settings["output_format"] not in FORMAT_OPTIONS:
        settings["output_format"] = "MKV"
    if settings["subtitle_mode"] not in SUBTITLE_MODES:
        settings["subtitle_mode"] = "Aucun"
    if settings["subtitle_lang"] not in SUBTITLE_LANG_OPTIONS:
        settings["subtitle_lang"] = "Français (fr)"
    if settings["playlist_mode"] not in PLAYLIST_MODES:
        settings["playlist_mode"] = "Vidéo seule"
    if settings["cookies_browser"] not in COOKIE_BROWSERS:
        settings["cookies_browser"] = "Aucun"
    settings["include_auto_subs"] = bool(settings["include_auto_subs"])
    if not settings["output_dir"] or not Path(settings["output_dir"]).is_dir():
        settings["output_dir"] = str(get_default_downloads_dir())
    return settings


def save_settings(settings: dict) -> None:
    try:
        cfg_path = get_config_path()
        cfg_path.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def _find_binary(base_name: str) -> str | None:
    exe_name = f"{base_name}.exe" if sys.platform == "win32" else base_name
    candidates: list[Path] = [app_base_dir() / exe_name]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / exe_name)
    for path in candidates:
        if path.is_file():
            return str(path)
    return shutil.which(base_name)


def find_ytdlp() -> str | None:
    return _find_binary("yt-dlp")


def find_ffmpeg() -> str | None:
    return _find_binary("ffmpeg")


def _utf8_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    base = str(app_base_dir())
    if base not in env.get("PATH", ""):
        env["PATH"] = f"{base}{os.pathsep}{env.get('PATH', '')}"
    return env


def _popen_kwargs() -> dict:
    kwargs: dict = {"env": _utf8_env()}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kwargs


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5,
            )
            return
        except Exception:
            pass
    proc.terminate()
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def get_ytdlp_version(ytdlp_bin: str) -> str:
    try:
        proc = subprocess.run(
            [ytdlp_bin, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            **_popen_kwargs(),
        )
        return (proc.stdout or "").strip() or "inconnue"
    except Exception:
        return "inconnue"


def update_ytdlp(ytdlp_bin: str) -> tuple[bool, str]:
    """Met à jour yt-dlp (binaire externe sur Windows, pip si lancé dans un .venv Linux)."""
    bin_path = Path(ytdlp_bin).resolve()
    py_dir = Path(sys.executable).resolve().parent

    if not getattr(sys, "frozen", False) and bin_path.parent == py_dir:
        cmd = [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"]
        mode_note = "pip (.venv)"
    else:
        cmd = [ytdlp_bin, "-U"]
        mode_note = "yt-dlp -U"

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        **_popen_kwargs(),
    )
    out = "\n".join(p.strip() for p in (proc.stdout, proc.stderr) if p and p.strip())
    if proc.returncode == 0:
        new_ver = get_ytdlp_version(ytdlp_bin)
        return True, f"Mise à jour terminée ({mode_note}) — version : {new_ver}"

    lower = out.lower()
    if "package manager" in lower or "permission denied" in lower:
        return (
            False,
            "yt-dlp est géré par le système Linux (ex. pacman).\n"
            "Mettez-le à jour avec : sudo pacman -Syu yt-dlp\n\n"
            f"Détail : {out[-350:]}",
        )
    return False, f"Échec de la mise à jour :\n{out[-450:]}"


def format_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "durée inconnue"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    return f"{m}:{s:02d}"


def _format_error_hint(raw_err: str) -> str:
    low = raw_err.lower()
    if "drm" in low:
        return "Ce contenu est protégé par DRM et n'est pas pris en charge."
    if "http error 403" in low or "403: forbidden" in low or "403" in low:
        return (
            "Accès refusé par le serveur (HTTP 403 Forbidden).\n"
            "Essayez dans cet ordre :\n"
            "1. Passez le format de sortie sur MKV.\n"
            "2. Cliquez sur « Mettre à jour yt-dlp ».\n"
            "3. Sélectionnez un navigateur dans « Cookies navigateur ».\n"
            "4. Vérifiez que Deno ou Node.js est installé.\n\n"
            f"Détail : {raw_err.strip()[-250:]}"
        )
    if "could not copy" in low and "cookie" in low:
        return (
            "Impossible de lire les cookies du navigateur (base verrouillée).\n"
            "Fermez le navigateur sélectionné ou choisissez Firefox / Aucun."
        )
    if "sign in" in low or "login required" in low or "private video" in low:
        return (
            "Cette vidéo nécessite une connexion.\n"
            "Sélectionnez un navigateur dans « Cookies navigateur » et réessayez."
        )
    if "unsupported url" in low:
        return "Lien non reconnu ou plateforme non supportée."
    return raw_err.strip()[-500:]


def _resolve_sub_langs(lang_label: str, video_lang: str | None = None) -> str:
    code = SUBTITLE_LANG_OPTIONS.get(lang_label, "fr.*")
    if code == "__VIDEO_LANG__":
        if video_lang:
            base = video_lang.split("-")[0].lower()
            return f"{base}.*"
        return "en.*,fr.*"
    return code


def analyze_url(
    url: str,
    cookies_browser: str,
    playlist_mode: str,
    cancel_event: threading.Event | None = None,
) -> VideoInfo:
    ytdlp = find_ytdlp()
    if not ytdlp:
        raise RuntimeError(
            "yt-dlp est introuvable à côté du logiciel (ou dans le PATH)."
        )

    cmd = [ytdlp, "--dump-single-json", "--no-warnings", "--skip-download"]
    if playlist_mode == "Playlist complète":
        cmd.append("--yes-playlist")
        cmd.append("--flat-playlist")
    else:
        cmd.append("--no-playlist")

    if cookies_browser and cookies_browser != "Aucun":
        cmd.extend(["--cookies-from-browser", cookies_browser])
    cmd.append(url.strip())

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_popen_kwargs(),
    )
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def _reader(stream, bucket: list[bytes]) -> None:
        if stream is not None:
            bucket.append(stream.read())

    t_out = threading.Thread(
        target=_reader, args=(proc.stdout, out_chunks), daemon=True
    )
    t_err = threading.Thread(
        target=_reader, args=(proc.stderr, err_chunks), daemon=True
    )
    t_out.start()
    t_err.start()

    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _kill_process_tree(proc)
            raise CancelledError("Analyse annulée.")
        threading.Event().wait(0.15)

    t_out.join(timeout=2)
    t_err.join(timeout=2)
    stdout_text = b"".join(out_chunks).decode("utf-8", errors="replace").strip()
    stderr_text = b"".join(err_chunks).decode("utf-8", errors="replace").strip()

    if proc.returncode != 0 or not stdout_text:
        raise RuntimeError(_format_error_hint(stderr_text or "Réponse vide de yt-dlp."))

    # Prend la dernière ligne JSON si des logs se sont glissés avant
    json_line = stdout_text.splitlines()[-1]
    data = json.loads(json_line)

    is_playlist = data.get("_type") == "playlist"
    entries = data.get("entries") or []
    if is_playlist:
        return VideoInfo(
            url=url.strip(),
            title=data.get("title") or "Playlist sans titre",
            duration=None,
            is_playlist=True,
            entry_count=len(entries),
            available_qualities=list(QUALITY_OPTIONS.keys()),
        )

    formats = data.get("formats") or []
    video_formats = [f for f in formats if f.get("vcodec") not in (None, "none")]
    drm_only = bool(video_formats) and all(
        f.get("has_drm") is True for f in video_formats
    )

    # Utilise le plus petit côté pour classer proprement les vidéos verticales (Shorts/TikTok)
    max_res = 0
    seen_heights: set[int] = set()
    for f in video_formats:
        if f.get("has_drm") is True:
            continue
        w = int(f.get("width") or 0)
        h = int(f.get("height") or 0)
        if w > 0 and h > 0:
            short_side = min(w, h)
        else:
            short_side = h or w
        if short_side > 0:
            seen_heights.add(short_side)
            max_res = max(max_res, short_side)

    available_qualities = ["Meilleure disponible"]
    for label, limit in QUALITY_OPTIONS.items():
        if limit is None:
            continue
        if max_res == 0 or any(
            abs(h - limit) <= 40 or h >= limit - 10 for h in seen_heights
        ):
            if max_res == 0 or max_res >= limit * 0.9:
                available_qualities.append(label)

    manual_subs = sorted((data.get("subtitles") or {}).keys())
    auto_subs = sorted(
        k for k in (data.get("automatic_captions") or {}).keys() if k != "live_chat"
    )
    video_lang = data.get("language")

    return VideoInfo(
        url=url.strip(),
        title=data.get("title") or "Vidéo sans titre",
        duration=data.get("duration"),
        is_playlist=False,
        entry_count=1,
        available_qualities=available_qualities,
        max_height=max_res,
        manual_sub_langs=[k for k in manual_subs if k != "live_chat"],
        auto_sub_langs=auto_subs,
        video_lang=video_lang,
        drm_only=drm_only,
    )


def _read_recorded_files(list_file: Path) -> list[Path]:
    if not list_file.is_file():
        return []
    files: list[Path] = []
    seen: set[str] = set()
    for raw in list_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        p = Path(line)
        key = str(p.resolve()) if p.exists() else line
        if key not in seen:
            seen.add(key)
            files.append(p)
    return files


def _remux_mkv_to_mp4_aac(
    ffmpeg: str,
    src_mkv: Path,
    progress_cb: ProgressCallback,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Convertit un MKV (ex. audio Opus) en MP4 universel (vidéo copiée, audio AAC)."""
    out_mp4 = src_mkv.with_suffix(".mp4")
    if out_mp4.resolve() == src_mkv.resolve():
        return src_mkv

    progress_cb(0.96, f"Finalisation MP4 (audio AAC) : {out_mp4.name}")
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src_mkv),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map",
        "0:s?",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-c:s",
        "mov_text",
        "-movflags",
        "+faststart",
        str(out_mp4),
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        **_popen_kwargs(),
    )
    err_chunks: list[bytes] = []

    def _drain_err() -> None:
        if proc.stderr is not None:
            err_chunks.append(proc.stderr.read())

    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_err.start()

    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _kill_process_tree(proc)
            out_mp4.unlink(missing_ok=True)
            raise CancelledError("Conversion annulée par l'utilisateur.")
        threading.Event().wait(0.15)

    t_err.join(timeout=2)
    if proc.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size == 0:
        out_mp4.unlink(missing_ok=True)
        err_txt = b"".join(err_chunks).decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"Échec de la conversion MP4 (audio AAC) :\n{err_txt[-400:]}"
        )

    src_mkv.unlink(missing_ok=True)
    return out_mp4


def _is_403_error(msg: str) -> bool:
    low = msg.lower()
    return "403" in low or "forbidden" in low


def _write_ytdlp_debug_log(url: str, attempt_logs: list[str]) -> None:
    try:
        dbg_path = app_base_dir() / "ytdlp_debug.log"
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with dbg_path.open("a", encoding="utf-8") as fh:
            fh.write(f"=== {stamp} | {url.strip()} ===\n")
            fh.write("\n---\n".join(attempt_logs) + "\n" + "=" * 60 + "\n")
    except Exception:
        pass


def download_video(
    url: str,
    quality_label: str,
    output_format: str,
    subtitle_mode: str,
    subtitle_lang_label: str,
    include_auto_subs: bool,
    playlist_mode: str,
    output_dir: Path,
    cookies_browser: str,
    progress_cb: ProgressCallback,
    video_lang: str | None = None,
    cancel_event: threading.Event | None = None,
) -> DownloadResult:
    ytdlp = find_ytdlp()
    if not ytdlp:
        raise RuntimeError(
            "yt-dlp est introuvable à côté du logiciel (ou dans le PATH)."
        )
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg est introuvable. Il est requis pour fusionner la 4K et les sous-titres."
        )

    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    max_res = QUALITY_OPTIONS.get(quality_label)
    fmt_lower = output_format.lower()
    sub_langs = _resolve_sub_langs(subtitle_lang_label, video_lang)

    want_subs = subtitle_mode != "Aucun"
    want_embed = subtitle_mode in ("Intégrés dans la vidéo", "Intégrés + .srt séparé")
    want_sidecar = subtitle_mode in ("Fichier .srt séparé", "Intégrés + .srt séparé")

    dl_pct_re = re.compile(
        r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+(?:~\s*)?([^\s]+)"
        r"(?:\s+at\s+([^\s]+))?(?:\s+ETA\s+([^\s]+))?"
    )
    item_re = re.compile(r"\[download\]\s+Downloading item\s+(\d+)\s+of\s+(\d+)")
    merge_re = re.compile(r'\[Merger\] Merging formats into "(.+)"')
    dest_re = re.compile(r"\[download\] Destination:\s+(.+)")
    already_re = re.compile(r"\[download\]\s+(.+?)\s+has already been downloaded")

    def _run_attempt(
        fmt_selector: str,
        sort_spec: str | None,
        merge_ext: str,
        attempt_list_file: Path,
    ) -> tuple[int, list[Path], str, str]:
        cmd: list[str] = [
            ytdlp,
            "--newline",
            "--progress",
            "--no-simulate",
            "--no-mtime",
            "--retries",
            "10",
            "--fragment-retries",
            "10",
            "--file-access-retries",
            "5",
            "--ffmpeg-location",
            ffmpeg,
            "--merge-output-format",
            merge_ext,
            "--print-to-file",
            "after_move:%(filepath)s",
            str(attempt_list_file),
            "-P",
            str(output_dir),
            "-f",
            fmt_selector,
        ]
        if sort_spec:
            cmd.extend(["-S", sort_spec])

        if sys.platform == "win32":
            cmd.append("--windows-filenames")

        if playlist_mode == "Playlist complète":
            cmd.append("--yes-playlist")
            cmd.extend(["-o", "%(playlist_index&{} - |)s%(title).160B.%(ext)s"])
        else:
            cmd.append("--no-playlist")
            cmd.extend(["-o", "%(title).180B.%(ext)s"])

        if cookies_browser and cookies_browser != "Aucun":
            cmd.extend(["--cookies-from-browser", cookies_browser])

        if want_subs:
            cmd.extend(
                ["--write-subs", "--sub-langs", sub_langs, "--convert-subs", "srt"]
            )
            if include_auto_subs:
                cmd.append("--write-auto-subs")
            if want_embed:
                cmd.append("--embed-subs")

        cmd.append(url.strip())

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **_popen_kwargs(),
        )

        tail_lines: list[str] = []
        error_lines: list[str] = []
        debug_lines: list[str] = []
        dest_fallback: list[Path] = []
        item_prefix = ""

        assert proc.stdout is not None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _kill_process_tree(proc)
                raise CancelledError("Téléchargement annulé par l'utilisateur.")

            raw_line = proc.stdout.readline()
            if not raw_line:
                if proc.poll() is not None:
                    break
                continue

            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            if not line.startswith("[download]"):
                tail_lines.append(line)
                if len(tail_lines) > 30:
                    tail_lines.pop(0)

            low_line = line.lower()
            if (
                "error:" in low_line
                or "403" in low_line
                or "forbidden" in low_line
                or "javascript runtime" in low_line
                or "warning:" in low_line
            ):
                error_lines.append(line)
                if len(error_lines) > 15:
                    error_lines.pop(0)

            if (
                not line.startswith("[download]")
                or "Destination:" in line
                or "has already been downloaded" in line
            ):
                debug_lines.append(line)
                if len(debug_lines) > 80:
                    debug_lines.pop(0)

            m_item = item_re.search(line)
            if m_item:
                item_prefix = f"[{m_item.group(1)}/{m_item.group(2)}] "
                progress_cb(0.05, f"{item_prefix}Récupération des informations…")
                continue

            m_pct = dl_pct_re.search(line)
            if m_pct:
                pct = min(100.0, max(0.0, float(m_pct.group(1))))
                size = m_pct.group(2)
                speed = m_pct.group(3) or "—"
                eta = m_pct.group(4) or "—"
                progress_cb(
                    0.05 + (pct / 100.0) * 0.85,
                    f"{item_prefix}Téléchargement : {pct:.1f} % ({size}) · {speed} · ETA {eta}",
                )
                continue

            m_merge = merge_re.search(line)
            if m_merge:
                dest_fallback.append(Path(m_merge.group(1)))
                progress_cb(
                    0.92, f"{item_prefix}Fusion vidéo + audio ({merge_ext.upper()})…"
                )
                continue

            if "[EmbedSubtitle]" in line:
                progress_cb(0.95, f"{item_prefix}Intégration des sous-titres…")
                continue

            if "[SubtitlesConvertor]" in line:
                progress_cb(0.94, f"{item_prefix}Conversion des sous-titres en .srt…")
                continue

            m_dest = dest_re.search(line)
            if m_dest:
                dest_fallback.append(Path(m_dest.group(1)))
                continue

            m_already = already_re.search(line)
            if m_already:
                dest_fallback.append(Path(m_already.group(1)))

        if any("ERROR:" in ln for ln in error_lines):
            err_payload = "\n".join(error_lines)
        else:
            err_payload = "\n".join((tail_lines[-10:] + error_lines)[-15:])

        return proc.returncode or 0, dest_fallback, err_payload, "\n".join(debug_lines)

    with tempfile.TemporaryDirectory() as tmp:
        progress_cb(0.02, "Préparation du téléchargement…")
        existing_srts = {p.resolve() for p in output_dir.glob("*.srt")}

        if fmt_lower == "mp4":
            primary_fmt = "bv*+ba[ext=m4a]/bv*+ba/b"
            primary_sort = (
                f"res:{max_res},ext:mp4:m4a" if max_res else "res,ext:mp4:m4a"
            )
        else:
            primary_fmt = "bv*+ba/b"
            primary_sort = f"res:{max_res}" if max_res else None

        fallback_fmt = "bv*[ext=mp4]+ba[ext=webm]/bv*+ba[ext=webm]/bv*+ba/b"
        fallback_sort = f"res:{max_res}" if max_res else None
        fallback_merge = "mkv" if fmt_lower == "mp4" else fmt_lower
        fallback_remux = fmt_lower == "mp4"

        # 1re tentative standard, puis 2 replis WebM/Opus avec pauses annulables contre les 403 intermittents
        attempts: list[tuple[str, str, str | None, str, bool, float]] = [
            ("Initiale", primary_fmt, primary_sort, fmt_lower, False, 0.0),
            (
                "Repli WebM/Opus (essai 2/3)",
                fallback_fmt,
                fallback_sort,
                fallback_merge,
                fallback_remux,
                4.0,
            ),
            (
                "Repli WebM/Opus (essai 3/3)",
                fallback_fmt,
                fallback_sort,
                fallback_merge,
                fallback_remux,
                8.0,
            ),
        ]

        rc = 1
        dest_fallback: list[Path] = []
        err_payload = ""
        used_mkv_fallback = False
        attempt_logs: list[str] = []
        list_file = Path(tmp) / "downloaded_files_0.txt"

        for idx, (label, a_fmt, a_sort, a_merge, a_remux, delay_s) in enumerate(
            attempts
        ):
            if delay_s > 0:
                progress_cb(
                    0.05,
                    f"HTTP 403 détecté — nouvelle tentative dans {int(delay_s)} s ({label})…",
                )
                if cancel_event is not None:
                    if cancel_event.wait(delay_s):
                        raise CancelledError("Téléchargement annulé par l'utilisateur.")
                else:
                    threading.Event().wait(delay_s)

            attempt_list_file = Path(tmp) / f"downloaded_files_{idx}.txt"
            used_mkv_fallback = a_remux
            rc, dest_fallback, err_payload, dbg_text = _run_attempt(
                a_fmt, a_sort, a_merge, attempt_list_file
            )
            list_file = attempt_list_file

            if rc == 0:
                break

            attempt_logs.append(
                f"[{label}] rc={rc} fmt={a_fmt} sort={a_sort} merge={a_merge}\n{dbg_text}"
            )
            if not _is_403_error(err_payload):
                break

        if rc != 0:
            _write_ytdlp_debug_log(url, attempt_logs)
            raise RuntimeError(_format_error_hint(err_payload))

        recorded = _read_recorded_files(list_file)
        if not recorded:
            recorded = [
                p
                for p in dest_fallback
                if p.exists() and p.suffix.lower() in (".mkv", ".mp4", ".webm")
            ]
        video_files = [
            p
            for p in recorded
            if p.exists() and p.suffix.lower() not in (".srt", ".vtt", ".ass", ".part")
        ]
        if not video_files:
            video_files = recorded

        if used_mkv_fallback:
            converted: list[Path] = []
            for vf in video_files:
                if vf.exists() and vf.suffix.lower() == ".mkv":
                    converted.append(
                        _remux_mkv_to_mp4_aac(ffmpeg, vf, progress_cb, cancel_event)
                    )
                else:
                    converted.append(vf)
            video_files = converted

        # Si "Intégrés + .srt séparé" est choisi et que yt-dlp a supprimé le .srt après embed
        sub_warning: str | None = None
        if want_sidecar and want_embed:
            new_srts = {p.resolve() for p in output_dir.glob("*.srt")} - existing_srts
            if not new_srts:
                progress_cb(0.97, "Enregistrement du fichier .srt séparé…")
                srt_cmd = [
                    ytdlp,
                    "--skip-download",
                    "--write-subs",
                    "--sub-langs",
                    sub_langs,
                    "--convert-subs",
                    "srt",
                    "--ffmpeg-location",
                    ffmpeg,
                    "-P",
                    str(output_dir),
                ]
                if sys.platform == "win32":
                    srt_cmd.append("--windows-filenames")
                if include_auto_subs:
                    srt_cmd.append("--write-auto-subs")
                if playlist_mode == "Playlist complète":
                    srt_cmd.append("--yes-playlist")
                    srt_cmd.extend(
                        ["-o", "%(playlist_index&{} - |)s%(title).160B.%(ext)s"]
                    )
                else:
                    srt_cmd.append("--no-playlist")
                    srt_cmd.extend(["-o", "%(title).180B.%(ext)s"])
                if cookies_browser and cookies_browser != "Aucun":
                    srt_cmd.extend(["--cookies-from-browser", cookies_browser])
                srt_cmd.append(url.strip())

                srt_proc = subprocess.run(
                    srt_cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    **_popen_kwargs(),
                )
                after_srts = {
                    p.resolve() for p in output_dir.glob("*.srt")
                } - existing_srts
                if srt_proc.returncode != 0 or not after_srts:
                    sub_warning = "Aucun sous-titre correspondant n'a été trouvé pour ce fichier .srt."

        if want_subs and not want_embed and want_sidecar:
            new_srts = {p.resolve() for p in output_dir.glob("*.srt")} - existing_srts
            if not new_srts:
                sub_warning = (
                    "Aucun sous-titre correspondant à la langue choisie n'a été trouvé."
                )

        primary = video_files[-1] if video_files else None
        progress_cb(1.0, "Téléchargement terminé !")
        return DownloadResult(
            files=video_files,
            primary_file=primary,
            subtitles_warning=sub_warning,
        )


def resolve_translator_command(saved_path: str = "") -> tuple[list[str], Path] | None:
    """Retourne (commande de lancement, dossier de travail) pour le Traducteur."""
    candidates: list[Path] = []
    if saved_path:
        candidates.append(Path(saved_path))

    base = app_base_dir()
    if sys.platform == "win32":
        candidates.extend(
            [
                base / "LabyrintheTraducteur.exe",
                base.parent / "LabyrintheTraducteur" / "LabyrintheTraducteur.exe",
                Path(r"C:\LabyrintheTraducteur\LabyrintheTraducteur.exe"),
            ]
        )
    else:
        candidates.extend(
            [
                base.parent / "labyrinthe-traducteur" / "app.py",
                Path.home() / "labyrinthe-traducteur" / "app.py",
            ]
        )

    for cand in candidates:
        if not cand.is_file():
            continue
        if cand.suffix.lower() == ".py":
            venv_py = (
                cand.parent / ".venv" / "Scripts" / "python.exe"
                if sys.platform == "win32"
                else cand.parent / ".venv" / "bin" / "python"
            )
            py_bin = str(venv_py) if venv_py.is_file() else sys.executable
            return [py_bin, str(cand.resolve())], cand.resolve().parent
        return [str(cand.resolve())], cand.resolve().parent

    return None


def launch_translator(video_path: Path, saved_path: str = "") -> bool:
    """Lance le Traducteur avec la vidéo pré-chargée. Retourne False si introuvable."""
    resolved = resolve_translator_command(saved_path)
    if resolved is None:
        return False
    cmd, cwd = resolved
    full_cmd = cmd + [str(video_path.resolve())]
    kwargs: dict = {"cwd": str(cwd)}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    subprocess.Popen(full_cmd, **kwargs)
    return True
