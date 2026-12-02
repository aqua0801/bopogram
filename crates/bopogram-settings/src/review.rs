//! The typing-log review window (`review_store.rs` holds the records).
//! Opened from the settings window, or on its own with
//! `bopogram-settings.exe --review <userdata folder>`.
//!
//! Keys while the text box is not focused: A approve, C approve without the
//! context, R reject, U back to pending, ← → previous and next.

use windows::core::{w, PCWSTR, PWSTR};
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    CreateFontW, GetSysColor, GetSysColorBrush, SetBkColor, SetTextColor, CLEARTYPE_QUALITY, COLOR_BTNFACE,
    DEFAULT_CHARSET, HDC, HFONT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::Controls::Dialogs::{
    GetSaveFileNameW, OFN_NOCHANGEDIR, OFN_OVERWRITEPROMPT, OFN_PATHMUSTEXIST, OPENFILENAMEW,
};
use windows::Win32::UI::HiDpi::GetDpiForSystem;
use windows::Win32::UI::Input::KeyboardAndMouse::{EnableWindow, GetFocus, GetKeyState, SetFocus, VK_CONTROL, VK_MENU};
use windows::Win32::UI::WindowsAndMessaging::{
    AdjustWindowRectEx, CreateWindowExW, DefWindowProcW, DestroyWindow, FindWindowW, GetAncestor,
    GetDlgCtrlID, GetWindowLongPtrW, GetWindowRect, LoadCursorW, MessageBoxW, PostQuitMessage,
    RegisterClassW, SendMessageW, SetForegroundWindow, SetWindowLongPtrW, SetWindowTextW, ShowWindow,
    CW_USEDEFAULT, GA_ROOT, GWLP_USERDATA, IDC_ARROW, IDYES, MB_DEFBUTTON2, MB_ICONINFORMATION,
    MB_ICONWARNING, MB_OK, MB_YESNO, MSG, SW_SHOW, WINDOW_EX_STYLE, WM_CLOSE, WM_COMMAND,
    WM_CTLCOLORSTATIC, WM_DESTROY, WM_KEYDOWN, WM_SETFONT, WNDCLASSW, WS_CAPTION, WS_MINIMIZEBOX,
    WS_OVERLAPPED, WS_SYSMENU, WS_TABSTOP, WS_VSCROLL,
};

use crate::review_store::{
    mark_changes, pending_view, Store, APPROVED, APPROVED_NO_CONTEXT, EXPORT_NAME, FILTERS, PENDING, REJECTED,
};
use crate::{item, ui_font, wide, Builder, ID_CANCEL};

const CLASS_NAME: PCWSTR = w!("BopogramReview");
const TITLE: &str = "打字紀錄審核";

/// Client area in pixels at 96 DPI.
const WIDTH: i32 = 900;
const HEIGHT: i32 = 600;

const ID_FILTER: i32 = 10;
const ID_COUNTER: i32 = 11;
const ID_TOTALS: i32 = 12;
const ID_CONTEXT: i32 = 20;
const ID_TEXT: i32 = 21;
const ID_FIRST: i32 = 22;
const ID_ITEMS: i32 = 23;
const ID_INFO: i32 = 24;
const ID_CAPTION: i32 = 25;
const ID_PREVIOUS: i32 = 30;
const ID_NEXT: i32 = 31;
const ID_APPROVE: i32 = 32;
const ID_APPROVE_NO_CONTEXT: i32 = 33;
const ID_REJECT: i32 = 34;
const ID_UNDO: i32 = 35;
const ID_NEEDLE: i32 = 40;
const ID_REJECT_ALL: i32 = 41;
const ID_EXPORT: i32 = 42;
const ID_CLEAN: i32 = 43;

