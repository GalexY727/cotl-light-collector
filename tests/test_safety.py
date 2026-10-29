"""Unit tests for WindowsSafety window discovery, process filtering, and disambiguation."""
import ctypes
from ctypes import wintypes
import unittest
from unittest.mock import Mock

from safety import WindowsSafety


def build_mock_windows(window_map):
    """Create mock user32 and kernel32 DLLs populated with a map of HWND -> (title, exe, visible)."""
    mock_user = Mock()
    mock_kernel = Mock()

    # Track process handles
    proc_map = {}
    next_handle = 1000

    for hwnd, (title, exe, visible) in window_map.items():
        pid = hwnd * 10
        proc_handle = next_handle
        next_handle += 1
        proc_map[pid] = (proc_handle, exe)

    def is_visible(h):
        return window_map[h][2] if h in window_map else False

    def text_len(h):
        return len(window_map[h][0]) if h in window_map else 0

    def get_text(h, buf, max_len):
        if h in window_map:
            val = window_map[h][0]
            buf.value = val
            return len(val)
        return 0

    def get_pid(h, pid_ptr):
        if h in window_map:
            pid_ptr._obj.value = h * 10
            return 1
        return 0

    def open_proc(access, inherit, pid):
        if pid in proc_map:
            return proc_map[pid][0]
        return 0

    def query_name(handle, flags, buf, size_ptr):
        for pid, (h, exe) in proc_map.items():
            if h == handle and exe:
                buf.value = exe
                size_ptr._obj.value = len(exe)
                return True
        return False

    def enum_windows(callback, lparam):
        for h in window_map:
            callback(h, lparam)
        return True

    mock_user.IsWindowVisible.side_effect = is_visible
    mock_user.GetWindowTextLengthW.side_effect = text_len
    mock_user.GetWindowTextW.side_effect = get_text
    mock_user.GetWindowThreadProcessId.side_effect = get_pid
    mock_user.EnumWindows.side_effect = enum_windows

    mock_kernel.OpenProcess.side_effect = open_proc
    mock_kernel.QueryFullProcessImageNameW.side_effect = query_name
    mock_kernel.CloseHandle.return_value = True

    return mock_user, mock_kernel


class WindowsSafetyDiscoveryTests(unittest.TestCase):
    def test_distinguishes_sky_game_from_sky_music_player(self):
        """When both Sky.exe and Sky Music Player (python.exe) are open, select Sky.exe."""
        windows = {
            101: ('Sky', 'C:\\Games\\Sky\\Sky.exe', True),
            202: ('Sky Music Player', 'C:\\Python314\\python.exe', True),
        }
        user, kernel = build_mock_windows(windows)
        safety = WindowsSafety(title='Sky', process_name='Sky.exe', _user=user, _kernel=kernel)
        self.assertEqual(safety.hwnd, 101)

    def test_rejects_sky_music_player_when_game_not_open(self):
        """If only Sky Music Player is running, do not match it; raise RuntimeError."""
        windows = {
            202: ('Sky Music Player', 'C:\\Python314\\python.exe', True),
        }
        user, kernel = build_mock_windows(windows)
        with self.assertRaises(RuntimeError) as ctx:
            WindowsSafety(title='Sky', process_name='Sky.exe', _user=user, _kernel=kernel)
        self.assertIn('found 0', str(ctx.exception))
        self.assertIn("process 'Sky.exe'", str(ctx.exception))

    def test_process_name_normalization(self):
        """Process name can be passed case-insensitively, with or without .exe, or as a path."""
        windows = {
            101: ('Sky', 'C:\\Steam\\steamapps\\common\\Sky\\Sky.exe', True),
        }
        for name in ('sky', 'Sky', 'sky.exe', 'SKY.EXE', 'C:\\Custom\\Path\\Sky.exe'):
            with self.subTest(name=name):
                user, kernel = build_mock_windows(windows)
                safety = WindowsSafety(title='Sky', process_name=name, _user=user, _kernel=kernel)
                self.assertEqual(safety.hwnd, 101)

    def test_exact_title_match_disambiguates_when_process_filter_disabled(self):
        """When process_name is None, exact title 'Sky' is preferred over 'Sky Music Player'."""
        windows = {
            101: ('Sky', 'C:\\Games\\Sky\\Sky.exe', True),
            202: ('Sky Music Player', 'C:\\Python314\\python.exe', True),
        }
        user, kernel = build_mock_windows(windows)
        safety = WindowsSafety(title='Sky', process_name=None, _user=user, _kernel=kernel)
        self.assertEqual(safety.hwnd, 101)

    def test_prefers_sky_exe_when_multiple_substring_titles_and_process_disabled(self):
        """When titles are ambiguous (e.g. Sky - Beta vs Sky - Music), prefer sky.exe."""
        windows = {
            101: ('Sky - Live', 'C:\\Games\\Sky\\Sky.exe', True),
            202: ('Sky Music Player', 'C:\\Python314\\python.exe', True),
        }
        user, kernel = build_mock_windows(windows)
        safety = WindowsSafety(title='Sky', process_name=None, _user=user, _kernel=kernel)
        self.assertEqual(safety.hwnd, 101)

    def test_invisible_windows_are_ignored(self):
        """Hidden or background helper windows with matching title are not matched."""
        windows = {
            101: ('Sky', 'C:\\Games\\Sky\\Sky.exe', False),  # hidden
            202: ('Sky', 'C:\\Games\\Sky\\Sky.exe', True),   # visible
        }
        user, kernel = build_mock_windows(windows)
        safety = WindowsSafety(title='Sky', process_name='Sky.exe', _user=user, _kernel=kernel)
        self.assertEqual(safety.hwnd, 202)

    def test_ambiguous_matching_windows_raise_with_helpful_diagnostics(self):
        """When multiple genuinely conflicting game windows exist, list details in error."""
        windows = {
            101: ('Sky 1', 'C:\\Games\\Sky\\Sky.exe', True),
            102: ('Sky 2', 'C:\\Games\\Sky\\Sky.exe', True),
        }
        user, kernel = build_mock_windows(windows)
        with self.assertRaises(RuntimeError) as ctx:
            WindowsSafety(title='Sky', process_name='Sky.exe', _user=user, _kernel=kernel)
        err = str(ctx.exception)
        self.assertIn('found 2', err)
        self.assertIn('HWND 101', err)
        self.assertIn('HWND 102', err)
        self.assertIn('Sky.exe', err)


if __name__ == '__main__':
    unittest.main()
