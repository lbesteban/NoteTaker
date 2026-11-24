import os
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"

import ctypes
from ctypes import wintypes
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox
import uuid
import wave
from datetime import datetime
import numpy as np

# ==============================================================================
# 1. CAPA NATIVA WINDOWS: VENTANAS, PROCESOS (+MEMORIA) Y WASAPI LOOPBACK
# ==============================================================================
ole32 = ctypes.windll.ole32
mmdevapi = ctypes.windll.mmdevapi
kernel32 = ctypes.windll.kernel32
user32 = ctypes.windll.user32
psapi = ctypes.windll.psapi

COINIT_MULTITHREADED = 0x0
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000

PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0
AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = "VAD\\Process_Loopback"

REFRESH_LABEL = "🔄 (Refrescar lista de procesos)"
CHUNK_SECONDS = 45  # Duración de cada bloque de audio enviado a transcribir


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, guid_str: str):
        u = uuid.UUID(guid_str)
        g = cls()
        g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
        for i in range(8):
            g.Data4[i] = u.bytes[8 + i]
        return g


IID_IAudioClient = GUID.from_string("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
IID_IAudioCaptureClient = GUID.from_string("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS(ctypes.Structure):
    _fields_ = [
        ("TargetProcessId", wintypes.DWORD),
        ("ProcessLoopbackMode", ctypes.c_int),
    ]


class AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [
        ("ActivationType", ctypes.c_int),
        ("ProcessLoopbackParams", AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS),
    ]


class BLOB(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("pBlobData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.USHORT),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("blob", BLOB),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class CompletionHandler(ctypes.Structure):
    pass


QueryInterfaceType = ctypes.WINFUNCTYPE(
    ctypes.HRESULT, ctypes.POINTER(CompletionHandler), ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
)
AddRefType = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.POINTER(CompletionHandler))
ReleaseType = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.POINTER(CompletionHandler))
ActivateCompletedType = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.POINTER(CompletionHandler), ctypes.c_void_p)


class CompletionHandlerVtbl(ctypes.Structure):
    _fields_ = [
        ("QueryInterface", QueryInterfaceType),
        ("AddRef", AddRefType),
        ("Release", ReleaseType),
        ("ActivateCompleted", ActivateCompletedType),
    ]


CompletionHandler._fields_ = [
    ("lpVtbl", ctypes.POINTER(CompletionHandlerVtbl)),
    ("ref_count", wintypes.ULONG),
    ("event", wintypes.HANDLE),
]


def _qi(this, riid, ppv):
    ppv[0] = ctypes.cast(this, ctypes.c_void_p)
    return 0


def _addref(this):
    this.contents.ref_count += 1
    return this.contents.ref_count


def _release(this):
    this.contents.ref_count -= 1
    return this.contents.ref_count


def _activate_completed(this, op):
    kernel32.SetEvent(this.contents.event)
    return 0


vtbl_instance = CompletionHandlerVtbl(
    QueryInterfaceType(_qi),
    AddRefType(_addref),
    ReleaseType(_release),
    ActivateCompletedType(_activate_completed),
)


def com_call(ptr, index, ret_type, *arg_types_and_vals):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    arg_types = [a[0] for a in arg_types_and_vals]
    arg_vals = [a[1] for a in arg_types_and_vals]
    func_type = ctypes.WINFUNCTYPE(ret_type, ctypes.c_void_p, *arg_types)
    return func_type(vtbl[index])(ptr, *arg_vals)


def get_process_memory_mb(pid: int) -> int:
    """Devuelve la RAM física (Working Set) en MB de un proceso."""
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h_proc:
        return 0
    try:
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if psapi.GetProcessMemoryInfo(h_proc, ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize / (1024 * 1024))
        return 0
    finally:
        kernel32.CloseHandle(h_proc)


def sanitize_filename(name: str, max_len: int = 45) -> str:
    """Convierte el título de ventana en un fragmento válido y legible para nombre de archivo."""
    clean = re.sub(r"^★\s*", "", name)
    clean = re.sub(r"\([^)]+\.exe\)$", "", clean, flags=re.IGNORECASE).strip()
    clean = re.sub(r'[\\/*?:"<>|]+', "", clean)
    clean = re.sub(r"\s+", "_", clean).strip("_")
    return (clean[:max_len].rstrip("_")) or "Sesion"


def list_active_windows():
    """Lista procesos de reunión/navegador (ordenados por RAM para distinguir el activo) y ventanas."""
    pid_titles = {}
    pid_exes = {}
    pid_parents = {}

    TH32CS_SNAPPROCESS = 0x00000002
    target_exes = {
        "zoom.exe", "cpthost.exe", "ms-teams.exe", "teams.exe",
        "chrome.exe", "msedge.exe", "firefox.exe", "webex.exe", "vlc.exe"
    }

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(wintypes.ULONG)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap != -1:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                pid_exes[pe.th32ProcessID] = pe.szExeFile
                pid_parents[pe.th32ProcessID] = pe.th32ParentProcessID
                if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
        kernel32.CloseHandle(snap)

    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buff = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buff, length + 1)
        title = buff.value.strip()
        if not title:
            return True

        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value and pid.value not in pid_titles:
            pid_titles[pid.value] = title
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)

    priority_items = []
    for pid, exe in pid_exes.items():
        exe_low = exe.lower()
        if exe_low in target_exes:
            parent_pid = pid_parents.get(pid, 0)
            parent_exe = pid_exes.get(parent_pid, "").lower()
            if exe_low in {"chrome.exe", "msedge.exe", "firefox.exe"} and parent_exe == exe_low:
                continue
            mem_mb = get_process_memory_mb(pid)
            raw_title = pid_titles.get(pid, f"Reunión / Sesión {exe}")
            display = f"★ {raw_title} ({exe} · {mem_mb} MB)"
            priority_items.append((pid, raw_title, display, mem_mb))

    # Ordenar primero por mayor consumo de RAM (el proceso real de la videollamada siempre consume más)
    priority_items.sort(key=lambda x: (-x[3], x[1].lower()))
    seen_pids = {x[0] for x in priority_items}

    other_items = []
    for pid, title in pid_titles.items():
        if pid not in seen_pids:
            exe = pid_exes.get(pid, "")
            suffix = f" ({exe})" if exe else ""
            other_items.append((pid, title, f"{title}{suffix}", 0))

    other_items.sort(key=lambda x: x[1].lower())
    return [(x[0], x[1], x[2]) for x in (priority_items + other_items)]