// Styles and messages of static, edit and combo box controls (winuser.h).
const SS_NOPREFIX: u32 = 0x80;
const SS_EDITCONTROL: u32 = 0x2000;
const WS_EX_CLIENTEDGE: u32 = 0x200;
const ES_MULTILINE: u32 = 0x4;
const ES_AUTOHSCROLL: u32 = 0x80;
const ES_READONLY: u32 = 0x800;
const CBS_DROPDOWNLIST: u32 = 0x3;
const CB_ADDSTRING: u32 = 0x143;
const CB_GETCURSEL: u32 = 0x147;
const CB_SETCURSEL: u32 = 0x14E;
const CBN_SELCHANGE: u32 = 1;

/// Grey for captions and the context, red for an engine choice that was changed.
const GREY: u32 = 0x0066_6666;
const RED: u32 = 0x0000_00B0;

struct Window {
    store: Store,
    /// The settings window, disabled while this one is open; none when run on its own.
    owner: Option<HWND>,
    ids: Vec<i64>,
    pos: usize,
    /// The engine's choice differs from what was committed.
    changed: bool,
    big: HFONT,
}

fn set_text(window: HWND, id: i32, text: &str) {
    if let Some(control) = item(window, id) {
        unsafe {
            let _ = SetWindowTextW(control, PCWSTR(wide(text).as_ptr()));
        }
    }
}

fn text_of(window: HWND, id: i32) -> String {
    use windows::Win32::UI::WindowsAndMessaging::{GetWindowTextLengthW, GetWindowTextW};
    let Some(control) = item(window, id) else { return String::new() };
    unsafe {
        let len = GetWindowTextLengthW(control).max(0) as usize;
        let mut buf = vec![0u16; len + 1];
        let got = GetWindowTextW(control, &mut buf).max(0) as usize;
        String::from_utf16_lossy(&buf[..got]).trim().to_owned()
    }
}

fn send(window: HWND, id: i32, msg: u32, wparam: usize, lparam: isize) -> isize {
    item(window, id).map_or(-1, |control| unsafe {
        SendMessageW(control, msg, Some(WPARAM(wparam)), Some(LPARAM(lparam))).0
    })
}

fn message_box(owner: HWND, text: &str, style: windows::Win32::UI::WindowsAndMessaging::MESSAGEBOX_STYLE) -> bool {
    unsafe { MessageBoxW(Some(owner), PCWSTR(wide(text).as_ptr()), PCWSTR(wide(TITLE).as_ptr()), style) == IDYES }
}

fn warn(owner: HWND, text: &str) {
    message_box(owner, text, MB_OK | MB_ICONWARNING);
}

fn notice(owner: HWND, text: &str) {
    message_box(owner, text, MB_OK | MB_ICONINFORMATION);
}

fn confirm(owner: HWND, text: &str) -> bool {
    message_box(owner, text, MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2)
}

impl Window {
    fn filter(&self, window: HWND) -> usize {
        usize::try_from(send(window, ID_FILTER, CB_GETCURSEL, 0, 0)).unwrap_or(0)
    }

    fn refresh(&mut self, window: HWND, keep_pos: bool) {
        match self.store.ids(self.filter(window)) {
            Ok(ids) => self.ids = ids,
            Err(err) => warn(window, &format!("讀不到審核資料：{err}")),
        }
        self.pos = if keep_pos { self.pos.min(self.ids.len().saturating_sub(1)) } else { 0 };
        self.show(window);
    }

    fn show(&mut self, window: HWND) {
        if let Ok(s) = self.store.stats() {
            let totals = format!("待審 {}　核准 {}　拒絕 {}", s.pending, s.approved + s.approved_no_context, s.rejected);
            set_text(window, ID_TOTALS, &totals);
        }
        let record = self.ids.get(self.pos).map(|&id| self.store.get(id));
        let Some(Ok(rec)) = record else {
            set_text(window, ID_COUNTER, "沒有紀錄");
            for id in [ID_CONTEXT, ID_TEXT, ID_FIRST, ID_ITEMS, ID_INFO] {
                set_text(window, id, "");
            }
            self.changed = false;
            return;
        };
        set_text(window, ID_COUNTER, &format!("第 {} / {} 筆", self.pos + 1, self.ids.len()));
        set_text(window, ID_CONTEXT, if rec.context.is_empty() { "（無）" } else { &rec.context });
        set_text(window, ID_TEXT, &mark_changes(&rec.first, &rec.text));
        self.changed = rec.first != rec.text;
        set_text(window, ID_FIRST, &rec.first);
        let items: Vec<&str> = rec.items.iter().map(|i| i.strip_prefix('=').unwrap_or(i)).collect();
        set_text(window, ID_ITEMS, &items.join(" "));
        let status = match rec.status.as_str() {
            APPROVED => "已核准（含上文）",
            APPROVED_NO_CONTEXT => "已核准（不含上文）",
            REJECTED => "已拒絕",
            _ => "待審",
        };
        let auto = if rec.auto { "　自動送出" } else { "" };
        set_text(window, ID_INFO, &format!("狀態：{status}　出現 {} 次　{}{auto}", rec.count, rec.t));
    }

