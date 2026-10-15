"""General-text rules for tools.corpus.normalize: the specifics everyday text is
full of (years, decades, times and time zones, dates, money, units, fractions,
phone numbers, ranges, codes, versions, roman numerals, abbreviations, math).

Each rule is a (regex, function) pass; normalize runs them in order before its
own leftovers pass (decimals, then cardinals). Conventions follow US speech:

  1999 -> nineteen ninety nine, 2008 -> two thousand eight, 2010 -> twenty ten;
          a bare four-digit number is a year only with a cue ("in", "since",
          "the", a month...) or at a clause end, otherwise a quantity
  0930 -> oh nine thirty, 1430 hours -> fourteen thirty hours
  03/09 -> March ninth (a leading zero or a date cue says it is a date), else a fraction
  $3.5 million -> three point five million dollars; 555-0123 -> digit groups
  21-14 -> twenty one to fourteen; B12 -> B twelve; Henry VIII -> Henry the eighth

Letters meant to be spelled out are followed by LETTER (U+2060, word joiner) so
the frontend can read them as letter names: espeak reads a lone "A" as the
article ("uh"), so "7:45 a.m." and "Gate A" would otherwise come out wrong.
"""
import re

LETTER = '⁠'


def spell(letters: str) -> str:
    return ' '.join(c.upper() + LETTER for c in letters)


# ---------------------------------------------------------------------------
# numbers (imported lazily from normalize to avoid a cycle)

def _n():
    from tools.corpus import normalize as N
    return N


def number(s: str) -> str:
    """'1,250' -> one thousand two hundred fifty, '3.5' -> three point five, '-5' -> minus five."""
    N = _n()
    neg = s.startswith('-')
    s = s.lstrip('-').replace(',', '')
    out = N._decimal(s) if '.' in s else N.cardinal(int(s))
    return ('minus ' + out) if neg else out


def plural_word(words: str) -> str:
    """nineteen eighty -> nineteen eighties, two thousand -> two thousands."""
    head, _, last = words.rpartition(' ')
    last = last[:-1] + 'ies' if last.endswith('y') else last + 's'
    return (head + ' ' + last).strip()


# ---------------------------------------------------------------------------
# years

_YEAR_CUE = (r"(?:in|since|by|from|until|till|before|after|of|circa|c\.|year|around|during|through|to|and|"
             r"summer|winter|spring|fall|autumn|early|late|mid|the|class|January|February|March|April|May|"
             r"June|July|August|September|October|November|December|[A-Z][a-z]+'s)")
_YEAR_RE = re.compile(r"(?<![\d,.$£€#])\b(1[0-9]\d\d|20\d\d)\b(?![\d,]\d|\.\d|\s*%)(?P<era>\s*(?:AD|BC|BCE|CE)\b)?")


def _year(m):
    N = _n()
    s, y = m.string, m.group(1)
    before = s[:m.start()]
    after = s[m.end():]
    cue = re.search(_YEAR_CUE + r"\s+$", before, re.I) is not None
    clause_end = re.match(r"\s*(?:$|[,.;:!?)—])", after) is not None
    lower_noun = re.match(r"\s+[a-z]", after) is not None
    if m.group('era') or cue or (clause_end and int(y) >= 1100) or (int(y) >= 1900 and not lower_noun):
        out = N.paired(y)
        if int(y) < 1100 and y[1] == '0' and y[2] != '0':    # 1066 -> ten sixty six
            out = N.cardinal(int(y[:2])) + ' ' + N.cardinal(int(y[2:]))
        return out + (' ' + spell(m.group('era').strip()) if m.group('era') else '')
    return m.group(0)


def _decade(m):
    N = _n()
    full, short = m.group(1), m.group(2)
    if full:
        return plural_word(N.paired(full))
    return plural_word(N.cardinal(int(short)))


# ---------------------------------------------------------------------------
# times

