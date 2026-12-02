import sys
import os
import re
import time
import threading
import ctypes
import ctypes.wintypes as wt
from datetime import datetime
from pathlib import Path
from typing import Literal
import hid
import wx
import wx._adv
import wx._html
import wx._xml
import wx.richtext as rt


# ---------------------------------------------------------------------------
# 資源路徑解析函數 (支援原本執行與 PyInstaller 打包後的單一 EXE 環境)
# ---------------------------------------------------------------------------
def get_resource_path(relative_path):
    """取得資源檔案的絕對路徑，兼容開發環境與 PyInstaller 打包環境"""
    if hasattr(sys, "_MEIPASS"):
        base_path = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    else:
        base_path = Path(__file__).resolve().parent
    return base_path / relative_path


def extract_version_from_appid(appid: str) -> str:
    """從 AppUserModelID 字串尾端擷取版號"""
    match = re.search(r"(\d+(?:\.\d+)+)$", appid.strip())
    return match.group(1) if match else ""


# ---------------------------------------------------------------------------
# Windows API 定義：讀取 HID Caps 取得 Input / Output / Feature 長度
# ---------------------------------------------------------------------------
class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wt.USHORT),
        ("UsagePage", wt.USHORT),
        ("InputReportByteLength", wt.USHORT),
        ("OutputReportByteLength", wt.USHORT),
        ("FeatureReportByteLength", wt.USHORT),
        ("Reserved", wt.USHORT * 17),
        ("NumberLinkCollectionNodes", wt.USHORT),
        ("NumberInputButtonCaps", wt.USHORT),
        ("NumberInputValueCaps", wt.USHORT),
        ("NumberInputDataIndices", wt.USHORT),
        ("NumberOutputButtonCaps", wt.USHORT),
        ("NumberOutputValueCaps", wt.USHORT),
        ("NumberFeatureButtonCaps", wt.USHORT),
        ("NumberFeatureValueCaps", wt.USHORT),
        ("NumberFeatureDataIndices", wt.USHORT),
    ]


def get_hid_report_lengths(device_path):
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3

    handle = ctypes.windll.kernel32.CreateFileW(
        device_path,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )

    if handle == -1 or handle == 0xFFFFFFFF:
        handle = ctypes.windll.kernel32.CreateFileW(
            device_path,
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )

    if handle == -1 or handle == 0xFFFFFFFF:
        return 0, 0, 0

    preparsed_data = ctypes.c_void_p()
    caps = HIDP_CAPS()
    i_len, o_len, f_len = 0, 0, 0

    try:
        if ctypes.windll.hid.HidD_GetPreparsedData(handle, ctypes.byref(preparsed_data)):
            if ctypes.windll.hid.HidP_GetCaps(preparsed_data, ctypes.byref(caps)) == 0x00110000:
                i_len = caps.InputReportByteLength
                o_len = caps.OutputReportByteLength
                f_len = caps.FeatureReportByteLength
            ctypes.windll.hid.HidD_FreePreparsedData(preparsed_data)
    except Exception:
        pass
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)

    return i_len, o_len, f_len


def win32_get_input_report(device_path, request_bytes, expected_i_len):
    """
    透過 Win32 HidD_GetInputReport 主動發送 Control Pipe Request 索取 Input Report
    """
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3

    path_str = device_path.decode("utf-8", errors="ignore") if isinstance(device_path, bytes) else str(device_path)

    handle = ctypes.windll.kernel32.CreateFileW(
        path_str,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )

    if handle == -1 or handle == 0xFFFFFFFF:
        err_code = ctypes.windll.kernel32.GetLastError()
        return False, f"CreateFileW 開啟失敗 (Win32 Error Code: {err_code})"

    try:
        buf_len = max(len(request_bytes), expected_i_len)
        buffer = ctypes.create_string_buffer(buf_len)

        # 將 request 內容拷貝至 buffer 前段
        ctypes.memmove(buffer, request_bytes, len(request_bytes))

        # 呼叫 HidD_GetInputReport
        success = ctypes.windll.hid.HidD_GetInputReport(handle, buffer, buf_len)

        if success:
            res_bytes = bytes(buffer.raw[:expected_i_len])
            return True, res_bytes
        else:
            err_code = ctypes.windll.kernel32.GetLastError()
            return False, f"HidD_GetInputReport 失敗 (Win32 Error Code: {err_code})"

    except Exception as e:
        return False, f"Win32 API 調用例外: {str(e)}"
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


# ---------------------------------------------------------------------------
# Airoha 黏包串流解析器 (精準規則：僅允許 0x5B 與 0x5B 後接的第一個 0x5D)
# ---------------------------------------------------------------------------
def parse_airoha_stuck_packets(raw_bytes: bytes, extract_valid_response_only: bool = True) -> list[bytes]:
    """
    根據 Airoha USB Data Format 與 RCMD 規格切分封包

    規則：
    1. 0x5B 必為正牌 Response
    2. 只有「緊跟在 0x5B 後面」的第一個 0x5D 才視為合法 Payload
    3. 在 0x5B 前面、或是 0x5B+0x5D 之後出現的 0x5D 皆為 Notification

    :param extract_valid_response_only:
        True  -> 只切出正確回應 (0x5B 以及緊跟在後的單一 0x5D)，給 Get Report 使用
        False -> 只切出多餘通知 (0x5B 前面與第二個之後的 0x5D)，給 Clear 功能使用
    """
    sub_packets: list[bytes] = []
    if len(raw_bytes) < 3:
        return sub_packets

    # 解析 USB Header
    report_id = raw_bytes[0]
    usb_len = raw_bytes[1]
    target_dev = raw_bytes[2]  # 0x00 Local, 0x80 Remote

    # 資料有效範圍：從 Byte 3 開始，長度最大為 usb_len
    data_start = 3
    data_end = min(3 + usb_len, len(raw_bytes))

    cursor = data_start
    found_5b = False
    has_attached_5d = False

    while cursor < data_end - 3:
        if raw_bytes[cursor] == 0x05 and raw_bytes[cursor + 1] in (0x5B, 0x5D):
            rcmd_start = cursor
            type_byte = raw_bytes[cursor + 1]

            # 讀取 2-byte Length 欄位 (代表 RCMD ID + Payload 的長度，Little-Endian)
            if rcmd_start + 4 > data_end:
                break
            payload_and_id_len = int.from_bytes(raw_bytes[rcmd_start + 2 : rcmd_start + 4], byteorder="little")

            # 該 RCMD 區塊總大小 = Channel(1) + Type(1) + Length欄位(2) + ID與Payload長度
            rcmd_total_size = 4 + payload_and_id_len

            if rcmd_start + rcmd_total_size <= data_end:
                # 擷取完整的 RCMD 區塊
                rcmd_block = raw_bytes[rcmd_start : rcmd_start + rcmd_total_size]

                # 重新封裝成符合 Table 4-1 的標準 USB HID 封包格式以供高亮顯示
                # USB Byte 1 (Length) 填入該 RCMD 區塊大小
                full_sub_pkt = bytes([report_id, len(rcmd_block), target_dev]) + rcmd_block

                is_valid = False

                if type_byte == 0x5B:
                    found_5b = True
                    is_valid = True
                elif type_byte == 0x5D:
                    # 只有在已經看到 0x5B 且尚未接過 0x5D 時，這顆 0x5D 才算合法
                    if found_5b and not has_attached_5d:
                        is_valid = True
                        has_attached_5d = True
                    else:
                        is_valid = False

                # 依據調用目的過濾輸出
                if extract_valid_response_only and is_valid:
                    sub_packets.append(full_sub_pkt)
                elif not extract_valid_response_only and not is_valid:
                    sub_packets.append(full_sub_pkt)

                cursor = rcmd_start + rcmd_total_size
            else:
                # 若剩餘位元組不足以構成完整的 RCMD，代表被邊界截斷，停止解析
                break
        else:
            cursor += 1

    return sub_packets


def decode_payload_to_text(payload_bytes: bytes, placeholder: str = "·") -> str:
    """
    將資料欄位 Bytes 轉換為可讀文字：
    僅保留 ASCII 0x20 ~ 0x7E (32 ~ 126) 的可顯示字元；
    其餘數值以 placeholder (預設中點 '·') 標示。
    """
    chars: list[str] = []
    for b in payload_bytes:
        if 0x20 <= b <= 0x7E:
            chars.append(chr(b))
        else:
            chars.append(placeholder)
    return "".join(chars)


