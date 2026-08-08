"""Shared Premium-style Telegram UI helpers.

Telegram custom emojis are entities in message text and are a separate icon
field on supported inline buttons.  Keeping the ID in one place makes it easy
to change later without scattering magic values through the bot.
"""

import html
import re

from telegram import InlineKeyboardButton
from telegram.constants import KeyboardButtonStyle


# ── Animated Emoji IDs ────────────────────────────────────────────────────────

# Done / completion actions
DONE_CUSTOM_EMOJI_ID       = "5980930633298350051"
DONE_CUSTOM_EMOJI_FALLBACK = "✅"

# Animated gift — Redeem Gift Code buttons & messages
GIFT_CUSTOM_EMOJI_ID       = "5285481647465053767"
GIFT_CUSTOM_EMOJI_FALLBACK = "🎁"

# Join Request DM button & heading messages
JD_CUSTOM_EMOJI_ID         = "5249050854392091366"
JD_CUSTOM_EMOJI_FALLBACK   = "👥"

# Start Campaign buttons
CAMPAIGN_CUSTOM_EMOJI_ID       = "5188481279963715781"
CAMPAIGN_CUSTOM_EMOJI_FALLBACK = "🚀"

# Set Ads button
SETADS_CUSTOM_EMOJI_ID       = "5399967660052081305"
SETADS_CUSTOM_EMOJI_FALLBACK = "📢"

# Go VIP Premium button
VIP_CUSTOM_EMOJI_ID       = "6271665430650163493"
VIP_CUSTOM_EMOJI_FALLBACK = "👑"

# Cancel button
CANCEL_CUSTOM_EMOJI_ID       = "5832262406226579218"
CANCEL_CUSTOM_EMOJI_FALLBACK = "🔙"

# How to Use button
HOWTO_CUSTOM_EMOJI_ID       = "6006051952847230749"
HOWTO_CUSTOM_EMOJI_FALLBACK = "📖"

# Auto Verify message emoji
AUTOVERIFY_CUSTOM_EMOJI_ID       = "6269118781331609137"
AUTOVERIFY_CUSTOM_EMOJI_FALLBACK = "⚡"

# Create Your Own Bot button
CYOB_CUSTOM_EMOJI_ID       = "5870531058755178453"
CYOB_CUSTOM_EMOJI_FALLBACK = "🤖"

# Add Account button
ADDACC_CUSTOM_EMOJI_ID       = "6120625823285251747"
ADDACC_CUSTOM_EMOJI_FALLBACK = "➕"

# Remove Account button
REMOVEACC_CUSTOM_EMOJI_ID       = "5287651735525937879"
REMOVEACC_CUSTOM_EMOJI_FALLBACK = "➖"

# Refer & Earn and channel join link buttons
REFER_CUSTOM_EMOJI_ID       = "5778271407435682765"
REFER_CUSTOM_EMOJI_FALLBACK = "🔗"


# ── Generic builder ───────────────────────────────────────────────────────────

def _make_button(text: str, emoji_id: str, fallback: str, **kwargs) -> InlineKeyboardButton:
    """Build a button with icon_custom_emoji_id where the Bot API supports it.
    Falls back gracefully on older PTB / Bot API versions.
    """
    try:
        return InlineKeyboardButton(text, icon_custom_emoji_id=emoji_id, **kwargs)
    except TypeError:
        # Older PTB doesn't know icon_custom_emoji_id — use text only (no fallback emoji)
        kwargs.pop("icon_custom_emoji_id", None)
        return InlineKeyboardButton(text, **kwargs)


# ── HTML emoji helpers ────────────────────────────────────────────────────────

def custom_emoji_html(symbol: str = DONE_CUSTOM_EMOJI_FALLBACK) -> str:
    """Return a Telegram HTML custom-emoji entity (done/checkmark)."""
    return f'<tg-emoji emoji-id="{DONE_CUSTOM_EMOJI_ID}">{symbol}</tg-emoji>'


def autoverify_emoji_html(symbol: str = AUTOVERIFY_CUSTOM_EMOJI_FALLBACK) -> str:
    """Return a Telegram HTML custom-emoji entity for the auto-verify animation."""
    return f'<tg-emoji emoji-id="{AUTOVERIFY_CUSTOM_EMOJI_ID}">{symbol}</tg-emoji>'