TIMEZONES = {'ET': 'Eastern', 'CT': 'Central', 'MT': 'Mountain', 'PT': 'Pacific', 'AKT': 'Alaska',
             'EST': 'Eastern Standard Time', 'EDT': 'Eastern Daylight Time', 'CST': 'Central Standard Time',
             'CDT': 'Central Daylight Time', 'MST': 'Mountain Standard Time', 'MDT': 'Mountain Daylight Time',
             'PST': 'Pacific Standard Time', 'PDT': 'Pacific Daylight Time', 'HST': 'Hawaii Standard Time',
             'AKST': 'Alaska Standard Time', 'AKDT': 'Alaska Daylight Time', 'UTC': spell('UTC'), 'GMT': spell('GMT')}
_TZ = r"(?:\s+(?P<tz>" + '|'.join(sorted(TIMEZONES, key=len, reverse=True)) + r")\b)?"
# the space before a.m./p.m. belongs to that optional group: a bare "\s*" here ate the
# space before the next word ("8:47 in" -> "eight forty sevenin")
TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})(?:\s*(?P<ap>[AaPp]\.?\s?[Mm]\b\.?))?" + _TZ + r"(?!\d)")


def time(m):
    N = _n()
    h, mi = int(m.group(1)), m.group(2)
    ap = re.sub(r'[\s.]', '', m.group('ap') or '')
    out = N.cardinal(h)
    if mi == '00':
        out += '' if ap else " o'clock"
    elif mi[0] == '0':
        out += ' oh ' + N._ONES[int(mi[1])]
    else:
        out += ' ' + N.cardinal(int(mi))
    if ap:
        out += ' ' + spell(ap)
        # "a.m." ending a sentence: keep the sentence's period
        if (m.group('ap') or '').endswith('.') and re.match(r"\s*$|\s+[A-Z]", m.string[m.end():]):
            out += '.'
    if m.group('tz'):
        out += ' ' + TIMEZONES[m.group('tz')]
    return out


def _military(m):
    return _military_parts(m.group(1), m.group(2), m.group(3) or '')


def _military_parts(h, mi, suffix):
    N = _n()
    lead = 'oh ' + N._ONES[int(h[1])] if h[0] == '0' else N.cardinal(int(h))
    tail = '' if mi == '00' else (' oh ' + N._ONES[int(mi[1])] if mi[0] == '0' else ' ' + N.cardinal(int(mi)))
    if mi == '00':
        tail = ' hundred'
    return lead + tail + suffix


# ---------------------------------------------------------------------------
# dates

MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
          'October', 'November', 'December']
MONTH_ABBR = {'Jan': 'January', 'Feb': 'February', 'Mar': 'March', 'Apr': 'April', 'Jun': 'June',
              'Jul': 'July', 'Aug': 'August', 'Sep': 'September', 'Sept': 'September', 'Oct': 'October',
              'Nov': 'November', 'Dec': 'December'}
_DATE_CUE = r"(?:on|due|by|until|till|from|since|dated|expires?|before|after|through|thru|starting|ending|between)"


def _iso_date(m):
    N = _n()
    y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return m.group(0)
    return f'{MONTHS[mo - 1]} {N.ordinal(d)}, {N.paired(y)}'


def _short_date(m):
    """mm/dd: a date if either part has a leading zero or a date cue precedes it."""
    N = _n()
    a, b = m.group(1), m.group(2)
    mo, d = int(a), int(b)
    cue = re.search(_DATE_CUE + r"\s+$", m.string[:m.start()], re.I)
    if (a[0] == '0' or b[0] == '0' or cue) and 1 <= mo <= 12 and 1 <= d <= 31:
        return f'{MONTHS[mo - 1]} {N.ordinal(d)}'
    return m.group(0)


def _month_abbr(m):
    out = MONTH_ABBR[m.group(1)]
    return out + ('.' if m.group(2) and re.match(r"\s*$", m.string[m.end():]) else '')


# ---------------------------------------------------------------------------
# money

CURRENCY = {'$': ('dollar', 'dollars', 'cent', 'cents'), '£': ('pound', 'pounds', 'penny', 'pence'),
            '€': ('euro', 'euros', 'cent', 'cents')}
SCALE = {'thousand': 'thousand', 'k': 'thousand', 'K': 'thousand', 'million': 'million', 'M': 'million',
         'mn': 'million', 'billion': 'billion', 'B': 'billion', 'bn': 'billion', 'trillion': 'trillion', 'T': 'trillion'}
