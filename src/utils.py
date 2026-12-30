# -*- coding: utf-8 -*-

import argparse
import base64
import collections
import html
import json
import logging
import time
import typing
import urllib.parse
import uuid

import lxml.etree
import lxml.html.builder
import requests
import requests_cache
import telegram
import telegram.ext

import complete_definition
import constants
import database
import parsed_definition

logger = logging.getLogger(__name__)


def get_raw_response(api_url: str) -> typing.Dict[str, typing.Any]:
    api_request = requests.get(api_url, timeout=10)
    api_final_url = api_request.url

    if not api_final_url.endswith(constants.DEX_API_JSON_PATH):
        api_request = requests.get(f'{api_final_url}{constants.DEX_API_JSON_PATH}', timeout=10)

    return api_request.json()


def get_image(url: str) -> bytes:
    with requests_cache.disabled():
        response = requests.get(url, timeout=10)

    response.raise_for_status()

    return response.content


def create_definition_url(raw_definition: typing.Dict[str, typing.Any], url: str) -> str:
    id = raw_definition['id']
    url_escaped = url.replace(' ', '')

    return f'{url_escaped}/{id}'


def create_footer(raw_definition: typing.Dict[str, typing.Any], definition_url: str) -> str:
    source_name = raw_definition['sourceName']
    author = raw_definition['userNick']

    author_url = f'{constants.DEX_AUTHOR_URL}/{urllib.parse.quote(author)}'

    return (
        f'{definition_url}\n'
        f'sursa: <a href="{constants.DEX_SOURCES_URL}">{source_name}</a> '
        f'adăugată de: <a href="{author_url}">{author}</a>'
    )


def get_message_limit(footer: str) -> int:
    message_limit = telegram.constants.MessageLimit.MAX_TEXT_LENGTH

    message_limit -= len(constants.DEFINITION_AND_FOOTER_SEPARATOR)
    message_limit -= len(footer)
    message_limit -= len(constants.ELLIPSIS)

    return message_limit


def get_links_limit(footer: str, prefix: str, suffix: str) -> int:
    root = lxml.html.fragment_fromstring(f'{prefix}{footer}{suffix}', create_parent=True)
    other_entities_count = len(root.xpath('.//*'))

    return constants.MESSAGE_ENTITIES_LIMIT - other_entities_count


def get_html(raw_definition: typing.Dict[str, typing.Any]) -> lxml.html.HtmlElement:
    html_rep = raw_definition['htmlRep']
    fragments = lxml.html.fragments_fromstring(html_rep)
    root = lxml.html.Element('root')

    text: typing.Optional[str] = None

    for fragment in fragments:
        if not isinstance(fragment, lxml.html.HtmlElement):
            if isinstance(fragment, str):
                text = fragment

            continue

        root.append(fragment)

    if text is not None and len(root) > 0:
        root[0].text = f'{text}{root[0].text}'

    return root


def replace_superscripts(root: lxml.html.HtmlElement, definition_url: str) -> None:
    for sup in root.findall('sup'):
        sup_text = sup.text_content()

        if not sup_text.strip():
            sup.drop_tag()

            continue

        superscript_text = get_superscript(sup_text)

        if superscript_text:
            sup.text = superscript_text
        elif not set(sup_text) <= constants.UNSUPPORTED_SUPERSCRIPT_CHARACTERS:
            logger.warning(f'Unsupported superscript "{sup_text}" in definition "{definition_url}"')


def get_word_link(word: str, bot_name: str) -> str:
    link = lxml.html.builder.A(word)
    link.set('href', constants.BOT_START_URL_FORMAT.format(bot_name, get_start_parameter(word)))

    return lxml.html.tostring(
        doc=link,
        encoding='unicode'
    )


def get_text_content(html_text: str) -> str:
    # Wrapping it manually keeps the leading whitespace, which `create_parent=True` strips.
    return lxml.html.fragment_fromstring(f'<div>{html_text}</div>').text_content()


def get_linked_html(html_text: str, links_limit: int, bot_name: str) -> str:
    text = get_text_content(html_text)

    linked_html_text = ''
    links_count = 0

    for element in constants.WORD_REGEX.finditer(text):
        word = element.group('word')
        other = element.group('other')

        if word is not None:
            if links_count >= links_limit:
                linked_html_text += constants.ELLIPSIS

                break

            linked_html_text += get_word_link(
                word=html.escape(word),
                bot_name=bot_name
            )

            links_count += 1

        if other is not None:
            linked_html_text += html.escape(other)

    return linked_html_text


