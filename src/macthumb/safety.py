from __future__ import annotations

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
SEARCH_SCREEN_LABELS: tuple[str, ...] = ("Siri 제안", "Siri 추천", "Siri Suggestions", "앱 보관함", "App Library")
HOME_SCREEN_NAMES = 4


def navigation_screen(texts: Iterable[dict[str, Any]], installed: set[str]) -> str | None:
    """What the screen is when it is one the agent must not act on: the home screen, a search screen,
    a prompt to open another app, or the AssistiveTouch menu."""
    captions = [str(item["text"]).strip() for item in texts]
    if sum(caption.lower() in installed for caption in captions) >= HOME_SCREEN_NAMES:
        return "home screen"
    if any(label.lower() in caption.lower() for caption in captions for label in SEARCH_SCREEN_LABELS):
        return "search screen"
    if any(label in caption.lower() for caption in captions for label in OPEN_ELSEWHERE_LABELS):
        return "prompt to open another app"
    if sum(caption.lower() in ASSISTIVE_TOUCH_MENU_LABELS for caption in captions) >= 2:
        return "AssistiveTouch menu"
    return None