MONEY_RE = re.compile(r"([$£€])\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
                      r"(?:\s?(thousand|million|billion|trillion|bn|mn|[kKMBT])\b)?(?P<adj>-|\s+(?=[a-z]))?")


def _money(m):
    N = _n()
    sym, whole, frac, scale = m.group(1), m.group(2), m.group(3), m.group(4)
    one, many, sub1, subs = CURRENCY[sym]
    adjective = m.group('adj') is not None and scale     # "a $3.5 million grant": dollar, singular
    if scale:
        amount = number(whole + ('.' + frac if frac else ''))
        unit = one if adjective else many
        return f'{amount} {SCALE[scale]} {unit}' + (' ' if m.group('adj') else '')
    n = int(whole.replace(',', ''))
    out = N.cardinal(n) + ' ' + (one if n == 1 else many)
    if frac and int(frac[:2].ljust(2, '0')):
        c = int(frac[:2].ljust(2, '0'))
        out += ' and ' + N.cardinal(c) + ' ' + (sub1 if c == 1 else subs)
    return out + (m.group('adj') or '')


# ---------------------------------------------------------------------------
# units, temperatures, fractions

UNITS = {
    'oz': ('ounce', 'ounces'), 'lb': ('pound', 'pounds'), 'lbs': ('pound', 'pounds'), 'kg': ('kilogram', 'kilograms'),
    'g': ('gram', 'grams'), 'mg': ('milligram', 'milligrams'), 'mL': ('milliliter', 'milliliters'),
    'ml': ('milliliter', 'milliliters'), 'L': ('liter', 'liters'), 'tsp': ('teaspoon', 'teaspoons'),
    'tbsp': ('tablespoon', 'tablespoons'), 'Tbsp': ('tablespoon', 'tablespoons'), 'cm': ('centimeter', 'centimeters'),
    'mm': ('millimeter', 'millimeters'), 'GB': ('gigabyte', 'gigabytes'), 'MB': ('megabyte', 'megabytes'),
    'TB': ('terabyte', 'terabytes'), 'KB': ('kilobyte', 'kilobytes'), 'kB': ('kilobyte', 'kilobytes'),
    'GHz': ('gigahertz', 'gigahertz'), 'MHz': ('megahertz', 'megahertz'), 'kHz': ('kilohertz', 'kilohertz'),
    'Hz': ('hertz', 'hertz'), 'V': ('volt', 'volts'), 'W': ('watt', 'watts'), 'kW': ('kilowatt', 'kilowatts'),
    'kWh': ('kilowatt hour', 'kilowatt hours'), 'mAh': ('milliamp hour', 'milliamp hours'),
    'ms': ('millisecond', 'milliseconds'), 'mpg': ('mile per gallon', 'miles per gallon'),
    'fps': ('frame per second', 'frames per second'), 'sq ft': ('square foot', 'square feet'),
    'qt': ('quart', 'quarts'), 'gal': ('gallon', 'gallons'), 'pt': ('pint', 'pints'),
    'cups': ('cup', 'cups'), 'cup': ('cup', 'cups'),
}
UNIT_RE = re.compile(r"(?<![\w.,/])(-?\d{1,3}(?:,\d{3})+|-?\d+(?:\.\d+)?)(?:\s+(\d{1,2})/(\d{1,2}))?"
                     r"\s?(" + '|'.join(re.escape(u) for u in sorted(UNITS, key=len, reverse=True)) + r")\b(?!\.\w)")
FRAC_UNIT_RE = re.compile(r"(?<![\w/])(\d{1,2})/(\d{1,2})\s?("
                          + '|'.join(re.escape(u) for u in sorted(UNITS, key=len, reverse=True)) + r")\b")
FRAC_PHRASE = {'1/2': 'half a', '1/4': 'a quarter', '3/4': 'three quarters of a', '1/3': 'a third of a',
               '2/3': 'two thirds of a', '1/8': 'an eighth of a', '3/8': 'three eighths of a'}
_DENOM = {2: ('half', 'halves'), 4: ('quarter', 'quarters')}