def clean_html_element(element: lxml.html.HtmlElement) -> None:
    lxml.etree.strip_tags(element, '*')

    if element.tag not in ['b', 'i']:
        element.tag = 'i'

    # etree.strip_attributes(element, '*') should work too.
    # See https://bugs.launchpad.net/lxml/+bug/1846267.
    element.attrib.clear()


def get_parsed_definition(raw_definition: typing.Dict[str, typing.Any], definition_url: str, links_toggle: bool, cli_args: argparse.Namespace, bot_name: str, prefix='', suffix='', linkable_suffix='') -> parsed_definition.ParsedDefinition:
    definition_index = raw_definition['index']

    footer = create_footer(
        raw_definition=raw_definition,
        definition_url=definition_url
    )

    message_limit = get_message_limit(footer)
    links_limit = get_links_limit(footer, prefix, suffix)
    suffix_text_content = get_text_content(f'{suffix}{linkable_suffix}')
    root = get_html(raw_definition)

    definition_text: str
    definition_html_text = prefix
    elements: collections.abc.Iterator

    replace_superscripts(
        root=root,
        definition_url=definition_url
    )

    first_element = root[0] if len(root) else None
    is_starting_with_word = first_element is not None and first_element.tag == 'b' and not (root.text or '').strip()
    definition_bold_text = first_element.text_content() if is_starting_with_word else None

    if links_toggle:
        lxml.etree.strip_tags(root, '*')

        definition_text = root.text
        elements = constants.WORD_REGEX.finditer(root.text)
    else:
        definition_text = ''
        elements = root.iterchildren()

    definition_text_content = ''
    links_count = 0

    for element in elements:
        text_content = None
        extra_text_content = None
        html_text = None

        if links_toggle:
            word = element.group('word')
            other = element.group('other')

            if word is not None:
                text_content = html.escape(word)
                html_text = get_word_link(
                    word=text_content,
                    bot_name=bot_name
                )

            if other is not None:
                extra_text_content = html.escape(other)
        else:
            clean_html_element(element)

            text_content = element.text_content() + (element.tail or '')
            html_text = lxml.html.tostring(element).decode()

            definition_text += text_content

        if text_content:
            is_over_message_limit = len(definition_text_content) + len(text_content) + len(suffix_text_content) > message_limit
            is_over_links_limit = links_toggle and links_count >= links_limit

            if is_over_message_limit or is_over_links_limit:
                definition_html_text += constants.ELLIPSIS

                break
            else:
                definition_html_text += html_text
                definition_text_content += text_content

                if links_toggle:
                    links_count += 1

        if extra_text_content:
            definition_html_text += extra_text_content
            definition_text_content += extra_text_content

    definition_single_line_text = definition_text.replace('\n', ' ')

    definition_title: str
    definition_description: str

    if definition_bold_text:
        definition_word = definition_bold_text.strip().rstrip(',')

        definition_title = f'Definiția {definition_index + 1}: {definition_word}'
        definition_description = definition_single_line_text[len(definition_bold_text):].strip()
    else:
        definition_title = f'Definiția {definition_index + 1}'
        definition_description = definition_single_line_text

    definition_html_text += f'{constants.DEFINITION_AND_FOOTER_SEPARATOR}{footer}'
    definition_html_text += suffix

    if links_toggle:
        definition_html_text += get_linked_html(
            html_text=linkable_suffix,
            links_limit=links_limit - links_count,
            bot_name=bot_name
        )
    else:
        definition_html_text += linkable_suffix

    if cli_args.debug:
        logger.info(f'Result: {definition_index}: {definition_html_text}')

    return parsed_definition.ParsedDefinition(
        index=definition_index,
        title=definition_title,
        description=definition_description,
        html=definition_html_text,
        url=definition_url
    )


def get_complete_definition(definition: parsed_definition.ParsedDefinition, inline_keyboard_buttons: typing.List[typing.List[telegram.InlineKeyboardButton]]) -> complete_definition.CompleteDefinition:
    return complete_definition.CompleteDefinition(
        title=definition.title,
        description=definition.description,
        html=definition.html,
        url=definition.url,

        inline_keyboard_buttons=inline_keyboard_buttons
    )


def get_inline_query_definition_result(definition: complete_definition.CompleteDefinition) -> telegram.InlineQueryResultArticle:
    reply_markup = telegram.InlineKeyboardMarkup(definition.inline_keyboard_buttons)

    return telegram.InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title=definition.title,
        description=definition.description,
        thumbnail_url=constants.DEX_THUMBNAIL_URL,
        url=definition.url,
        reply_markup=reply_markup,
        input_message_content=telegram.InputTextMessageContent(
            message_text=definition.html,
            parse_mode=telegram.constants.ParseMode.HTML,
            link_preview_options=telegram.LinkPreviewOptions(is_disabled=True)
        )
    )


