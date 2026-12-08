import ctypes
from ctypes import wintypes
from pathlib import PureWindowsPath

from navigation_test import TestStopped


class MouseInput(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class KeyboardInput(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class HardwareInput(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class InputData(ctypes.Union):
    _fields_ = [("mouse", MouseInput), ("keyboard", KeyboardInput), ("hardware", HardwareInput)]


class Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("data", InputData)]


class WindowsMovement:
    def __init__(self, combined=False, recording=False):
        self.user = ctypes.windll.user32
        self.kernel = ctypes.windll.kernel32
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        self.user.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        self.user.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
        self.user.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int)
        self.kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.kernel.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        self.held = False
        self.window = None
        self.cursor = None
        self.combined = combined
        self.recording = recording

    def __enter__(self):
        if not self.user.RegisterHotKey(None, 1, 0x4000, 0x70):
            raise OSError("Не удалось зарегистрировать F1. Убедитесь, что клавиша свободна.")
        if self.combined and not self.user.RegisterHotKey(None, 2, 0x4000, 0x71):
            self.user.UnregisterHotKey(None, 1)
            raise OSError("Не удалось зарегистрировать F2. Убедитесь, что клавиша свободна.")
        if self.recording and not self.user.RegisterHotKey(None, 4, 0x4000, 0x73):
            self.user.UnregisterHotKey(None, 1)
            self.user.UnregisterHotKey(None, 2)
            raise OSError("Не удалось зарегистрировать F4. Убедитесь, что клавиша свободна.")
        if self.recording and not self.user.RegisterHotKey(None, 5, 0x4000, 0x74):
            for key in (1, 2, 4):
                self.user.UnregisterHotKey(None, key)
            raise OSError("Не удалось зарегистрировать F5. Убедитесь, что клавиша свободна.")
        return self

    def __exit__(self, *_):
        try:
            self.release()
        finally:
            self.user.UnregisterHotKey(None, 1)
            if self.combined:
                self.user.UnregisterHotKey(None, 2)
            if self.recording:
                self.user.UnregisterHotKey(None, 4)
                self.user.UnregisterHotKey(None, 5)

    def hotkey_pressed(self):
        message = wintypes.MSG()
        if self.user.PeekMessageW(ctypes.byref(message), None, 0x0312, 0x0312, 1):
            return message.wParam
        return 0

    def claim_game(self, require_released=True):
        window = self.user.GetForegroundWindow()
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        process = self.kernel.OpenProcess(0x1000, False, pid.value)  # Query limited information.
        match = False
        if process:
            try:
                buffer = ctypes.create_unicode_buffer(32768)
                length = wintypes.DWORD(len(buffer))
                if self.kernel.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(length)):
                    match = PureWindowsPath(buffer.value).name.casefold() == "albion-online.exe"
            finally:
                self.kernel.CloseHandle(process)
        if not match:
            raise TestStopped("Переключитесь в окно Albion Online и нажмите F1.")
        if require_released and self.user.GetAsyncKeyState(2) & 0x8000:
            raise TestStopped("Отпустите ПКМ и нажмите F1 ещё раз.")
        self.window = window

    def require_focus(self):
        if not self.has_focus():
            raise TestStopped("Окно Albion Online потеряло фокус. ПКМ отпущена.")

    def has_focus(self):
        return bool(self.window and self.user.GetForegroundWindow() == self.window)

    def manual_cursor(self):
        if self.has_focus() and self.user.GetAsyncKeyState(2) & 0x8000:
            point = wintypes.POINT()
            if self.user.GetCursorPos(ctypes.byref(point)):
                return point.x, point.y
        return None

    def client_center(self, dx=0, dy=0):
        self.require_focus()
        bounds = wintypes.RECT()
        if not self.user.GetClientRect(self.window, ctypes.byref(bounds)):
            raise OSError("Не удалось определить размер окна игры.")
        point = wintypes.POINT(bounds.right // 2 + dx, bounds.bottom // 2 + dy)
        if not (0 <= point.x < bounds.right and 0 <= point.y < bounds.bottom):
            raise TestStopped("Рассчитанная точка курсора вне окна Albion Online.")
        if not self.user.ClientToScreen(self.window, ctypes.byref(point)):
            raise OSError("Не удалось определить положение окна игры.")
        return point.x, point.y

    def steer(self, dx, dy):
        target = self.client_center(dx, dy)
        if target != self.cursor:
            if not self.user.SetCursorPos(*target):
                raise OSError("Не удалось переместить курсор.")
            self.cursor = target
        if not self.held:
            self.require_focus()
            self.send_button(0x0008)  # Right down.
            self.held = True

    def send_button(self, flag):
        event = Input(0, InputData(mouse=MouseInput(dwFlags=flag)))
        if self.user.SendInput(1, ctypes.byref(event), ctypes.sizeof(event)) != 1:
            raise OSError("Windows не приняла событие ПКМ. Проверьте права игры и радара.")

    def release(self):
        if self.held:
            self.send_button(0x0010)  # Right up.
            self.held = False
        self.cursor = None
