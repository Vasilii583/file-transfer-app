import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk
import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

try:
    import windnd
except Exception:
    windnd = None

SERVER_URL = os.environ.get(
    "FILE_TRANSFER_SERVER_URL",
    "https://file-transfer-api-c0aj.onrender.com",
).rstrip("/")

MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB
REQUEST_TIMEOUT = 120
MAX_RETRIES = 4


def format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024.0 or unit == "ГБ":
            if unit == "Б":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{num_bytes} Б"


def format_code_display(code: str) -> str:
    clean = re.sub(r"\D", "", code or "")
    if len(clean) == 6:
        return f"{clean[:3]}-{clean[3:]}"
    return code


def normalize_code(raw: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", raw or "").strip()


def format_expiry_local(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        local_dt = dt.astimezone()
        return local_dt.strftime("%d.%m.%Y в %H:%M")
    except Exception:
        return "24 часа"


def get_downloads_dir() -> str:
    downloads = Path.home() / "Downloads"
    if downloads.is_dir():
        return str(downloads)
    return str(Path.home())


def decode_drop_path(item) -> str:
    if isinstance(item, bytes):
        for enc in ("utf-8", "mbcs", "cp1251"):
            try:
                return item.decode(enc)
            except Exception:
                continue
        return item.decode("utf-8", errors="replace")
    return str(item)


class FileTransferApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("Передача файлов")
        self.geometry("580x620")
        self.minsize(540, 580)
        self.resizable(True, True)

        self.selected_file_path: str | None = None
        self.last_code: str | None = None
        self.last_saved_path: str | None = None
        self.is_busy = False

        self._build_ui()
        self._center_window()
        self._setup_drag_and_drop()

    def _center_window(self):
        self.update_idletasks()
        w = self.winfo_width()
        h = self.winfo_height()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _build_ui(self):
        # Header
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=24, pady=(20, 8))

        ctk.CTkLabel(
            header,
            text="Передача файлов",
            font=ctk.CTkFont(size=24, weight="bold"),
        ).pack(anchor="w")

        ctk.CTkLabel(
            header,
            text="Отправьте файл с одного компьютера и получите по коду на другом",
            font=ctk.CTkFont(size=13),
            text_color=("#475569", "#94a3b8"),
        ).pack(anchor="w", pady=(2, 0))

        # Tabs
        self.tabs = ctk.CTkTabview(self, corner_radius=14)
        self.tabs.pack(fill="both", expand=True, padx=24, pady=(8, 12))

        self.send_tab = self.tabs.add("Отправить")
        self.recv_tab = self.tabs.add("Получить")

        self._build_send_tab()
        self._build_receive_tab()

        # Footer
        footer = ctk.CTkLabel(
            self,
            text="Максимум 50 МБ • Хранение 24 ч • Автоудаление",
            font=ctk.CTkFont(size=11),
            text_color=("#64748b", "#64748b"),
        )
        footer.pack(pady=(0, 12))

    # ---------------- SEND TAB ----------------

    def _build_send_tab(self):
        container = ctk.CTkFrame(self.send_tab, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=12, pady=12)

        # Drop zone
        self.drop_frame = ctk.CTkFrame(
            container,
            corner_radius=14,
            border_width=2,
            border_color=("#cbd5e1", "#334155"),
            fg_color=("#f1f5f9", "#1e293b"),
            height=135,
            cursor="hand2",
        )
        self.drop_frame.pack(fill="x", pady=(0, 12))
        self.drop_frame.pack_propagate(False)

        self.drop_icon = ctk.CTkLabel(
            self.drop_frame,
            text="📁",
            font=ctk.CTkFont(size=30),
            cursor="hand2",
        )
        self.drop_icon.pack(pady=(18, 4))

        self.drop_title = ctk.CTkLabel(
            self.drop_frame,
            text="Перетащите файл сюда или нажмите, чтобы выбрать",
            font=ctk.CTkFont(size=14, weight="bold"),
            cursor="hand2",
        )
        self.drop_title.pack()

        self.drop_subtitle = ctk.CTkLabel(
            self.drop_frame,
            text="Максимальный размер файла — 50 МБ",
            font=ctk.CTkFont(size=12),
            text_color=("#64748b", "#94a3b8"),
            cursor="hand2",
        )
        self.drop_subtitle.pack(pady=(2, 0))

        for w in (self.drop_frame, self.drop_icon, self.drop_title, self.drop_subtitle):
            w.bind("<Button-1>", lambda _e: self._choose_file())

        # Options
        self.one_time_var = ctk.BooleanVar(value=False)
        self.one_time_cb = ctk.CTkCheckBox(
            container,
            text="Удалить файл после первого скачивания",
            variable=self.one_time_var,
            font=ctk.CTkFont(size=13),
        )
        self.one_time_cb.pack(anchor="w", pady=(2, 12))

        # Send button
        self.send_btn = ctk.CTkButton(
            container,
            text="Отправить файл",
            height=42,
            corner_radius=10,
            font=ctk.CTkFont(size=15, weight="bold"),
            command=self._start_upload,
            state="disabled",
        )
        self.send_btn.pack(fill="x")

        # Progress + status
        self.send_progress = ctk.CTkProgressBar(container, height=10, corner_radius=5)
        self.send_progress.set(0)
        self.send_progress.pack(fill="x", pady=(14, 6))

        self.send_status = ctk.CTkLabel(
            container,
            text="Выберите файл для отправки",
            font=ctk.CTkFont(size=12),
            text_color=("#64748b", "#94a3b8"),
            wraplength=480,
        )
        self.send_status.pack(anchor="w")

        # Result card (hidden until upload succeeds)
        self.result_card = ctk.CTkFrame(
            container,
            corner_radius=14,
            border_width=1,
            border_color=("#93c5fd", "#1d4ed8"),
            fg_color=("#eff6ff", "#172554"),
        )

        ctk.CTkLabel(
            self.result_card,
            text="Код для получения файла:",
            font=ctk.CTkFont(size=13),
            text_color=("#1e3a8a", "#bfdbfe"),
        ).pack(pady=(12, 2))

        self.code_label = ctk.CTkLabel(
            self.result_card,
            text="000-000",
            font=ctk.CTkFont(family="Consolas", size=40, weight="bold"),
            text_color=("#1d4ed8", "#ffffff"),
        )
        self.code_label.pack(pady=(0, 6))

        btn_row = ctk.CTkFrame(self.result_card, fg_color="transparent")
        btn_row.pack(pady=(0, 8))

        self.copy_btn = ctk.CTkButton(
            btn_row,
            text="Копировать код",
            width=160,
            height=34,
            corner_radius=8,
            command=self._copy_code,
        )
        self.copy_btn.pack(side="left", padx=6)

        self.reset_btn = ctk.CTkButton(
            btn_row,
            text="Новый файл",
            width=120,
            height=34,
            corner_radius=8,
            fg_color=("#475569", "#334155"),
            hover_color=("#334155", "#475569"),
            command=self._reset_send,
        )
        self.reset_btn.pack(side="left", padx=6)

        self.result_meta = ctk.CTkLabel(
            self.result_card,
            text="",
            font=ctk.CTkFont(size=11),
            text_color=("#1e40af", "#93c5fd"),
            wraplength=460,
        )
        self.result_meta.pack(pady=(0, 12), padx=12)

    # ---------------- RECEIVE TAB ----------------

    def _build_receive_tab(self):
        container = ctk.CTkFrame(self.recv_tab, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=12, pady=18)

        ctk.CTkLabel(
            container,
            text="Введите 6-значный код с другого компьютера",
            font=ctk.CTkFont(size=15, weight="bold"),
        ).pack(pady=(12, 12))

        self.code_entry = ctk.CTkEntry(
            container,
            placeholder_text="482-915",
            width=260,
            height=56,
            corner_radius=12,
            justify="center",
            font=ctk.CTkFont(family="Consolas", size=28, weight="bold"),
        )
        self.code_entry.pack(pady=(0, 16))
        self.code_entry.bind("<Return>", lambda _e: self._start_receive())

        self.recv_btn = ctk.CTkButton(
            container,
            text="Получить файл",
            width=260,
            height=44,
            corner_radius=10,
            font=ctk.CTkFont(size=15, weight="bold"),
            command=self._start_receive,
        )
        self.recv_btn.pack()

        self.recv_progress = ctk.CTkProgressBar(container, height=10, corner_radius=5)
        self.recv_progress.set(0)
        self.recv_progress.pack(fill="x", pady=(22, 8), padx=12)

        self.recv_status = ctk.CTkLabel(
            container,
            text="Введите код (можно с дефисом или без)",
            font=ctk.CTkFont(size=13),
            text_color=("#64748b", "#94a3b8"),
            wraplength=480,
        )
        self.recv_status.pack(pady=(0, 16))

        # Action buttons after download
        self.recv_actions = ctk.CTkFrame(container, fg_color="transparent")

        self.open_folder_btn = ctk.CTkButton(
            self.recv_actions,
            text="Открыть папку",
            width=160,
            height=38,
            corner_radius=8,
            command=self._open_saved_folder,
        )
        self.open_folder_btn.pack(side="left", padx=6)

        self.open_file_btn = ctk.CTkButton(
            self.recv_actions,
            text="Открыть файл",
            width=150,
            height=38,
            corner_radius=8,
            fg_color=("#0f766e", "#0f766e"),
            hover_color=("#115e59", "#115e59"),
            command=self._open_saved_file,
        )
        self.open_file_btn.pack(side="left", padx=6)

    # ---------------- DRAG & DROP ----------------

    def _setup_drag_and_drop(self):
        if sys.platform == "win32" and windnd is not None:
            try:
                windnd.hook_dropfiles(self, func=self._on_files_dropped, force_unicode=True)
            except Exception:
                try:
                    windnd.hook_dropfiles(self, func=self._on_files_dropped)
                except Exception:
                    pass

    def _on_files_dropped(self, files):
        if self.is_busy or not files:
            return
        path = decode_drop_path(files[0])
        self.after(0, lambda: self._select_file_from_drop(path))

    def _select_file_from_drop(self, path: str):
        self.tabs.set("Отправить")
        self._set_selected_file(path)

    # ---------------- SEND LOGIC ----------------

    def _choose_file(self):
        if self.is_busy:
            return
        path = filedialog.askopenfilename(title="Выберите файл для отправки")
        if path:
            self._set_selected_file(path)

    def _set_selected_file(self, path: str):
        if not os.path.exists(path):
            self._set_send_status("Файл не найден.", error=True)
            return
        if os.path.isdir(path):
            self._set_send_status(
                "Выбрана папка. Пожалуйста, выберите файл (папку можно сначала сжать в ZIP).",
                error=True,
            )
            return

        size = os.path.getsize(path)
        name = os.path.basename(path)
        if size > MAX_FILE_SIZE:
            self.selected_file_path = None
            self.send_btn.configure(state="disabled")
            self._set_send_status(
                f"Файл «{name}» слишком большой ({format_size(size)}). Максимум — 50 МБ.",
                error=True,
            )
            return

        self.selected_file_path = path
        self.result_card.pack_forget()
        self.drop_icon.configure(text="📄")
        self.drop_title.configure(text=name if len(name) <= 46 else name[:43] + "...")
        self.drop_subtitle.configure(text=f"Размер: {format_size(size)} • Нажмите, чтобы выбрать другой")
        self.send_btn.configure(state="normal")
        self.send_progress.set(0)
        self._set_send_status("Файл готов к отправке.")

    def _reset_send(self):
        self.selected_file_path = None
        self.last_code = None
        self.result_card.pack_forget()
        self.drop_icon.configure(text="📁")
        self.drop_title.configure(text="Перетащите файл сюда или нажмите, чтобы выбрать")
        self.drop_subtitle.configure(text="Максимальный размер файла — 50 МБ")
        self.send_btn.configure(state="disabled")
        self.send_progress.set(0)
        self._set_send_status("Выберите файл для отправки")

    def _set_send_status(self, text: str, error: bool = False, success: bool = False):
        color = ("#dc2626", "#f87171") if error else (("#15803d", "#4ade80") if success else ("#64748b", "#94a3b8"))
        self.send_status.configure(text=text, text_color=color)

    def _start_upload(self):
        if self.is_busy or not self.selected_file_path:
            return
        self.is_busy = True
        self.send_btn.configure(state="disabled")
        self.one_time_cb.configure(state="disabled")
        self.result_card.pack_forget()
        self.send_progress.set(0)
        self._set_send_status("Подключение к серверу (первый запуск может занять до 40 сек)...")

        path = self.selected_file_path
        one_time = self.one_time_var.get()
        threading.Thread(target=self._upload_worker, args=(path, one_time), daemon=True).start()

    def _upload_worker(self, path: str, one_time: bool):
        filename = os.path.basename(path)
        last_error = "Неизвестная ошибка"

        for attempt in range(1, MAX_RETRIES + 1):
            fh = None
            try:
                if attempt > 1:
                    self.after(
                        0,
                        lambda a=attempt: self._set_send_status(
                            f"Сервер просыпается, повторная попытка ({a}/{MAX_RETRIES})..."
                        ),
                    )
                    time.sleep(min(4 * attempt, 10))

                fh = open(path, "rb")
                encoder = MultipartEncoder(
                    fields={
                        "one_time": "true" if one_time else "false",
                        "ttl_hours": "24",
                        "file": (filename, fh, "application/octet-stream"),
                    }
                )
                total = max(encoder.len, 1)

                def on_progress(monitor):
                    ratio = min(1.0, monitor.bytes_read / total)
                    pct = int(ratio * 100)
                    self.after(0, lambda r=ratio, p=pct: self._update_upload_progress(r, p))

                monitor = MultipartEncoderMonitor(encoder, on_progress)
                resp = requests.post(
                    f"{SERVER_URL}/api/upload",
                    data=monitor,
                    headers={"Content-Type": monitor.content_type},
                    timeout=REQUEST_TIMEOUT,
                )

                if resp.status_code in (502, 503, 504):
                    last_error = f"Сервер временно недоступен (HTTP {resp.status_code})"
                    continue

                if resp.status_code >= 400:
                    try:
                        detail = resp.json().get("detail", resp.text)
                    except Exception:
                        detail = resp.text or f"HTTP {resp.status_code}"
                    self.after(0, lambda d=detail: self._upload_failed(str(d)))
                    return

                data = resp.json()
                self.after(0, lambda d=data: self._upload_succeeded(d))
                return

            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = f"Ошибка подключения: {exc}"
            except Exception as exc:
                self.after(0, lambda e=exc: self._upload_failed(f"Ошибка отправки: {e}"))
                return
            finally:
                if fh is not None:
                    try:
                        fh.close()
                    except Exception:
                        pass

        self.after(0, lambda e=last_error: self._upload_failed(f"Не удалось подключиться к серверу: {e}"))

    def _update_upload_progress(self, ratio: float, pct: int):
        self.send_progress.set(ratio)
        if pct < 100:
            self._set_send_status(f"Загрузка файла... {pct}%")
        else:
            self._set_send_status("Сохранение файла на сервере...")

    def _upload_succeeded(self, data: dict):
        self.is_busy = False
        self.one_time_cb.configure(state="normal")
        self.send_btn.configure(state="normal")
        self.send_progress.set(1.0)

        code = str(data.get("code", ""))
        self.last_code = code
        fname = data.get("filename", "")
        fsize = int(data.get("file_size", 0))
        one_time = bool(data.get("one_time", False))
        expires_str = format_expiry_local(data.get("expires_at", ""))

        self.code_label.configure(text=format_code_display(code))
        extra = "Удалится сразу после первого скачивания" if one_time else f"Хранится до {expires_str}"
        self.result_meta.configure(text=f"{fname} • {format_size(fsize)}\n{extra}")
        self.result_card.pack(fill="x", pady=(12, 0))
        self._set_send_status("Файл успешно загружен! Передайте код на второй компьютер.", success=True)

    def _upload_failed(self, message: str):
        self.is_busy = False
        self.one_time_cb.configure(state="normal")
        self.send_btn.configure(state="normal")
        self.send_progress.set(0)
        self._set_send_status(message, error=True)

    def _copy_code(self):
        if not self.last_code:
            return
        self.clipboard_clear()
        self.clipboard_append(self.last_code)
        self.update()
        self.copy_btn.configure(text="Скопировано ✓")
        self.after(2000, lambda: self.copy_btn.configure(text="Копировать код"))

    # ---------------- RECEIVE LOGIC ----------------

    def _set_recv_status(self, text: str, error: bool = False, success: bool = False):
        color = ("#dc2626", "#f87171") if error else (("#15803d", "#4ade80") if success else ("#64748b", "#94a3b8"))
        self.recv_status.configure(text=text, text_color=color)

    def _start_receive(self):
        if self.is_busy:
            return
        code = normalize_code(self.code_entry.get())
        if len(code) < 4:
            self._set_recv_status("Введите корректный 6-значный код.", error=True)
            return

        self.is_busy = True
        self.recv_btn.configure(state="disabled")
        self.code_entry.configure(state="disabled")
        self.recv_actions.pack_forget()
        self.recv_progress.set(0)
        self._set_recv_status("Подключение к серверу (первый запуск может занять до 40 сек)...")

        threading.Thread(target=self._fetch_info_worker, args=(code,), daemon=True).start()

    def _request_with_retry(self, url: str, stream: bool = False):
        last_exc = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                if attempt > 1:
                    self.after(
                        0,
                        lambda a=attempt: self._set_recv_status(
                            f"Сервер просыпается, повторная попытка ({a}/{MAX_RETRIES})..."
                        ),
                    )
                    time.sleep(min(4 * attempt, 10))
                resp = requests.get(url, stream=stream, timeout=REQUEST_TIMEOUT)
                if resp.status_code in (502, 503, 504):
                    resp.close()
                    last_exc = RuntimeError(f"HTTP {resp.status_code}")
                    continue
                return resp
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = exc
        raise RuntimeError(f"Не удалось подключиться к серверу: {last_exc}")

    def _fetch_info_worker(self, code: str):
        try:
            resp = self._request_with_retry(f"{SERVER_URL}/api/info/{code}", stream=False)
            if resp.status_code == 404:
                self.after(0, lambda: self._receive_failed("Файл с таким кодом не найден или уже удалён."))
                return
            if resp.status_code >= 400:
                try:
                    detail = resp.json().get("detail", resp.text)
                except Exception:
                    detail = f"HTTP {resp.status_code}"
                self.after(0, lambda d=detail: self._receive_failed(str(detail)))
                return
            info = resp.json()
            self.after(0, lambda i=info: self._ask_save_location(code, i))
        except Exception as exc:
            self.after(0, lambda e=exc: self._receive_failed(str(e)))

    def _ask_save_location(self, code: str, info: dict):
        filename = info.get("filename") or "downloaded_file"
        file_size = int(info.get("file_size") or 0)
        self._set_recv_status(f"Найден файл: {filename} ({format_size(file_size)}). Выберите куда сохранить...")

        save_path = filedialog.asksaveasfilename(
            title="Сохранить файл как",
            initialdir=get_downloads_dir(),
            initialfile=filename,
        )
        if not save_path:
            self.is_busy = False
            self.recv_btn.configure(state="normal")
            self.code_entry.configure(state="normal")
            self._set_recv_status("Скачивание отменено.")
            return

        self._set_recv_status(f"Скачивание {filename}...")
        threading.Thread(
            target=self._download_worker,
            args=(code, save_path, file_size, filename),
            daemon=True,
        ).start()

    def _download_worker(self, code: str, save_path: str, expected_size: int, filename: str):
        try:
            resp = self._request_with_retry(f"{SERVER_URL}/api/download/{code}", stream=True)
            with resp:
                if resp.status_code == 404:
                    self.after(0, lambda: self._receive_failed("Файл не найден или уже был удалён."))
                    return
                if resp.status_code >= 400:
                    self.after(0, lambda: self._receive_failed(f"Ошибка скачивания (HTTP {resp.status_code})"))
                    return

                total = int(resp.headers.get("Content-Length") or expected_size or 0)
                downloaded = 0
                with open(save_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=262144):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                ratio = min(1.0, downloaded / total)
                                pct = int(ratio * 100)
                                self.after(
                                    0,
                                    lambda r=ratio, p=pct, d=downloaded, t=total: self._update_download_progress(
                                        r, p, d, t
                                    ),
                                )

            self.after(0, lambda: self._receive_succeeded(save_path, filename, downloaded))
        except Exception as exc:
            self.after(0, lambda e=exc: self._receive_failed(f"Ошибка при скачивании: {e}"))

    def _update_download_progress(self, ratio: float, pct: int, downloaded: int, total: int):
        self.recv_progress.set(ratio)
        self._set_recv_status(f"Скачивание... {pct}% ({format_size(downloaded)} / {format_size(total)})")

    def _receive_succeeded(self, save_path: str, filename: str, size: int):
        self.is_busy = False
        self.recv_btn.configure(state="normal")
        self.code_entry.configure(state="normal")
        self.recv_progress.set(1.0)
        self.last_saved_path = save_path
        self._set_recv_status(
            f"Готово! Файл «{filename}» ({format_size(size)}) сохранён.",
            success=True,
        )
        self.recv_actions.pack(pady=(6, 0))

    def _receive_failed(self, message: str):
        self.is_busy = False