# ==============================================================================
# 2. GRABADOR POR TROZOS (CHUNKED STREAMING) + TRANSCRIPTOR PARALELO
# ==============================================================================
class ChunkedProcessRecorder:
    """Captura audio WASAPI en bloques de N segundos y los encola para transcripción continua."""

    def __init__(self, pid: int, base_path_no_ext: str, chunk_queue: queue.Queue, chunk_sec: int = CHUNK_SECONDS):
        self.pid = pid
        self.base_path = base_path_no_ext
        self.chunk_queue = chunk_queue
        self.chunk_sec = chunk_sec
        self._stop_event = threading.Event()
        self._thread = None
        self.error = None

    def start(self):
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._record_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=6)
        if self.error:
            raise RuntimeError(self.error)

    def _open_chunk_wav(self, index: int, sample_rate: int, channels: int, bits_per_sample: int):
        path = f"{self.base_path}_part{index:04d}.wav"
        wf = wave.open(path, "wb")
        wf.setnchannels(channels)
        wf.setsampwidth(bits_per_sample // 8)
        wf.setframerate(sample_rate)
        return path, wf

    def _record_loop(self):
        ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        try:
            act_params = AUDIOCLIENT_ACTIVATION_PARAMS()
            act_params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
            act_params.ProcessLoopbackParams.TargetProcessId = self.pid
            act_params.ProcessLoopbackParams.ProcessLoopbackMode = (
                PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
            )

            prop = PROPVARIANT()
            prop.vt = 65  # VT_BLOB
            prop.blob.cbSize = ctypes.sizeof(act_params)
            prop.blob.pBlobData = ctypes.cast(ctypes.pointer(act_params), ctypes.POINTER(ctypes.c_ubyte))

            event = kernel32.CreateEventW(None, False, False, None)
            handler = CompletionHandler(ctypes.pointer(vtbl_instance), 1, event)
            async_op = ctypes.c_void_p()

            ActivateAudioInterfaceAsync = mmdevapi.ActivateAudioInterfaceAsync
            ActivateAudioInterfaceAsync.argtypes = [
                wintypes.LPCWSTR,
                ctypes.POINTER(GUID),
                ctypes.POINTER(PROPVARIANT),
                ctypes.POINTER(CompletionHandler),
                ctypes.POINTER(ctypes.c_void_p),
            ]
            ActivateAudioInterfaceAsync.restype = ctypes.HRESULT

            hr = ActivateAudioInterfaceAsync(
                VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
                ctypes.byref(IID_IAudioClient),
                ctypes.byref(prop),
                ctypes.byref(handler),
                ctypes.byref(async_op),
            )
            if hr != 0:
                self.error = f"ActivateAudioInterfaceAsync error: 0x{hr & 0xFFFFFFFF:08X}"
                return

            kernel32.WaitForSingleObject(event, 5000)
            kernel32.CloseHandle(event)

            activate_hr = ctypes.HRESULT()
            audio_client = ctypes.c_void_p()
            com_call(
                async_op, 3, ctypes.HRESULT,
                (ctypes.POINTER(ctypes.HRESULT), ctypes.byref(activate_hr)),
                (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(audio_client)),
            )
            if activate_hr.value != 0 or not audio_client.value:
                self.error = f"GetActivateResult error: 0x{activate_hr.value & 0xFFFFFFFF:08X}"
                return

            sample_rate = 16000
            channels = 1
            bits_per_sample = 16
            block_align = channels * (bits_per_sample // 8)
            bytes_per_chunk = sample_rate * block_align * self.chunk_sec

            wfx = WAVEFORMATEX(
                wFormatTag=1,
                nChannels=channels,
                nSamplesPerSec=sample_rate,
                nAvgBytesPerSec=sample_rate * block_align,
                nBlockAlign=block_align,
                wBitsPerSample=bits_per_sample,
                cbSize=0,
            )

            flags = (
                AUDCLNT_STREAMFLAGS_LOOPBACK
                | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
                | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
            )
            hr = com_call(
                audio_client, 3, ctypes.HRESULT,
                (ctypes.c_int, AUDCLNT_SHAREMODE_SHARED),
                (wintypes.DWORD, flags),
                (ctypes.c_int64, 10_000_000),
                (ctypes.c_int64, 0),
                (ctypes.POINTER(WAVEFORMATEX), ctypes.byref(wfx)),
                (ctypes.POINTER(GUID), None),
            )
            if hr != 0:
                self.error = f"IAudioClient::Initialize error: 0x{hr & 0xFFFFFFFF:08X}"
                return

            capture_client = ctypes.c_void_p()
            hr = com_call(
                audio_client, 14, ctypes.HRESULT,
                (ctypes.POINTER(GUID), ctypes.byref(IID_IAudioCaptureClient)),
                (ctypes.POINTER(ctypes.c_void_p), ctypes.byref(capture_client)),
            )
            if hr != 0:
                self.error = f"GetService error: 0x{hr & 0xFFFFFFFF:08X}"
                return

            com_call(audio_client, 10, ctypes.HRESULT)  # Start

            chunk_idx = 1
            bytes_written_in_chunk = 0
            total_bytes_written = 0
            chunk_path, wf = self._open_chunk_wav(chunk_idx, sample_rate, channels, bits_per_sample)

            try:
                while not self._stop_event.is_set():
                    packet_len = wintypes.UINT()
                    com_call(
                        capture_client, 5, ctypes.HRESULT,
                        (ctypes.POINTER(wintypes.UINT), ctypes.byref(packet_len)),
                    )
                    while packet_len.value > 0:
                        data_ptr = ctypes.POINTER(ctypes.c_ubyte)()
                        num_frames = wintypes.UINT()
                        buf_flags = wintypes.DWORD()
                        com_call(
                            capture_client, 3, ctypes.HRESULT,
                            (ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)), ctypes.byref(data_ptr)),
                            (ctypes.POINTER(wintypes.UINT), ctypes.byref(num_frames)),
                            (ctypes.POINTER(wintypes.DWORD), ctypes.byref(buf_flags)),
                            (ctypes.POINTER(ctypes.c_uint64), None),
                            (ctypes.POINTER(ctypes.c_uint64), None),
                        )
                        byte_count = num_frames.value * block_align
                        if buf_flags.value & 0x2:
                            wf.writeframes(b"\x00" * byte_count)
                        else:
                            wf.writeframes(ctypes.string_at(data_ptr, byte_count))

                        bytes_written_in_chunk += byte_count
                        total_bytes_written += byte_count

                        com_call(capture_client, 4, ctypes.HRESULT, (wintypes.UINT, num_frames))
                        com_call(
                            capture_client, 5, ctypes.HRESULT,
                            (ctypes.POINTER(wintypes.UINT), ctypes.byref(packet_len)),
                        )

                        # Si alcanzamos los N segundos del trozo, cerramos y encolamos para transcribir
                        if bytes_written_in_chunk >= bytes_per_chunk:
                            wf.close()
                            offset_sec = (total_bytes_written - bytes_written_in_chunk) / (sample_rate * block_align)
                            self.chunk_queue.put((chunk_path, offset_sec))

                            chunk_idx += 1
                            bytes_written_in_chunk = 0
                            chunk_path, wf = self._open_chunk_wav(
                                chunk_idx, sample_rate, channels, bits_per_sample
                            )

                    time.sleep(0.02)
            finally:
                wf.close()
                if bytes_written_in_chunk > 0:
                    offset_sec = (total_bytes_written - bytes_written_in_chunk) / (sample_rate * block_align)
                    self.chunk_queue.put((chunk_path, offset_sec))
                elif os.path.exists(chunk_path):
                    os.remove(chunk_path)

                # Señal de fin de cola para el hilo transcriptor
                self.chunk_queue.put(None)

            com_call(audio_client, 11, ctypes.HRESULT)  # Stop
        except Exception as e:
            self.error = str(e)
            self.chunk_queue.put(None)
        finally:
            ole32.CoUninitialize()