    fn decide(&mut self, window: HWND, status: &str) {
        let Some(&id) = self.ids.get(self.pos) else { return };
        if let Err(err) = self.store.decide(id, status) {
            warn(window, &format!("沒有存下：{err}"));
            return;
        }
        // In a pending view the decided record leaves the list, so the next one moves up.
        if pending_view(self.filter(window)) && status != PENDING {
            self.refresh(window, true);
        } else {
            self.step(window, 1);
        }
    }

    fn step(&mut self, window: HWND, delta: isize) {
        if !self.ids.is_empty() {
            self.pos = self.pos.saturating_add_signed(delta).min(self.ids.len() - 1);
        }
        self.show(window);
    }

    fn reject_all(&mut self, window: HWND) {
        let needle = text_of(window, ID_NEEDLE);
        if needle.is_empty() || !confirm(window, &format!("拒絕所有包含「{needle}」的紀錄？\n（包含已核准的）")) {
            return;
        }
        match self.store.reject_containing(&needle) {
            Ok(n) => notice(window, &format!("已拒絕 {n} 筆")),
            Err(err) => warn(window, &format!("沒有變更：{err}")),
        }
        set_text(window, ID_NEEDLE, "");
        self.refresh(window, true);
    }

    fn export(&mut self, window: HWND) {
        let pending = self.store.stats().map_or(0, |s| s.pending);
        if pending > 0 && !confirm(window, &format!("還有 {pending} 筆待審，它們不會被匯出。繼續？")) {
            return;
        }
        let Some(path) = save_as(window, &self.store.userdata) else { return };
        match self.store.export(&path) {
            Ok(n) => notice(window, &format!("已匯出 {n} 筆核准的紀錄到\n{}", path.display())),
            Err(err) => warn(window, &format!("無法匯出：{err}")),
        }
    }

    fn clean(&mut self, window: HWND) {
        let question = "刪除引擎的原始紀錄檔內容，並永久刪除已拒絕的紀錄？\n（待審與已核准的紀錄會保留在審核資料庫）";
        if !confirm(window, question) {
            return;
        }
        let done = self.store.clear_raw_log().and_then(|()| self.store.delete_rejected().map_err(|e| e.to_string()));
        match done {
            Ok(n) => notice(window, &format!("原始紀錄檔已清空，刪除了 {n} 筆已拒絕的紀錄")),
            Err(err) => warn(window, &format!("沒有完成：{err}")),
        }
        self.refresh(window, false);
    }

    fn command(&mut self, window: HWND, id: i32, code: u32) {
        match (id, code) {
            (ID_FILTER, CBN_SELCHANGE) => {
                self.refresh(window, false);
                // Back to the window, so that the keys decide again.
                unsafe {
                    let _ = SetFocus(Some(window));
                }
            }
            (ID_FILTER, _) => {}
            (ID_PREVIOUS, _) => self.step(window, -1),
            (ID_NEXT, _) => self.step(window, 1),
            (ID_APPROVE, _) => self.decide(window, APPROVED),
            (ID_APPROVE_NO_CONTEXT, _) => self.decide(window, APPROVED_NO_CONTEXT),
            (ID_REJECT, _) => self.decide(window, REJECTED),
            (ID_UNDO, _) => self.decide(window, PENDING),
            (ID_REJECT_ALL, _) => self.reject_all(window),
            (ID_EXPORT, _) => self.export(window),
            (ID_CLEAN, _) => self.clean(window),
            (ID_CANCEL, _) => close(window, self.owner),
            _ => {}
        }
    }

