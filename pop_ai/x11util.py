"""Read the active window and the X11 selection.

X11 only. Supported versions are in README.md. Clipboard owners must
outlive this process: xclip is started in its own session so a later
restore is still served after we exit.
"""

from __future__ import annotations

import atexit
import os
import subprocess
import time

from Xlib import X, display as xdisplay


class X11Error(RuntimeError):
    pass


def _run(args: list[str], data: bytes | None = None, timeout: float = 2) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            args,
            input=data,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise X11Error(f"找不到命令 {args[0]}") from exc


def active_window() -> tuple[int, str, str]:
    """Return (window id, instance, class). Zeros and empty strings when unreadable."""
    try:
        disp = xdisplay.Display()
    except Exception:
        return 0, "", ""
    try:
        root = disp.screen().root
        prop = root.get_full_property(disp.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
        window_id = int(prop.value[0]) if prop is not None and prop.value else 0
        if window_id <= 0:
            window_id = _focused_toplevel(disp)
        if window_id <= 0:
            return 0, "", ""
        window = disp.create_resource_object("window", window_id)
        wm_class = window.get_full_property(disp.intern_atom("WM_CLASS"), X.AnyPropertyType)
        if wm_class is None or not wm_class.value:
            return window_id, "", ""
        parts = [part.decode("utf-8", "replace") for part in bytes(wm_class.value).split(b"\x00") if part]
        instance = parts[0] if parts else ""
        klass = parts[1] if len(parts) > 1 else instance
        return window_id, instance, klass
    except Exception:
        return 0, "", ""
    finally:
        disp.close()


def _focused_toplevel(disp) -> int:
    """Top-level window that has the keyboard, when the active-window hint is empty."""
    try:
        focus = disp.get_input_focus().focus
    except Exception:
        return 0
    if focus is None:
        return 0
    root = disp.screen().root
    window = focus
    seen: set[int] = set()
    chosen = 0
    while window is not None and window.id not in seen and window.id != root.id:
        seen.add(window.id)
        try:
            wm_class = window.get_full_property(disp.intern_atom("WM_CLASS"), X.AnyPropertyType)
        except Exception:
            wm_class = None
        if wm_class is not None and wm_class.value:
            chosen = int(window.id)
        try:
            window = window.query_tree().parent
        except Exception:
            break
    return chosen


def pointer_position() -> tuple[int, int]:
    try:
        disp = xdisplay.Display()
    except Exception:
        return 0, 0
    try:
        pointer = disp.screen().root.query_pointer()
        return int(pointer.root_x), int(pointer.root_y)
    except Exception:
        return 0, 0
    finally:
        disp.close()


def release_modifiers() -> None:
    """Drop held modifiers so the copy shortcut is not Super+Ctrl+C.

    The keys are released and left released. Putting Super back down
    afterwards opens the activities overview and holds the popup back.
    """
    _run([
        "xdotool", "keyup", "--delay", "0",
        "Control_L", "Control_R", "Alt_L", "Alt_R",
        "Shift_L", "Shift_R", "Super_L", "Super_R",
    ])


def read_text_selection(selection: str) -> tuple[bool, str]:
    """Return (available, text). available is False when the selection has no text."""
    for target in ("UTF8_STRING", "STRING"):
        result = _run(["xclip", "-selection", selection, "-o", "-t", target])
        if result.returncode == 0:
            text = result.stdout.decode("utf-8", "replace").replace("\x00", "")
            return True, text
    return False, ""


def write_clipboard(text: str) -> None:
    proc = subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    assert proc.stdin is not None
    proc.stdin.write(text.encode("utf-8"))
    proc.stdin.close()
    proc.wait(timeout=2)


def send_key(combo: str, window_id: int = 0) -> None:
    """Send a key chord. Focus window_id first when it is known.

    Modifiers stay as release_modifiers left them. Clearing them here
    would press those keys again after the chord, including Super.
    """
    if window_id > 0:
        _run(["xdotool", "windowfocus", "--sync", str(window_id)])
    _run(["xdotool", "key", "--delay", "0", combo])


def copied_text(before: str, after: str) -> str | None:
    """Text written by a copy shortcut. Unchanged or blank text is not a copy."""
    if not after.strip():
        return None
    if after.replace("\r\n", "\n") == before.replace("\r\n", "\n"):
        return None
    return after


def re_show_is_empty(
    surface: str,
    primary: str,
    clipboard: str,
    clipboard_known: bool,
    owner_in_window: bool,
) -> bool:
    """True when a re-show has nothing to copy, so no copy key is sent.

    The key would copy nothing, or an editor's current line, and the popup
    would wait that out before appearing. A real highlight still uses the
    key, so a stale PRIMARY is not pasted.
    """
    if surface == "terminal":
        if terminal_copied_selection(clipboard if clipboard_known else "", primary) is not None:
            return False
        return not primary.strip()
    if surface != "editable":
        return False
    return not primary_is_selection(primary, clipboard, clipboard_known, owner_in_window)


def terminal_copied_selection(clipboard: str, primary: str) -> str | None:
    """Selection a terminal program already copied on highlight.

    Claude Code writes the double-clicked word to the clipboard and to
    PRIMARY together. The two matching is that selection. A later
    Ctrl+Shift+C does not change them again.
    """
    if not clipboard.strip() or not same_text(clipboard, primary):
        return None
    return clipboard


class ClipboardBackup:
    """Remember the text clipboard so a copy can put it back.

    Non-text contents (an image, for example) cannot be restored. That only
    matters on the Ctrl+C path, when the clipboard is overwritten to read
    the selection.
    """

    def __init__(self) -> None:
        self.had_text = False
        self.original = ""
        self.dirty = False
        self._restored = False

    def save(self) -> ClipboardBackup:
        self.had_text, self.original = read_text_selection("clipboard")
        return self

    def mark_dirty(self) -> None:
        if not self.dirty:
            self.dirty = True
            atexit.register(self.restore)

    def restore(self) -> None:
        if self._restored or not self.dirty:
            return
        self._restored = True
        if self.had_text:
            write_clipboard(self.original)
        else:
            write_clipboard("")


def is_unselected_line_copy(copied: str, primary: str) -> bool:
    """True when an editor copied the current line because nothing was selected.

    VS Code and Cursor copy that line plus a trailing newline. A real
    selection of the same line is also stored in PRIMARY.
    """
    if not copied.endswith("\n"):
        return False
    line = copied[:-1]
    if not line.strip() or "\n" in line:
        return False
    return primary.replace("\r\n", "\n").strip("\n").strip() != line.strip()


def same_text(left: str, right: str) -> bool:
    """True when two selection strings are the same aside from surrounding space."""
    return left.replace("\r\n", "\n").strip() == right.replace("\r\n", "\n").strip()


def primary_is_selection(
    primary: str,
    clipboard: str,
    clipboard_known: bool,
    owner_in_window: bool,
) -> bool:
    """True when PRIMARY is highlighted text, not another window's clipboard.

    Text owned by this window is a selection, even if it was also copied.
    Text that differs from the clipboard is a selection too. The same text
    owned by a clipboard helper is just the clipboard.
    """
    if not primary.strip():
        return False
    if owner_in_window:
        return True
    if clipboard_known and same_text(primary, clipboard):
        return False
    return True


def accept_copied_text(copied: str, original: str, clipboard_known: bool, saw_token: bool) -> bool:
    """True when Ctrl+C returned a selection rather than the previous clipboard.

    After the sentinel has been seen, the following text is the selection,
    even when it matches the clipboard. The clipboard itself, still sitting
    there because nothing was copied, is not.
    """
    if not copied.strip():
        return False
    if saw_token or not clipboard_known:
        return True
    return not same_text(copied, original)


def owner_is_within(owner_id: int, window_id: int, parent_of: dict[int, int], root_id: int) -> bool:
    """True when window_id is the selection owner, or a parent of it below the root.

    Clipboard helpers are their own top-level windows. They are not inside
    the focused window, so ownership alone does not make their PRIMARY a selection.
    """
    if owner_id <= 0 or window_id <= 0 or owner_id == root_id:
        return False
    current = owner_id
    seen: set[int] = set()
    while current and current not in seen and current != root_id:
        if current == window_id:
            return True
        seen.add(current)
        current = parent_of.get(current, 0)
    return False


def primary_owner_in_window(window_id: int) -> bool:
    """True when the focused window, or a widget inside it, owns PRIMARY."""
    if window_id <= 0:
        return False
    try:
        disp = xdisplay.Display()
    except Exception:
        return False
    try:
        root = disp.screen().root
        owner = disp.get_selection_owner(disp.intern_atom("PRIMARY"))
        owner_id = getattr(owner, "id", 0)
        if not owner_id:
            return False
        parent_of: dict[int, int] = {}
        current = owner
        seen: set[int] = set()
        while current.id not in seen and current.id != root.id:
            seen.add(current.id)
            parent = current.query_tree().parent
            if parent is None or parent.id == current.id:
                break
            parent_of[current.id] = parent.id
            if parent.id == root.id:
                break
            current = parent
        return owner_is_within(owner_id, window_id, parent_of, root.id)
    except Exception:
        return False
    finally:
        disp.close()


def _copy_via_keyboard(backup: ClipboardBackup, copy_wait_ms: int, combo: str = "ctrl+c") -> str | None:
    """Ask the focused window to copy its selection.

    A sentinel is written, then the copy shortcut is sent. Text that
    replaces the sentinel is kept. When the shortcut copies nothing, the
    previous clipboard is restored and the result is empty.
    """
    token = f"\u2063pop-ai-{os.getpid()}-{time.time_ns()}\u2063"
    backup.mark_dirty()
    write_clipboard(token)
    ok, current = read_text_selection("clipboard")
    saw_token = ok and current == token
    send_key(combo)
    deadline = time.monotonic() + (copy_wait_ms / 1000)
    while True:
        ok, current = read_text_selection("clipboard")
        if ok and current == token:
            saw_token = True
        elif ok and current != token and accept_copied_text(
            current, backup.original, backup.had_text, saw_token
        ):
            return current
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    backup.restore()
    return None


def _copy_terminal(backup: ClipboardBackup, copy_wait_ms: int, window_id: int) -> str | None:
    """Read a terminal selection.

    Some programs write the highlight to the clipboard and PRIMARY as soon
    as it is made. That pair is returned as-is. Otherwise Ctrl+Shift+C is
    sent, and only text that appears afterwards is kept.
    """
    ok_clip, clip = read_text_selection("clipboard")
    ok_primary, primary_before = read_text_selection("primary")
    already = terminal_copied_selection(clip if ok_clip else "", primary_before if ok_primary else "")
    if already is not None:
        return already
    send_key("ctrl+shift+c", window_id)
    deadline = time.monotonic() + (copy_wait_ms / 1000)
    while True:
        ok_clip, clip = read_text_selection("clipboard")
        ok_primary, primary = read_text_selection("primary")
        copied = copied_text(backup.original, clip) if ok_clip else None
        if copied is None and ok_primary:
            copied = copied_text(primary_before, primary)
        if copied is not None:
            backup.mark_dirty()
            return copied
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    return None


def capture_selection(
    surface: str,
    copy_wait_ms: int,
    window_id: int = 0,
    quick_empty: bool = False,
) -> tuple[str | None, ClipboardBackup]:
    """Read a real selection. An empty selection stays empty.

    A terminal program may already have copied the highlight onto both the
    clipboard and PRIMARY. That pair is the selection. Otherwise Ctrl+Shift+C
    is sent, and only text that appears afterwards is kept. Other read-only
    windows are read from PRIMARY. A clipboard helper may leave the clipboard
    there; that copy is ignored. Editors copy the current line when nothing
    is selected. That line is ignored unless PRIMARY holds the same text.

    quick_empty skips that copy key when nothing is highlighted. Bringing
    the popup back would otherwise wait out a copy that copies nothing.
    """
    backup = ClipboardBackup().save()
    if surface == "terminal":
        if quick_empty:
            available, primary = read_text_selection("primary")
            primary_text = primary if available else ""
            if re_show_is_empty(
                "terminal", primary_text, backup.original, backup.had_text, False,
            ):
                return None, backup
        return _copy_terminal(backup, copy_wait_ms, window_id), backup
    available, primary = read_text_selection("primary")
    primary_text = primary if available else ""
    if surface != "editable":
        owned = primary_owner_in_window(window_id) if primary_text.strip() else False
        if primary_is_selection(primary_text, backup.original, backup.had_text, owned):
            return primary_text, backup
        return None, backup
    if quick_empty:
        owned = primary_owner_in_window(window_id) if primary_text.strip() else False
        if re_show_is_empty("editable", primary_text, backup.original, backup.had_text, owned):
            return None, backup
    copied = _copy_via_keyboard(backup, copy_wait_ms)
    if copied is None:
        return None, backup
    if is_unselected_line_copy(copied, primary_text):
        return None, backup
    return copied, backup
