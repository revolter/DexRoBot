# -*- coding: utf-8 -*-

import dataclasses


@dataclasses.dataclass
class ParsedDefinition:
    index: int
    title: str
    description: str
    html: str
    url: str
