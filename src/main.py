#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import asyncio
import configparser
import datetime
import json
import logging
import os
import sys
import typing
import weakref

import httpx
import pytz
import requests_cache
import telegram.ext
import telegram.request
import tenacity

import constants
import custom_logger
import database
import telegram_utils
import utils

custom_logger.configure_root_logger()

database.run_migrations()

os.environ['PTB_TIMEDELTA'] = '1'

logger = logging.getLogger(__name__)

BOT_NAME: str
BOT_TOKEN: str

ADMIN_USER_ID: int

application: telegram.ext.Application

worker_semaphore: asyncio.Semaphore
chat_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


async def create_or_update_user(bot: telegram.Bot, user: telegram.User) -> None:
    db_user = await database.User.create_or_update_user(
        id=user.id,
        username=user.username,
        bot=bot,
        admin_id=ADMIN_USER_ID
    )

    if db_user is not None:
        prefix = 'New user:'

        try:
            await bot.send_message(
                chat_id=ADMIN_USER_ID,
                text=(
                    f'{telegram_utils.escape_v2_markdown_text(prefix)} '
                    f'{db_user.get_markdown_description()}'
                ),
                parse_mode=telegram.constants.ParseMode.MARKDOWN_V2
            )
        except telegram.error.TelegramError as error:
            logger.error(f'Failed to send the new user message: {error}')


async def start_command_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message

    if message is None:
        return

    bot = context.bot

    chat_id = message.chat_id
    user = message.from_user

    args = context.args or []
    query = ' '.join(args)
    is_query_trimmed = utils.is_trimmed_query_start_parameter(query)

    if is_query_trimmed:
        query = query[len(constants.TRIMMED_QUERY_START_PARAMETER_PREFIX):]

    try:
        query = utils.base64_decode(query)
    except UnicodeDecodeError:
        pass

    if user is not None:
        await create_or_update_user(bot, user)

    if query:
        query_text = f'{query}…' if is_query_trimmed else query
        query_message = await bot.send_message(chat_id, query_text)
        message_id = query_message.message_id

        if is_query_trimmed:
            await bot.send_message(
                chat_id=chat_id,
                text='Cuvântul este prea lung pentru a putea fi căutat rapid. Poți să-l scrii direct aici în chat.',
                reply_to_message_id=message_id
            )

            return

        try:
            await bot.send_chat_action(chat_id, telegram.constants.ChatAction.TYPING)

            links_toggle = False

            (definitions, offset) = await run_in_worker(utils.get_query_definitions, update, query, links_toggle, cli_args, BOT_NAME)

            if len(definitions) == 0:
                await telegram_utils.send_no_results_message(bot, chat_id, message_id, query)
            else:
                definition = definitions[offset]
                reply_markup = telegram.InlineKeyboardMarkup(definition.inline_keyboard_buttons)

                await bot.send_message(
                    chat_id=chat_id,
                    text=definition.html,
                    reply_markup=reply_markup,
                    parse_mode=telegram.constants.ParseMode.HTML,
                    link_preview_options=telegram.LinkPreviewOptions(is_disabled=True),
                    reply_to_message_id=message_id
                )

                if user is not None:
                    await utils.send_subscription_onboarding_message_if_needed(
                        bot=bot,
                        user=user,
                        chat_id=chat_id
                    )
        except Exception as error:
            log_update_error(update, error)

            await telegram_utils.send_error_message(update, context, query_message)
    else:
        reply_button = telegram.InlineKeyboardButton('Încearcă', switch_inline_query='cuvânt')
        reply_markup = telegram.InlineKeyboardMarkup([[reply_button]])

        first_phrase = 'Salut, sunt un bot care caută definiții pentru cuvinte folosind'
        link = telegram_utils.escape_v2_markdown_text_link(
            text='dexonline.ro',
            url='http://dexonline.ro'
        )

        second_phrase_1 = 'Poți scrie direct cuvântul căutat aici în chat sau poți să scrii "@'
        second_phrase_2 = '_cuvânt_"'
        second_phrase_3 = 'în orice alt chat.'

        await bot.send_message(
            chat_id=chat_id,
            text=(
                f'{telegram_utils.escape_v2_markdown_text(first_phrase)} {link}{telegram_utils.ESCAPED_FULL_STOP}\n'

                f'{telegram_utils.escape_v2_markdown_text(second_phrase_1)}{BOT_NAME} '
                f'{second_phrase_2} {telegram_utils.escape_v2_markdown_text(second_phrase_3)}'
            ),
            reply_markup=reply_markup,
            parse_mode=telegram.constants.ParseMode.MARKDOWN_V2
        )