def fraction(num: int, den: int) -> str:
    N = _n()
    if den in _DENOM:
        word = _DENOM[den][0 if num == 1 else 1]
    else:
        word = N.ordinal(den) + ('' if num == 1 else 's')
    return ('a' if num == 1 and den != 8 and den != 11 and den != 18 else
            'an' if num == 1 else N.cardinal(num)) + ' ' + word


def _unit(m):
    num, fn, fd, unit = m.group(1), m.group(2), m.group(3), m.group(4)
    sing, plur = UNITS[unit]
    if fn:                                        # 1 1/2 cups -> one and a half cups
        return f'{number(num)} and {fraction(int(fn), int(fd))} {plur}'
    one = num.lstrip('-') == '1'
    return f'{number(num)} {sing if one else plur}'


def _frac_unit(m):
    key, unit = f'{m.group(1)}/{m.group(2)}', m.group(3)
    sing = UNITS[unit][0]
    if key in FRAC_PHRASE:
        return f'{FRAC_PHRASE[key]} {sing}'
    return f'{fraction(int(m.group(1)), int(m.group(2)))} of a {sing}'


def _temp(m):
    scale = {'F': ' Fahrenheit', 'C': ' Celsius', 'K': ' Kelvin'}.get(m.group(2) or '', '')
    n = m.group(1)
    return number(n) + (' degree' if n.lstrip('-') == '1' else ' degrees') + scale


def _fraction(m):
    num, den = int(m.group(1)), int(m.group(2))
    if den == 0 or den > 16:
        return m.group(0)
    return fraction(num, den)


def _mixed(m):
    return f'{number(m.group(1))} and {fraction(int(m.group(2)), int(m.group(3)))}'


# ---------------------------------------------------------------------------
# phone numbers, ranges

def _groups(*gs, area=None):
    N = _n()
    out = []
    for g in gs:
        if g is area and g in ('800', '888', '877', '866', '855', '844', '833'):
            out.append(N.cardinal(int(g[0])) + ' hundred' if g[1:] == '00' else N.digits(g))
        else:
            out.append(N.digits(g))
    return ', '.join(out)


def _phone(m):
    one, area, a, b = m.group(1), m.group(2), m.group(3), m.group(4)
    head = 'one, ' if one else ''
    ext = ', extension ' + _n().cardinal(int(m.group(5))) if m.group(5) else ''
    return head + _groups(area, a, b, area=area) + ext


def _phone7(m):
    return _groups(m.group(1), m.group(2))


def _range(m):
    N = _n()
    a, b, pct = m.group(1), m.group(2), m.group(3)
    s = m.string
    if '=' in s:                                   # arithmetic: "10 - 3 = 7"
        return f'{number(a)} minus {number(b)}' + (' percent' if pct else '')
    def say(x):
        return N.paired(x) if re.fullmatch(r'1[1-9]\d\d|20\d\d', x) else number(x)
    return f'{say(a)} to {say(b)}' + (' percent' if pct else '')


# ---------------------------------------------------------------------------
# codes, versions

def _digit_run(d: str) -> str:
    N = _n()
    if len(d) <= 2:
        return N.cardinal(int(d))
    if len(d) <= 4:
        return N.paired(d)
    return N.digits(d)


def _code_part(tok: str) -> str:
    out = []
    for run in re.findall(r'[A-Za-z]+|\d+', tok):
        if run.isdigit():
            out.append(_digit_run(run))
        elif len(run) <= 3 or (run.isupper() and len(run) <= 3):
            out.append(spell(run))
        else:
            out.append(run)
    return ' '.join(out)


def _code(m):
    tok = m.group(0)
    return ', '.join(_code_part(p) for p in tok.split('-')) if '-' in tok and not re.fullmatch(r'[A-Z]{2,}-\d+', tok) \
        else ' '.join(_code_part(p) for p in tok.split('-'))


def _letters_number(m):
    """'UA 1234', 'RTX 3090': a short all-caps code and a number."""
    return spell(m.group(1)) + ' ' + _digit_run(m.group(2))


def _version(m):
    N = _n()
    parts = m.group(2).split('.')
    return ('version ' if m.group(1) else '') + ' point '.join(N.cardinal(int(p)) for p in parts)


