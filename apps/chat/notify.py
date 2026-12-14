"""Push the other chat participants when a message is saved."""

from __future__ import annotations


def notify_chat_message(room, sender, text: str = "") -> None:
    try:
        from apps.accounts.push import send_push_to_user
    except Exception:
        return

    preview = (text or "").strip() or "Новое сообщение"
    if len(preview) > 140:
        preview = preview[:137] + "..."
    title = ""
    try:
        title = sender.get_full_name() or ""
    except Exception:
        title = ""
    if not title:
        title = "Новое сообщение"

    try:
        recipients = room.participants.exclude(id=sender.id)
    except Exception:
        return

    data = {
        "type": "chat_message",
        "room_id": str(room.id),
    }
    for user in recipients:
        try:
            send_push_to_user(user=user, title=title, body=preview, data=data)
        except Exception:
            continue