class StreamingTranscriberWorker:
    """Consume los bloques WAV en tiempo real, escribe el MD y borra o consolida el audio."""

    def __init__(
        self,
        chunk_queue: queue.Queue,
        md_path: str,
        final_wav_path: str,
        session_title: str,
        model_size: str,
        language: str,
        delete_audio: bool,
        status_cb,
        done_cb,
    ):
        self.chunk_queue = chunk_queue
        self.md_path = md_path
        self.final_wav_path = final_wav_path
        self.session_title = session_title
        self.model_size = model_size
        self.language = language
        self.delete_audio = delete_audio
        self.status_cb = status_cb
        self.done_cb = done_cb
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _load_wav_float32(self, wav_path: str) -> np.ndarray:
        with wave.open(wav_path, "rb") as wf:
            frames = wf.readframes(wf.getnframes())
        return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0

    def _append_chunk_to_master_wav(self, chunk_path: str, master_wf: wave.Wave_write):
        with wave.open(chunk_path, "rb") as src:
            master_wf.writeframes(src.readframes(src.getnframes()))

    def _run(self):
        master_wf = None
        try:
            self.status_cb(f"Cargando Whisper '{self.model_size}' en memoria (listo para bloques)...")
            from faster_whisper import WhisperModel
            model = WhisperModel(self.model_size, device="cpu", compute_type="int8")

            # Inicializar archivo Markdown con cabecera
            with open(self.md_path, "w", encoding="utf-8") as f:
                f.write(f"# {self.session_title}\n\n")
                f.write(f"- **Fecha:** {datetime.now().strftime('%Y-%m-%d %H:%M')}\n")
                f.write(f"- **Modelo:** `{self.model_size}` (100% local)\n\n---\n\n")

            if not self.delete_audio:
                master_wf = wave.open(self.final_wav_path, "wb")
                master_wf.setnchannels(1)
                master_wf.setsampwidth(2)
                master_wf.setframerate(16000)

            self.status_cb("Grabando y transcribiendo por bloques en segundo plano...")
            lang_arg = None if self.language == "auto" else self.language
            parts_done = 0

            while True:
                item = self.chunk_queue.get()
                if item is None:
                    break

                chunk_path, offset_sec = item
                parts_done += 1
                self.status_cb(f"Transcribiendo bloque #{parts_done} (min {int(offset_sec // 60):02d})...")

                audio_data = self._load_wav_float32(chunk_path)
                if audio_data.size > 0:
                    segments, _ = model.transcribe(
                        audio_data,
                        language=lang_arg,
                        beam_size=5,
                        vad_filter=True,
                        vad_parameters=dict(min_silence_duration_ms=500),
                    )

                    new_lines = []
                    for seg in segments:
                        abs_sec = int(offset_sec + seg.start)
                        mins, secs = divmod(abs_sec, 60)
                        text = seg.text.strip()
                        if text:
                            new_lines.append(f"**[{mins:02d}:{secs:02d}]** {text}\n")

                    if new_lines:
                        with open(self.md_path, "a", encoding="utf-8") as f:
                            f.write("\n".join(new_lines) + "\n")

                # Gestión del audio temporal: borrar o consolidar en el WAV único
                if self.delete_audio:
                    if os.path.exists(chunk_path):
                        os.remove(chunk_path)
                else:
                    self._append_chunk_to_master_wav(chunk_path, master_wf)
                    if os.path.exists(chunk_path):
                        os.remove(chunk_path)

            if master_wf:
                master_wf.close()
                master_wf = None

            self.done_cb(True, self.md_path)
        except Exception as e:
            if master_wf:
                master_wf.close()
            self.done_cb(False, str(e))