# ---------------------------------------------------------------------------
# roman numerals

_ROMAN_CUE = (r"(?:Chapter|Ch\.|Part|Pt\.|Volume|Vol\.|Book|Act|Scene|Phase|Stage|Level|Grade|Class|Type|Gallery|"
              r"Room|Theater|Theatre|Floor|Floors|Section|Article|Title|Appendix|Bowl|War|Apollo|Episode|Round|"
              r"Gen|Generation|Mark|Mk\.|Series|Season|Track|Tier|Step|Wave|Unit|Building|Hall|Wing|Division)")
_ROMAN = r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
ROMAN_RE = re.compile(r"\b(?=[MDCLXVI]+\b)(" + _ROMAN + r")\b")


def roman_value(s: str) -> int:
    vals = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100, 'D': 500, 'M': 1000}
    total = 0
    for a, b in zip(s, s[1:] + ' '):
        v = vals[a]
        total += -v if b != ' ' and vals[b] > v else v
    return total


def _roman(m):
    N = _n()
    r, s = m.group(1), m.string
    before = s[:m.start()]
    if re.search(r"\b" + _ROMAN_CUE + r"\s+$", before):
        return N.cardinal(roman_value(r))
    # "Floors I through IV": a range continuing a cued numeral
    if re.search(r"\b" + _ROMAN_CUE + r"\s+" + _ROMAN + r"\s+(?:through|to|and|or|-)\s*$", before):
        return N.cardinal(roman_value(r))
    # regnal: Henry VIII, Louis XIV, Elizabeth II (I/V/X only, 2..39, right after a name;
    # a lone "I" never qualifies, so "Then I" stays a pronoun)
    if re.search(r"\b[A-Z][a-z]+\s+$", before) and re.fullmatch(r"[IVX]{2,6}", r) and 2 <= roman_value(r) <= 39:
        return 'the ' + N.ordinal(roman_value(r))
    return r


# ---------------------------------------------------------------------------
# abbreviations

TITLES = {'Mr': 'Mister', 'Mrs': 'Missus', 'Ms': 'Miz', 'Mx': 'Mix', 'Dr': 'Doctor', 'Prof': 'Professor',
          'Gov': 'Governor', 'Gen': 'General', 'Capt': 'Captain', 'Lt': 'Lieutenant', 'Sgt': 'Sergeant',
          'Col': 'Colonel', 'Rev': 'Reverend', 'Hon': 'Honorable', 'Pres': 'President', 'Sen': 'Senator',
          'Rep': 'Representative', 'St': 'Saint', 'Ste': 'Sainte', 'Mt': 'Mount', 'Ft': 'Fort'}
TITLE_RE = re.compile(r"\b(" + '|'.join(sorted(TITLES, key=len, reverse=True)) + r")\.?(?=\s+[A-Z][a-z]|\s+and\s+(?:Mrs?|Ms|Dr)\b)")
WORD_ABBR = {'vs': 'versus', 'etc': 'et cetera', 'approx': 'approximately', 'appt': 'appointment',
             'dept': 'department', 'Dept': 'Department', 'misc': 'miscellaneous', 'Inc': 'Incorporated',
             'Corp': 'Corporation', 'Ltd': 'Limited', 'Bros': 'Brothers', 'Univ': 'University', 'Assn': 'Association',
             'ext': 'extension', 'Ext': 'extension', 'Apt': 'Apartment', 'apt': 'apartment', 'Ste': 'Suite',
             'Bldg': 'Building', 'Rm': 'Room', 'Fig': 'Figure', 'fig': 'figure', 'Vol': 'Volume', 'vol': 'volume',
             'Ch': 'Chapter', 'ch': 'chapter', 'pp': 'pages', 'Jr': 'Junior', 'Sr': 'Senior', 'Co': 'Company'}