def get_query_definitions(update: telegram.Update, query: typing.Optional[str], links_toggle: bool, cli_args: argparse.Namespace, bot_name: str) -> typing.Tuple[typing.List[complete_definition.CompleteDefinition], int]:
    if cli_args.fragment:
        url = 'debug'

        raw_definitions = [{
            'id': 0,
            'htmlRep': cli_args.fragment,
            'sourceName': None,
            'userNick': None
        }]
    else:
        api_url = constants.DEX_DEFINITION_API_URL_FORMAT.format(query)
        raw_response = get_raw_response(api_url)

        raw_definitions = raw_response['definitions']

        url = constants.DEX_DEFINITION_URL

    definitions_count = len(raw_definitions)

    # Set the global index of the definitions.
    for index in range(definitions_count):
        raw_definitions[index]['index'] = index

    definitions: typing.List[complete_definition.CompleteDefinition] = []

    if cli_args.index is not None:
        if cli_args.index >= definitions_count:
            logger.warning('Index out of bounds')

            return definitions, 0

        raw_definitions = [raw_definitions[cli_args.index]]

    offset_string = None
    offset = 0

    inline_query = update.inline_query

    if inline_query is not None:
        offset_string = inline_query.offset

    if offset_string:
        offset = int(offset_string)

        if offset < definitions_count:
            raw_definitions = raw_definitions[offset:]

    for raw_definition in raw_definitions:
        definition_url = create_definition_url(
            raw_definition=raw_definition,
            url=url
        )
        parsed_definition_data = get_parsed_definition(
            raw_definition=raw_definition,
            definition_url=definition_url,
            links_toggle=links_toggle,
            cli_args=cli_args,
            bot_name=bot_name
        )
        inline_keyboard_buttons = get_definition_inline_keyboard_buttons(query, definitions_count, parsed_definition_data.index, links_toggle)
        complete_definition_data = get_complete_definition(
            definition=parsed_definition_data,
            inline_keyboard_buttons=inline_keyboard_buttons
        )

        definitions.append(complete_definition_data)

    return definitions, offset


def get_word_of_the_day_definition(date: typing.Optional[str], links_toggle: bool, cli_args: argparse.Namespace, bot_name: str, with_stop=False) -> complete_definition.CompleteDefinition:
    if date is not None:
        api_url = constants.DEX_SPECIFIC_WORD_OF_THE_DAY_URL_FORMAT.format(date)
        raw_response = get_raw_response(api_url)
    else:
        timestamp = int(time.time())
        api_url = constants.DEX_TODAY_WORD_OF_THE_DAY_URL_FORMAT.format(timestamp)

        with requests_cache.disabled():
            raw_response = get_raw_response(api_url)

    raw_day = raw_response['day']
    month = raw_response['month']

    raw_requested = raw_response['requested']
    raw_record = raw_requested['record']

    year = raw_record['year']
    reason = raw_record['reason']
    image_url = raw_record['image']
    image_author = raw_record['imageAuthor']

    raw_definition = raw_record['definition']
    raw_definition['index'] = 0

    day = f'{raw_day:0>2}'

    definition_url = constants.DEX_WORD_OF_THE_DAY_URL_FORMAT.format(f'{year}/{month}/{day}')
    prefix = f'<b>Cuvântul zilei {day}.{month}.{year}:</b>\n\n'
    suffix = '\n\n<b>Cheia alegerii:</b> '

    parsed_definition_data = get_parsed_definition(
        raw_definition=raw_definition,
        definition_url=definition_url,
        links_toggle=links_toggle,
        cli_args=cli_args,
        bot_name=bot_name,
        prefix=prefix,
        suffix=suffix,
        linkable_suffix=reason
    )
    inline_keyboard_buttons = get_subscription_notification_inline_keyboard_buttons(
        date=f'{year}/{month}/{day}',
        links_toggle=links_toggle,
        with_stop=with_stop
    )
    completed_definition_data = get_complete_definition(
        definition=parsed_definition_data,
        inline_keyboard_buttons=inline_keyboard_buttons
    )
    completed_definition_data.image_url = image_url
    completed_definition_data.image_author = image_author

    return completed_definition_data


def clear_definitions_cache(query: str) -> str:
    api_url = constants.DEX_DEFINITION_API_URL_FORMAT.format(query)

    cache = requests_cache.get_cache()

    if cache is not None and cache.contains(url=api_url):
        cache.delete(urls=[api_url])

        return f'Cache successfully deleted for "{query}"'
    else:
        return f'No cache for "{query}"'