# ---------------------------------------------------------------------------
# 全時背景監測 Thread：採用 Callback + wx.CallAfter 實現跨執行緒解耦 (含 Debounce)
# ---------------------------------------------------------------------------
class USBGlobalMonitorThread(threading.Thread):
    def __init__(self, on_usb_changed_cb, on_target_disconnected_cb, debounce_time=0.3):
        super().__init__()
        self.daemon = True
        self.running = True
        self.target_path = None
        self.last_device_paths = set()

        self.on_usb_changed_cb = on_usb_changed_cb
        self.on_target_disconnected_cb = on_target_disconnected_cb

        # Debounce (防突發/防去抖動) 控制參數
        self.debounce_time = debounce_time
        self.pending_paths = None
        self.last_change_time = 0.0

    def set_target_path(self, path):
        self.target_path = path

    def clear_target_path(self):
        self.target_path = None

    def run(self):
        initial_devs = hid.enumerate()
        self.last_device_paths = {d.get("path") for d in initial_devs}

        while self.running:
            time.sleep(0.1)  # 縮短採樣週期以實現精確的 Debounce 計時
            if not self.running:
                break

            current_devs = hid.enumerate()
            current_paths = {d.get("path") for d in current_devs}
            now = time.time()

            # 偵測硬體變動並重置 Debounce 計時器
            if current_paths != self.last_device_paths:
                if self.pending_paths != current_paths:
                    self.pending_paths = current_paths
                    self.last_change_time = now

            # 只有在狀態持續穩定超過 debounce_time 後才正式觸發 Callback
            if self.pending_paths is not None:
                if (now - self.last_change_time) >= self.debounce_time:
                    self.last_device_paths = self.pending_paths
                    self.pending_paths = None
                    if self.on_usb_changed_cb:
                        wx.CallAfter(self.on_usb_changed_cb)  # type: ignore[reportCallIssue]

            # 若當前有連線中的目標裝置，專門檢查該裝置路徑是否因晶片重置失效或消失
            if self.target_path:
                path_still_exists = self.target_path in current_paths
                if not path_still_exists:
                    if self.on_target_disconnected_cb:
                        wx.CallAfter(self.on_target_disconnected_cb)  # type: ignore[reportCallIssue]
                    self.target_path = None  # 避免重複觸發

    def stop(self):
        self.running = False


# ---------------------------------------------------------------------------
# 背景中斷傳輸 (Interrupt IN) 監聽 Thread：持續抓取裝置回傳資料並回報主執行緒
# ---------------------------------------------------------------------------
class USBInterruptReadThread(threading.Thread):
    def __init__(self, dev: hid.device, read_len: int, on_data_received_cb, on_read_error_cb):
        super().__init__()
        self.daemon = True
        self._stop_event = threading.Event()
        self.dev = dev
        self.read_len = max(read_len, 64)
        self.on_data_received_cb = on_data_received_cb
        self.on_read_error_cb = on_read_error_cb

    def stop(self):
        self._stop_event.set()

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def run(self):
        while not self._stop_event.is_set():
            try:
                data = self.dev.read(self.read_len, timeout_ms=50)
                if self._stop_event.is_set():
                    break
                if data:
                    recv_bytes = bytes(data)
                    if self.on_data_received_cb:
                        wx.CallAfter(self.on_data_received_cb, recv_bytes)  # type: ignore[reportCallIssue]
                else:
                    time.sleep(0.01)
            except Exception as e:
                if not self._stop_event.is_set() and self.on_read_error_cb:
                    wx.CallAfter(self.on_read_error_cb, str(e))  # type: ignore[reportCallIssue]
                break