# Apt./Ste./Rm./Fig./Vol./Ch./pp./ext. only before a number or code; Co./Jr./Sr./Inc. only after a name
_BEFORE_NUMBER = {'ext', 'Ext', 'Apt', 'apt', 'Ste', 'Bldg', 'Rm', 'Fig', 'fig', 'Vol', 'vol', 'Ch', 'ch', 'pp'}
_AFTER_NAME = {'Co', 'Jr', 'Sr', 'Inc', 'Corp', 'Ltd', 'Bros'}
WORD_ABBR_RE = re.compile(r"\b(" + '|'.join(sorted(WORD_ABBR, key=len, reverse=True)) + r")(\.)?(?![\w'])")
LATIN_RE = re.compile(r"\b(e\.g|i\.e)\.?(?=[\s,;:)]|$)")
NUMBER_SIGN_RE = re.compile(r"(?:#|\b[Nn]o\.\s?)(?=\d)")


def _keep_period(s: str, end: int) -> str:
    return '.' if re.match(r"\s*$", s[end:]) else ''


def _word_abbr(m):
    key, dot = m.group(1), m.group(2)
    s, nxt, before = m.string, m.string[m.end():], m.string[:m.start()]
    if key in _BEFORE_NUMBER and not re.match(r"\s*\d|\s*[A-Z]\d", nxt):
        return m.group(0)
    if key in _AFTER_NAME and not re.search(r"[A-Z][\w&]*,?\s+$", before):
        return m.group(0)
    if key in ('vs', 'etc', 'approx') or dot or key in _AFTER_NAME:
        return WORD_ABBR[key] + (_keep_period(s, m.end()) if dot else '')
    return m.group(0)


# street suffixes in ordinary text: only after a name or number, and only the
# unambiguous ones (the nav mode has the full table)
SUFFIX_SAFE = {'St': 'Street', 'Ave': 'Avenue', 'Blvd': 'Boulevard', 'Rd': 'Road', 'Ln': 'Lane', 'Hwy': 'Highway',
               'Pkwy': 'Parkway', 'Fwy': 'Freeway', 'Dr': 'Drive', 'Ct': 'Court', 'Pl': 'Place', 'Cir': 'Circle'}
SUFFIX_RE = re.compile(r"(?<=[A-Za-z0-9] )(" + '|'.join(SUFFIX_SAFE) + r")\.?(?=$|[\s,;:)])")


def _suffix(m):
    s = m.string
    before = s[:m.start()].rstrip()
    prev = re.search(r"(\S+)$", before)
    if not prev or not (prev.group(1)[0].isupper() or prev.group(1)[0].isdigit()):
        return m.group(0)
    dot = m.group(0).endswith('.')
    return SUFFIX_SAFE[m.group(1)] + (_keep_period(s, m.end()) if dot else '')


# letters people mean as letters: "Gate A", "Plan B", "vitamin C", "Terminal 2A" (codes handled above)
_LETTER_CUE = (r"(?:Gate|gate|Plan|plan|Vitamin|vitamin|Grade|grade|Type|type|Class|class|Terminal|terminal|"
               r"Concourse|concourse|Section|section|Row|row|Level|level|Lot|lot|Building|building|Option|option|"
               r"Part|part|Exit|exit|Wing|wing|Unit|unit|Suite|suite|Apartment|apartment|Block|block|Zone|zone|"
               r"Group|group|Platform|platform|Track|track|Lane|lane|Hall|hall|letter|Letter|Pier|pier)")
LETTER_RE = re.compile(r"\b(" + _LETTER_CUE + r") ([A-Z])(?=$|[\s,.;:!?)])")

# ---------------------------------------------------------------------------
# math

MATH = [(re.compile(r"(?<=[\w)])\s*\+\s*(?=[\w(])"), ' plus '), (re.compile(r"\s*=\s*"), ' equals '),
        (re.compile(r"(?<=\d)\s*[×✕]\s*(?=\d)|(?<=\d)\s+x\s+(?=\d)"), ' times '),
        (re.compile(r"\s*÷\s*"), ' divided by '), (re.compile(r"²"), ' squared'), (re.compile(r"³"), ' cubed')]


# ---------------------------------------------------------------------------

