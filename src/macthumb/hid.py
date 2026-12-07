"""The reports macthumb sends when it types and taps over Bluetooth (`--input bt`).

The mirror app presents this Mac to the iPhone as a Bluetooth keyboard with an absolute
pointer and writes these reports as they are. Their layout follows the HID descriptor in
mirror/Sources/MacthumbMirror/Bluetooth.swift: report 1 is the keyboard, 2 the pointer
(0..32767 across the screen on each axis), 3 consumer keys.

Each step is a report and how many milliseconds to wait after sending it.
"""

from __future__ import annotations

from collections.abc import Iterable

Step = tuple[bytes, int]

POINTER_MAX = 32767
KEY_GAP_MS = 30
LANGUAGE_SWITCH_MS = 400

CONTROL, SHIFT, OPTION, COMMAND = 0x01, 0x02, 0x04, 0x08
MODIFIERS = {"control": CONTROL, "shift": SHIFT, "option": OPTION, "command": COMMAND}
SPACE = 0x2C

PLAIN: dict[str, int] = {
    **{ch: 0x04 + i for i, ch in enumerate("abcdefghijklmnopqrstuvwxyz")},
    **{ch: 0x1E + i for i, ch in enumerate("1234567890")},
    "\n": 0x28, "\t": 0x2B, " ": SPACE, "-": 0x2D, "=": 0x2E, "[": 0x2F, "]": 0x30, "\\": 0x31,
    ";": 0x33, "'": 0x34, "`": 0x35, ",": 0x36, ".": 0x37, "/": 0x38,
}
SHIFTED: dict[str, str] = {
    **dict(zip('!@#$%^&*()_+{}|:"~<>?', "1234567890-=[]\\;'`,./", strict=True)),
    **{ch.upper(): ch for ch in "abcdefghijklmnopqrstuvwxyz"},
}

# Hangul syllable = initial, medial and final jamo; each jamo as keys on the iPhone's 2-set (두벌식) layout.
INITIAL = "r R s e E f a q Q t T d w W c z x v g".split()
MEDIAL = "k o i O j p u P h hk ho hl y n nj np nl b m ml l".split()
FINAL = [""] + "r R rt s sw sg e f fr fa fq ft fx fv fg a q qt t T d w c z x v g".split()

# macOS virtual key codes of the keys a person presses in the mirror window.
MAC_KEYS: dict[int, int] = {
    **{code: PLAIN[ch] for code, ch in zip(
        [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 17, 31, 32, 34, 35, 37, 38, 40, 45, 46],
        "asdfhgzxcvbqwerytouipljknm", strict=True)},
    **{code: PLAIN[ch] for code, ch in zip(
        [18, 19, 20, 21, 23, 22, 26, 28, 25, 29, 24, 27, 30, 33, 39, 41, 42, 43, 44, 47, 50, 36, 48, 49],
        "1234567890=-][';\\,/.`\n\t ", strict=True)},
    51: 0x2A, 53: 0x29, 76: 0x28, 117: 0x4C, 123: 0x50, 124: 0x4F, 125: 0x51, 126: 0x52,
}
MAC_CAPS_LOCK = 57
MAC_SPACE = 49


def keyboard(usage: int = 0, modifiers: int = 0) -> bytes:
    return bytes([0xA1, 0x01, modifiers, 0, usage, 0, 0, 0, 0, 0])


def pointer(x: float, y: float, screen: tuple[float, float], buttons: int = 0) -> bytes:
    """Pointer report for (x, y) in screen points on a screen `screen` points large."""
    hx, hy = (round(min(max(v / size, 0.0), 1.0) * POINTER_MAX) for v, size in zip((x, y), screen, strict=True))
    return bytes([0xA1, 0x02, buttons, hx & 0xFF, hx >> 8, hy & 0xFF, hy >> 8, 0])


def consumer(usage: int = 0) -> bytes:
    return bytes([0xA1, 0x03, usage & 0xFF, usage >> 8])


HOME: list[Step] = [(consumer(0x0223), 60), (consumer(), 0)]


def tap(x: float, y: float, screen: tuple[float, float]) -> list[Step]:
    return [(pointer(x, y, screen), 60), (pointer(x, y, screen, 1), 80), (pointer(x, y, screen), 0)]


def press(usage: int, modifiers: int = 0) -> list[Step]:
    # Modifiers other than shift go down first and up last, or iOS reads the key alone.
    held = [(keyboard(0, modifiers), KEY_GAP_MS)] if modifiers & ~SHIFT else []
    return [*held, (keyboard(usage, modifiers), KEY_GAP_MS), *held, (keyboard(), KEY_GAP_MS)]


# Ctrl+Space moves the iPhone's hardware keyboard to its next language.
SWITCH_LANGUAGE: list[Step] = [*press(SPACE, CONTROL)[:-1], (keyboard(), LANGUAGE_SWITCH_MS)]


def _keys(chars: Iterable[str]) -> list[Step]:
    steps: list[Step] = []
    for ch in chars:
        if ch in PLAIN:
            steps += press(PLAIN[ch])
        else:
            steps += press(PLAIN[SHIFTED[ch]], SHIFT)
    return steps


def type_text(text: str, korean: bool) -> tuple[list[Step], bool]:
    """Key presses that type `text` when the phone keyboard is in Korean (`korean`) or English.

    Switches the keyboard where the text changes between Hangul and Latin letters, and returns
    the steps with the keyboard's language afterwards. Raises ValueError, before anything is
    sent, for characters a 2-set Korean or US keyboard cannot type.
    """
    unsupported = sorted({ch for ch in text if ch not in PLAIN and ch not in SHIFTED and not _hangul(ch)})
    if unsupported:
        raise ValueError(f"cannot type {''.join(unsupported)!r} as key presses")
    steps: list[Step] = []
    for ch in text:
        needs = _hangul(ch) or (korean and not ch.isalpha())
        if needs != korean:
            steps += SWITCH_LANGUAGE
            korean = needs
        if _hangul(ch):
            s = ord(ch) - 0xAC00
            steps += _keys(INITIAL[s // 588] + MEDIAL[s % 588 // 28] + FINAL[s % 28])
        else:
            steps += _keys(ch)
    return steps, korean


def mac_key(code: int, modifiers: Iterable[str]) -> list[Step]:
    """Steps for a key a person pressed in the mirror window; caps lock (한/영) switches language."""
    if code == MAC_CAPS_LOCK:
        return SWITCH_LANGUAGE
    if code not in MAC_KEYS:
        return []
    return press(MAC_KEYS[code], sum(MODIFIERS.get(name, 0) for name in set(modifiers)))


def _hangul(ch: str) -> bool:
    return "\uac00" <= ch <= "\ud7a3"