def get_superscript(text: str) -> typing.Optional[str]:
    superscript = ''

    for letter in text:
        treated_letter = letter.replace('[', '(').replace(']', ')')

        if treated_letter not in constants.UNICODE_SUPERSCRIPTS:
            treated_letter = treated_letter.lower()

        if treated_letter not in constants.UNICODE_SUPERSCRIPTS:
            return None

        superscript += constants.UNICODE_SUPERSCRIPTS[treated_letter]

    return superscript


def get_definition_inline_keyboard_buttons(query: typing.Optional[str], definitions_count: int, offset: int, links_toggle: bool) -> typing.List[typing.List[telegram.InlineKeyboardButton]]:
    buttons: typing.List[typing.List[telegram.InlineKeyboardButton]] = []

    paging_buttons: typing.List[telegram.InlineKeyboardButton] = []
    links_toggle_buttons: typing.List[telegram.InlineKeyboardButton] = []

    if definitions_count > 1:
        is_first_page = offset == 0
        is_last_page = offset == definitions_count - 1

        previous_offset = offset - 1
        next_offset = offset + 1

        previous_text = constants.PREVIOUS_OVERLAP_PAGE_ICON if is_first_page else constants.PREVIOUS_PAGE_ICON
        current_text = f'{offset + 1} / {definitions_count}'
        next_text = constants.NEXT_OVERLAP_PAGE_ICON if is_last_page else constants.NEXT_PAGE_ICON

        if is_first_page:
            previous_offset = definitions_count - 1

        previous_data = {
            constants.BUTTON_DATA_QUERY_KEY: query,
            constants.BUTTON_DATA_OFFSET_KEY: previous_offset,
            constants.BUTTON_DATA_LINKS_TOGGLE_KEY: links_toggle
        }

        first_data = {
            constants.BUTTON_DATA_QUERY_KEY: query,
            constants.BUTTON_DATA_OFFSET_KEY: 0,
            constants.BUTTON_DATA_LINKS_TOGGLE_KEY: links_toggle
        }

        if is_last_page:
            next_offset = 0

        next_data = {
            constants.BUTTON_DATA_QUERY_KEY: query,
            constants.BUTTON_DATA_OFFSET_KEY: next_offset,
            constants.BUTTON_DATA_LINKS_TOGGLE_KEY: links_toggle
        }

        previous_button = telegram.InlineKeyboardButton(previous_text, callback_data=json.dumps(previous_data))

        if is_first_page:
            # TODO: Use the `disabled` parameter when python-telegram-bot supports Bot API 10.3.
            current_button = telegram.InlineKeyboardButton(current_text, api_kwargs={'disabled': {}})
        else:
            current_button = telegram.InlineKeyboardButton(current_text, callback_data=json.dumps(first_data))

        next_button = telegram.InlineKeyboardButton(next_text, callback_data=json.dumps(next_data))

        paging_buttons.append(previous_button)
        paging_buttons.append(current_button)
        paging_buttons.append(next_button)

    links_toggle_data = {
        constants.BUTTON_DATA_QUERY_KEY: query,
        constants.BUTTON_DATA_OFFSET_KEY: offset,
        constants.BUTTON_DATA_LINKS_TOGGLE_KEY: not links_toggle
    }

    links_toggle_text = constants.LINKS_TOGGLE_ON_TEXT if links_toggle else constants.LINKS_TOGGLE_OFF_TEXT
    links_toggle_button = telegram.InlineKeyboardButton(links_toggle_text, callback_data=json.dumps(links_toggle_data))
    links_toggle_buttons.append(links_toggle_button)

    inline_results_button = telegram.InlineKeyboardButton(constants.INLINE_RESULTS_BUTTON_TEXT, switch_inline_query_current_chat=query or '')
    links_toggle_buttons.append(inline_results_button)

    if len(paging_buttons) > 0:
        buttons.append(paging_buttons)

    buttons.append(links_toggle_buttons)

    return buttons


async def send_subscription_onboarding_message_if_needed(bot: telegram.Bot, user: telegram.User, chat_id: int) -> None:
    db_user = database.User.get_or_none(database.User.telegram_id == user.id)

    if db_user is None:
        return

    if db_user.subscription != database.User.Subscription.undetermined.value:
        return

    reply_markup = telegram.InlineKeyboardMarkup(get_subscription_onboarding_inline_keyboard_buttons())

    try:
        await bot.send_message(
            chat_id=chat_id,
            text='Vrei să primești cuvântul zilei?',
            reply_markup=reply_markup
        )
    except telegram.error.TelegramError as error:
        logger.error(f'Failed to send the subscription onboarding message: {error}')