async def subscribe_command_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message

    if message is None:
        return

    bot = context.bot

    chat_id = message.chat_id
    user = message.from_user

    if user is None:
        return

    await create_or_update_user(bot, user)

    db_user: database.User = database.User.get_or_none(database.User.telegram_id == user.id)

    if db_user is None:
        return

    if db_user.subscription != database.User.Subscription.accepted.value:
        db_user.subscription = database.User.Subscription.accepted.value
        db_user.save()

        subscription_update_message = db_user.get_subscription_update_message()

        await telegram_utils.send_subscription_update_message(
            bot=bot,
            chat_id=ADMIN_USER_ID,
            text=subscription_update_message
        )

    await utils.send_subscription_accepted_message_if_needed(
        bot=bot,
        user=user,
        chat_id=chat_id
    )


async def logs_command_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message

    if message is None:
        return

    bot = context.bot

    chat_id = message.chat_id

    if not await telegram_utils.check_admin(bot, message, ADMIN_USER_ID):
        return

    try:
        await bot.send_document(chat_id, open('errors.log', 'rb'), read_timeout=20, write_timeout=None)
    except telegram.error.TelegramError:
        await bot.send_message(chat_id, 'Log is empty')


async def users_command_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message

    if message is None:
        return

    bot = context.bot

    chat_id = message.chat_id

    if not await telegram_utils.check_admin(bot, message, ADMIN_USER_ID):
        return

    args = context.args or []

    await bot.send_message(
        chat_id=chat_id,
        text=database.User.get_users_table(
            sorted_by_updated_at='updated' in args,
            include_only_subscribed='subscribed' in args
        ),
        parse_mode=telegram.constants.ParseMode.MARKDOWN_V2
    )


async def clear_command_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message

    if message is None:
        return

    bot = context.bot

    chat_id = message.chat_id

    if not await telegram_utils.check_admin(bot, message, ADMIN_USER_ID):
        return

    args = context.args or []

    for query in args:
        await bot.send_message(chat_id, utils.clear_definitions_cache(query))


async def inline_query_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    inline_query = update.inline_query

    if inline_query is None:
        return

    bot = context.bot

    user = inline_query.from_user

    await create_or_update_user(bot, user)

    query = None

    if not cli_args.fragment:
        if cli_args.query:
            query = cli_args.query
        else:
            query = inline_query.query

        if not query:
            return

    if not cli_args.server:
        user_identification = f'#{user.id}'
        user_name = None

        if user.first_name and user.last_name:
            user_name = f'{user.first_name} {user.last_name}'
        elif user.first_name:
            user_name = user.first_name
        elif user.last_name:
            user_name = user.last_name

        if user_name:
            user_identification += f': {user_name}'

        if user.username:
            user_identification += f' (@{user.username})'

        user_identification += ':'

        logger.info(f'{user_identification} {query}')

    links_toggle = False

    (definitions, offset) = await run_in_worker(utils.get_query_definitions, update, query, links_toggle, cli_args, BOT_NAME)

    definitions_count = len(definitions)

    no_results_text = None
    no_results_parameter = None

    if definitions_count == 0:
        no_results_text = 'Niciun rezultat'
        no_results_parameter = utils.get_start_parameter(query) if query is not None else ''
    else:
        definitions = definitions[:telegram.constants.InlineQueryLimit.RESULTS]

    cache_time = int(constants.RESULTS_CACHE_TIME.total_seconds())

    if cli_args.debug:
        cache_time = 0

    next_offset = None

    if definitions_count > len(definitions):
        next_offset = str(offset + telegram.constants.InlineQueryLimit.RESULTS)

    definitions_results = list(map(utils.get_inline_query_definition_result, definitions))

    await inline_query.answer(
        results=definitions_results,
        cache_time=cache_time,
        next_offset=next_offset,
        button=telegram.InlineQueryResultsButton(
            text=no_results_text,
            start_parameter=no_results_parameter
        ) if no_results_text is not None else None
    )