# ==============================================================================
# 3. INTERFAZ GRÁFICA (TKINTER)
# ==============================================================================
class LocalScribeApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Local Meeting Scribe (100% Offline · Streaming)")
        self.root.geometry("600x295")
        self.root.resizable(False, False)

        self.recorder = None
        self.transcriber = None
        self.windows_map = {}  # display_str -> (pid, raw_title)
        self.delete_audio_var = tk.BooleanVar(value=True)

        self._build_ui()
        self.refresh_windows()

    def _build_ui(self):
        pad = {"padx": 12, "pady": 6}

        # Selector de ventana/proceso
        frame_top = ttk.Frame(self.root)
        frame_top.pack(fill="x", **pad)
        ttk.Label(frame_top, text="Ventana / Aplicación a capturar (ordenadas por uso de RAM):").pack(anchor="w")

        self.combo_win = ttk.Combobox(frame_top, state="readonly", width=78)
        self.combo_win.pack(fill="x", pady=(4, 0))
        self.combo_win.bind("<<ComboboxSelected>>", self._on_combo_selected)

        # Opciones de modelo e idioma
        frame_opts = ttk.Frame(self.root)
        frame_opts.pack(fill="x", **pad)

        ttk.Label(frame_opts, text="Modelo Whisper:").pack(side="left")
        self.combo_model = ttk.Combobox(
            frame_opts, state="readonly", width=11, values=["tiny", "base", "small", "medium"]
        )
        self.combo_model.set("small")
        self.combo_model.pack(side="left", padx=(6, 18))

        ttk.Label(frame_opts, text="Idioma:").pack(side="left")
        self.combo_lang = ttk.Combobox(
            frame_opts, state="readonly", width=10, values=["auto", "es", "en"]
        )
        self.combo_lang.set("auto")
        self.combo_lang.pack(side="left", padx=(6, 0))

        # Checkbox de limpieza automática de audio
        frame_chk = ttk.Frame(self.root)
        frame_chk.pack(fill="x", padx=12, pady=(2, 4))
        self.chk_delete = ttk.Checkbutton(
            frame_chk,
            text="Eliminar bloques de audio automáticamente a medida que se transcriben (dejar solo .md)",
            variable=self.delete_audio_var,
        )
        self.chk_delete.pack(anchor="w")

        # Botones de acción
        frame_btns = ttk.Frame(self.root)
        frame_btns.pack(fill="x", pady=12, padx=12)

        self.btn_start = ttk.Button(frame_btns, text="● Grabar y Transcribir en Vivo", command=self.start_capture)
        self.btn_start.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 6))

        self.btn_stop = ttk.Button(
            frame_btns, text="■ Finalizar Sesión", command=self.stop_capture, state="disabled"
        )
        self.btn_stop.pack(side="right", fill="x", expand=True, ipady=6, padx=(6, 0))

        # Estado
        self.status_var = tk.StringVar(
            value="Listo. En Zoom/Teams elige el proceso con mayor consumo de MB (★) y pulsa Grabar."
        )
        lbl_status = ttk.Label(self.root, textvariable=self.status_var, wraplength=570, foreground="#333333")
        lbl_status.pack(fill="x", padx=12, pady=(2, 0))

    def _on_combo_selected(self, event=None):
        if self.combo_win.get() == REFRESH_LABEL:
            self.refresh_windows()
            self.status_var.set("Lista de procesos actualizada.")

    def refresh_windows(self):
        wins = list_active_windows()
        self.windows_map = {f"[{pid}] {display}": (pid, raw_title) for pid, raw_title, display in wins}
        items = list(self.windows_map.keys()) + [REFRESH_LABEL]
        self.combo_win["values"] = items
        if len(items) > 1:
            self.combo_win.current(0)

    def start_capture(self):
        selection = self.combo_win.get()
        if not selection or selection == REFRESH_LABEL:
            self.refresh_windows()
            return

        pid, raw_title = self.windows_map[selection]
        os.makedirs("transcripciones", exist_ok=True)

        stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
        clean_title = sanitize_filename(raw_title)
        base_name = f"{stamp}_{clean_title}"

        base_path_no_ext = os.path.abspath(f"transcripciones/{base_name}")
        final_wav = f"{base_path_no_ext}.wav"
        final_md = f"{base_path_no_ext}.md"

        chunk_queue = queue.Queue()

        self.transcriber = StreamingTranscriberWorker(
            chunk_queue=chunk_queue,
            md_path=final_md,
            final_wav_path=final_wav,
            session_title=raw_title,
            model_size=self.combo_model.get(),
            language=self.combo_lang.get(),
            delete_audio=self.delete_audio_var.get(),
            status_cb=lambda msg: self.root.after(0, self.status_var.set, msg),
            done_cb=lambda ok, info: self.root.after(0, self._on_finished, ok, info),
        )
        self.transcriber.start()

        self.recorder = ChunkedProcessRecorder(
            pid=pid,
            base_path_no_ext=base_path_no_ext,
            chunk_queue=chunk_queue,
            chunk_sec=CHUNK_SECONDS,
        )
        self.recorder.start()

        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.combo_win.config(state="disabled")
        self.chk_delete.config(state="disabled")

    def stop_capture(self):
        self.btn_stop.config(state="disabled")
        self.status_var.set("Cerrando captura y transcribiendo el último bloque restante...")
        threading.Thread(target=self.recorder.stop, daemon=True).start()

    def _on_finished(self, success: bool, info: str):
        self.btn_start.config(state="normal")
        self.combo_win.config(state="readonly")
        self.chk_delete.config(state="normal")
        if success:
            self.status_var.set(f"Transcripción lista: {os.path.basename(info)}")
            os.startfile(os.path.dirname(info))
        else:
            self.status_var.set(f"Error: {info}")
            messagebox.showerror("Error", info)


if __name__ == "__main__":
    root = tk.Tk()
    app = LocalScribeApp(root)
    root.mainloop()
    