    /// Colors of the read-only texts.
    fn color(&self, id: i32, dc: HDC) -> Option<LRESULT> {
        let color = match id {
            ID_CAPTION | ID_CONTEXT | ID_INFO => GREY,
            ID_FIRST if self.changed => RED,
            ID_FIRST => GREY,
            _ => return None,
        };
        unsafe {
            SetTextColor(dc, COLORREF(color));
            SetBkColor(dc, COLORREF(GetSysColor(COLOR_BTNFACE)));
            Some(LRESULT(GetSysColorBrush(COLOR_BTNFACE).0 as isize))
        }
    }
}

/// Where to export; starts in the userdata folder with the default name.
fn save_as(owner: HWND, folder: &std::path::Path) -> Option<std::path::PathBuf> {
    let filter: Vec<u16> = "JSON Lines (*.jsonl)\0*.jsonl\0\0".encode_utf16().collect();
    let folder = wide(&folder.to_string_lossy());
    let ext = wide("jsonl");
    let mut file: Vec<u16> = EXPORT_NAME.encode_utf16().collect();
    file.resize(1024, 0);
    let mut ofn = OPENFILENAMEW {
        lStructSize: std::mem::size_of::<OPENFILENAMEW>() as u32,
        hwndOwner: owner,
        lpstrFilter: PCWSTR(filter.as_ptr()),
        lpstrFile: PWSTR(file.as_mut_ptr()),
        nMaxFile: file.len() as u32,
        lpstrInitialDir: PCWSTR(folder.as_ptr()),
        lpstrDefExt: PCWSTR(ext.as_ptr()),
        Flags: OFN_OVERWRITEPROMPT | OFN_PATHMUSTEXIST | OFN_NOCHANGEDIR,
        ..Default::default()
    };
    if !unsafe { GetSaveFileNameW(&mut ofn) }.as_bool() {
        return None;
    }
    let len = file.iter().position(|&c| c == 0).unwrap_or(0);
    Some(std::path::PathBuf::from(String::from_utf16_lossy(&file[..len])))
}

fn close(window: HWND, owner: Option<HWND>) {
    unsafe {
        if let Some(owner) = owner {
            let _ = EnableWindow(owner, true);
        }
        let _ = DestroyWindow(window);
        if let Some(owner) = owner {
            let _ = SetForegroundWindow(owner);
        }
    }
}

/// The decision keys, before the dialog handling sees them. True if `msg`
/// was one of them.
pub fn key(msg: &MSG) -> bool {
    if msg.message != WM_KEYDOWN {
        return false;
    }
    unsafe {
        let window = GetAncestor(msg.hwnd, GA_ROOT);
        // Only the review window: the settings window keeps other data there.
        let Ok(review) = FindWindowW(CLASS_NAME, PCWSTR::null()) else { return false };
        if review != window || GetKeyState(VK_CONTROL.0 as i32) < 0 || GetKeyState(VK_MENU.0 as i32) < 0 {
            return false;
        }
        let Some(state) = (GetWindowLongPtrW(window, GWLP_USERDATA) as *mut Window).as_mut() else {
            return false;
        };
        // Typing in the text box must not decide anything.
        if item(window, ID_NEEDLE) == Some(GetFocus()) {
            return false;
        }
        match msg.wParam.0 as u8 {
            b'A' => state.decide(window, APPROVED),
            b'C' => state.decide(window, APPROVED_NO_CONTEXT),
            b'R' => state.decide(window, REJECTED),
            b'U' => state.decide(window, PENDING),
            0x25 => state.step(window, -1), // VK_LEFT
            0x27 => state.step(window, 1),  // VK_RIGHT
            _ => return false,
        }
        true
    }
}