def gift_emoji_html(symbol: str = GIFT_CUSTOM_EMOJI_FALLBACK) -> str:
    """Return a Telegram HTML custom-emoji entity for the animated gift."""
    return f'<tg-emoji emoji-id="{GIFT_CUSTOM_EMOJI_ID}">{symbol}</tg-emoji>'


def jd_emoji_html(symbol: str = JD_CUSTOM_EMOJI_FALLBACK) -> str:
    """Return a Telegram HTML custom-emoji entity for the Join Request DM emoji."""
    return f'<tg-emoji emoji-id="{JD_CUSTOM_EMOJI_ID}">{symbol}</tg-emoji>'


# ── Message composer ──────────────────────────────────────────────────────────

def done_message_html(markdown_text: str) -> str:
    """Add the done custom emoji while retaining common Markdown styling.

    Used for completion/done messages only.  Avoids changing the parsing mode
    of the rest of the bot, where user-entered Markdown may contain
    Telegram-specific formatting.
    """
    text = html.escape(markdown_text, quote=False)
    text = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", text)
    text = re.sub(r"_([^_\n]+)_", r"<i>\1</i>", text)
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    return f"{custom_emoji_html()} {text}"


# ── Animated button helpers ───────────────────────────────────────────────────

def jd_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Join Request DM button with 👥 emoji and green success styling."""
    kwargs.setdefault("style", KeyboardButtonStyle.SUCCESS)
    return _make_button(text, JD_CUSTOM_EMOJI_ID, JD_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def gift_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Gift / Redeem Code button with green success styling."""
    kwargs.setdefault("style", KeyboardButtonStyle.SUCCESS)
    return _make_button(text, GIFT_CUSTOM_EMOJI_ID, GIFT_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def done_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Done/confirm button with animated custom emoji."""
    return _make_button(text, DONE_CUSTOM_EMOJI_ID, DONE_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def campaign_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Start Campaign button with animated custom emoji (green/success style)."""
    kwargs.setdefault("style", KeyboardButtonStyle.SUCCESS)
    return _make_button(text, CAMPAIGN_CUSTOM_EMOJI_ID, CAMPAIGN_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def setads_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Set Ads button with animated custom emoji (primary/blue style)."""
    kwargs.setdefault("style", KeyboardButtonStyle.PRIMARY)
    return _make_button(text, SETADS_CUSTOM_EMOJI_ID, SETADS_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def vip_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Go VIP Premium button with animated custom emoji (green/success style)."""
    kwargs.setdefault("style", KeyboardButtonStyle.SUCCESS)
    return _make_button(text, VIP_CUSTOM_EMOJI_ID, VIP_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def cancel_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Cancel button with animated custom emoji (danger/red style)."""
    kwargs.setdefault("style", KeyboardButtonStyle.DANGER)
    return _make_button(text, CANCEL_CUSTOM_EMOJI_ID, CANCEL_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def howto_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """How to Use button with animated custom emoji (primary/blue style)."""
    kwargs.setdefault("style", KeyboardButtonStyle.PRIMARY)
    return _make_button(text, HOWTO_CUSTOM_EMOJI_ID, HOWTO_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def cyob_button(text: str, **kwargs) -> InlineKeyboardButton:
    """Create Your Own Bot button with animated custom emoji."""
    return _make_button(text, CYOB_CUSTOM_EMOJI_ID, CYOB_CUSTOM_EMOJI_FALLBACK, **kwargs)


def addacc_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Add Account button with animated custom emoji (green/success style)."""
    kwargs.setdefault("style", KeyboardButtonStyle.SUCCESS)
    return _make_button(text, ADDACC_CUSTOM_EMOJI_ID, ADDACC_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def removeacc_button(text: str, callback_data: str, **kwargs) -> InlineKeyboardButton:
    """Remove Account button with animated custom emoji (danger/red style)."""
    kwargs.setdefault("style", KeyboardButtonStyle.DANGER)
    return _make_button(text, REMOVEACC_CUSTOM_EMOJI_ID, REMOVEACC_CUSTOM_EMOJI_FALLBACK,
                        callback_data=callback_data, **kwargs)


def refer_button(text: str, **kwargs) -> InlineKeyboardButton:
    """Refer & Earn and channel join link buttons with animated custom emoji."""
    kwargs.setdefault("style", KeyboardButtonStyle.SUCCESS)
    return _make_button(text, REFER_CUSTOM_EMOJI_ID, REFER_CUSTOM_EMOJI_FALLBACK, **kwargs)
