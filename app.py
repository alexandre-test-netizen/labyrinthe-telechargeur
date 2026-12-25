from __future__ import annotations


import datetime
import multiprocessing
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from downloader_engine import (
    COOKIE_BROWSERS,
    FORMAT_OPTIONS,
    PLAYLIST_MODES,
    QUALITY_OPTIONS,
    SUBTITLE_LANG_OPTIONS,
    SUBTITLE_MODES,
    DownloadResult,
    VideoInfo,
    CancelledError,
    app_base_dir,
    analyze_url,
    download_video,
    find_ffmpeg,
    find_ytdlp,
    format_duration,
    get_ytdlp_version,
    launch_translator,
    load_settings,
    resolve_translator_command,
    save_settings,
    update_ytdlp,
)

if sys.platform == "win32":
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "DuLabyrinthe.Telechargeur"
        )
        )
    except Exception:
        pass

APP_TITLE = "Du Labyrinthe aux Hypothèses - Téléchargeur"


class _DummyStream:
    def write(self, _data: str) -> int:
        return 0

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


if sys.stdout is None:
    sys.stdout = _DummyStream()  # type: ignore[assignment]
if sys.stderr is None:
    sys.stderr = _DummyStream()  # type: ignore[assignment]


def log_error(context: str, details: str) -> None:
    try:
        log_path = app_base_dir() / "erreur.log"
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {context}\n{details.rstrip()}\n{'-' * 60}\n")
    except Exception:
        pass


def _install_global_error_hooks() -> None:
    def _sys_hook(exc_type, exc_val, exc_tb) -> None:
        log_error(
            "Erreur fatale",
            "".join(traceback.format_exception(exc_type, exc_val, exc_tb)),
        )

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        tb = "".join(
            traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback
            )
        )
        log_error(f"Erreur thread ({args.thread.name if args.thread else '?'})", tb)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook

def _find_icon_file(filename: str = "icon.ico") -> Path | None:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / filename)
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / filename)
    candidates.append(Path(__file__).resolve().parent / filename)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None

class VideoDownloaderApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        self._apply_window_icon()
        if sys.platform == "win32":
            # CustomTkinter réapplique parfois son icône par défaut ~200 ms après le démarrage
            self.after(250, self._apply_window_icon)
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.title(APP_TITLE)
        self.geometry("740x650")
        self.minsize(690, 620)

        self.settings = load_settings()
        self.msg_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False
        self.last_info: VideoInfo | None = None
        self.last_file: Path | None = None

        self._build_ui()
        self._sync_sub_controls()
        self._refresh_ytdlp_version_async()
        self.after(100, self._poll_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def report_callback_exception(self, exc, val, tb) -> None:
        details = "".join(traceback.format_exception(exc, val, tb))
        log_error("Erreur interface Tkinter", details)
        messagebox.showerror(
            "Erreur inattendue", f"{val}\n\nDétail écrit dans erreur.log."
        )

    def _apply_window_icon(self) -> None:
        if sys.platform == "win32":
            ico = _find_icon_file("icon.ico")
            if ico is not None:
                try:
                    self.iconbitmap(str(ico))
                except Exception:
                    pass
        else:
            png = _find_icon_file("icon.png")
            if png is not None:
                try:
                    import tkinter as tk

                    self._icon_photo = tk.PhotoImage(file=str(png))
                    self.iconphoto(True, self._icon_photo)
                except Exception:
                    pass

    def _build_ui(self) -> None:
        container = ctk.CTkFrame(self, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=22, pady=18)

        # En-tête + bouton Mettre à jour yt-dlp
        header = ctk.CTkFrame(container, fg_color="transparent")
        header.pack(fill="x", pady=(0, 14))

        title_col = ctk.CTkFrame(header, fg_color="transparent")
        title_col.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(
            title_col,
            text="Du Labyrinthe aux Hypothèses",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_col,
            text="Téléchargeur vidéo (jusqu'à 4K) — vos derniers choix sont mémorisés",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).pack(anchor="w")

        update_col = ctk.CTkFrame(header, fg_color="transparent")
        update_col.pack(side="right")
        self.update_btn = ctk.CTkButton(
            update_col,
            text="Mettre à jour yt-dlp",
            width=160,
            height=32,
            command=self._start_update,
        )
        self.update_btn.pack(anchor="e")
        self.version_label = ctk.CTkLabel(
            update_col,
            text="yt-dlp : vérification…",
            font=ctk.CTkFont(size=11),
            text_color=("gray40", "gray65"),
        )
        self.version_label.pack(anchor="e", pady=(2, 0))

        # Lien vidéo + Coller + Analyser
        url_frame = ctk.CTkFrame(container)
        url_frame.pack(fill="x", pady=(0, 12))

        ctk.CTkLabel(url_frame, text="Lien de la vidéo ou de la playlist").pack(
            anchor="w", padx=12, pady=(10, 4)
        )
        url_row = ctk.CTkFrame(url_frame, fg_color="transparent")
        url_row.pack(fill="x", padx=12, pady=(0, 8))

        self.url_var = ctk.StringVar()
        self.url_entry = ctk.CTkEntry(
            url_row,
            textvariable=self.url_var,
            placeholder_text="Collez ici l'URL (YouTube, Vimeo, Dailymotion, Twitch, TikTok…)",
            height=36,
        )
        self.url_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.paste_btn = ctk.CTkButton(
            url_row, text="Coller", width=76, height=36, command=self._paste_url
        )
        self.paste_btn.pack(side="left", padx=(0, 8))

        self.analyze_btn = ctk.CTkButton(
            url_row, text="Analyser", width=96, height=36, command=self._start_analyze
        )
        self.analyze_btn.pack(side="left")

        self.info_label = ctk.CTkLabel(
            url_frame,
            text="Collez un lien puis cliquez sur « Analyser » (ou directement sur « Télécharger »).",
            anchor="w",
            wraplength=660,
            justify="left",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        )
        self.info_label.pack(fill="x", padx=12, pady=(0, 10))

        # Options vidéo (mémorisées automatiquement)
        opts = ctk.CTkFrame(container)
        opts.pack(fill="x", pady=(0, 12))
        opts.grid_columnconfigure((0, 1, 2), weight=1, uniform="col")

        ctk.CTkLabel(opts, text="Qualité vidéo").grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 2)
        )
        ctk.CTkLabel(opts, text="Format de sortie").grid(
            row=0, column=1, sticky="w", padx=12, pady=(10, 2)
        )
        ctk.CTkLabel(opts, text="Mode").grid(
            row=0, column=2, sticky="w", padx=12, pady=(10, 2)
        )

        self.quality_var = ctk.StringVar(value=self.settings["quality"])
        self.quality_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.quality_var,
            values=list(QUALITY_OPTIONS.keys()),
            command=lambda _v: self._persist_settings(),
        )
        self.quality_menu.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))

        self.format_var = ctk.StringVar(value=self.settings["output_format"])
        self.format_seg = ctk.CTkSegmentedButton(
            opts,
            values=FORMAT_OPTIONS,
            variable=self.format_var,
            command=lambda _v: self._persist_settings(),
        )
        self.format_seg.grid(row=1, column=1, sticky="ew", padx=12, pady=(0, 10))

        self.playlist_var = ctk.StringVar(value=self.settings["playlist_mode"])
        self.playlist_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.playlist_var,
            values=PLAYLIST_MODES,
            command=lambda _v: self._persist_settings(),
        )
        self.playlist_menu.grid(row=1, column=2, sticky="ew", padx=12, pady=(0, 10))

        # Ligne sous-titres
        ctk.CTkLabel(opts, text="Sous-titres").grid(
            row=2, column=0, sticky="w", padx=12, pady=(2, 2)
        )
        ctk.CTkLabel(opts, text="Langue des sous-titres").grid(
            row=2, column=1, sticky="w", padx=12, pady=(2, 2)
        )
        ctk.CTkLabel(opts, text="Cookies navigateur").grid(
            row=2, column=2, sticky="w", padx=12, pady=(2, 2)
        )

        self.sub_mode_var = ctk.StringVar(value=self.settings["subtitle_mode"])
        self.sub_mode_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.sub_mode_var,
            values=SUBTITLE_MODES,
            command=self._on_sub_mode_change,
        )
        self.sub_mode_menu.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 8))

        self.sub_lang_var = ctk.StringVar(value=self.settings["subtitle_lang"])
        self.sub_lang_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.sub_lang_var,
            values=list(SUBTITLE_LANG_OPTIONS.keys()),
            command=lambda _v: self._persist_settings(),
        )
        self.sub_lang_menu.grid(row=3, column=1, sticky="ew", padx=12, pady=(0, 8))

        self.cookies_var = ctk.StringVar(value=self.settings["cookies_browser"])
        self.cookies_menu = ctk.CTkOptionMenu(
            opts,
            variable=self.cookies_var,
            values=COOKIE_BROWSERS,
            command=lambda _v: self._persist_settings(),
        )
        self.cookies_menu.grid(row=3, column=2, sticky="ew", padx=12, pady=(0, 8))

        self.auto_subs_var = ctk.BooleanVar(value=self.settings["include_auto_subs"])
        self.auto_subs_chk = ctk.CTkCheckBox(
            opts,
            text="Inclure les sous-titres auto-générés si disponibles",
            variable=self.auto_subs_var,
            command=self._persist_settings,
        )
        self.auto_subs_chk.grid(
            row=4, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 12)
        )

        # Dossier de destination
        dest_frame = ctk.CTkFrame(container)
        dest_frame.pack(fill="x", pady=(0, 14))
        ctk.CTkLabel(dest_frame, text="Dossier :").pack(
            side="left", padx=(12, 6), pady=10
        )

        self.dest_var = ctk.StringVar(value=self.settings["output_dir"])
        self.dest_label = ctk.CTkLabel(
            dest_frame,
            textvariable=self.dest_var,
            anchor="w",
            text_color=("gray20", "gray85"),
        )
        self.dest_label.pack(side="left", fill="x", expand=True, pady=10)

        self.dest_btn = ctk.CTkButton(
            dest_frame,
            text="Choisir…",
            width=96,
            height=32,
            command=self._choose_folder,
        )
        self.dest_btn.pack(side="right", padx=12, pady=10)

        # Bouton principal
        self.run_btn = ctk.CTkButton(
            container,
            text="Télécharger la vidéo",
            height=46,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color=("#1f8b4c", "#239b56"),
            hover_color=("#186f3c", "#1d8348"),
            command=self._on_primary_click,
        )
        self.run_btn.pack(fill="x", pady=(0, 12))

        # Barre de progression & statut
        self.progress = ctk.CTkProgressBar(container, height=12)
        self.progress.set(0.0)
        self.progress.pack(fill="x", pady=(0, 6))

        self.status_label = ctk.CTkLabel(
            container,
            text="Prêt.",
            anchor="w",
            wraplength=650,
            justify="left",
            text_color=("gray25", "gray80"),
        )
        self.status_label.pack(fill="x", pady=(0, 12))

        # Actions finales
        bottom = ctk.CTkFrame(container, fg_color="transparent")
        bottom.pack(fill="x")

        self.translator_btn = ctk.CTkButton(
            bottom,
            text="Ouvrir dans le Traducteur",
            height=36,
            state="disabled",
            command=self._open_in_translator,
        )
        self.translator_btn.pack(side="right")

        self.open_btn = ctk.CTkButton(
            bottom,
            text="Ouvrir le dossier",
            height=36,
            state="disabled",
            fg_color="transparent",
            border_width=1,
            text_color=("gray20", "gray90"),
            command=self._open_output_folder,
        )
        self.open_btn.pack(side="right", padx=(0, 10))

    def _persist_settings(self) -> None:
        self.settings["quality"] = self.quality_var.get()
        self.settings["output_format"] = self.format_var.get()
        self.settings["playlist_mode"] = self.playlist_var.get()
        self.settings["subtitle_mode"] = self.sub_mode_var.get()
        self.settings["subtitle_lang"] = self.sub_lang_var.get()
        self.settings["include_auto_subs"] = bool(self.auto_subs_var.get())
        self.settings["cookies_browser"] = self.cookies_var.get()
        self.settings["output_dir"] = self.dest_var.get()
        save_settings(self.settings)

    def _on_close(self) -> None:
        self._persist_settings()
        self.destroy()

    def _on_sub_mode_change(self, _value: str) -> None:
        self._sync_sub_controls()
        self._persist_settings()

    def _sync_sub_controls(self) -> None:
        enabled = (not self.is_running) and self.sub_mode_var.get() != "Aucun"
        state = "normal" if enabled else "disabled"
        self.sub_lang_menu.configure(state=state)
        self.auto_subs_chk.configure(state=state)

    def _paste_url(self) -> None:
        try:
            clip = self.clipboard_get().strip()
        except Exception:
            clip = ""
        if clip:
            self.url_var.set(clip)
            self.info_label.configure(
                text="Lien collé. Cliquez sur « Analyser » ou directement sur « Télécharger »."
            )

    def _choose_folder(self) -> None:
        folder = filedialog.askdirectory(
            title="Choisir le dossier de téléchargement",
            initialdir=self.dest_var.get() or str(Path.home()),
        )
        if folder:
            self.dest_var.set(folder)
            self._persist_settings()

    def _refresh_ytdlp_version_async(self) -> None:
        def _worker() -> None:
            ytdlp = find_ytdlp()
            if not ytdlp:
                self.msg_queue.put(("version", "introuvable"))
                return
            self.msg_queue.put(("version", get_ytdlp_version(ytdlp)))

        threading.Thread(target=_worker, daemon=True).start()

    def _set_running(self, running: bool, allow_cancel: bool = True) -> None:
        self.is_running = running
        state = "disabled" if running else "normal"
        for widget in (
            self.url_entry,
            self.paste_btn,
            self.analyze_btn,
            self.update_btn,
            self.quality_menu,
            self.format_seg,
            self.playlist_menu,
            self.sub_mode_menu,
            self.cookies_menu,
            self.dest_btn,
        ):
            widget.configure(state=state)

        if running:
            self.sub_lang_menu.configure(state="disabled")
            self.auto_subs_chk.configure(state="disabled")
            if allow_cancel:
                self.run_btn.configure(
                    state="normal",
                    text="Annuler",
                    fg_color=("#b03a2e", "#c0392b"),
                    hover_color=("#922b21", "#a93226"),
                )
            else:
                self.run_btn.configure(state="disabled")
        else:
            self.run_btn.configure(
                state="normal",
                text="Télécharger la vidéo",
                fg_color=("#1f8b4c", "#239b56"),
                hover_color=("#186f3c", "#1d8348"),
            )
            self._sync_sub_controls()

    def _validate_url(self) -> str | None:
        url = self.url_var.get().strip()
        if not url or not url.startswith(("http://", "https://")):
            messagebox.showwarning(
                "Lien invalide", "Collez un lien commençant par http:// ou https://."
            )
            return None
        return url

    def _start_update(self) -> None:
        if self.is_running:
            return
        ytdlp = find_ytdlp()
        if not ytdlp:
            messagebox.showerror(
                "yt-dlp manquant",
                "Le fichier yt-dlp.exe (ou yt-dlp) est introuvable à côté du logiciel.",
            )
            return
        self._set_running(True, allow_cancel=False)
        self.progress.set(0.3)
        self.status_label.configure(text="Recherche d'une mise à jour de yt-dlp…")

        def _worker() -> None:
            try:
                ok, msg = update_ytdlp(ytdlp)
                self.msg_queue.put(("updated", ok, msg))
            except Exception as exc:
                log_error("Erreur mise à jour yt-dlp", traceback.format_exc())
                self.msg_queue.put(("updated", False, str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _start_analyze(self) -> None:
        if self.is_running:
            return
        url = self._validate_url()
        if not url:
            return
        self._persist_settings()
        self.cancel_event.clear()
        self._set_running(True, allow_cancel=True)
        self.progress.set(0.2)
        self.status_label.configure(text="Analyse du lien en cours…")

        cookies = self.cookies_var.get()
        playlist_mode = self.playlist_var.get()

        def _worker() -> None:
            try:
                info = analyze_url(url, cookies, playlist_mode, self.cancel_event)
                self.msg_queue.put(("analyzed", info))
            except CancelledError:
                self.msg_queue.put(("cancelled",))
            except Exception as exc:
                log_error("Erreur analyse URL", traceback.format_exc())
                self.msg_queue.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_primary_click(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.run_btn.configure(state="disabled", text="Annulation…")
            self.status_label.configure(text="Annulation en cours, patientez…")
            return
        self._start_download()

    def _start_download(self) -> None:
        url = self._validate_url()
        if not url:
            return
        if not find_ytdlp():
            messagebox.showerror("yt-dlp manquant", "yt-dlp est introuvable.")
            return
        if not find_ffmpeg():
            messagebox.showerror(
                "FFmpeg manquant",
                "ffmpeg.exe (ou ffmpeg) est introuvable. Il est nécessaire pour assembler la 4K et les sous-titres.",
            )
            return

        if self.last_info and self.last_info.url == url and self.last_info.drm_only:
            messagebox.showerror(
                "Contenu protégé (DRM)",
                "Cette vidéo est protégée par DRM et n'est pas prise en charge.",
            )
            return

        self._persist_settings()
        self.cancel_event.clear()
        self.last_file = None
        self.open_btn.configure(state="disabled")
        self.translator_btn.configure(state="disabled")
        self._set_running(True, allow_cancel=True)
        self.progress.set(0.01)
        self.status_label.configure(text="Démarrage…")

        video_lang = (
            self.last_info.video_lang
            if self.last_info and self.last_info.url == url
            else None
        )
        download_kwargs = {
            "url": url,
            "quality_label": self.quality_var.get(),
            "output_format": self.format_var.get(),
            "subtitle_mode": self.sub_mode_var.get(),
            "subtitle_lang_label": self.sub_lang_var.get(),
            "include_auto_subs": bool(self.auto_subs_var.get()),
            "playlist_mode": self.playlist_var.get(),
            "output_dir": Path(self.dest_var.get()),
            "cookies_browser": self.cookies_var.get(),
            "video_lang": video_lang,
        }

        def _worker() -> None:
            try:
                res = download_video(
                    **download_kwargs,
                    progress_cb=lambda frac, msg: self.msg_queue.put(
                        ("progress", frac, msg)
                    ),
                    cancel_event=self.cancel_event,
                )
                self.msg_queue.put(("done", res))
            except CancelledError:
                self.msg_queue.put(("cancelled",))
            except Exception as exc:
                log_error("Erreur téléchargement", traceback.format_exc())
                self.msg_queue.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.msg_queue.get_nowait()
                kind = item[0]
                if kind == "version":
                    self.version_label.configure(text=f"yt-dlp : {item[1]}")
                elif kind == "updated":
                    _, ok, msg = item
                    self._set_running(False)
                    self.progress.set(0.0)
                    self.status_label.configure(text=msg.splitlines()[0])
                    self._refresh_ytdlp_version_async()
                    if ok:
                        messagebox.showinfo("Mise à jour", msg)
                    else:
                        messagebox.showwarning("Mise à jour", msg)
                elif kind == "analyzed":
                    info: VideoInfo = item[1]
                    self.last_info = info
                    self._set_running(False)
                    self.progress.set(0.0)
                    if info.is_playlist:
                        self.info_label.configure(
                            text=f"Playlist : {info.title} ({info.entry_count} vidéos détectées)"
                        )
                        self.status_label.configure(
                            text="Playlist prête à télécharger."
                        )
                    elif info.drm_only:
                        self.info_label.configure(
                            text=f"DRM détecté — non pris en charge : {info.title}",
                            text_color=("#b03a2e", "#e74c3c"),
                        )
                        self.status_label.configure(text="Contenu protégé par DRM.")
                    else:
                        # Conserve la préférence mémorisée si disponible dans cette vidéo
                        prev_q = self.quality_var.get()
                        avail = info.available_qualities or list(QUALITY_OPTIONS.keys())
                        self.quality_menu.configure(values=avail)
                        if prev_q in avail:
                            self.quality_var.set(prev_q)
                        else:
                            self.quality_var.set(avail[0])

                        max_txt = (
                            f"{info.max_height}p max"
                            if info.max_height
                            else "qualité variable"
                        )
                        sub_txt = (
                            f"{len(info.manual_sub_langs)} langue(s) manuelle(s)"
                            if info.manual_sub_langs
                            else "aucun sous-titre manuel"
                        )
                        if info.auto_sub_langs:
                            sub_txt += " + auto"
                        self.info_label.configure(
                            text=(
                                f"{info.title}\n"
                                f"Durée : {format_duration(info.duration)} · {max_txt} · {sub_txt}"
                            ),
                            text_color=("gray15", "gray90"),
                        )
                        self.status_label.configure(text="Prêt à télécharger.")
                elif kind == "progress":
                    _, frac, msg = item
                    self.progress.set(frac)
                    self.status_label.configure(text=msg)
                elif kind == "done":
                    res: DownloadResult = item[1]
                    self._set_running(False)
                    self.progress.set(1.0)
                    self.last_file = res.primary_file
                    self.open_btn.configure(state="normal")
                    if self.last_file and self.last_file.exists():
                        self.translator_btn.configure(state="normal")
                    msg = (
                        f"Terminé : {res.primary_file.name}"
                        if len(res.files) == 1 and res.primary_file
                        else f"Terminé : {len(res.files)} fichier(s) enregistré(s)."
                    )
                    if res.subtitles_warning:
                        msg += f"\nNote : {res.subtitles_warning}"
                    self.status_label.configure(text=msg)
                elif kind == "cancelled":
                    self._set_running(False)
                    self.progress.set(0.0)
                    self.status_label.configure(text="Opération annulée.")
                elif kind == "error":
                    err_msg = item[1]
                    self._set_running(False)
                    self.progress.set(0.0)
                    self.status_label.configure(
                        text=f"Erreur : {err_msg} (détail dans erreur.log)"
                    )
                    messagebox.showerror(
                        "Erreur", f"{err_msg}\n\nUn détail a été écrit dans erreur.log."
                    )
        except queue.Empty:
            pass
        finally:
            self.after(100, self._poll_queue)

    def _open_output_folder(self) -> None:
        target = (
            self.last_file
            if (self.last_file and self.last_file.exists())
            else Path(self.dest_var.get())
        )
        if sys.platform == "win32":
            if target.is_file():
                subprocess.Popen(["explorer", f"/select,{target.resolve()}"])
            else:
                subprocess.Popen(["explorer", str(target.resolve())])
        else:
            folder = target.parent if target.is_file() else target
            subprocess.Popen(["xdg-open", str(folder.resolve())])

    def _open_in_translator(self) -> None:
        if not self.last_file or not self.last_file.exists():
            return
        saved = self.settings.get("translator_path", "")
        if resolve_translator_command(saved) is None:
            filetypes = (
                [
                    ("Traducteur", "LabyrintheTraducteur.exe *.exe"),
                    ("Tous les fichiers", "*.*"),
                ]
                if sys.platform == "win32"
                else [("Script app.py", "app.py *.py"), ("Tous les fichiers", "*.*")]
            )
            picked = filedialog.askopenfilename(
                title="Localiser Du Labyrinthe aux Hypothèses - Traducteur",
                filetypes=filetypes,
            )
            if not picked:
                return
            self.settings["translator_path"] = picked
            save_settings(self.settings)
            saved = picked

        try:
            ok = launch_translator(self.last_file, saved)
            if not ok:
                messagebox.showerror(
                    "Introuvable", "Impossible de lancer le Traducteur."
                )
        except Exception as exc:
            log_error("Erreur lancement Traducteur", traceback.format_exc())
            messagebox.showerror(
                "Erreur", f"Impossible de lancer le Traducteur :\n{exc}"
            )


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _install_global_error_hooks()
    app = VideoDownloaderApp()
    app.mainloop()