unsafe extern "system" fn window_proc(window: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let state = unsafe { (GetWindowLongPtrW(window, GWLP_USERDATA) as *mut Window).as_mut() };
    match (msg, state) {
        (WM_COMMAND, Some(state)) => {
            state.command(window, (wparam.0 & 0xFFFF) as i32, ((wparam.0 >> 16) & 0xFFFF) as u32);
            LRESULT(0)
        }
        (WM_CTLCOLORSTATIC, Some(state)) => {
            let id = unsafe { GetDlgCtrlID(HWND(lparam.0 as *mut _)) };
            state
                .color(id, HDC(wparam.0 as *mut _))
                .unwrap_or_else(|| unsafe { DefWindowProcW(window, msg, wparam, lparam) })
        }
        (WM_CLOSE, Some(state)) => {
            close(window, state.owner);
            LRESULT(0)
        }
        (WM_DESTROY, _) => {
            unsafe {
                let state = GetWindowLongPtrW(window, GWLP_USERDATA) as *mut Window;
                SetWindowLongPtrW(window, GWLP_USERDATA, 0);
                if !state.is_null() {
                    let state = Box::from_raw(state);
                    let _ = windows::Win32::Graphics::Gdi::DeleteObject(state.big.into());
                    if state.owner.is_none() {
                        PostQuitMessage(0);
                    }
                }
            }
            LRESULT(0)
        }
        _ => unsafe { DefWindowProcW(window, msg, wparam, lparam) },
    }
}

fn big_font(dpi: i32) -> HFONT {
    unsafe {
        CreateFontW(
            -(26 * dpi / 96),
            0,
            0,
            0,
            400,
            0,
            0,
            0,
            DEFAULT_CHARSET,
            Default::default(),
            Default::default(),
            CLEARTYPE_QUALITY,
            0,
            w!("Microsoft JhengHei UI"),
        )
    }
}

