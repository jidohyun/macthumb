from __future__ import annotations

import io

from collections.abc import Iterable
from typing import Any

from PIL import Image

from agent_iphone.policy import DEFAULT_BLOCKED_BUNDLE_PREFIXES

# agent-iphone already blocks wallets, banks and payment apps. macthumb adds
# authenticators and password managers.
BLOCKED_BUNDLE_PREFIXES: tuple[str, ...] = DEFAULT_BLOCKED_BUNDLE_PREFIXES + (
    "com.apple.Passwords",
    "com.google.Authenticator",
    "com.microsoft.azureauthenticator",
    "com.authy",
    "com.agilebits.onepassword",
    "com.1password",
    "com.kakaopay",
)

# Labels that only appear on account, sign-in and passcode screens. Taps and
# typing are refused while any of them is on screen.
SENSITIVE_SCREEN_LABELS: tuple[str, ...] = (
    "로그인 및 보안",
    "Sign-In & Security",
    "결제 및 배송",
    "Payment & Shipping",
    "로그아웃",
    "Sign Out",
    "암호 입력",
    "Enter Passcode",
)


def sensitive_label(captions: Iterable[str]) -> str | None:
    for caption in captions:
        lowered = caption.lower()
        for label in SENSITIVE_SCREEN_LABELS:
            if label.lower() in lowered:
                return label
    return None


# With Bluetooth input macthumb reads the screen as text and cannot know the foreground app's
# bundle id, so taps and typing are refused while a blocked app's name is on screen (an icon, a
# banner, an "Open in" dialog): the installed names of blocked bundles, plus these words.
SENSITIVE_APP_WORDS: tuple[str, ...] = (
    "은행", "뱅크", "뱅킹", "bank", "페이", "pay", "증권", "카드", "토스", "toss", "wallet", "지갑",
    "authenticator", "인증", "password", "암호", "coinbase", "binance", "업비트",
    "authy", "bitwarden", "1password", "lastpass", "metamask", "하나원큐", "신한 sol", "kb스타",
)


def blocked_app_text(texts: Iterable[dict[str, Any]], names: Iterable[str]) -> str | None:
    """The first text holding a blocked app's name (two letters or more) or one of SENSITIVE_APP_WORDS:
    a banner "하나원큐 · 입금" or a dialog "Open in 'Authy'?" counts as much as an icon label."""
    words = [name.strip().lower() for name in names if len(name.strip()) >= 2] + list(SENSITIVE_APP_WORDS)
    for item in texts:
        lowered = str(item["text"]).strip().lower()
        if any(word in lowered for word in words):
            return str(item["text"])
    return None


# Screens where a tap or a Return opens another app. With Bluetooth input the agent moves between
# apps only through open_app, which checks the bundle id, so it does not act on these.
# A dialog asking to leave for another app ("Open in “Authy”?", "‘우리WON’에서 열겠습니까?").
OPEN_ELSEWHERE_LABELS: tuple[str, ...] = ("에서 열기", "에서 열겠습니까", "open in", "open this page in")
# The AssistiveTouch menu (the pointer needs AssistiveTouch on): from it one tap reaches the app
# switcher or another app. Two of these together mark it; one alone can be a Settings row.
ASSISTIVE_TOUCH_MENU_LABELS: tuple[str, ...] = (
    "알림 센터", "제어 센터", "앱 전환기", "notification center", "control center", "app switcher",
)
# Pairing a Bluetooth device is the person's job: the agent never acts on the device list or a prompt.
# Pairing, unpairing or switching Bluetooth off is the person's job: unpairing this Mac would also cut
# off the person's own input from the window. Exact captions first, then text found inside a caption.
BLUETOOTH_CAPTIONS: tuple[str, ...] = ("나의 기기", "다른 기기", "my devices", "other devices", "페어링", "pair")
BLUETOOTH_TEXT: tuple[str, ...] = (
    "페어링 요청", "연결 요청", "pairing request", "bluetooth pairing",
    "이 기기 지우기", "forget this device", "연결 해제", "disconnect",
    "bluetooth 설정이 열려 있는 동안", "now discoverable as", "액세서리에 연결", "connect to accessories",
)
SEARCH_SCREEN_LABELS: tuple[str, ...] = ("Siri 제안", "Siri 추천", "Siri Suggestions", "앱 보관함", "App Library")
HOME_SCREEN_NAMES = 4


def navigation_screen(texts: Iterable[dict[str, Any]], installed: set[str]) -> str | None:
    """What the screen is when it is one the agent must not act on: the home screen, a search screen,
    a prompt to open another app, the AssistiveTouch menu, or Bluetooth settings or a pairing prompt."""
    captions = [str(item["text"]).strip() for item in texts]
    if sum(caption.lower() in installed for caption in captions) >= HOME_SCREEN_NAMES:
        return "home screen"
    if any(label.lower() in caption.lower() for caption in captions for label in SEARCH_SCREEN_LABELS):
        return "search screen"
    if any(label in caption.lower() for caption in captions for label in OPEN_ELSEWHERE_LABELS):
        return "prompt to open another app"
    if sum(caption.lower() in ASSISTIVE_TOUCH_MENU_LABELS for caption in captions) >= 2:
        return "AssistiveTouch menu"
    if any(caption.lower() in BLUETOOTH_CAPTIONS for caption in captions) or any(
        text in caption.lower() for caption in captions for text in BLUETOOTH_TEXT
    ):
        return "Bluetooth settings"
    return None


FINGERPRINT_SIZE = (24, 52)
# Measured on real captures: the same screen with a moved pointer, a new clock and a typed line differs
# in at most 20 of 1248 cells, two different screens in at least 125; a dark-mode alert over the
# Bluetooth page against the page alone, 243.
CHANGED_CELLS = 0.03
CELL_CHANGED = 24
# Around the tap, a toggle flipping or a row's text changing is too small for the whole-screen count,
# so the 3x3 cells there must all hold; this per-cell bar is high enough for a blinking text cursor.
TAP_CELL_CHANGED = 40


def screen_fingerprint(jpeg: bytes) -> bytes:
    """A small grayscale copy of a screenshot, enough to tell one screen from another."""
    with Image.open(io.BytesIO(jpeg)) as frame:
        return frame.convert("L").resize(FINGERPRINT_SIZE, Image.Resampling.BOX).tobytes()


def same_screen(a: bytes, b: bytes, tap: tuple[float, float] | None = None, screen: tuple[int, int] = (1, 1)) -> bool:
    """Whether two fingerprints show the same screen, allowing the pointer dot and the clock to move,
    and, with a tap point in screen points, nothing changed right where the tap lands."""
    changed = sum(abs(x - y) > CELL_CHANGED for x, y in zip(a, b, strict=True))
    if changed > CHANGED_CELLS * len(a):
        return False
    if tap is None:
        return True
    columns, rows = FINGERPRINT_SIZE
    column = min(int(tap[0] / screen[0] * columns), columns - 1)
    row = min(int(tap[1] / screen[1] * rows), rows - 1)
    near = [
        r * columns + c
        for r in range(max(row - 1, 0), min(row + 2, rows))
        for c in range(max(column - 1, 0), min(column + 2, columns))
    ]
    return all(abs(a[i] - b[i]) <= TAP_CELL_CHANGED for i in near)