def passes(state_names, route_re, route_fn):
    """The ordered general passes. Router and state table come from normalize."""
    states = '|'.join(state_names)
    return [
        # identifiers first, while their digits are intact
        (re.compile(r"\b24/7\b"), lambda m: 'twenty four seven'),
        (re.compile(r"\b911\b"), lambda m: 'nine one one'),
        (re.compile(r"(?:\b(1)[-.\s])?\(?\b(\d{3})\)?[-.\s](\d{3})[-.](\d{4})\b(?:,?\s*(?:ext\.?|x)\s*(\d+))?"), _phone),
        (re.compile(r"(?<![\d-])\b(\d{3})-(\d{4})\b(?!-)"), _phone7),
        (re.compile(r"\b(" + states + r")\s+(\d{5})(?:-\d{4})?\b"),
         lambda m: _n().STATES[m.group(1)] + ' ' + _n().digits(m.group(2), zero='zero')),
        # hyphenated route numbers are unambiguous even in prose: I-405, US-101, H-1
        (re.compile(r"\b(?:I|US|SR|H)-\d{1,4}[A-Z]?\b(?:\s+(?:N|S|E|W)\b(?!\.\w))?"), lambda m: route_re.sub(route_fn, m.group(0))),
        (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), _iso_date),
        (TIME_RE, time),
        (re.compile(r"\b([01]\d|2[0-3])([0-5]\d)(\s+hours|\s+hrs)\b"), _military),
        (re.compile(r"\b(at|for|by|until|till|from|to) (0\d)([0-5]\d)\b"),
         lambda m: m.group(1) + ' ' + _military_parts(m.group(2), m.group(3), '')),
        (re.compile(r"\b(" + '|'.join(MONTH_ABBR) + r")(?:(\.)|(?=\s*\d|\s*$|\s*[,;]))"), _month_abbr),
        (UNIT_RE, _unit),
        (FRAC_UNIT_RE, _frac_unit),
        (re.compile(r"(?<![\d/])\b(\d{1,2})/(\d{1,2})\b(?![/\d])"), _short_date),
        (re.compile(r"\bv(\d+(?:\.\d+)+)\b"), lambda m: _version(type('M', (), {'group': lambda self, i: ('v', m.group(1))[i - 1]})())),
        (re.compile(r"\b()(\d+\.\d+\.\d+(?:\.\d+)?)\b"), _version),
        # money, temperatures, units, fractions
        (MONEY_RE, _money),
        (re.compile(r"(\d+)\s?¢"), lambda m: _n().cardinal(int(m.group(1))) + (' cent' if m.group(1) == '1' else ' cents')),
        (re.compile(r"(-?\d+(?:\.\d+)?)\s?°\s?([FCK])?\b"), _temp),
        (re.compile(r"\b(\d+)\s+(\d{1,2})/(\d{1,2})\b"), _mixed),
        (re.compile(r"(?<![\d/])\b(\d{1,2})/(\d{1,2})\b(?![/\d])"), _fraction),
        # ranges and scores: 21-14, 5-10, 10-20%
        (re.compile(r"(?<![\w.\-/])(\d+(?:\.\d+)?)\s?[-–]\s?(\d+(?:\.\d+)?)(%)?(?![\w\-/]|\.\d)"), _range),
        # decades
        (re.compile(r"(?<!\w)(?:(1[0-9]\d0|20\d0)|['’]?([1-9]0))s\b"), _decade),
        (NUMBER_SIGN_RE, lambda m: 'number '),
        (TITLE_RE, lambda m: TITLES[m.group(1)]),
        (SUFFIX_RE, _suffix),
        (LATIN_RE, lambda m: {'e.g': 'for example', 'i.e': 'that is'}[m.group(1)] + _keep_period(m.string, m.end())),
        (WORD_ABBR_RE, _word_abbr),
        # codes: B12, 14C, 4B7-22X, PG-13, COVID-19 (but not 3rd, 1990s, 5km)
        (re.compile(r"\b(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])(?![0-9]+(?:st|nd|rd|th|s)\b)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\b"), _code),
        (re.compile(r"\b([A-Z]{2,3})\s(\d{3,4})\b"), _letters_number),
        (ROMAN_RE, _roman),
        (LETTER_RE, lambda m: m.group(1) + ' ' + spell(m.group(2))),
        *MATH,
    ]


YEAR_RE = _YEAR_RE
year = _year