# ---------------------------------------------------------------------------
# GUI 主視窗
# ---------------------------------------------------------------------------
class USBHIDFrame(wx.Frame):
    ALLOWED_NAV_KEYS = {
        wx.WXK_BACK,
        wx.WXK_DELETE,
        wx.WXK_LEFT,
        wx.WXK_RIGHT,
        wx.WXK_UP,
        wx.WXK_DOWN,
        wx.WXK_HOME,
        wx.WXK_END,
    }

    def __init__(self, app_version: str = ""):
        base_title = "USB HID Tool"
        window_title = f"{base_title} {app_version}".strip() if app_version else base_title
        super().__init__(None, title=window_title, size=wx.Size(840, 720))

        self.dev: hid.device | None = None
        self.connected_path = None
        self.monitor_thread: USBGlobalMonitorThread | None = None
        self.interrupt_thread: USBInterruptReadThread | None = None
        self.device_info_list: list[dict] = []
        self.cmd_list: list[tuple[str, str]] = []  # [(cmd_name, hex_str), ...]
        self.stop_requested = False  # 控制 Run All 中止標記

        # 動態 Report 長度紀錄 (由 HIDP_CAPS 決定)
        self.dev_caps_i_len = 0
        self.dev_caps_o_len = 0
        self.dev_caps_f_len = 0

        self.initUI()
        self.start_global_monitor()

    # ---------------------------------------------------------------------------
    # TextCtrl 輸入字元過濾器 (純數字 0-9 / 十六進位 HEX)
    # ---------------------------------------------------------------------------
    def bind_digits_only(self, ctrl: wx.TextCtrl):
        """限制 TextCtrl 僅能輸入十進位數字 0-9（同時過濾貼上的非數字字元）"""

        def on_char(event: wx.KeyEvent):
            key = event.GetKeyCode()
            if key in self.ALLOWED_NAV_KEYS or event.ControlDown() or event.AltDown():
                event.Skip()
                return
            if ord("0") <= key <= ord("9"):
                event.Skip()
                return
            # 擋掉 '-'、'.'、空白及所有非 0-9 字元

        def on_text(event: wx.CommandEvent):
            val = ctrl.GetValue()
            cleaned = re.sub(r"[^0-9]", "", val)
            if cleaned != val:
                pos = ctrl.GetInsertionPoint()
                ctrl.ChangeValue(cleaned)
                ctrl.SetInsertionPoint(min(pos, len(cleaned)))
            event.Skip()

        ctrl.Bind(wx.EVT_CHAR, on_char)
        ctrl.Bind(wx.EVT_TEXT, on_text)

    def bind_hex_only(self, ctrl: wx.TextCtrl, allow_space: bool = False):
        """限制 TextCtrl 僅能輸入十六進位字元 0-9, A-F, a-f（可選擇是否允許空白/換行分隔）"""
        pattern = r"[^0-9A-Fa-f\s]" if allow_space else r"[^0-9A-Fa-f]"

        def on_char(event: wx.KeyEvent):
            key = event.GetKeyCode()
            if key in self.ALLOWED_NAV_KEYS or event.ControlDown() or event.AltDown():
                event.Skip()
                return
            if allow_space and key in (wx.WXK_SPACE, wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
                event.Skip()
                return
            if (ord("0") <= key <= ord("9")) or (ord("A") <= key <= ord("F")) or (ord("a") <= key <= ord("f")):
                event.Skip()
                return
            # 擋掉所有非十六進位字元

        def on_text(event: wx.CommandEvent):
            val = ctrl.GetValue()
            cleaned = re.sub(pattern, "", val)
            if cleaned != val:
                pos = ctrl.GetInsertionPoint()
                ctrl.ChangeValue(cleaned)
                ctrl.SetInsertionPoint(min(pos, len(cleaned)))
            event.Skip()

        ctrl.Bind(wx.EVT_CHAR, on_char)
        ctrl.Bind(wx.EVT_TEXT, on_text)

    def initUI(self):
        """建立主視窗面板與區塊化佈局"""
        main_panel = wx.Panel(self)
        main_sizer = wx.BoxSizer(wx.VERTICAL)

        # 依功能區塊獨立構建 UI 元件
        main_sizer.Add(self._build_device_section(main_panel), 0, wx.EXPAND | wx.ALL, 5)
        main_sizer.Add(self._build_cmd_section(main_panel), 0, wx.EXPAND | wx.ALL, 5)
        main_sizer.Add(self._build_data_section(main_panel), 0, wx.EXPAND | wx.ALL, 5)
        main_sizer.Add(self._build_action_section(main_panel), 0, wx.EXPAND | wx.ALL, 5)
        main_sizer.Add(self._build_log_section(main_panel), 1, wx.EXPAND | wx.ALL, 5)

        main_panel.SetSizer(main_sizer)

        # 視窗關閉事件綁定
        self.Bind(wx.EVT_CLOSE, self.on_close)

        # 初始化連線狀態控制 (停用未連線的組件)
        self.update_ui_state()

        # 啟動時自動掃描一次裝置
        self.refresh_devices()

    # ---------------------------------------------------------------------------
    # UI 區塊建構子與事件綁定
    # ---------------------------------------------------------------------------
    def _build_device_section(self, parent):
        """1. 裝置選擇與連線控制區塊"""
        sizer = wx.BoxSizer(wx.HORIZONTAL)

        self.refresh_btn = wx.Button(parent, label="Refresh")
        self.refresh_btn.Bind(wx.EVT_BUTTON, self.on_btn_refresh)

        self.device_combo = wx.ComboBox(parent, style=wx.CB_READONLY)

        self.connect_btn = wx.Button(parent, label="Connect")
        self.connect_btn.Bind(wx.EVT_BUTTON, self.on_btn_connect)

        sizer.Add(self.refresh_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        sizer.Add(self.device_combo, 1, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        sizer.Add(self.connect_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        return sizer

    def _build_cmd_section(self, parent):
        """2. 命令清單載入、自動批次執行與 4 個 CheckBox 選擇區塊"""
        v_sizer = wx.BoxSizer(wx.VERTICAL)

        # 第一排：檔案載入與 Run/Stop 按鈕
        r1_sizer = wx.BoxSizer(wx.HORIZONTAL)

        self.load_cmd_btn = wx.Button(parent, label="Load CMD List")
        self.load_cmd_btn.Bind(wx.EVT_BUTTON, self.on_btn_load_cmd)

        self.cmd_combo = wx.ComboBox(parent, style=wx.CB_READONLY)
        self.cmd_combo.Append("-- 請先載入命令清單 --")
        self.cmd_combo.SetSelection(0)
        self.cmd_combo.Bind(wx.EVT_COMBOBOX, self.on_cmd_selected)
        self.cmd_combo.Enable(False)

        self.run_one_btn = wx.Button(parent, label="Run One", size=wx.Size(70, -1))
        self.run_one_btn.Bind(wx.EVT_BUTTON, self.on_btn_run_one)
        self.run_one_btn.Enable(False)

        self.run_all_btn = wx.Button(parent, label="Run All", size=wx.Size(70, -1))
        self.run_all_btn.Bind(wx.EVT_BUTTON, self.on_btn_run_all)
        self.run_all_btn.Enable(False)

        self.stop_run_btn = wx.Button(parent, label="Stop", size=wx.Size(70, -1))
        self.stop_run_btn.Bind(wx.EVT_BUTTON, self.on_btn_stop_run)
        self.stop_run_btn.Enable(False)

        r1_sizer.Add(self.load_cmd_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r1_sizer.Add(self.cmd_combo, 1, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r1_sizer.Add(self.run_one_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r1_sizer.Add(self.run_all_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r1_sizer.Add(self.stop_run_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        # 第二排：Run One / Run All 執行項目勾選框 (CheckBoxes)
        r2_sizer = wx.BoxSizer(wx.HORIZONTAL)
        lbl_batch = wx.StaticText(parent, label="批次執行項目：")

        self.chk_set_feature = wx.CheckBox(parent, label="Set Feature")
        self.chk_get_feature = wx.CheckBox(parent, label="Get Feature")
        self.chk_set_report = wx.CheckBox(parent, label="Set Report")
        self.chk_get_report = wx.CheckBox(parent, label="Get Report")

        action_delay_label = wx.StaticText(parent, label="執行項目間隔時間 (ms)：")
        self.action_delay_input = wx.TextCtrl(parent, value="100", size=wx.Size(50, -1))
        self.action_delay_input.SetMaxLength(5)
        self.bind_digits_only(self.action_delay_input)

        r2_sizer.Add(lbl_batch, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.chk_set_feature, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.chk_get_feature, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.chk_set_report, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.chk_get_report, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(action_delay_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.action_delay_input, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        # 第三排：中斷傳輸提示說明與背景監聽切換按鈕
        r3_sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.interrupt_hint = wx.StaticText(
            parent,
            label="提醒：若USB裝置不支援控制傳輸(Control Transfer)，請改用中斷傳輸(Interrupt Transfer)來抓取資料",
        )
        self.interrupt_btn = wx.Button(parent, label="開始監聽 USB HID 中斷傳輸")
        self.interrupt_btn.Bind(wx.EVT_BUTTON, self.on_btn_toggle_interrupt)
        self.interrupt_btn.Enable(False)

        r3_sizer.Add(self.interrupt_hint, 1, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r3_sizer.Add(self.interrupt_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        v_sizer.Add(r1_sizer, 0, wx.EXPAND)
        v_sizer.Add(r2_sizer, 0, wx.EXPAND)
        v_sizer.Add(r3_sizer, 0, wx.EXPAND)
        return v_sizer

    def _build_data_section(self, parent):
        """3. HEX 資料輸入與 Report ID 自動轉置設定區塊"""
        sizer = wx.BoxSizer(wx.VERTICAL)

        self.input_label = wx.StaticText(parent, label="HEX 資料輸入 (未滿長度自動補 0x00，超過則阻擋)")
        sizer.Add(self.input_label, 0, wx.ALL, 5)

        self.hex_input = wx.TextCtrl(parent, style=wx.TE_MULTILINE | wx.TE_BESTWRAP, size=wx.Size(-1, 36))
        self.hex_input.SetHint("例如: 00 01 02 03 或 06 06 00 05 5A 02 00 23 2F")
        self.bind_hex_only(self.hex_input, allow_space=True)
        sizer.Add(self.hex_input, 0, wx.EXPAND | wx.ALL, 5)

        convert_sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.chk_auto_convert = wx.CheckBox(parent, label="啟用 Get Report 封包自動轉換 Report ID:")
        self.chk_auto_convert.SetValue(True)
        self.chk_auto_convert.Bind(wx.EVT_CHECKBOX, self.on_convert_toggled)

        convert_label = wx.StaticText(parent, label="0x")
        self.get_report_id_input = wx.TextCtrl(parent, value="07", size=wx.Size(25, -1))
        self.get_report_id_input.SetMaxLength(2)
        self.bind_hex_only(self.get_report_id_input, allow_space=False)

        self.chk_clear_airoha = wx.CheckBox(parent, label="清除 Airoha 系統類通知封包(Airoha IC 建議勾選)")
        self.chk_clear_airoha.SetValue(True)

        convert_sizer.Add(self.chk_auto_convert, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        convert_sizer.Add(convert_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 2)
        convert_sizer.Add(self.get_report_id_input, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        convert_sizer.AddSpacer(15)
        convert_sizer.Add(self.chk_clear_airoha, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        sizer.Add(convert_sizer, 0, wx.EXPAND | wx.ALL, 2)
        return sizer

    def _build_action_section(self, parent):
        """4. Set/Get Feature 及 Set/Get Report 獨立操作按鈕區塊 (4個按鈕)"""
        sizer = wx.BoxSizer(wx.HORIZONTAL)

        self.set_feature_btn = wx.Button(parent, label="Set Feature")
        self.set_feature_btn.Bind(wx.EVT_BUTTON, self.on_btn_set_feature)

        self.get_feature_btn = wx.Button(parent, label="Get Feature")
        self.get_feature_btn.Bind(wx.EVT_BUTTON, self.on_btn_get_feature)

        self.set_report_btn = wx.Button(parent, label="Set Report")
        self.set_report_btn.Bind(wx.EVT_BUTTON, self.on_btn_set_report)

        self.get_report_btn = wx.Button(parent, label="Get Report")
        self.get_report_btn.Bind(wx.EVT_BUTTON, self.on_btn_get_report)

        for btn in [self.set_feature_btn, self.get_feature_btn, self.set_report_btn, self.get_report_btn]:
            sizer.Add(btn, 1, wx.ALL, 5)

        return sizer

    def _build_log_section(self, parent):
        """5. 通訊日誌顯示與匯出控制區塊"""
        sizer = wx.BoxSizer(wx.VERTICAL)

        # 第一排：三個 CheckBox 開關
        r1_sizer = wx.BoxSizer(wx.HORIZONTAL)

        self.chk_enable_highlight = wx.CheckBox(parent, label="啟用封包高亮設定")
        self.chk_enable_highlight.SetValue(True)  # 預設開啟
        self.chk_enable_highlight.Bind(wx.EVT_CHECKBOX, self.on_highlight_toggled)

        self.chk_big_endian = wx.CheckBox(parent, label="長度欄位大小數值為 Big-Endian 排列")
        self.chk_big_endian.SetValue(False)  # 預設 Little-Endian

        self.chk_decode_ascii = wx.CheckBox(parent, label="轉換資料欄位數值為文字(非 ASCII 可列印字元則以中點 · 替代)")
        self.chk_decode_ascii.SetValue(False)  # 預設關閉

        r1_sizer.Add(self.chk_enable_highlight, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r1_sizer.AddSpacer(15)
        r1_sizer.Add(self.chk_big_endian, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r1_sizer.AddSpacer(15)
        r1_sizer.Add(self.chk_decode_ascii, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        # 第二排：偏移量與長度的參數輸入框
        r2_sizer = wx.BoxSizer(wx.HORIZONTAL)

        lbl_len_offset = wx.StaticText(parent, label="長度欄位偏移 (Offset)：")
        self.txt_len_offset = wx.TextCtrl(parent, value="1", size=wx.Size(25, -1))
        self.txt_len_offset.SetMaxLength(2)
        self.bind_digits_only(self.txt_len_offset)

        lbl_len_length = wx.StaticText(parent, label="長度欄位大小 (Bytes)：")
        self.txt_len_length = wx.TextCtrl(parent, value="1", size=wx.Size(25, -1))
        self.txt_len_length.SetMaxLength(2)
        self.bind_digits_only(self.txt_len_length)

        lbl_payload_offset = wx.StaticText(parent, label="資料欄位偏移 (Offset)：")
        self.txt_payload_offset = wx.TextCtrl(parent, value="3", size=wx.Size(25, -1))
        self.txt_payload_offset.SetMaxLength(2)
        self.bind_digits_only(self.txt_payload_offset)

        r2_sizer.Add(lbl_len_offset, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.txt_len_offset, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.AddSpacer(10)

        r2_sizer.Add(lbl_len_length, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.txt_len_length, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.AddSpacer(10)

        r2_sizer.Add(lbl_payload_offset, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r2_sizer.Add(self.txt_payload_offset, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        # 第三排：封包高亮設定快速鍵按鈕
        r3_sizer = wx.BoxSizer(wx.HORIZONTAL)

        lbl_highlight_shortcut = wx.StaticText(parent, label="高亮設定快速鍵：")
        r3_sizer.Add(lbl_highlight_shortcut, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        self.apply_airoha_usb_btn = wx.Button(parent, label="Airoha USB")
        self.apply_airoha_usb_btn.Bind(wx.EVT_BUTTON, self.on_btn_apply_airoha_usb)

        self.apply_airoha_race_btn = wx.Button(parent, label="Airoha RACE")
        self.apply_airoha_race_btn.Bind(wx.EVT_BUTTON, self.on_btn_apply_airoha_race)

        self.apply_valkyrie_t3_btn = wx.Button(parent, label="Valkyrie T3")
        self.apply_valkyrie_t3_btn.Bind(wx.EVT_BUTTON, self.on_btn_apply_valkyrie_t3)

        r3_sizer.Add(self.apply_airoha_usb_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r3_sizer.Add(self.apply_airoha_race_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r3_sizer.Add(self.apply_valkyrie_t3_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        # 第四排：Log 標題與 Clear / Save 按鈕
        r4_sizer = wx.BoxSizer(wx.HORIZONTAL)

        lbl_log = wx.StaticText(parent, label="輸出日誌：")
        r4_sizer.Add(lbl_log, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r4_sizer.AddStretchSpacer(1)

        self.clear_log_btn = wx.Button(parent, label="Clear Log")
        self.clear_log_btn.Bind(wx.EVT_BUTTON, self.on_btn_clear_log)

        self.save_log_btn = wx.Button(parent, label="Save Log")
        self.save_log_btn.Bind(wx.EVT_BUTTON, self.on_btn_save_log)

        r4_sizer.Add(self.clear_log_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)
        r4_sizer.Add(self.save_log_btn, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        # 組裝主 Sizer
        sizer.Add(r1_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 2)
        sizer.Add(r2_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 2)
        sizer.Add(r3_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 2)
        sizer.Add(r4_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 2)

        # Log 文字顯示區域 (RichTextCtrl)
        self.log_text = rt.RichTextCtrl(parent, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.HSCROLL)

        font = wx.Font(10, wx.FONTFAMILY_TELETYPE, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL)
        font.SetFaceName("Consolas")  # 設定字型為等寬字型
        self.log_text.SetFont(font)

        # 直接對 RichTextCtrl 設定 Margins
        self.log_text.SetMargins(1, 1)

        sizer.Add(self.log_text, 1, wx.EXPAND | wx.ALL, 5)
        return sizer

    # ---------------------------------------------------------------------------
    # 按鈕與控制項事件處理
    # ---------------------------------------------------------------------------
    def on_btn_refresh(self, event):
        self.refresh_devices()

    def on_btn_connect(self, event):
        self.toggle_connect()

    def on_btn_load_cmd(self, event):
        self.load_cmd_file()

    def on_btn_run_one(self, event):
        self.run_one()

    def on_btn_run_all(self, event):
        self.run_all()

    def on_btn_stop_run(self, event):
        self.stop_run_all()

    def on_btn_toggle_interrupt(self, event):
        if self.interrupt_thread is not None and self.interrupt_thread.is_alive():
            self.stop_interrupt_monitor(log_msg=True, reopen_dev=True)
        else:
            self.start_interrupt_monitor()

    def on_btn_set_feature(self, event):
        self.set_feature(clear_airoha=True)

    def on_btn_get_feature(self, event):
        self.get_feature(clear_airoha=False)

    def on_btn_set_report(self, event):
        self.set_report(clear_airoha=True)

    def on_btn_get_report(self, event):
        self.get_report(clear_airoha=False)

    def on_btn_apply_airoha_usb(self, event):
        self.txt_len_offset.SetValue("1")
        self.txt_len_length.SetValue("1")
        self.txt_payload_offset.SetValue("3")

    def on_btn_apply_airoha_race(self, event):
        self.txt_len_offset.SetValue("5")
        self.txt_len_length.SetValue("2")
        self.txt_payload_offset.SetValue("7")

    def on_btn_apply_valkyrie_t3(self, event):
        self.txt_len_offset.SetValue("6")
        self.txt_len_length.SetValue("1")
        self.txt_payload_offset.SetValue("9")

    def on_btn_clear_log(self, event):
        self.clear_log()

    def on_btn_save_log(self, event):
        self.save_log()

    def on_convert_toggled(self, event):
        """根據「自動Report ID轉換」勾選狀態連動決定輸入框是否可用"""
        is_chk = self.chk_auto_convert.IsChecked() and self.chk_auto_convert.IsEnabled()
        self.get_report_id_input.Enable(is_chk)

    def on_highlight_toggled(self, event):
        """封包資料結構參數 (偏移/大小/Big-Endian) 維持獨立可調，不與高亮開關強制連動"""
        event.Skip()

    # ---------------------------------------------------------------------------
    # 背景中斷傳輸 (Interrupt IN) 監聽控制
    # ---------------------------------------------------------------------------
    def _reopen_hid_device_handle(self) -> bool:
        """關閉現有 hid.device handle 並於同一個 connected_path 重新開啟"""
        if not self.connected_path:
            return False

        try:
            if self.dev is not None:
                try:
                    self.dev.close()
                except Exception:
                    pass
                self.dev = None

            new_dev = hid.device()
            new_dev.open_path(self.connected_path)
            new_dev.set_nonblocking(True)
            self.dev = new_dev

            if self.monitor_thread:
                self.monitor_thread.set_target_path(self.connected_path)
            return True
        except Exception as e:
            self.log(f"[警告] 重新開啟 HID 裝置連線失敗: {str(e)}")
            self.dev = None
            return False

    def start_interrupt_monitor(self):
        if self.connected_path is None:
            wx.MessageBox("請先連接 USB HID 裝置！", "警告", wx.OK | wx.ICON_WARNING, self)
            return

        if self.interrupt_thread is not None and self.interrupt_thread.is_alive():
            return

        # 若先前停止時已關閉 handle 或 handle 尚未建立，重新開啟乾淨的 hid.device handle
        if self.dev is None and not self._reopen_hid_device_handle():
            wx.MessageBox("無法重新開啟 USB HID 裝置進行中斷監聽！", "錯誤", wx.OK | wx.ICON_ERROR, self)
            return

        assert self.dev is not None
        read_len = self.dev_caps_i_len if self.dev_caps_i_len > 0 else 64
        self.interrupt_thread = USBInterruptReadThread(
            dev=self.dev,
            read_len=read_len,
            on_data_received_cb=self._on_interrupt_data_received,
            on_read_error_cb=self._on_interrupt_read_error,
        )
        self.interrupt_thread.start()
        self.interrupt_btn.SetLabel("停止監聽 USB HID 中斷傳輸")
        self.log(f"[Interrupt IN] 開始監聽 USB HID 中斷傳輸 (緩衝區長度: {read_len} Bytes)...")

    def stop_interrupt_monitor(self, log_msg: bool = False, reopen_dev: bool = False):
        thread = self.interrupt_thread
        self.interrupt_thread = None

        if thread is not None:
            thread.stop()
            if thread.is_alive() and threading.current_thread() is not thread:
                thread.join(timeout=0.5)

        # 停止背景 read 執行緒後關閉舊 handle，避免後續重啟時共用卡住/異常的 read 狀態
        if reopen_dev and self.connected_path is not None:
            self._reopen_hid_device_handle()
        elif not reopen_dev and self.dev is not None:
            try:
                self.dev.close()
            except Exception:
                pass
            self.dev = None

        if hasattr(self, "interrupt_btn") and self.interrupt_btn:
            self.interrupt_btn.SetLabel("開始監聽 USB HID 中斷傳輸")

        if log_msg:
            self.log("[Interrupt IN] 已停止監聽 USB HID 中斷傳輸。")

    def _on_interrupt_data_received(self, recv_bytes: bytes):
        if self.interrupt_thread is None or self.interrupt_thread.is_stopped():
            return
        title = f"[RX] Interrupt IN 接收資料 (長度: {len(recv_bytes)} Bytes):"
        self.log_payload(title, recv_bytes, len(recv_bytes), direction="<-")

    def _on_interrupt_read_error(self, err_msg: str):
        if self.interrupt_thread is None or self.interrupt_thread.is_stopped():
            return
        self.stop_interrupt_monitor(log_msg=False, reopen_dev=True)
        self.log(f"[錯誤] Interrupt IN 監聽發生例外: {err_msg}")

    # ---------------------------------------------------------------------------
    # 全時背景監測管理 (CallAfter 核心)
    # ---------------------------------------------------------------------------
    def start_global_monitor(self):
        self.monitor_thread = USBGlobalMonitorThread(
            on_usb_changed_cb=self.on_usb_changed, on_target_disconnected_cb=self.handle_unexpected_disconnect
        )
        self.monitor_thread.start()

    def on_usb_changed(self):
        if self.dev is None:
            self.log("[系統] 偵測到 USB 裝置變更，自動更新選單...")
            self.refresh_devices()

    def handle_unexpected_disconnect(self):
        if self.dev is None and self.connected_path is None:
            return

        self.stop_requested = True  # 若正在 Run All 亦一併中斷
        self.stop_interrupt_monitor(log_msg=False, reopen_dev=False)

        if self.monitor_thread:
            self.monitor_thread.clear_target_path()

        try:
            if self.dev:
                self.dev.close()
        except Exception:
            pass

        self.dev = None
        self.connected_path = None
        self.dev_caps_i_len = 0
        self.dev_caps_o_len = 0
        self.dev_caps_f_len = 0

        # 重置 UI 按鈕狀態
        self.connect_btn.SetLabel("Connect")
        self.device_combo.Enable(True)
        self.refresh_btn.Enable(True)

        self.input_label.SetLabel("HEX 資料輸入 (未滿長度自動補 0x00，超過則阻擋)")
        self.update_ui_state()

        self.log("[系統] 警告: 當前連線的 USB 裝置已被拔除或內部重置，已自動中斷連線！")
        wx.MessageBox(
            "偵測到 USB 裝置已被拔除或重置，系統已自動斷開連線！", "裝置狀態提示", wx.OK | wx.ICON_WARNING, self
        )

    # ---------------------------------------------------------------------------
    # 日誌寫入封裝 (核心底層與上層 API)
    # ---------------------------------------------------------------------------
    def _write_log_entry(self, write_func):
        """
        統一處理 RichTextCtrl 的日誌寫入流程：
        1. 強制將游標移至最末端 (防止滑鼠選取文字後寫入位置錯亂)
        2. 執行寫入邏輯
        3. 自動捲動視窗至最新一行
        """
        self.log_text.SetInsertionPointEnd()
        write_func()
        self.log_text.ShowPosition(self.log_text.GetLastPosition())

    def log(self, message):
        """輸出標準日誌 (預設黑色)"""

        def _do_write():
            timestamp = datetime.now().strftime("[%H:%M:%S.%f]")[:-3] + "]"
            self.log_text.BeginTextColour(wx.BLACK)
            if "\n" in message:
                lines = message.split("\n")
                formatted_message = f"{timestamp} {lines[0]}"
                for line in lines[1:]:
                    formatted_message += f"\n{timestamp} {line}"
                self.log_text.WriteText(formatted_message + "\n")
            else:
                self.log_text.WriteText(f"{timestamp} {message}\n")
            self.log_text.EndTextColour()

        self._write_log_entry(_do_write)

    def log_payload(self, prefix_title, raw_bytes, total_caps_len, direction="->"):
        """
        將收發的 HEX 封包寫入 Log (支援高亮、單色模式與資料欄位轉文字)
        """

        def _do_write():
            timestamp = datetime.now().strftime("[%H:%M:%S.%f]")[:-3] + "]"

            # 確保第一行的格式與第二行的箭頭完全平行對齊
            self.log_text.BeginTextColour(wx.BLACK)
            self.log_text.WriteText(f"{timestamp} {prefix_title}\n")
            self.log_text.WriteText(f"{timestamp} [{direction}] ")

            try:
                len_offset = int(self.txt_len_offset.GetValue().strip())
                len_length = int(self.txt_len_length.GetValue().strip())
                payload_offset = int(self.txt_payload_offset.GetValue().strip())
                is_big_endian = self.chk_big_endian.IsChecked()
            except ValueError:
                len_offset, len_length, payload_offset, is_big_endian = 1, 1, 3, False

            # 解析長度欄位數值
            payload_len = 0
            if len_length > 0 and len(raw_bytes) >= (len_offset + len_length) and len_offset >= 0:
                len_bytes = raw_bytes[len_offset : len_offset + len_length]
                byte_order: Literal["big", "little"] = "big" if is_big_endian else "little"
                payload_len = int.from_bytes(len_bytes, byte_order)

            len_start_idx = len_offset
            len_end_idx = len_start_idx + len_length
            payload_start_idx = payload_offset
            payload_end_idx = payload_start_idx + payload_len

            # ------------------------------------------------------------------
            # 情境 A：未啟用高亮 -> 直接輸出單色 HEX 字串
            # ------------------------------------------------------------------
            if not self.chk_enable_highlight.IsChecked():
                hex_str = raw_bytes.hex(" ").upper()
                self.log_text.WriteText(hex_str + "\n")
            else:
                # --------------------------------------------------------------
                # 情境 B：啟用高亮 -> 進行 Length Field (紅) 與 Payload (藍) 解析輸出
                # --------------------------------------------------------------
                chunks: list[tuple[wx.Colour, str]] = []
                current_color: wx.Colour = wx.BLACK
                current_str = ""

                total_bytes = len(raw_bytes)
                for i, b in enumerate(raw_bytes):
                    # 如果是最後一個 Byte，就不加尾巴的空格，省下 1~2 個字元寬度！
                    hex_str = f"{b:02X}" if i == total_bytes - 1 else f"{b:02X} "

                    if len_start_idx <= i < len_end_idx:
                        color = wx.RED
                    elif payload_start_idx <= i < payload_end_idx:
                        color = wx.BLUE
                    else:
                        color = wx.BLACK

                    if color != current_color:
                        if current_str:
                            chunks.append((current_color, current_str))
                        current_color = color
                        current_str = hex_str
                    else:
                        current_str += hex_str

                if current_str:
                    chunks.append((current_color, current_str))

                # 批次寫入顏色區塊
                for color, text in chunks:
                    if color is not None:
                        self.log_text.BeginTextColour(color)
                        self.log_text.WriteText(text)
                        self.log_text.EndTextColour()

                self.log_text.WriteText("\n")

            # ------------------------------------------------------------------
            # 情境 C：若勾選「轉換資料欄位數值為文字」-> 輸出解析後文字
            # ------------------------------------------------------------------
            if self.chk_decode_ascii.IsChecked() and payload_len > 0 and payload_start_idx >= 0:
                payload_slice = raw_bytes[payload_start_idx : min(payload_end_idx, len(raw_bytes))]
                decoded_text = decode_payload_to_text(payload_slice)
                self.log_text.BeginTextColour(wx.BLUE)
                self.log_text.WriteText(f"{timestamp} [ASCII] {decoded_text}\n")
                self.log_text.EndTextColour()

            self.log_text.BeginTextColour(wx.BLACK)

        self._write_log_entry(_do_write)

    def clear_log(self):
        self.log_text.Clear()

    def save_log(self):
        log_content = self.log_text.GetValue()
        if not log_content.strip():
            wx.MessageBox("目前沒有任何 Log 紀錄可供儲存！", "提示", wx.OK | wx.ICON_INFORMATION, self)
            return

        vid_pid_prefix = "Disconnected"
        if self.dev and self.device_info_list:
            idx = self.device_combo.GetSelection()
            if 0 <= idx < len(self.device_info_list):
                dev_info = self.device_info_list[idx]
                vid = dev_info.get("vendor_id", 0)
                pid = dev_info.get("product_id", 0)
                vid_pid_prefix = f"{vid:04X}_{pid:04X}"

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_filename = f"{vid_pid_prefix}_log_{timestamp}.txt"

        with wx.FileDialog(
            self,
            "儲存 Log 紀錄",
            defaultFile=default_filename,
            wildcard="Text Files (*.txt)|*.txt|Log Files (*.log)|*.log|All Files (*)|*",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        ) as file_dialog:
            if file_dialog.ShowModal() == wx.ID_CANCEL:
                return
            file_path = file_dialog.GetPath()

        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(log_content)
            self.log(f"[系統] Log 已成功匯出至: {file_path}")
            wx.MessageBox("Log 紀錄已成功儲存！", "成功", wx.OK | wx.ICON_INFORMATION, self)
        except Exception as e:
            wx.MessageBox(f"儲存檔案失敗:\n{e}", "錯誤", wx.OK | wx.ICON_ERROR, self)

    def update_ui_state(self, preserve_checkboxes=False):
        """根據連線狀態、裝置 CAPS 長度與 CMD 列表，動態控制按鈕與 CheckBox 開關與勾選狀態"""
        is_connected = self.dev is not None
        has_commands = len(self.cmd_list) > 0

        self.load_cmd_btn.Enable(is_connected)
        self.action_delay_input.Enable(is_connected)
        self.interrupt_btn.Enable(is_connected)

        if not is_connected:
            if self.interrupt_thread is not None:
                self.stop_interrupt_monitor(log_msg=False, reopen_dev=False)
            self.interrupt_btn.SetLabel("開始監聽 USB HID 中斷傳輸")

            self.run_one_btn.Enable(False)
            self.run_all_btn.Enable(False)
            self.stop_run_btn.Enable(False)
            self.set_feature_btn.Enable(False)
            self.get_feature_btn.Enable(False)
            self.set_report_btn.Enable(False)
            self.get_report_btn.Enable(False)

            for chk in [self.chk_set_feature, self.chk_get_feature, self.chk_set_report, self.chk_get_report]:
                chk.SetValue(False)
                chk.Enable(False)

            # 未連線時 convert_layout 停用
            self.chk_auto_convert.SetValue(False)
            self.chk_auto_convert.Enable(False)
            self.get_report_id_input.Enable(False)
            self.chk_clear_airoha.Enable(False)
            return

        has_f = self.dev_caps_f_len > 0
        has_o = self.dev_caps_o_len > 0
        has_i = self.dev_caps_i_len > 0

        # Set / Get Feature (對應 F)
        self.set_feature_btn.Enable(has_f)
        self.get_feature_btn.Enable(has_f)
        self.chk_set_feature.Enable(has_f)
        self.chk_get_feature.Enable(has_f)

        # Set Report (對應 O)
        self.set_report_btn.Enable(has_o)
        self.chk_set_report.Enable(has_o)

        # Get Report (對應 I)
        self.get_report_btn.Enable(has_i)
        self.chk_get_report.Enable(has_i)

        # 只有在 preserve_checkboxes=False 時才重新設定勾選狀態
        if not preserve_checkboxes:
            self.chk_set_feature.SetValue(has_f)
            self.chk_get_feature.SetValue(has_f)
            self.chk_set_report.SetValue(has_o)
            self.chk_get_report.SetValue(has_i)

        can_convert = has_o and has_i
        self.chk_auto_convert.Enable(can_convert)
        if not preserve_checkboxes:
            self.chk_auto_convert.SetValue(can_convert)

        self.get_report_id_input.Enable(can_convert and self.chk_auto_convert.IsChecked())

        # 連線狀態下啟用 Airoha 清除 CheckBox
        self.chk_clear_airoha.Enable(True)

        any_valid_caps = has_f or has_o or has_i
        self.run_one_btn.Enable(any_valid_caps)
        self.run_all_btn.Enable(any_valid_caps and has_commands)

    @staticmethod
    def _parse_and_validate_cmd_line(line: str) -> tuple[bool, str, tuple[str, str] | None]:
        """
        驗證單行命令格式是否符合 [Name],[Command]：
        - 整行須以 '[' 開頭、']' 結尾，且僅含一組 '],[' 分隔
        - Name：不可為空白，且須為 ASCII 可列印字元 (0x20 ~ 0x7E)
        - Command：不可為空白，僅允許 HEX (0-9, A-F, a-f) 與空白字元，且移除空白後字元數為偶數
        """
        if not (line.startswith("[") and line.endswith("]")):
            return False, "整行必須以 '[' 開頭並以 ']' 結尾（檢查括號或同一行是否有多組命令）", None

        inner = line[1:-1]
        if "],[" not in inner:
            return False, "缺少合法的 '],[' 分隔符", None

        parts = inner.split("],[")
        if len(parts) != 2:
            return False, f"偵測到 {len(parts) - 1} 組 '],[' 分隔符（每行僅允許一組 [Name],[Command]）", None

        cmd_name = parts[0].strip()
        cmd_hex_raw = parts[1].strip()

        if not cmd_name:
            return False, "Name 不可為空白", None

        if not all(0x20 <= ord(ch) <= 0x7E for ch in cmd_name):
            invalid_name_chars = sorted({ch for ch in cmd_name if not (0x20 <= ord(ch) <= 0x7E)})
            return False, f"Name 包含非 ASCII 可列印字元: {invalid_name_chars}", None

        if not cmd_hex_raw:
            return False, "Command 不可為空白", None

        # Command 只能包含 HEX 字元與空白字元
        if not re.fullmatch(r"[0-9A-Fa-f\s]+", cmd_hex_raw):
            invalid_cmd_chars = sorted({ch for ch in cmd_hex_raw if not re.fullmatch(r"[0-9A-Fa-f\s]", ch)})
            return (
                False,
                f"Command 只能包含 HEX 與空白字元，發現非法字元: {', '.join(repr(c) for c in invalid_cmd_chars)}",
                None,
            )

        compact_hex = re.sub(r"\s+", "", cmd_hex_raw)
        if not compact_hex:
            return False, "Command 不可全為空白", None

        if len(compact_hex) % 2 != 0:
            return False, f"Command HEX 字元數 ({len(compact_hex)}) 為奇數，無法組成完整 Bytes", None

        formatted_hex = " ".join(compact_hex[i : i + 2].upper() for i in range(0, len(compact_hex), 2))
        return True, "", (cmd_name, formatted_hex)

    def load_cmd_file(self):
        with wx.FileDialog(
            self,
            "開啟命令清單檔案",
            wildcard="Text Files (*.txt)|*.txt|All Files (*)|*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as file_dialog:
            if file_dialog.ShowModal() == wx.ID_CANCEL:
                return
            file_path = file_dialog.GetPath()

        cmd_filename = Path(file_path).name

        try:
            self.cmd_list.clear()
            self.cmd_combo.Clear()
            self.cmd_combo.Append(f"-- 請選擇命令 -- <{cmd_filename}>")

            valid_count = 0
            error_entries: list[tuple[int, str, str]] = []

            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                for line_no, raw_line in enumerate(f, 1):
                    line = raw_line.strip()
                    if not line:
                        continue

                    is_valid, reason, parsed = self._parse_and_validate_cmd_line(line)
                    if is_valid and parsed is not None:
                        cmd_name, formatted_hex = parsed
                        self.cmd_list.append((cmd_name, formatted_hex))
                        self.cmd_combo.Append(f"#{valid_count + 1} {cmd_name}")
                        valid_count += 1
                    else:
                        error_entries.append((line_no, reason, line))

            self.cmd_combo.SetSelection(0)
            self.log(
                f"[命令載入] 完成解析「{cmd_filename}」：合法命令 {valid_count} 筆，錯誤行數 {len(error_entries)} 行。"
            )

            for line_no, reason, raw_preview in error_entries:
                preview = raw_preview if len(raw_preview) <= 120 else raw_preview[:117] + "..."
                self.log(f"[命令格式錯誤] 第 {line_no} 行：{reason}")

            if valid_count > 0:
                self.cmd_combo.Enable(True)
            else:
                self.cmd_combo.Enable(False)

            self.update_ui_state(preserve_checkboxes=True)

            if error_entries:
                summary_lines = [f"第 {line_no} 行：{reason}" for line_no, reason, _ in error_entries[:10]]
                if len(error_entries) > 10:
                    summary_lines.append(f"... 其餘 {len(error_entries) - 10} 筆錯誤詳情請見輸出日誌。")
                dialog_title = "命令載入完成 (含格式錯誤)" if valid_count > 0 else "命令載入失敗"
                dialog_icon = wx.ICON_WARNING if valid_count > 0 else wx.ICON_ERROR
                wx.MessageBox(
                    f"共發現 {len(error_entries)} 行格式錯誤（已載入 {valid_count} 筆合法命令）：\n\n"
                    + "\n".join(summary_lines),
                    dialog_title,
                    wx.OK | dialog_icon,
                    self,
                )
            elif valid_count == 0:
                wx.MessageBox(
                    "檔案為空或僅包含空白行，未解析到任何符合 [Name],[Command] 格式的命令！",
                    "警告",
                    wx.OK | wx.ICON_WARNING,
                    self,
                )

        except Exception as e:
            self.cmd_combo.Enable(False)
            self.log(f"[錯誤] 載入命令清單檔案失敗: {str(e)}")
            wx.MessageBox(f"讀取檔案失敗:\n{e}", "錯誤", wx.OK | wx.ICON_ERROR, self)

    def on_cmd_selected(self, event):
        index = self.cmd_combo.GetSelection()
        cmd_index = index - 1
        if 0 <= cmd_index < len(self.cmd_list):
            _, hex_str = self.cmd_list[cmd_index]
            self.hex_input.SetValue(hex_str)

    def stop_run_all(self):
        if not self.stop_requested:
            self.stop_requested = True
            self.stop_run_btn.Enable(False)
            self.log("[Run All] 收到使用者中斷請求，等待當前命令完成後將自動停止...")

    def _safe_delay(self, delay_sec):
        start_time = time.time()
        while (time.time() - start_time) < delay_sec:
            wx.Yield()
            time.sleep(0.005)

    def _get_selected_batch_actions(self):
        """
        根據使用者勾選的 CheckBox 取得要執行的動作清單：
        關鍵邏輯：Set 類動作傳入 clear_airoha=True (發送前先幫管道淨空)；
        Get 類動作傳入 clear_airoha=False (嚴禁在讀取回應前清理，避免吞掉回應！)。
        """
        actions = []
        if self.chk_set_feature.IsChecked() and self.chk_set_feature.IsEnabled():
            actions.append(("Set Feature", lambda: self.set_feature(clear_airoha=True)))
        if self.chk_get_feature.IsChecked() and self.chk_get_feature.IsEnabled():
            actions.append(("Get Feature", lambda: self.get_feature(clear_airoha=False)))
        if self.chk_set_report.IsChecked() and self.chk_set_report.IsEnabled():
            actions.append(("Set Report", lambda: self.set_report(clear_airoha=True)))
        if self.chk_get_report.IsChecked() and self.chk_get_report.IsEnabled():
            actions.append(("Get Report", lambda: self.get_report(clear_airoha=False)))
        return actions

    # ---------------------------------------------------------------------------
    # Airoha 背景清道夫 (只清理非屬合法的通知類 0x5D)
    # ---------------------------------------------------------------------------
    def _clear_airoha_extra_packets_if_needed(self):
        """
        若勾選「清除 Airoha 系統類通知封包」，發送 0x07 索取。
        利用 extract_valid_response_only=False 切出「不合法的 0x5D」並進行清理。
        如果包含合法回應，清完穿插的廢包後停止清理。
        """
        if not self.chk_clear_airoha.IsChecked() or not self.connected_path or self.dev_caps_i_len <= 0:
            return

        try:
            req = bytearray(self.dev_caps_i_len)
            req[0] = 0x07

            max_attempts = 100
            attempt = 0
            total_sub_cleared = 0

            while attempt < max_attempts and self.connected_path:
                attempt += 1
                success, res = win32_get_input_report(self.connected_path, bytes(req), self.dev_caps_i_len)

                if not success or not isinstance(res, bytes) or len(res) == 0:
                    break

                # 若整包扣除 Report ID 後全為 0，代表緩衝區已淨空
                if len(res) > 1 and all(b == 0 for b in res[1:]):
                    break

                # 提取無效的多餘通知封包 (0x5B 前面的 0x5D，以及 0x5B+0x5D 之後的多餘 0x5D)
                invalid_sub_packets = parse_airoha_stuck_packets(res, extract_valid_response_only=False)

                if not invalid_sub_packets:
                    # 如果已經沒有任何不合法的通知封包，停止清理
                    break

                for sub_pkt in invalid_sub_packets:
                    total_sub_cleared += 1
                    self.log_payload(
                        f"[Airoha Clear] 自動清除 Airoha 系統類通知封包 #{total_sub_cleared}:",
                        sub_pkt,
                        len(sub_pkt),
                        direction="<-",
                    )

                # 檢查當前包內是否含有 0x5B；若有，說明剩下的資料包含有效回應，清除無效 0x5D 後立刻退出！
                has_response = any(res[i] == 0x05 and res[i + 1] == 0x5B for i in range(len(res) - 1))
                if has_response:
                    break

                wx.Yield()
                time.sleep(0.01)

        except Exception as e:
            self.log(f"[警告] 清除 Airoha 系統類通知封包過程發生例外: {str(e)}")

    def run_one(self):
        if not self.dev:
            return

        actions = self._get_selected_batch_actions()
        if not actions:
            wx.MessageBox(
                "請至少勾選一個要執行的項目 (Set/Get Feature/Report)！", "未選擇項目", wx.OK | wx.ICON_WARNING, self
            )
            return

        try:
            delay_ms = int(self.action_delay_input.GetValue().strip())
            if delay_ms < 0:
                raise ValueError
            delay_sec = delay_ms / 1000.0
        except ValueError:
            wx.MessageBox("請輸入有效的延遲時間 (0 或正整數毫秒)！", "輸入錯誤", wx.OK | wx.ICON_WARNING, self)
            return

        # 鎖定 UI 按鈕
        self.run_one_btn.Enable(False)
        self.run_all_btn.Enable(False)
        self.set_feature_btn.Enable(False)
        self.get_feature_btn.Enable(False)
        self.set_report_btn.Enable(False)
        self.get_report_btn.Enable(False)

        try:
            self.log("==========================================")
            self._clear_airoha_extra_packets_if_needed()

            self.log(f"[Run One] 開始執行單組命令 (包含 {len(actions)} 個勾選項，delay={delay_ms}ms)...")
            self.log("==========================================")

            for i, (act_name, act_func) in enumerate(actions):
                act_func()
                wx.Yield()

                # 動作之間與動作完成後皆執行延遲
                if delay_sec > 0:
                    self._safe_delay(delay_sec)

            self.log("==========================================")
            self.log("[Run One] 單組命令測試完成！")
            self.log("==========================================")

        finally:
            self.update_ui_state(preserve_checkboxes=True)

    def run_all(self):
        if not self.dev or not self.cmd_list:
            return

        actions = self._get_selected_batch_actions()
        if not actions:
            wx.MessageBox(
                "請至少勾選一個要執行的項目 (Set/Get Feature/Report)！", "未選擇項目", wx.OK | wx.ICON_WARNING, self
            )
            return

        try:
            delay_ms = int(self.action_delay_input.GetValue().strip())
            if delay_ms < 0:
                raise ValueError
            delay_sec = delay_ms / 1000.0
        except ValueError:
            wx.MessageBox("請輸入有效的延遲時間 (0 或正整數毫秒)！", "輸入錯誤", wx.OK | wx.ICON_WARNING, self)
            return

        self.stop_requested = False
        self.log("==========================================")
        # 整個 Run All 開始前統一清除一次
        self._clear_airoha_extra_packets_if_needed()

        self.log(f"[Run All] 開始執行批次測試，共 {len(self.cmd_list)} 項命令 (間隔 delay={delay_ms}ms)...")
        self.log("==========================================")

        self.run_one_btn.Enable(False)
        self.run_all_btn.Enable(False)
        self.stop_run_btn.Enable(True)
        self.set_feature_btn.Enable(False)
        self.get_feature_btn.Enable(False)
        self.set_report_btn.Enable(False)
        self.get_report_btn.Enable(False)

        total = len(self.cmd_list)
        executed_count = 0

        try:
            for idx, (name, hex_str) in enumerate(self.cmd_list, 1):
                if not self.dev:
                    break

                self.log(f">>> [{idx}/{total}] 執行命令: {name} (delay={delay_ms}ms)")

                self.cmd_combo.SetSelection(idx)
                self.hex_input.SetValue(hex_str)
                wx.Yield()

                for act_name, act_func in actions:
                    if self.stop_requested or not self.dev:
                        break

                    act_func()
                    wx.Yield()

                    if delay_sec > 0:
                        self._safe_delay(delay_sec)

                executed_count += 1

                if self.stop_requested or not self.dev:
                    self.log("==========================================")
                    self.log(f"[Run All] 已依照請求完成第 {idx} 項命令後安全停止！")
                    break
        finally:
            self.stop_requested = False
            self.stop_run_btn.Enable(False)
            self.update_ui_state(preserve_checkboxes=True)

        self.log("==========================================")
        if self.stop_requested:
            self.log(f"[Run All] 批次命令已手動中斷！(共完成 {executed_count}/{total} 項命令)")
        else:
            self.log(f"[Run All] 批次命令測試完成！(共執行 {total} 項命令)")
        self.log("==========================================")

    def refresh_devices(self):
        self.device_combo.Clear()
        raw_list = hid.enumerate()

        if not raw_list:
            self.device_combo.Append("未找到任何 HID 裝置")
            self.device_combo.SetSelection(0)
            self.log("[系統] 未偵測到任何 USB HID 裝置。")
            return

        # 1. Mask 過濾 Unknown 裝置
        self.device_info_list = []
        for dev in raw_list:
            prod = dev.get("product_string")
            mfg = dev.get("manufacturer_string")

            # 若無名稱字串或全是空白，則視為 Unknown 裝置予以 Mask
            if not prod and not mfg:
                continue

            self.device_info_list.append(dev)

        if not self.device_info_list:
            self.device_combo.Append("未找到具名的 HID 裝置 (已過濾 Unknown)")
            self.device_combo.SetSelection(0)
            self.log("[系統] 掃描完成，但所有裝置皆為 Unknown 並已自動過濾。")
            return

        # 2. 依 VID -> PID -> Product String 排序
        self.device_info_list.sort(
            key=lambda d: (
                d.get("vendor_id", 0),
                d.get("product_id", 0),
                (d.get("product_string") or "").lower(),
            )
        )

        # 3. 填入 ComboBox 介面
        for dev in self.device_info_list:
            vid = f"{dev['vendor_id']:04X}"
            pid = f"{dev['product_id']:04X}"
            mfg = dev.get("manufacturer_string") or "Unknown"
            prod = dev.get("product_string") or "Unknown"

            path = dev.get("path")
            if isinstance(path, bytes):
                path_str = path.decode("utf-8", errors="ignore")
            else:
                path_str = str(path)

            i_len, o_len, f_len = get_hid_report_lengths(path_str)
            display_str = f"[{vid}, {pid}] (I={i_len}, O={o_len}, F={f_len}) | {prod} ({mfg})"
            self.device_combo.Append(display_str)

        self.device_combo.SetSelection(0)
        masked_count = len(raw_list) - len(self.device_info_list)
        self.log(
            f"[系統] 掃描完成：共 {len(self.device_info_list)} 個有效 HID 裝置 (已排序，已自動遮罩 {masked_count} 個 Unknown 裝置)。"
        )

    def toggle_connect(self):
        if self.dev is None:
            idx = self.device_combo.GetSelection()
            if idx < 0 or not self.device_info_list:
                wx.MessageBox("請先選擇有效的 USB 裝置！", "警告", wx.OK | wx.ICON_WARNING, self)
                return

            target_dev = self.device_info_list[idx]
            try:
                path = target_dev["path"]
                path_str = path.decode("utf-8", errors="ignore") if isinstance(path, bytes) else str(path)

                i_len, o_len, f_len = get_hid_report_lengths(path_str)

                # 若三個 Report 長度皆為 0，則拒絕連線
                if i_len == 0 and o_len == 0 and f_len == 0:
                    self.log("[錯誤] 拒絕連線：該裝置宣告之 Input/Output/Feature 長度皆為 0！")
                    wx.MessageBox(
                        "該裝置宣告之 Input/Output/Feature 長度皆為 0，無法進行傳輸！",
                        "拒絕連線",
                        wx.OK | wx.ICON_WARNING,
                        self,
                    )
                    return

                self.dev_caps_i_len = i_len
                self.dev_caps_o_len = o_len
                self.dev_caps_f_len = f_len

                self.dev = hid.device()
                self.dev.open_path(path)
                self.dev.set_nonblocking(True)
                self.connected_path = path

                # 通知監控 Thread 當前連線的裝置路徑
                if self.monitor_thread:
                    self.monitor_thread.set_target_path(self.connected_path)

                self.log(f"[連線] 成功連接至: VID={target_dev['vendor_id']:04X}&PID={target_dev['product_id']:04X}")
                self.log(f"[連線] 裝置預設封包長度 -> Input={i_len}, Output={o_len}, Feature={f_len}")

                self.input_label.SetLabel(f"HEX 資料長度上限 (Bytes) -> Input={i_len}, Output={o_len}, Feature={f_len}")

                self.connect_btn.SetLabel("Disconnect")
                self.device_combo.Enable(False)
                self.refresh_btn.Enable(False)

            except Exception as e:
                self.log(f"[錯誤] 連接失敗: {str(e)}")
                wx.MessageBox(f"無法連接至該裝置:\n{e}", "錯誤", wx.OK | wx.ICON_ERROR, self)
                self.dev = None
                self.connected_path = None
                self.dev_caps_i_len = 0
                self.dev_caps_o_len = 0
                self.dev_caps_f_len = 0
        else:
            self.stop_interrupt_monitor(log_msg=False, reopen_dev=False)

            if self.monitor_thread:
                self.monitor_thread.clear_target_path()

            try:
                if self.dev:
                    self.dev.close()
            except Exception:
                pass
            self.dev = None
            self.connected_path = None
            self.dev_caps_i_len = 0
            self.dev_caps_o_len = 0
            self.dev_caps_f_len = 0
            self.log("[連線] 已中斷裝置連接。")
            self.connect_btn.SetLabel("Connect")
            self.device_combo.Enable(True)
            self.refresh_btn.Enable(True)
            self.input_label.SetLabel("HEX 資料輸入 (未滿長度自動補 0x00，超過則阻擋)")

        self.update_ui_state()

    # ---------------------------------------------------------------------------
    # 解析並驗證傳送的封包 (長度超過直接阻擋，未滿則自動補 0x00)
    # ---------------------------------------------------------------------------
    def _prepare_payload(self, target_len, override_report_id=None):
        if target_len <= 0:
            raise ValueError("該裝置不支援此 Report 類型 (宣告長度為 0 Bytes)！")

        raw_text = re.sub(r"\s+", "", self.hex_input.GetValue())

        if not raw_text:
            raise ValueError("HEX 輸入欄位為空，請填入有效資料！")

        try:
            parsed_bytes = bytearray(bytes.fromhex(raw_text))
        except ValueError:
            raise ValueError("請輸入有效的 HEX 字串（例如：00 01 02 ...）！")

        if override_report_id is not None and len(parsed_bytes) > 0:
            parsed_bytes[0] = override_report_id

        # 若超過裝置預設長度：嚴格阻擋並丟出例外，拒絕發送無效/不完整封包
        if len(parsed_bytes) > target_len:
            raise ValueError(
                f"輸入資料長度 ({len(parsed_bytes)} Bytes) 已超過裝置預設長度 ({target_len} Bytes)！\n"
                f"為維護 Protocol 完整性，拒絕自動裁切並停止發送。"
            )

        # 若未滿預設長度：自動向後補 0x00 填滿至裝置預設長度
        padded_bytes = bytes(parsed_bytes).ljust(target_len, b"\x00")
        return padded_bytes

    def set_feature(self, clear_airoha=True):
        if not self.dev:
            return

        try:
            if clear_airoha:
                self._clear_airoha_extra_packets_if_needed()

            payload = self._prepare_payload(self.dev_caps_f_len)
            report_id = payload[0]

            bytes_written = self.dev.send_feature_report(payload)
            if bytes_written > 0:
                title = f"[TX] Set Feature 傳送成功 (Report ID: 0x{report_id:02X}, 長度: {bytes_written}/{self.dev_caps_f_len} Bytes):"
                self.log_payload(title, payload, self.dev_caps_f_len, direction="->")
            else:
                self.log("[錯誤] Set Feature 傳送失敗。")

        except Exception as e:
            self.log(f"[錯誤] Set Feature 操作失敗: {str(e)}")
            if "write" in str(e).lower() or "device" in str(e).lower():
                self.handle_unexpected_disconnect()
            else:
                wx.MessageBox(str(e), "長度驗證失敗", wx.OK | wx.ICON_WARNING, self)

    def get_feature(self, clear_airoha=False):
        if not self.dev:
            return

        try:
            if clear_airoha:
                self._clear_airoha_extra_packets_if_needed()

            payload = self._prepare_payload(self.dev_caps_f_len)
            report_id = payload[0]

            target_len = self.dev_caps_f_len
            response = self.dev.get_feature_report(report_id, target_len)

            if response:
                recv_bytes = bytes(response)
                title = f"[RX] Get Feature 接收成功 (Report ID: 0x{report_id:02X}, 長度: {len(recv_bytes)}/{self.dev_caps_f_len} Bytes):"
                self.log_payload(title, recv_bytes, self.dev_caps_f_len, direction="<-")
            else:
                self.log(f"[警告] 未收到來自裝置的 Get Feature 回應 (Report ID: 0x{report_id:02X})。")

        except Exception as e:
            self.log(f"[錯誤] Get Feature 操作失敗: {str(e)}")
            if "read" in str(e).lower() or "device" in str(e).lower():
                self.handle_unexpected_disconnect()
            else:
                wx.MessageBox(str(e), "長度驗證失敗", wx.OK | wx.ICON_WARNING, self)

    def set_report(self, clear_airoha=True):
        if not self.dev:
            return

        try:
            if clear_airoha:
                self._clear_airoha_extra_packets_if_needed()

            payload = self._prepare_payload(self.dev_caps_o_len)
            report_id = payload[0]

            bytes_written = self.dev.write(payload)
            if bytes_written > 0:
                title = f"[TX] Set Report 傳送成功 (Report ID: 0x{report_id:02X}, 長度: {bytes_written}/{self.dev_caps_o_len} Bytes):"
                self.log_payload(title, payload, self.dev_caps_o_len, direction="->")
            else:
                self.log("[錯誤] Set Report 傳送失敗。")

        except Exception as e:
            self.log(f"[錯誤] Set Report 操作失敗: {str(e)}")
            if "write" in str(e).lower() or "device" in str(e).lower():
                self.handle_unexpected_disconnect()
            else:
                wx.MessageBox(str(e), "長度驗證失敗", wx.OK | wx.ICON_WARNING, self)

    def get_report(self, clear_airoha=False):
        if not self.connected_path:
            return

        try:
            if clear_airoha:
                self._clear_airoha_extra_packets_if_needed()

            target_report_id = None

            if self.chk_auto_convert.IsChecked() and self.chk_auto_convert.IsEnabled():
                id_hex_str = self.get_report_id_input.GetValue().strip()
                if not id_hex_str:
                    wx.MessageBox(
                        "「自動 Report ID 轉換」已啟用，請在 Report ID 輸入框填寫數值（不可留空）！",
                        "輸入錯誤",
                        wx.OK | wx.ICON_WARNING,
                        self,
                    )
                    return
                try:
                    target_report_id = int(id_hex_str, 16)
                except ValueError:
                    wx.MessageBox(
                        f"無效的 Report ID HEX 數值: '{id_hex_str}'，請輸入 HEX 格式（例如 07 或 08）！",
                        "輸入錯誤",
                        wx.OK | wx.ICON_WARNING,
                        self,
                    )
                    return

            request_bytes = self._prepare_payload(self.dev_caps_i_len, override_report_id=target_report_id)
            report_id = request_bytes[0]

            success, res = win32_get_input_report(self.connected_path, request_bytes, self.dev_caps_i_len)

            if success:
                # 告訴靜態分析器此時 res 必為 bytes
                assert isinstance(res, bytes)
                recv_bytes = res
                ret_report_id = recv_bytes[0] if len(recv_bytes) > 0 else 0x00

                # 檢查收到的原始資料中是否包含 0x5B (正牌 Response)
                has_5b_response = any(
                    recv_bytes[i] == 0x05 and recv_bytes[i + 1] == 0x5B for i in range(len(recv_bytes) - 1)
                )

                # 只有勾選清除 Airoha 系統類通知封包時才進行切開與狀態判斷
                if self.chk_clear_airoha.IsChecked():
                    # 如果整包完全沒有 0x5B，且包含 0x5D 通知，代表這是一次「斷線/無回應」的錯誤狀態
                    if not has_5b_response and any(
                        recv_bytes[i] == 0x05 and recv_bytes[i + 1] == 0x5D for i in range(len(recv_bytes) - 1)
                    ):
                        self.log("[警告] 未收到代表正確回應的 0x5B 封包！請檢查目標裝置是否已進入睡眠或斷線。")

                    valid_sub_packets = parse_airoha_stuck_packets(recv_bytes, extract_valid_response_only=True)
                    if valid_sub_packets:
                        for idx, sub_pkt in enumerate(valid_sub_packets, 1):
                            sub_type = sub_pkt[4] if len(sub_pkt) > 4 else 0x00
                            title = f"[RX] Get Report 回應 RACE 封包(已剖析) #{idx} (RACE Type: 0x{sub_type:02X}, 長度: {len(sub_pkt)} Bytes):"
                            self.log_payload(title, sub_pkt, len(sub_pkt), direction="<-")
                    else:
                        title = f"[RX] Get Report 接收成功 (Request ID: 0x{report_id:02X}, Response ID: 0x{ret_report_id:02X}, 長度: {len(recv_bytes)}/{self.dev_caps_i_len} Bytes):"
                        self.log_payload(title, recv_bytes, self.dev_caps_i_len, direction="<-")
                else:
                    title = f"[RX] Get Report 接收成功 (Request ID: 0x{report_id:02X}, Response ID: 0x{ret_report_id:02X}, 長度: {len(recv_bytes)}/{self.dev_caps_i_len} Bytes):"
                    self.log_payload(title, recv_bytes, self.dev_caps_i_len, direction="<-")

            else:
                # 正確列出 Win32 API 傳回的具體 Error Message / Code
                self.log(f"[錯誤] Get Report 失敗: {res}")

        except Exception as e:
            self.log(f"[錯誤] Get Report 操作失敗: {str(e)}")
            if "device" in str(e).lower() or "handle" in str(e).lower():
                self.handle_unexpected_disconnect()
            else:
                wx.MessageBox(str(e), "長度驗證失敗", wx.OK | wx.ICON_WARNING, self)

    def on_close(self, event):
        self.stop_interrupt_monitor(log_msg=False, reopen_dev=False)

        if self.monitor_thread:
            self.monitor_thread.stop()

        if self.dev:
            try:
                self.dev.close()
            except Exception:
                pass
        self.Destroy()


# ---------------------------------------------------------------------------
# 主程式進入點
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    myappid = "neilxia.usbhidtool.wx.1.2.6"
    app_version = extract_version_from_appid(myappid)

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)
    except Exception:
        pass

    app = wx.App(False)
    frame = USBHIDFrame(app_version=app_version)

    icon_path = get_resource_path("usb_hid_tool.ico")
    if icon_path.exists():
        icon = wx.Icon(str(icon_path), wx.BITMAP_TYPE_ICO)
        frame.SetIcon(icon)

    frame.Show()
    app.MainLoop()
