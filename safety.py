"""Windows foreground and pause watchdog. No hooks or input at import time."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import threading
import time


class AutomationPaused(RuntimeError):
    pass


class WindowsSafety:
    def __init__(self, title='Sky', process_name='Sky.exe', *, _user=None, _kernel=None):
        self.user = _user if _user is not None else ctypes.WinDLL('user32', use_last_error=True)
        self.kernel = _kernel if _kernel is not None else ctypes.WinDLL('kernel32', use_last_error=True)

        if process_name and isinstance(process_name, str):
            clean_process = Path(process_name.strip()).name
            if not clean_process.casefold().endswith('.exe'):
                clean_process += '.exe'
            self.process_name = clean_process
        else:
            self.process_name = None

        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.IsWindow.argtypes = [wintypes.HWND]
        self.user.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        self.user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.user.GetAsyncKeyState.restype = ctypes.c_short
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.GetWindowThreadProcessId.restype = wintypes.DWORD

        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        self.kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL

        found = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        @callback_type
        def visit(hwnd, _):
            if not self.user.IsWindowVisible(hwnd):
                return True
            length = self.user.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            text = ctypes.create_unicode_buffer(length + 1)
            self.user.GetWindowTextW(hwnd, text, length + 1)
            window_title = text.value
            if title.casefold() not in window_title.casefold():
                return True
            exe_name = self.get_window_process_name(hwnd)
            if self.process_name and (not exe_name or exe_name.casefold() != self.process_name.casefold()):
                return True
            found.append((hwnd, window_title, exe_name))
            return True

        self.user.EnumWindows(visit, 0)
        if not found and hasattr(self.user, 'OpenInputDesktop'):
            try:
                self.user.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                self.user.OpenInputDesktop.restype = wintypes.HANDLE
                self.user.CloseDesktop.argtypes = [wintypes.HANDLE]
                self.user.CloseDesktop.restype = wintypes.BOOL
                self.user.EnumDesktopWindows.argtypes = [wintypes.HANDLE, callback_type, wintypes.LPARAM]
                self.user.EnumDesktopWindows.restype = wintypes.BOOL
                hdesk = self.user.OpenInputDesktop(0, False, 0x0040)
                if hdesk:
                    try:
                        self.user.EnumDesktopWindows(hdesk, visit, 0)
                    finally:
                        self.user.CloseDesktop(hdesk)
            except Exception:
                pass

        if len(found) > 1:
            exact_matches = [item for item in found if item[1].strip().casefold() == title.strip().casefold()]
            if len(exact_matches) == 1:
                found = exact_matches
            elif not self.process_name:
                sky_proc_matches = [item for item in found if item[2] and item[2].casefold().endswith('sky.exe')]
                if len(sky_proc_matches) == 1:
                    found = sky_proc_matches

        if len(found) != 1:
            target_desc = f'title {title!r}'
            if self.process_name:
                target_desc += f' and process {self.process_name!r}'
            if not found:
                raise RuntimeError(
                    f'Expected one visible game window matching {target_desc}; found 0. '
                    'Make sure the game is running and visible.'
                )
            details = ', '.join(f'{t!r} (HWND {h}, exe: {e or "unknown"})' for h, t, e in found)
            raise RuntimeError(
                f'Expected one visible game window matching {target_desc}; found {len(found)}: {details}. '
                'Use --game-title and/or --game-process with unique identifiers.'
            )

        self.hwnd = found[0][0]
        self.lock = threading.RLock()
        self.paused = threading.Event()
        self.stopped = threading.Event()
        self.held = set()
        self.ahk = None
        self.reason = ''
        self.generation = 0
        self.worker = threading.Thread(target=self.watch, daemon=True)

    def get_window_process_name(self, hwnd):
        """Return the executable basename (e.g. 'Sky.exe') of the process owning hwnd."""
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = self.kernel.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return None
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if self.kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return os.path.basename(buffer.value)
        finally:
            self.kernel.CloseHandle(handle)
        return None

    def focused(self):
        return self.user.IsWindow(self.hwnd) and self.user.GetForegroundWindow() == self.hwnd

    def release(self):
        # Track before key_down so an interrupted backend call is released too.
        with self.lock:
            failures = []
            for key in tuple(self.held):
                try:
                    self.ahk.key_up(key)
                    self.held.remove(key)
                except Exception as error:
                    failures.append(error)
            if failures:
                raise RuntimeError('Could not release an automation key') from failures[0]

    def pause(self, reason):
        with self.lock:
            if not self.paused.is_set():
                self.reason = reason
                self.generation += 1
                self.paused.set()
                print(f'Paused: {reason}. Focus the game and press = to rescan and resume.')
            self.release()

    def check(self):
        if not self.focused():
            self.pause('game lost foreground focus')
        if self.paused.is_set():
            raise AutomationPaused(self.reason)

    def watch(self):
        was_resume = False
        while not self.stopped.wait(.02):
            try:
                if any(self.user.GetAsyncKeyState(k) & 0x8000 for k in (0xBD, 0x6D, 0x08)):
                    self.pause('pause key')
                elif not self.focused():
                    self.pause('game lost foreground focus')
                resume = bool(self.user.GetAsyncKeyState(0xBB) & 0x8000)
                if resume and not was_resume and self.focused():
                    with self.lock:
                        self.paused.clear()
                was_resume = resume
            except Exception as error:
                self.reason = str(error)
                self.paused.set()
                self.stopped.set()

    def start(self):
        self.worker.start()

    def key(self, key, *, generation=None):
        if self.ahk is None:
            # Starting the backend can block; leave the watchdog free to pause.
            from ahk import AHK
            self.ahk = AHK()
        try:
            with self.lock:
                self.check()
                if generation is not None and generation != self.generation:
                    raise AutomationPaused('interaction interrupted; rescan required')
                self.held.add(key)
                self.ahk.key_down(key)
            time.sleep(.1)
        finally:
            self.release()
        self.check()

    def action(self, function, *args, generation=None):
        with self.lock:
            self.check()
            if generation is not None and generation != self.generation:
                raise AutomationPaused('interaction interrupted; rescan required')
            function(*args)
        self.check()

    def open_friend(self, x, y, *, generation=None):
        if self.ahk is None:
            from ahk import AHK
            self.ahk = AHK()
        self.action(lambda: self.ahk.click(x, y, coord_mode='Screen'), generation=generation)

    def close(self):
        self.stopped.set()
        self.worker.join(timeout=1)
        self.release()
