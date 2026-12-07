from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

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
# bundle id, so a tap is refused when it lands on a blocked app's name (an icon, a search result,
# an app switcher card): the installed names of blocked bundles, plus these words.
SENSITIVE_APP_WORDS: tuple[str, ...] = (
    "은행", "뱅크", "뱅킹", "bank", "페이", "pay", "증권", "카드", "토스", "toss", "wallet", "지갑",
    "authenticator", "인증", "password", "암호", "coinbase", "binance", "업비트",
)
TAP_REACH = 60.0


def blocked_app_text(texts: Iterable[dict[str, Any]], names: Iterable[str]) -> str | None:
    """The first text that is a blocked app's name or has one of SENSITIVE_APP_WORDS, if any."""
    exact = {name.strip().lower() for name in names}
    for item in texts:
        lowered = str(item["text"]).strip().lower()
        if lowered in exact or any(word in lowered for word in SENSITIVE_APP_WORDS):
            return str(item["text"])
    return None


def blocked_app_at(texts: Iterable[dict[str, Any]], x: float, y: float, names: Iterable[str]) -> str | None:
    """The text of a blocked app's name within TAP_REACH points of (x, y), if there is one."""
    near = [item for item in texts if math.hypot(float(item["x"]) - x, float(item["y"]) - y) <= TAP_REACH]
    return blocked_app_text(near, names)


# Screens where a tap or a Return opens another app. With Bluetooth input the agent moves between
# apps only through open_app, which checks the bundle id, so it does not act on these.
SEARCH_SCREEN_LABELS: tuple[str, ...] = ("Siri 제안", "Siri 추천", "Siri Suggestions", "앱 보관함", "App Library")
HOME_SCREEN_NAMES = 4


def navigation_screen(texts: Iterable[dict[str, Any]], installed: set[str]) -> str | None:
    """'home screen' or 'search screen' when the text read off the screen looks like one."""
    captions = [str(item["text"]).strip() for item in texts]
    if sum(caption.lower() in installed for caption in captions) >= HOME_SCREEN_NAMES:
        return "home screen"
    if any(label.lower() in caption.lower() for caption in captions for label in SEARCH_SCREEN_LABELS):
        return "search screen"
    return None
