# -*- coding: utf-8 -*-

import logging
import typing
import urllib.parse

import telegram.ext
import telegram.helpers

import constants
import utils

logger = logging.getLogger(__name__)


async def check_admin(bot: telegram.Bot, message: telegram.Message, admin_user_id: int) -> bool:
    user = message.from_user

    if user is None:
        return False

    if user.id != admin_user_id:
        await bot.send_message(message.chat_id, 'Nu ai permisiunea să folosești această comandă')

        return False

    return True


def is_unsent_network_error(error: BaseException) -> bool:
    if not isinstance(error, telegram.error.NetworkError):
        return False

    # Bad requests are rejected by Telegram and would fail the same way again,
    # while timed out requests might have already been delivered.
    return not isinstance(error, (telegram.error.BadRequest, telegram.error.TimedOut))


def get_no_results_message(query: str) -> str:
    url = constants.DEX_SEARCH_URL_FORMAT.format(urllib.parse.quote(query))
    url_text = escape_v2_markdown_text_link(
        text='aici',
        url=url
    )

    first_phrase = f'Niciun rezultat găsit pentru "{query}".'
    second_phrase = 'Incearcă o căutare in tot textul definițiilor'

    return (
        f'{escape_v2_markdown_text(first_phrase)} '
        f'{escape_v2_markdown_text(second_phrase)} '
        f'{url_text}{ESCAPED_FULL_STOP}'
    )


async def send_no_results_message(bot: telegram.Bot, chat_id: int, message_id: int, query: str) -> None:
    await bot.send_message(
        chat_id=chat_id,
        text=get_no_results_message(query),
        parse_mode=telegram.constants.ParseMode.MARKDOWN_V2,
        link_preview_options=telegram.LinkPreviewOptions(is_disabled=True),
        reply_to_message_id=message_id
    )


async def send_error_message(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE, reply_to_message: typing.Optional[telegram.Message] = None) -> None:
    text = 'A apărut o eroare. Încearcă din nou mai târziu.'
    callback_query = update.callback_query

    if callback_query is not None:
        try:
            await callback_query.answer(
                text=text,
                show_alert=True
            )
        except telegram.error.TelegramError:
            pass

        return

    inline_query = update.inline_query

    if inline_query is not None:
        try:
            await inline_query.answer(
                results=[],
                cache_time=0,
                button=telegram.InlineQueryResultsButton(
                    text='A apărut o eroare',
                    start_parameter=utils.get_start_parameter(inline_query.query)
                )
            )
        except telegram.error.TelegramError:
            pass

        return

    message = reply_to_message or update.effective_message

    if message is None:
        return

    message_id = message.message_id
    chat_id = message.chat_id

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_to_message_id=message_id
        )
    except telegram.error.TelegramError:
        pass


async def send_subscription_update_message(bot: telegram.Bot, chat_id: int, text: str) -> None:
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=telegram.constants.ParseMode.MARKDOWN_V2
        )
    except telegram.error.TelegramError as error:
        logger.error(f'Failed to send the subscription update message: {error}')


def escape_v2_markdown_text(text: str, entity_type: typing.Optional[str] = None) -> str:
    return telegram.helpers.escape_markdown(
        text=text,
        version=2,
        entity_type=entity_type
    )


def escape_v2_markdown_text_link(text: str, url: str) -> str:
    escaped_text = escape_v2_markdown_text(text)
    escaped_url = escape_v2_markdown_text(
        text=url,
        entity_type=telegram.MessageEntity.TEXT_LINK
    )

    return f'[{escaped_text}]({escaped_url})'


ESCAPED_FULL_STOP = escape_v2_markdown_text('.')
ESCAPED_VERTICAL_LINE = escape_v2_markdown_text('|')