/// Open the review window for `userdata` over `owner` (or bring it forward).
/// Returns false, after saying why, if the review database cannot be opened.
pub fn open(owner: Option<HWND>, userdata: &std::path::Path) -> bool {
    unsafe {
        if let Ok(open) = FindWindowW(CLASS_NAME, PCWSTR::null()) {
            let _ = SetForegroundWindow(open);
            return true;
        }
        let mut store = match Store::open(userdata) {
            Ok(store) => store,
            Err(err) => {
                warn(owner.unwrap_or_default(), &format!("無法開啟審核資料（{}）：{err}", userdata.display()));
                return false;
            }
        };
        let imported = store.import_new();
        let Ok(instance) = GetModuleHandleW(None) else { return false };
        // Fails harmlessly when the class is already registered.
        RegisterClassW(&WNDCLASSW {
            lpfnWndProc: Some(window_proc),
            hInstance: instance.into(),
            hCursor: LoadCursorW(None, IDC_ARROW).unwrap_or_default(),
            hbrBackground: GetSysColorBrush(COLOR_BTNFACE),
            lpszClassName: CLASS_NAME,
            ..WNDCLASSW::default()
        });
        let style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX;
        let dpi = GetDpiForSystem() as i32;
        let mut frame = RECT { left: 0, top: 0, right: WIDTH * dpi / 96, bottom: HEIGHT * dpi / 96 };
        let _ = AdjustWindowRectEx(&mut frame, style, false, WINDOW_EX_STYLE(0));
        let (x, y) = match owner {
            Some(owner) => {
                let mut at = RECT::default();
                let _ = GetWindowRect(owner, &mut at);
                (at.left + 40 * dpi / 96, at.top + 40 * dpi / 96)
            }
            None => (CW_USEDEFAULT, CW_USEDEFAULT),
        };
        let Ok(window) = CreateWindowExW(
            WINDOW_EX_STYLE(0),
            CLASS_NAME,
            PCWSTR(wide(TITLE).as_ptr()),
            style,
            x,
            y,
            frame.right - frame.left,
            frame.bottom - frame.top,
            owner,
            None,
            Some(instance.into()),
            None,
        ) else {
            return false;
        };
        crate::set_icon(window);

        let b = Builder { window, font: ui_font(dpi), dpi, tooltip: None };
        let big = big_font(dpi);
        let full = WIDTH - 24;
        let combo = WS_TABSTOP.0 | WS_VSCROLL.0 | CBS_DROPDOWNLIST;
        b.control(w!("COMBOBOX"), "", combo, ID_FILTER, 12, 12, 220, 200);
        for (label, _) in FILTERS {
            send(window, ID_FILTER, CB_ADDSTRING, 0, wide(label).as_ptr() as isize);
        }
        send(window, ID_FILTER, CB_SETCURSEL, 0, 0);
        b.label("", ID_COUNTER, 248, 16, 200);
        b.control(w!("STATIC"), "", SS_NOPREFIX | 0x2, ID_TOTALS, WIDTH - 12 - 360, 16, 360, 20); // SS_RIGHT

        // Captions and the record. The values wrap; the context scrolls.
        let caption = |text: &str, y: i32| {
            b.control(w!("STATIC"), text, SS_NOPREFIX, ID_CAPTION, 12, y, full, 20);
        };
        let value = |id: i32, y: i32, h: i32, font: Option<HFONT>| {
            if let Some(control) = b.control(w!("STATIC"), "", SS_NOPREFIX | SS_EDITCONTROL, id, 12, y, full, h) {
                if let Some(font) = font {
                    SendMessageW(control, WM_SETFONT, Some(WPARAM(font.0 as usize)), Some(LPARAM(1)));
                }
            }
        };
        caption("上文（核准時可選擇不含）", 52);
        let context = ES_MULTILINE | ES_READONLY | WS_VSCROLL.0;
        b.control(w!("EDIT"), "", context, ID_CONTEXT, 12, 74, full, 64);
        caption("送出的文字（【】內是你改過的字）", 148);
        value(ID_TEXT, 170, 76, Some(big));
        caption("引擎原本的選字", 254);
        value(ID_FIRST, 276, 76, Some(big));
        caption("輸入的注音", 360);
        value(ID_ITEMS, 382, 42, None);
        value(ID_INFO, 430, 22, None);

        let buttons = [
            ("← 上一筆", ID_PREVIOUS, 100),
            ("下一筆 →", ID_NEXT, 100),
            ("核准 (A)", ID_APPROVE, 110),
            ("核准但不含上文 (C)", ID_APPROVE_NO_CONTEXT, 170),
            ("拒絕 (R)", ID_REJECT, 110),
            ("改回待審 (U)", ID_UNDO, 130),
        ];
        let mut x = 12;
        for (text, id, w) in buttons {
            b.button(text, id, x, 468, w);
            x += w + 8;
        }

        b.label("拒絕所有包含此文字的紀錄：", -1, 12, 520, 200);
        let edit = WS_TABSTOP.0 | ES_AUTOHSCROLL;
        b.control_ex(WS_EX_CLIENTEDGE, w!("EDIT"), "", edit, ID_NEEDLE, 212, 516, 160, 26);
        b.button("全部拒絕", ID_REJECT_ALL, 380, 515, 100);
        b.button("匯出核准的紀錄", ID_EXPORT, WIDTH - 12 - 230 - 8 - 150, 515, 150);
        b.button("清除原始紀錄與已拒絕的紀錄", ID_CLEAN, WIDTH - 12 - 230, 515, 230);
        b.button("關閉", ID_CANCEL, WIDTH - 12 - 80, 560, 80);

        let state = Box::into_raw(Box::new(Window { store, owner, ids: Vec::new(), pos: 0, changed: false, big }));
        SetWindowLongPtrW(window, GWLP_USERDATA, state as isize);
        (*state).refresh(window, false);
        if let Some(owner) = owner {
            let _ = EnableWindow(owner, false);
        }
        let _ = ShowWindow(window, SW_SHOW);
        let _ = SetForegroundWindow(window);
        if let Err(err) = imported {
            warn(window, &format!("打字紀錄有部分讀不進來：{err}"));
        }
        true
    }
}
