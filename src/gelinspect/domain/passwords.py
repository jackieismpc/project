"""密码复杂度与策略校验（纯领域规则，无外部依赖）。"""

from __future__ import annotations

from enum import StrEnum

MIN_PASSWORD_LENGTH = 8
"""账户登录密码的最小长度。"""


class PasswordViolation(StrEnum):
    """密码校验不通过的原因。"""

    TOO_SHORT = "too_short"
    SAME_AS_USERNAME = "same_as_username"
    TOO_WEAK = "too_weak"


def password_character_classes(password: str) -> int:
    """统计密码包含的字符类别数（ASCII 数字、ASCII 字母、非空白特殊符号）。

    Args:
        password: 待检查的密码原文。

    Returns:
        命中的类别数量（0 至 3）。空白字符不计为特殊符号。
    """
    has_digit = any(ch.isascii() and ch.isdigit() for ch in password)
    has_letter = any(ch.isascii() and ch.isalpha() for ch in password)
    has_special = any(not ch.isspace() and not (ch.isascii() and ch.isalnum()) for ch in password)
    return int(has_digit) + int(has_letter) + int(has_special)


def meets_password_complexity(password: str) -> bool:
    """检查密码是否包含数字、字母、特殊符号三类中的至少两类。

    Args:
        password: 待检查的密码原文。

    Returns:
        满足三选二要求时返回 True。
    """
    return password_character_classes(password) >= 2


def validate_password_policy(
    password: str,
    username: str | None = None,
    *,
    min_length: int = MIN_PASSWORD_LENGTH,
) -> PasswordViolation | None:
    """按统一密码策略校验密码。

    Args:
        password: 待校验的密码原文。
        username: 可选用户名；传入时禁止密码与用户名相同（忽略大小写）。
        min_length: 最小密码长度，默认 ``MIN_PASSWORD_LENGTH``。

    Returns:
        若不符合要求返回 ``PasswordViolation``，符合则返回 None。
    """
    if len(password) < min_length:
        return PasswordViolation.TOO_SHORT
    if username is not None and password.casefold() == username.casefold():
        return PasswordViolation.SAME_AS_USERNAME
    if not meets_password_complexity(password):
        return PasswordViolation.TOO_WEAK
    return None
