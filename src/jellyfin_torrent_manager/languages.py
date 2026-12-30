"""The languages of subtitles, and the codes that files use for them."""

from __future__ import annotations

import re

# The code Jellyfin gets in the file name, other codes for the same language, and its name.
_TABLE = """
ar ara        Arabic
bg bul        Bulgarian
bn ben        Bengali
bs bos        Bosnian
ca cat        Catalan
cs cze ces    Czech
da dan        Danish
de ger deu    German
el gre ell    Greek
en eng        English
es spa        Spanish
et est        Estonian
eu baq eus    Basque
fa per fas    Persian
fi fin        Finnish
fr fre fra    French
gl glg        Galician
he heb iw     Hebrew
hi hin        Hindi
hr hrv scr    Croatian
hu hun        Hungarian
hy arm hye    Armenian
id ind        Indonesian
is ice isl    Icelandic
it ita        Italian
ja jpn        Japanese
ka geo kat    Georgian
kk kaz        Kazakh
ko kor        Korean
lt lit        Lithuanian
lv lav        Latvian
mk mac mkd    Macedonian
ml mal        Malayalam
ms may msa    Malay
nl dut nld    Dutch
no nor nob nb nno nn  Norwegian
pl pol        Polish
pt por pob    Portuguese
ro rum ron mo mol  Romanian
ru rus        Russian
sk slo slk    Slovak
sl slv        Slovenian
sq alb sqi    Albanian
sr srp scc    Serbian
sv swe        Swedish
ta tam        Tamil
te tel        Telugu
th tha        Thai
tl tgl fil    Filipino
tr tur        Turkish
uk ukr        Ukrainian
ur urd        Urdu
vi vie        Vietnamese
zh chi zho    Chinese
"""

NAMES: dict[str, str] = {}
_CODES: dict[str, str] = {}
for _line in _TABLE.split("\n"):
    if _line:
        *_codes, _name = _line.split()
        NAMES[_codes[0]] = _name
        _CODES |= dict.fromkeys([*_codes, _name.lower()], _codes[0])


def find_language(text: str | None) -> str | None:
    """The two-letter code for "eng", "en-US" or "English". None if it is not known."""
    text = (text or "").strip().lower()
    return _CODES.get(text) or _CODES.get(re.split(r"[-_ (]", text)[0])
