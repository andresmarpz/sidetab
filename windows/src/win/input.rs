use std::mem::size_of;

use windows::Win32::Foundation::POINT;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    SendInput, INPUT, INPUT_0, INPUT_MOUSE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_HWHEEL,
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MOVE, MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_WHEEL, MOUSEINPUT, MOUSE_EVENT_FLAGS,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetCursorPos, GetSystemMetrics, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
};

use crate::input_math::{map_to_virtual_desktop, ScrollAccumulator, VirtualDesktop};
use crate::platform::{DisplayGeometry, InputInjector};

pub struct WinInputInjector {
    display: Option<DisplayGeometry>,
    video_height: u32,
    pointer_down: bool,
    last_abs: Option<(i32, i32)>,
    scroll_acc: ScrollAccumulator,
}

impl WinInputInjector {
    pub fn new() -> Self {
        Self {
            display: None,
            video_height: 0,
            pointer_down: false,
            last_abs: None,
            scroll_acc: ScrollAccumulator::default(),
        }
    }

    fn virtual_desktop() -> VirtualDesktop {
        unsafe {
            VirtualDesktop {
                x: GetSystemMetrics(SM_XVIRTUALSCREEN),
                y: GetSystemMetrics(SM_YVIRTUALSCREEN),
                width: GetSystemMetrics(SM_CXVIRTUALSCREEN),
                height: GetSystemMetrics(SM_CYVIRTUALSCREEN),
            }
        }
    }

    fn send_mouse(dx: i32, dy: i32, mouse_data: u32, flags: MOUSE_EVENT_FLAGS) {
        let input = INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: mouse_data,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        unsafe {
            let _ = SendInput(&[input], size_of::<INPUT>() as i32);
        }
    }
}

impl InputInjector for WinInputInjector {
    fn set_display(&mut self, geom: Option<DisplayGeometry>, video_height: u32) {
        self.display = geom;
        self.video_height = video_height;
        self.scroll_acc.reset();
    }

    fn pointer(&mut self, phase: u8, x: f32, y: f32) {
        let Some(mon) = self.display.as_ref() else {
            return;
        };
        let desk = Self::virtual_desktop();
        let Some((ax, ay)) = map_to_virtual_desktop(mon, desk, x, y) else {
            if phase == 2 && self.pointer_down {
                self.release_all();
            }
            return;
        };
        let base = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE;
        match phase {
            0 => {
                Self::send_mouse(ax, ay, 0, base | MOUSEEVENTF_LEFTDOWN);
                self.pointer_down = true;
                self.last_abs = Some((ax, ay));
            }
            1 => {
                Self::send_mouse(ax, ay, 0, base);
                self.last_abs = Some((ax, ay));
            }
            2 => {
                Self::send_mouse(ax, ay, 0, base | MOUSEEVENTF_LEFTUP);
                self.pointer_down = false;
                self.last_abs = Some((ax, ay));
            }
            _ => {}
        }
    }

    fn scroll(&mut self, dx: f32, dy: f32) {
        let Some(mon) = self.display.as_ref() else {
            return;
        };
        let (hx, vy) = self
            .scroll_acc
            .accumulate(dx, dy, mon.pixel_height, self.video_height);
        if hx == 0 && vy == 0 {
            return;
        }
        // If cursor is outside the virtual monitor, move it to the center of the virtual monitor
        // so scroll targets the window under the tablet display (mirroring Mac Input.swift).
        unsafe {
            let mut pt = POINT::default();
            if GetCursorPos(&mut pt).is_ok() {
                let inside = pt.x >= mon.x
                    && pt.x < mon.x + mon.pixel_width as i32
                    && pt.y >= mon.y
                    && pt.y < mon.y + mon.pixel_height as i32;
                if !inside {
                    let desk = Self::virtual_desktop();
                    if let Some((ax, ay)) = map_to_virtual_desktop(mon, desk, 0.5, 0.5) {
                        Self::send_mouse(
                            ax,
                            ay,
                            0,
                            MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE,
                        );
                    }
                }
            }
        }
        if vy != 0 {
            Self::send_mouse(0, 0, vy as u32, MOUSEEVENTF_WHEEL);
        }
        if hx != 0 {
            Self::send_mouse(0, 0, hx as u32, MOUSEEVENTF_HWHEEL);
        }
    }

    fn right_click(&mut self, x: f32, y: f32) {
        let Some(mon) = self.display.as_ref() else {
            return;
        };
        let desk = Self::virtual_desktop();
        let Some((ax, ay)) = map_to_virtual_desktop(mon, desk, x, y) else {
            return;
        };
        let base = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE;
        Self::send_mouse(ax, ay, 0, base | MOUSEEVENTF_RIGHTDOWN);
        Self::send_mouse(ax, ay, 0, base | MOUSEEVENTF_RIGHTUP);
    }

    fn release_all(&mut self) {
        if self.pointer_down {
            if let Some((ax, ay)) = self.last_abs {
                Self::send_mouse(
                    ax,
                    ay,
                    0,
                    MOUSEEVENTF_ABSOLUTE
                        | MOUSEEVENTF_VIRTUALDESK
                        | MOUSEEVENTF_MOVE
                        | MOUSEEVENTF_LEFTUP,
                );
            } else {
                Self::send_mouse(0, 0, 0, MOUSEEVENTF_LEFTUP);
            }
            self.pointer_down = false;
        }
    }
}
