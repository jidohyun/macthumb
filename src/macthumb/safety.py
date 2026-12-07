from __future__ import annotations

from collections.abc import Iterable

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
