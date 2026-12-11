import io


async def send_patch(bot, chat_id, prompt, patch, reply_markup):
    prefix = prompt + "\n\n"
    text = prefix + patch
    if len(text) <= 4096:
        return await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=None,
            reply_markup=reply_markup,
            api_kwargs={
                "entities": [
                    {
                        "type": "pre",
                        "language": "diff",
                        "offset": len(prefix.encode("utf-16-le")) // 2,
                        "length": len(patch.encode("utf-16-le")) // 2,
                    }
                ]
            },
        )
    if len(prompt) >= 1024:
        raise ValueError("The proposal target is too long for a Telegram attachment.")
    document = io.BytesIO(patch.encode("utf-8"))
    document.name = "proposed-change.patch"
    return await bot.send_document(
        chat_id=chat_id,
        document=document,
        caption=prompt,
        parse_mode=None,
        reply_markup=reply_markup,
    )
