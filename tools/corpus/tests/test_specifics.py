"""General-text specifics: years, times, dates, money, units, phones, codes, roman
numerals, abbreviations. Spelled letters carry a word-joiner mark (normalize.LETTER)
so the frontend can say "ay" for A; tests strip it."""
import pytest

from tools.corpus.normalize import LETTER, normalize


def n(text, nav=False):
    return normalize(text, nav=nav).replace(LETTER, '')


@pytest.mark.parametrize('raw,spoken', [
    # years and decades
    ('It was built in 1999, renovated in 2008, and again in 2010.',
     'It was built in nineteen ninety nine, renovated in two thousand eight, and again in twenty ten.'),
    ('In 1066 and in 1900.', 'In ten sixty six and in nineteen hundred.'),
    ('The 2024 election.', 'The twenty twenty four election.'),
    ('There were 1500 people.', 'There were one thousand five hundred people.'),
    ('Back in the 90s and the 1980s, then the 2000s.', 'Back in the nineties and the nineteen eighties, then the two thousands.'),
    ("The '60s.", 'The sixties.'),
    ('From 2020-2024.', 'From twenty twenty to twenty twenty four.'),
    # times
    ('The meeting is at 7:45 a.m. and ends at 12:00.', 'The meeting is at seven forty five A M and ends at twelve o\'clock.'),
    ('Your alarm is set for 0930.', 'Your alarm is set for oh nine thirty.'),
    ('Report at 1430 hours.', 'Report at fourteen thirty hours.'),
    ('It closes at 5:30 PM ET today.', 'It closes at five thirty P M Eastern today.'),
    ('Kickoff is 6:05pm HST.', 'Kickoff is six oh five P M Hawaii Standard Time.'),
    # dates
    ('Due 03/09.', 'Due March ninth.'),
    ('Today is 2026-10-14.', 'Today is October fourteenth, twenty twenty six.'),
    ('Born 3/14/1988.', 'Born March fourteenth, nineteen eighty eight.'),
    ('Since the 1st of Jan. and until Feb. 3.', 'Since the first of January and until February three.'),
    # money
    ('That costs $1,250.', 'That costs one thousand two hundred fifty dollars.'),
    ('A $3.5 million grant.', 'A three point five million dollar grant.'),
    ('It raised $2 billion.', 'It raised two billion dollars.'),
    ('Only 50¢ or £20 or €1.', 'Only fifty cents or twenty pounds or one euro.'),
    ('It costs $4.99.', 'It costs four dollars and ninety nine cents.'),
    # units and fractions
    ('It weighs 12 oz and is 72°F.', 'It weighs twelve ounces and is seventy two degrees Fahrenheit.'),
    ('Use 3.5 GB of 120 V power at 5 km.', 'Use three point five gigabytes of one hundred twenty volts power at five kilometers.'),
    ('It is -5°C outside.', 'It is minus five degrees Celsius outside.'),
    ('Add 1/2 cup of flour and 3/4 tsp of salt.', 'Add half a cup of flour and three quarters of a teaspoon of salt.'),
    ('Add 1 1/2 cups of milk.', 'Add one and a half cups of milk.'),
    ('About 3/8 of it.', 'About three eighths of it.'),
    ('Open 24/7.', 'Open twenty four seven.'),
    # phones and ranges
    ('Call 555-867-5309 ext. 42.', 'Call five five five, eight six seven, five three oh nine, extension forty two.'),
    ('Call (808) 555-0123.', 'Call eight oh eight, five five five, oh one two three.'),
    ('Call 1-800-555-0199.', 'Call one, eight hundred, five five five, oh one nine nine.'),
    ('Dial 911.', 'Dial nine one one.'),
    ('The score was 21-14.', 'The score was twenty one to fourteen.'),
    ('Wait 5-10 minutes.', 'Wait five to ten minutes.'),
    ('A 10-20% drop.', 'A ten to twenty percent drop.'),
    # codes and versions
    ('Gate B12, flight UA 1234, seat 14C.', 'Gate B twelve, flight U A twelve thirty four, seat fourteen C.'),
    ('Version 2.14.1 is out, or v3.0.', 'Version two point fourteen point one is out, or version three point zero.'),
    ('Apt. 4B on the 3rd floor.', 'Apartment four B on the third floor.'),
    ('Plan A or Gate A.', 'Plan A or Gate A.'),
    ('It is rated PG-13 and has COVID-19 rules.', 'It is rated P G thirteen and has COVID nineteen rules.'),
    ('Item #4, No. 7.', 'Item number four, number seven.'),
    # roman numerals
    ('Chapter IV of Henry VIII.', 'Chapter four of Henry the eighth.'),
    ('World War II and Louis XIV, Super Bowl LVIII.', 'World War two and Louis the fourteenth, Super Bowl fifty eight.'),
    ('Floors I through IV are closed. I think so.', 'Floors one through four are closed. I think so.'),
    ('Washington, DC and the CD.', 'Washington, DC and the CD.'),
    # abbreviations
    ('Dr. Smith lives on St. James St. near Mt. Rainier.', 'Doctor Smith lives on Saint James Street near Mount Rainier.'),
    ('Mr. and Mrs. Smith met Ms. Lee.', 'Mister and Missus Smith met Miz Lee.'),
    ('Apples vs. oranges, e.g. fruit, i.e. food, etc.', 'Apples versus oranges, for example fruit, that is food, et cetera.'),
    ('It took approx. 3 hrs.', 'It took approximately three hours.'),
    ('Acme Inc. and Bolt Corp.', 'Acme Incorporated and Bolt Corporation.'),
    # math
    ('2 + 2 = 4, and 3 × 4 = 12, and x² is 9.', 'Two plus two equals four, and three times four equals twelve, and x squared is nine.'),
    ('10 - 3 = 7.', 'Ten minus three equals seven.'),
    # addresses in general text
    ('Write to 1450 Ala Moana Blvd., Honolulu, HI 96814.', 'Write to fourteen fifty Ala Moana Boulevard, Honolulu, Hawaii nine six eight one four.'),
    ('Take I-405 N to US-101.', 'Take I four oh five North to U S one oh one.'),
])
def test_general_specifics(raw, spoken):
    assert n(raw) == spoken


@pytest.mark.parametrize('raw,spoken', [
    ('Moonrise is at 8:47 in the evening.', 'Moonrise is at eight forty seven in the evening.'),
    ('Take exit 8 toward Wahiawa.', 'Take exit eight toward Wahiawa.'),
    ('Take Exit 23 B toward Aiea.', 'Take Exit twenty three B toward Aiea.'),
])
def test_no_glued_words(raw, spoken):
    assert n(raw, nav=True) == spoken


def test_letter_mark():
    # spelled letters are marked so the frontend can read A as "ay", never "uh"
    assert normalize('At 7:45 a.m.') == f'At seven forty five A{LETTER} M{LETTER}.'
    assert normalize('Gate A.') == f'Gate A{LETTER}.'
    assert normalize('A dog.') == 'A dog.'


def test_nav_unchanged():
    assert n('Take Exit 23A toward US-101 S/Ventura Fwy.', nav=True) == \
        'Take Exit twenty three A toward U S one oh one South, Ventura Freeway.'