async def send_subscription_accepted_message_if_needed(bot: telegram.Bot, user: telegram.User, chat_id: int) -> None:
    db_user = database.User.get_or_none(database.User.telegram_id == user.id)

    if db_user is None:
        return

    if db_user.subscription != database.User.Subscription.accepted.value:
        return

    await bot.send_message(
        chat_id=chat_id,
        text='Te-ai abonat să primești cuvântul zilei!',
    )


def get_subscription_onboarding_inline_keyboard_buttons() -> typing.List[typing.List[telegram.InlineKeyboardButton]]:
    no_data = {
        constants.BUTTON_DATA_IS_SUBSCRIPTION_ONBOARDING_KEY: True,
        constants.BUTTON_DATA_SUBSCRIPTION_STATE_KEY: database.User.Subscription.denied.value
    }

    no_button = telegram.InlineKeyboardButton(
        text='Nu',
        callback_data=json.dumps(no_data)
    )

    yes_data = {
        constants.BUTTON_DATA_IS_SUBSCRIPTION_ONBOARDING_KEY: True,
        constants.BUTTON_DATA_SUBSCRIPTION_STATE_KEY: database.User.Subscription.accepted.value
    }

    yes_button = telegram.InlineKeyboardButton(
        text='Da',
        callback_data=json.dumps(yes_data)
    )

    return [[no_button, yes_button]]


def get_subscription_notification_inline_keyboard_buttons(date: typing.Optional[str], links_toggle=False, with_stop=True) -> typing.List[typing.List[telegram.InlineKeyboardButton]]:
    links_toggle_data = {
        constants.BUTTON_DATA_DATE_KEY: date,
        constants.BUTTON_DATA_LINKS_TOGGLE_KEY: not links_toggle,
        constants.BUTTON_DATA_SUBSCRIPTION_STATE_KEY: None
    }

    links_toggle_text = constants.LINKS_TOGGLE_ON_TEXT if links_toggle else constants.LINKS_TOGGLE_OFF_TEXT

    links_toggle_button = telegram.InlineKeyboardButton(
        text=links_toggle_text,
        callback_data=json.dumps(links_toggle_data)
    )

    subscription_data: typing.Dict[str, typing.Any]
    subscription_text: str

    if with_stop:
        subscription_data = {
            constants.BUTTON_DATA_LINKS_TOGGLE_KEY: links_toggle,
            constants.BUTTON_DATA_SUBSCRIPTION_STATE_KEY: database.User.Subscription.revoked.value
        }

        subscription_text = 'Oprește'
    else:
        subscription_data = {
            constants.BUTTON_DATA_LINKS_TOGGLE_KEY: links_toggle,
            constants.BUTTON_DATA_SUBSCRIPTION_STATE_KEY: database.User.Subscription.accepted.value
        }

        subscription_text = 'Repornește'

    subscription_button = telegram.InlineKeyboardButton(
        text=subscription_text,
        callback_data=json.dumps(subscription_data)
    )

    return [[links_toggle_button, subscription_button]]


def base64_encode(string: str) -> str:
    """
    Removes any `=` used as padding from the encoded string.
    Copied from https://gist.github.com/cameronmaske/f520903ade824e4c30ab.
    """

    encoded = base64.urlsafe_b64encode(string.encode())

    return encoded.decode().rstrip('=')


def base64_decode(string: str) -> str:
    """
    Adds back in the required padding before decoding.
    Copied from https://gist.github.com/cameronmaske/f520903ade824e4c30ab.
    """

    padding = 4 - (len(string) % 4)
    string += '=' * padding

    return base64.urlsafe_b64decode(string).decode('utf-8')


def get_start_parameter(query: str) -> str:
    max_length = telegram.InlineQueryResultsButton.MAX_START_PARAMETER_LENGTH
    parameter = base64_encode(query)

    if len(parameter) <= max_length:
        return parameter

    prefix = constants.TRIMMED_QUERY_START_PARAMETER_PREFIX

    # Every 3 bytes are encoded as 4 characters, so a multiple of 3 bytes is encoded without padding.
    max_bytes = (max_length - len(prefix)) // 4 * 3
    trimmed_query = query

    while len(trimmed_query.encode()) > max_bytes or len(trimmed_query.encode()) % 3 != 0:
        trimmed_query = trimmed_query[:-1]

    return prefix + base64_encode(trimmed_query)


def is_trimmed_query_start_parameter(parameter: str) -> bool:
    return len(parameter) % 4 == 1 and parameter.startswith(constants.TRIMMED_QUERY_START_PARAMETER_PREFIX)
