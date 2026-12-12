# SPDX-License-Identifier: GPL-2.0-or-later
"""fonts - which font file draws which language, for vposd and vpapi.

The Latin fonts (Liberation Sans, else DejaVu Sans) draw Latin, Cyrillic
and Greek. The image adds Noto Sans CJK (SIL Open Font License 1.1) as two
region fonts, Simplified Chinese and Japanese, in the slot's software layer
(/storage/.vp/fonts, next to vpapi/): Chinese and Japanese draw many of the
same characters differently, so a page's language picks one. Both carry
Latin letters too, so a mixed label draws in one font.

Fonts are looked for in that directory, then in each directory of the
SYMPHONYVP_FONTS environment variable (separated by ":"), then in any the
caller adds (vposd's --fonts). The Latin fonts are first looked for where
the system keeps them.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SLOT_FONTS = os.path.normpath(os.path.join(HERE, '..', 'fonts'))
ENV = 'SYMPHONYVP_FONTS'

# The system's own fonts (Kodi's skin copy of NotoSans is a reduced font that
# draws wrong letters).
SYSTEM_LATIN = ('/usr/share/fonts/liberation/LiberationSans-Regular.ttf',
                '/usr/share/kodi/media/Fonts/DejaVuSans.ttf')
LATIN_NAMES = ('LiberationSans-Regular.ttf', 'DejaVuSans.ttf')
CJK = {'zh': 'NotoSansSC-Regular.otf', 'ja': 'NotoSansJP-Regular.otf'}
# Languages written in Latin, Cyrillic or Greek letters: what the Latin fonts draw.
LATIN_LANGS = ('en', 'ru', 'es', 'de', 'fr', 'it', 'pt', 'nl', 'sv', 'da', 'nb', 'no', 'fi', 'pl',
               'cs', 'sk', 'hu', 'ro', 'hr', 'sl', 'tr', 'uk', 'bg', 'sr', 'el', 'ca', 'et', 'lv', 'lt')


def search_dirs(extra=()):
    """Where font files are looked for, in order."""
    out = [SLOT_FONTS]
    out += [d for d in os.environ.get(ENV, '').split(':') if d]
    out += [d for d in extra if d]
    return out


def lang_key(lang):
    """The language part of a tag: 'zh-CN' -> 'zh', 'ja_JP' -> 'ja', None -> 'en'."""
    return (str(lang or 'en').replace('_', '-').split('-')[0].lower()) or 'en'


def _find(name, dirs):
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return None


def latin_path(dirs):
    return next((p for p in SYSTEM_LATIN if os.path.isfile(p)), None) or \
        next((p for p in (_find(n, dirs) for n in LATIN_NAMES) if p), None)


def path_for(lang, dirs):
    """The font file a page in `lang` is drawn in (None: Pillow's own)."""
    name = CJK.get(lang_key(lang))
    return (name and _find(name, dirs)) or latin_path(dirs)


def langs(dirs):
    """The languages the box's fonts draw: GET /api/menu's `langs`."""
    return list(LATIN_LANGS) + [k for k, name in CJK.items() if _find(name, dirs)]