async def message_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message

    if message is None:
        return

    bot = context.bot

    message_id = message.message_id
    query = message.text
    chat_id = message.chat.id
    user = message.from_user

    if user is not None:
        await create_or_update_user(bot, user)

    if message.via_bot is not None:
        return

    await bot.send_chat_action(chat_id, telegram.constants.ChatAction.TYPING)

    links_toggle = False

    (definitions, offset) = await run_in_worker(utils.get_query_definitions, update, query, links_toggle, cli_args, BOT_NAME)

    if len(definitions) == 0:
        await telegram_utils.send_no_results_message(bot, chat_id, message_id, query or '')
    else:
        definition = definitions[offset]
        reply_markup = telegram.InlineKeyboardMarkup(definition.inline_keyboard_buttons)

        await bot.send_message(
            chat_id=chat_id,
            text=definition.html,
            reply_markup=reply_markup,
            parse_mode=telegram.constants.ParseMode.HTML,
            link_preview_options=telegram.LinkPreviewOptions(is_disabled=True),
            reply_to_message_id=message_id
        )

    if user is not None:
        await utils.send_subscription_onboarding_message_if_needed(
            bot=bot,
            user=user,
            chat_id=chat_id
        )


async def message_answer_handler(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    callback_query = update.callback_query

    if callback_query is None:
        return

    try:
        await handle_button_press(update, context, callback_query)
    except telegram.error.BadRequest as error:
        if 'message is not modified' not in error.message.lower():
            raise

    await callback_query.answer()


async def handle_button_press(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE, callback_query: telegram.CallbackQuery) -> None:
    bot = context.bot

    raw_callback_data = callback_query.data

    if not raw_callback_data:
        return

    callback_data = json.loads(raw_callback_data)

    if not callback_data:
        return

    is_inline = callback_query.inline_message_id is not None
    chat_id = 0

    message_id = 0
    inline_message_id: typing.Optional[str] = None

    wotd_date: typing.Optional[str] = None

    if constants.BUTTON_DATA_DATE_KEY in callback_data:
        wotd_date = callback_data[constants.BUTTON_DATA_DATE_KEY]

    if is_inline:
        inline_message_id = callback_query.inline_message_id

        if inline_message_id is None:
            return

    else:
        callback_message = callback_query.message

        if callback_message is None:
            return

        chat_id = callback_message.chat_id
        message_id = callback_message.message_id

        if wotd_date is None:
            text = callback_message.text
            match = constants.WORD_OF_THE_DAY_DATE_REGEX.search(text)

            if match is not None:
                raw_day = match.group('day')
                month = match.group('month')
                year = match.group('year')

                day = f'{raw_day:0>2}'

                wotd_date = f'{year}/{month}/{day}'

    links_toggle = False

    if constants.BUTTON_DATA_LINKS_TOGGLE_KEY in callback_data:
        links_toggle = callback_data[constants.BUTTON_DATA_LINKS_TOGGLE_KEY]

    if constants.BUTTON_DATA_SUBSCRIPTION_STATE_KEY in callback_data:
        state: int = callback_data[constants.BUTTON_DATA_SUBSCRIPTION_STATE_KEY]
        user = update.effective_user

        if user is None:
            return

        user_id = user.id

        db_user: database.User = database.User.get_or_none(database.User.telegram_id == user_id)

        if db_user is not None:
            is_toggling_links = state is None

            if is_toggling_links:
                is_active = db_user.subscription != database.User.Subscription.revoked.value
                definition = await run_in_worker(utils.get_word_of_the_day_definition,
                    date=wotd_date,
                    links_toggle=links_toggle,
                    cli_args=cli_args,
                    bot_name=BOT_NAME,
                    with_stop=is_active
                )
                reply_markup = telegram.InlineKeyboardMarkup(definition.inline_keyboard_buttons)

                await bot.edit_message_text(
                    text=definition.html,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=reply_markup,
                    parse_mode=telegram.constants.ParseMode.HTML,
                    link_preview_options=telegram.LinkPreviewOptions(is_disabled=True)
                )
            else:
                subscription = database.User.Subscription(state)

                db_user.subscription = subscription.value
                db_user.save()

                if constants.BUTTON_DATA_IS_SUBSCRIPTION_ONBOARDING_KEY in callback_data:
                    try:
                        await bot.delete_message(
                            chat_id=chat_id,
                            message_id=message_id
                        )
                    except telegram.error.TelegramError:
                        pass
                else:
                    is_active = db_user.subscription != database.User.Subscription.revoked.value
                    reply_markup = telegram.InlineKeyboardMarkup(utils.get_subscription_notification_inline_keyboard_buttons(
                        date=wotd_date,
                        links_toggle=links_toggle,
                        with_stop=is_active
                    ))

                    await callback_query.edit_message_reply_markup(reply_markup)

                subscription_update_message = db_user.get_subscription_update_message()

                await telegram_utils.send_subscription_update_message(
                    bot=bot,
                    chat_id=ADMIN_USER_ID,
                    text=subscription_update_message
                )

                try:
                    await utils.send_subscription_accepted_message_if_needed(
                        bot=bot,
                        user=user,
                        chat_id=chat_id
                    )
                except telegram.error.TelegramError as error:
                    logger.error(f'Failed to send the subscription accepted message: {error}')
    else:
        query: typing.Optional[str] = callback_data[constants.BUTTON_DATA_QUERY_KEY]
        offset = callback_data[constants.BUTTON_DATA_OFFSET_KEY]

        (definitions, _offset) = await run_in_worker(utils.get_query_definitions, update, query, links_toggle, cli_args, BOT_NAME)
        definition = definitions[offset]
        reply_markup = telegram.InlineKeyboardMarkup(definition.inline_keyboard_buttons)

        if is_inline:
            await bot.edit_message_text(
                text=definition.html,
                inline_message_id=inline_message_id,
                reply_markup=reply_markup,
                parse_mode=telegram.constants.ParseMode.HTML,
                link_preview_options=telegram.LinkPreviewOptions(is_disabled=True)
            )
        else:
            await bot.edit_message_text(
                text=definition.html,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
                parse_mode=telegram.constants.ParseMode.HTML,
                link_preview_options=telegram.LinkPreviewOptions(is_disabled=True)
            )


async def sleep_while_running(seconds: float) -> None:
    loop = asyncio.get_running_loop()
    end_time = loop.time() + seconds

    while application.running and (remaining_seconds := end_time - loop.time()) > 0:
        await asyncio.sleep(min(remaining_seconds, 1))


async def get_word_of_the_day_image(url: typing.Optional[str]) -> typing.Optional[bytes]:
    if url is None:
        return None

    try:
        async for attempt in tenacity.AsyncRetrying(
            sleep=sleep_while_running,
            wait=tenacity.wait_exponential(),
            stop=tenacity.stop_after_attempt(5),
            before_sleep=tenacity.before_sleep_log(logger, logging.ERROR),
            reraise=True
        ):
            with attempt:
                return await asyncio.to_thread(utils.get_image, url)
    except Exception as error:
        logger.exception(f'Failed to download the word of the day image: {error}')

    return None


async def word_of_the_day_job_handler(context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    date: typing.Optional[str] = None
    job = context.job

    if job is not None and isinstance(job.data, datetime.date):
        date = job.data.strftime('%Y/%m/%d')

    retry_time_unit = 0.125 if cli_args.debug else 60

    try:
        async for attempt in tenacity.AsyncRetrying(
            sleep=sleep_while_running,
            wait=tenacity.wait_exponential(multiplier=retry_time_unit, max=60 * retry_time_unit),
            stop=tenacity.stop_after_delay(4 * 60 * retry_time_unit),
            before_sleep=tenacity.before_sleep_log(logger, logging.ERROR),
            reraise=True
        ):
            # Stopping the bot waits for this job to finish.
            if not application.running:
                return

            with attempt:
                definition = await asyncio.to_thread(utils.get_word_of_the_day_definition,
                    date=date,
                    links_toggle=False,
                    cli_args=cli_args,
                    bot_name=BOT_NAME,
                    with_stop=True
                )
    except Exception as error:
        logger.exception(f'Failed to fetch the word of the day: {error}')

        await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text='Failed to fetch the word of the day'
        )

        return

    url = definition.image_url
    image = await get_word_of_the_day_image(url)
    image_file_id: typing.Optional[str] = None

    reply_markup = telegram.InlineKeyboardMarkup(definition.inline_keyboard_buttons)
    users = database.User.select().where(database.User.subscription == database.User.Subscription.accepted.value)

    for user in users:
        id = user.telegram_id

        def log_text_retry(retry_state: tenacity.RetryCallState) -> None:
            error = retry_state.outcome.exception() if retry_state.outcome is not None else None

            logger.error(f'Retrying to send the word of the day text to the user {id}: {error}')

        try:
            async for attempt in tenacity.AsyncRetrying(
                retry=tenacity.retry_if_exception(telegram_utils.is_unsent_network_error),
                wait=tenacity.wait_exponential(),
                stop=tenacity.stop_after_attempt(3),
                before_sleep=log_text_retry,
                reraise=True
            ):
                with attempt:
                    await context.bot.send_message(
                        chat_id=id,
                        text=definition.html,
                        reply_markup=reply_markup,
                        parse_mode=telegram.constants.ParseMode.HTML,
                        link_preview_options=telegram.LinkPreviewOptions(is_disabled=True),
                        disable_notification=True
                    )
        except telegram.error.Forbidden:
            try:
                await mark_user_as_blocked(context.bot, id)
            except Exception as error:
                logger.exception(f'Failed to mark the user {id} as blocked: {error}')

            continue
        except Exception as error:
            logger.exception(f'Failed to send the word of the day text to the user {id}: {error}')

            continue

        if url is not None and image is not None:
            caption = f'© imagine {definition.image_author}'

            try:
                if url.endswith('gif'):
                    message = await context.bot.send_animation(
                        chat_id=id,
                        animation=image_file_id or image,
                        filename=os.path.basename(url),
                        caption=caption,
                        disable_notification=True,
                        read_timeout=20,
                        write_timeout=None
                    )

                    if message.animation is not None:
                        image_file_id = message.animation.file_id
                else:
                    message = await context.bot.send_photo(
                        chat_id=id,
                        photo=image_file_id or image,
                        caption=caption,
                        disable_notification=True,
                        read_timeout=20,
                        write_timeout=None
                    )

                    image_file_id = max(message.photo, key=lambda photo_size: photo_size.width * photo_size.height).file_id
            except telegram.error.Forbidden:
                try:
                    await mark_user_as_blocked(context.bot, id)
                except Exception as error:
                    logger.exception(f'Failed to mark the user {id} as blocked: {error}')
            except Exception as error:
                logger.exception(f'Failed to send the word of the day image to the user {id}: {error}')

    sent_messages = len(users)

    try:
        await context.bot.send_message(
            chat_id=ADMIN_USER_ID,
            text=f'''Sent {sent_messages} word of the day message{'s' if sent_messages > 1 else ''}'''
        )
    except Exception:
        pass


def log_update_error(update: object, error: typing.Optional[Exception]) -> None:
    update_str = update.to_dict() if isinstance(update, telegram.Update) else str(update)

    logger.error(f'Update "{json.dumps(update_str, indent=4, ensure_ascii=False)}" caused error "{error}"')


async def error_handler(update: object, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
    log_update_error(update, context.error)

    if isinstance(update, telegram.Update):
        await telegram_utils.send_error_message(update, context)


async def mark_user_as_blocked(bot: telegram.Bot, chat_id: int) -> None:
    db_user: database.User = database.User.get_or_none(database.User.telegram_id == chat_id)
    blocked_status = database.User.Subscription.blocked.value

    if db_user is not None and db_user.subscription != blocked_status:
        db_user.subscription = blocked_status
        db_user.save()

        subscription_update_message = db_user.get_subscription_update_message()

        await telegram_utils.send_subscription_update_message(
            bot=bot,
            chat_id=ADMIN_USER_ID,
            text=subscription_update_message
        )


def with_chat_lock(callback: typing.Callable[[telegram.Update, telegram.ext.ContextTypes.DEFAULT_TYPE], typing.Awaitable[None]]) -> typing.Callable[[telegram.Update, telegram.ext.ContextTypes.DEFAULT_TYPE], typing.Awaitable[None]]:
    async def locked_callback(update: telegram.Update, context: telegram.ext.ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat

        if chat is None:
            return

        # The lock is removed automatically once no message uses it anymore.
        chat_lock = chat_locks.setdefault(chat.id, asyncio.Lock())

        async with chat_lock:
            await callback(update, context)

    return locked_callback


async def run_in_worker[**P, T](function: typing.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    async with worker_semaphore:
        return await asyncio.to_thread(function, *args, **kwargs)


async def post_init(application: telegram.ext.Application) -> None:
    global worker_semaphore
    worker_semaphore = asyncio.Semaphore(4)

    logger.info('Bot started. Press Ctrl-C to stop.')

    try:
        await application.bot.send_message(ADMIN_USER_ID, 'Bot has started')
    except telegram.error.TelegramError as error:
        logger.error(f'Failed to send the startup message: {error}')


def main() -> None:
    application.add_handler(telegram.ext.CommandHandler('start', with_chat_lock(start_command_handler)))
    application.add_handler(telegram.ext.CommandHandler('subscribe', with_chat_lock(subscribe_command_handler)))

    application.add_handler(telegram.ext.CommandHandler('logs', with_chat_lock(logs_command_handler)))
    application.add_handler(telegram.ext.CommandHandler('users', with_chat_lock(users_command_handler)))
    application.add_handler(telegram.ext.CommandHandler('clear', with_chat_lock(clear_command_handler)))

    application.add_handler(telegram.ext.InlineQueryHandler(inline_query_handler))

    application.add_handler(telegram.ext.MessageHandler(telegram.ext.filters.TEXT & ~telegram.ext.filters.COMMAND, with_chat_lock(message_handler)))
    application.add_handler(telegram.ext.CallbackQueryHandler(message_answer_handler))

    application.add_error_handler(error_handler)

    if cli_args.debug:
        logger.info('Started polling')

        application.run_polling()
    else:
        if cli_args.server and not cli_args.polling:
            logger.info('Started webhook')

            if config:
                webhook = config['Webhook']

                port = int(webhook['Port'])
                key = webhook['Key']
                cert = webhook['Cert']
                url = webhook['Url'] + BOT_TOKEN

                application.run_webhook(
                    listen='0.0.0.0',
                    port=port,
                    url_path=BOT_TOKEN,
                    key=key,
                    cert=cert,
                    webhook_url=url
                )
            else:
                logger.error('Missing bot webhook config')

                return
        else:
            logger.info('Started polling')

            application.run_polling()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()

    parser.add_argument('-d', '--debug', action='store_true')

    parser.add_argument('-q', '--query')
    parser.add_argument('-i', '--index', type=int)
    parser.add_argument('-f', '--fragment')
    parser.add_argument('-w', '--word-of-the-day', nargs='?', const=True, type=datetime.date.fromisoformat, metavar='DATE')

    parser.add_argument('-p', '--polling', action='store_true')
    parser.add_argument('-s', '--server', action='store_true')

    cli_args = parser.parse_args()

    if cli_args.debug:
        logger.info('Debug')

    config = None

    try:
        config = configparser.ConfigParser()

        config.read('config.cfg')

        BOT_NAME = config.get('Telegram', 'Name' if cli_args.server else 'TestName')
        BOT_TOKEN = config.get('Telegram', 'Key' if cli_args.server else 'TestKey')

        ADMIN_USER_ID = config.getint('Telegram', 'Admin')
    except configparser.Error as error:
        logger.error(f'Config error: {error}')

        sys.exit(1)

    if not BOT_TOKEN:
        logger.error('Missing bot token')

        sys.exit(2)

    application = (
        telegram.ext.Application.builder()
        .token(BOT_TOKEN)
        .defaults(telegram.ext.Defaults(block=False))
        .request(telegram.request.HTTPXRequest(
            read_timeout=20,
            httpx_kwargs={
                'transport': httpx.AsyncHTTPTransport(
                    limits=httpx.Limits(max_connections=8),
                    retries=3
                )
            }
        ))
        .rate_limiter(telegram.ext.AIORateLimiter())
        .post_init(post_init)
        .build()
    )
    job_queue = application.job_queue

    requests_cache.install_cache(expire_after=constants.RESULTS_CACHE_TIME)

    if cli_args.query or cli_args.fragment:
        class DummyInlineQuery(telegram.InlineQuery):
            async def answer(self, *args, **kwargs):
                return True

        dummy_inline_query = DummyInlineQuery(
            id='0',
            from_user=telegram.User(
                id=0,
                first_name='Dummy',
                is_bot=False
            ),
            query='',
            offset=''
        )

        dummy_update = telegram.Update(0, inline_query=dummy_inline_query)

        dummy_context = telegram.ext.CallbackContext(application)

        asyncio.run(inline_query_handler(dummy_update, dummy_context))
    else:
        timezone = pytz.timezone('Europe/Bucharest')
        time = datetime.time(
            hour=12,
            minute=0,
            second=0
        )
        date = datetime.datetime.combine(datetime.datetime.today(), time)
        local_time = timezone.localize(date).timetz()

        job_queue.run_daily(
            callback=word_of_the_day_job_handler,
            time=local_time
        )

        if cli_args.word_of_the_day:
            word_of_the_day_date = cli_args.word_of_the_day if isinstance(cli_args.word_of_the_day, datetime.date) else None

            job_queue.run_once(
                callback=word_of_the_day_job_handler,
                when=0,
                data=word_of_the_day_date,
                job_kwargs={
                    'misfire_grace_time': None
                }
            )

        main()
