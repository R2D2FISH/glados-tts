"""Optional: generate original corpus text with Claude.

The base corpus wants tens of thousands of lines across many registers, and the
hand-written seed sets are only ~100 lines each. Each mode asks Claude for
original lines on a random (topic, form) pair and writes them in the curated-file
format, under its own category, so `build` picks them up and the profiles can
weight them:

  glados       general GLaDOS-tone lines and passages           -> prose
  home         a GLaDOS home assistant: timers, weather, lights,
               reminders, device errors, numbers and times       -> home
  agent        chatbot / agent replies: explanations, steps,
               clarifying questions, tool-status updates; mostly
               in character, some neutral                        -> agent
  internet     neutral (not GLaDOS) internet-style text: reviews,
               forum posts, recipes, news briefs, emails, FAQs   -> internet
  nav-asides   in-character asides for route instructions,
               tagged by context (see data/nav_asides.tsv)       -> nav_asides_<seed>.tsv
  nav-rewrite  real Valhalla instructions from corpus_work
               rewritten in character, names and numbers kept    -> nav_glados
  hard-text    heteronyms, acronyms, and times/dates/years/money/
               units written in digits for the normalizer        -> hard_text
  simple       one- to four-word utterances                      -> simple
  vocoder-stress  sibilant/plosive/nasal-dense lines, long vowels,
               dramatic pauses                                    -> vocoder_stress

Lines are original; the prompts forbid quoting game scripts.

Two backends:
  claude-code  runs `claude -p` headless (default model claude-sonnet-5-5),
               on whatever account Claude Code is logged in with; no API key.
               Tools, MCP servers and project settings are switched off and
               the coding-agent system prompt is replaced, so each call is a
               plain writing request.
  api          the Anthropic Python SDK (default model claude-opus-5-5); needs
               `pip install anthropic` and ANTHROPIC_API_KEY or `ant auth login`.
"""
import json
import os
import random
import threading
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, List, Optional

DEFAULT_MODEL = {'claude-code': 'claude-sonnet-5-5', 'api': 'claude-opus-5-5'}
SYSTEM = 'You are a comedy writer producing original voice lines for a text-to-speech dataset.'

GLADOS = ('a calm, dry, clinical, passive-aggressive AI narrator who runs a research facility and now also '
          'helps with everyday life. The humor is deadpan and understated; she is polite on the surface and '
          'quietly insulting underneath')

COMMON = """- Every line must be original. Do not quote or paraphrase lines from any video game, film or book.
- Vary sentence length, rhythm and punctuation. Use plain American English words a TTS system can read aloud.
- No stage directions, emoji, markdown, URLs, speaker names or numbering.
- One line per output line, nothing else."""

GLADOS_TOPICS = [
    'giving driving directions', 'a traffic jam', 'getting lost', 'arriving at a destination', 'a road trip in Hawaii',
    'morning alarms', 'the weather', 'cooking dinner', 'a smart home', 'grocery shopping', 'doing laundry',
    'a science experiment', 'safety training', 'a fire drill', 'a job interview', 'a birthday party',
    'learning to play piano', 'gardening', 'a pet cat', 'a broken printer', 'airport security', 'a museum tour',
    'astronomy', 'chemistry class', 'a power outage', 'exercise and fitness', 'a dentist appointment',
    'a camping trip', 'reading a bedtime story', 'a sports game', 'a spelling bee', 'a parade',
    'the ocean', 'volcanoes', 'robots', 'a library', 'a train station', 'a long elevator ride',
    'a customer service call', 'a software update', 'a museum of failed inventions', 'the history of cake',
]
GLADOS_SHAPES = [
    'short one-sentence quips', 'two- or three-sentence passages', 'questions addressed to the listener',
    'lists with commas and semicolons', 'lines with numbers, times, dates and measurements written as words or digits',
    'long, winding sentences with parenthetical asides', 'exclamations and interruptions',
    'calm, slow, deliberate announcements with pauses marked by ellipses',
]

HOME_TOPICS = [
    'setting and cancelling timers', 'alarms and wake-up routines', "today's weather forecast with temperatures",
    'a weekly forecast', 'turning lights on and off and dimming them', 'the thermostat and room temperatures',
    'calendar events and appointments', 'reminders', 'adding items to a shopping list', 'reading back a shopping list',
    'playing music and adjusting the volume', 'a package delivery', 'the doorbell and front door camera',
    'locking doors and arming the security system', 'the robot vacuum', 'the washing machine and dryer finishing',
    'the dishwasher', 'the oven preheating', 'unit conversions in the kitchen', 'quick facts and trivia questions',
    'a morning news briefing', 'sports scores', 'the commute and traffic', 'a bedtime routine', 'energy usage report',
    'a device that is offline', 'not understanding a request', 'a smoke alarm test', 'water leak sensor',
    'phone calls and messages', 'birthdays of family members', 'medication reminders', 'the garage door',
    'the sprinklers and the lawn', 'the air quality', 'a firmware update for the toaster',
]
HOME_SHAPES = [
    'short confirmations of a completed action', 'answers that include exact times, dates, temperatures or amounts',
    'status reports of several devices in one line', 'gentle error messages that blame the user',
    'questions asking the user to clarify a request', 'two-sentence answers followed by an unsolicited remark',
    'proactive announcements the assistant makes without being asked', 'lists of items read aloud with commas',
]

AGENT_TOPICS = [
    'explaining how something works', 'step-by-step instructions', 'asking a clarifying question',
    'summarizing a long document', 'comparing two products', 'recommending a book or film',
    'searching the web and reporting results', 'booking a flight or a table', 'drafting an email',
    'fixing a bug in some code, described in words', 'a math word problem', 'planning a trip itinerary',
    'translating a phrase', 'refusing an unreasonable request politely', 'confirming before taking an action',
    'reporting that a tool or website failed', 'progress updates during a long task', 'a cooking recipe',
    'troubleshooting a wifi connection', 'explaining a historical event', 'answering a health question carefully',
    'budgeting and personal finance', 'a homework question about biology', 'tips for a job interview',
]
AGENT_SHAPES = [
    'short direct answers', 'three- or four-sentence explanations', 'numbered steps written as full sentences '
    'with "first", "next", "finally"', 'a question back to the user followed by options',
    'status updates like an assistant that is working on a task', 'answers with figures, prices, percentages and dates',
    'answers that contain an acronym, a product name or a technical term', 'a brief apology followed by a fix',
]
AGENT_VOICES = [(7, f'{GLADOS}, acting as a chatbot or AI agent'),
                (3, 'a friendly, neutral, helpful AI assistant (not a character), clear and concise')]

INTERNET_TOPICS = [
    'a product review', 'a restaurant review', 'a forum post asking for help', 'a reply in a forum thread',
    'a recipe introduction and steps', 'a short news brief', 'a local news story', 'a how-to guide',
    'a personal blog post', 'a work email', 'a text message conversation', 'a social media post',
    'an encyclopedia-style paragraph about a place', 'an encyclopedia-style paragraph about an animal',
    'a frequently asked questions entry', 'a sports recap', 'travel tips', 'a tech support thread',
    'a movie synopsis', 'a classified ad', 'a weather service bulletin', 'a school newsletter',
    'a podcast description', 'an app store description', 'a public transit service notice', 'a museum placard',
    'a gardening column', 'a car maintenance tip', 'a science explainer for kids', 'a real-estate listing',
]
INTERNET_SHAPES = [
    'casual, chatty writing with contractions', 'formal, informative writing', 'short punchy sentences',
    'long sentences with commas and clauses', 'writing with prices, dates, times, phone numbers and measurements',
    'writing with abbreviations and acronyms that are common online', 'questions and answers',
    'writing with quotes from people, using quotation marks',
]

HARD_TOPICS = [
    'clock times (7:45 a.m., 12:00, 0930, noon, midnight, quarter past)', 'dates (3/14, March 3rd, 2026-10-14, the 1st)',
    'years and decades (1999, 2008, 1900s, the 90s, 1066, 2010)', 'money ($4.99, $1,250, 50 cents, $3.5 million, £20)',
    'phone numbers and extensions', 'street addresses with numbers and abbreviations (St., Ave., Apt. 4B)',
    'measurements and units (5 km, 12 oz, 72°F, 3.5 GB, 120 V, 1/2 cup)', 'percentages, decimals and fractions',
    'ordinals and rankings (1st, 22nd, 103rd)', 'sports scores and records (21-14, 3-for-4)',
    'version numbers, model numbers and serial codes', 'flight numbers, gates and seat numbers',
    'acronyms read as words (NASA, scuba) versus initialisms read as letters (FBI, USB)',
    'heteronyms (read/read, lead/lead, wind/wind, tear/tear, live/live, bass/bass, close/close)',
    'titles and abbreviations (Dr., Mr., Mrs., St. as Saint, Jr., vs., etc., e.g.)', 'roman numerals (Chapter IV, World War II, Louis XIV)',
    'math read aloud (2 + 2 = 4, 10%, x², 3 × 4)', 'email-style and web-style references written in words',
    'nested punctuation: quotes, parentheses, semicolons, colons, dashes', 'questions with unusual intonation and tag questions',
]
HARD_SHAPES = [
    'one sentence per line, each with two or three different number formats written in digits',
    'short announcements written the way an app or a sign would print them',
    'sentences where the same word is used in both of its pronunciations',
    'lines a GLaDOS-style AI might say that happen to contain these formats',
]
SIMPLE_TOPICS = ['confirmations and acknowledgements', 'status words a device says', 'navigation one-liners',
                 'greetings and farewells', 'single words of all kinds (nouns, verbs, adjectives)', 'numbers and letters alone',
                 'exclamations and interjections', 'yes/no answers with attitude', 'error and warning words', 'names of the days and months']
SIMPLE_SHAPES = ['one to four words per line, with final punctuation', 'one or two words per line, mixing . ! and ?']
VOCODER_TOPICS = ['sibilants and fricatives (s, sh, z, f, th)', 'plosives and stops (p, t, k, b, d, g)', 'nasals and liquids (m, n, ng, l, r)',
                  'long sustained vowels and drawn-out words', 'dramatic pauses written with ellipses and dashes',
                  'whispery, breathy words (h, wh)', 'rapid repeated syllables', 'very long sentences with no punctuation break']
VOCODER_SHAPES = ['original tongue twisters', 'deadpan GLaDOS-style lines dense in these sounds', 'lists of words dense in these sounds']

NAV_CONTEXTS = {
    'start': 'when the route begins', 'turn': 'right after telling the driver to turn',
    'continue': 'during a long stretch of driving straight', 'highway': 'when merging, exiting or taking a ramp',
    'uturn': 'after the driver missed a turn and must make a U-turn or reroute', 'arrive': 'on arrival',
    'any': 'at any moment of a drive',
}

PROMPT = """Write {n} original lines for {voice}.

Topic: {topic}
Form: {shape}

Requirements:
{common}"""

ASIDES_PROMPT = """Write {n} original one- or two-sentence asides that {voice} adds to car navigation \
instructions {when}. The asides are short, varied in structure and deadpan; they never give \
directions themselves and never name streets.

Requirements:
{common}"""

REWRITE_PROMPT = """Below are {n} car navigation instructions. Rewrite each one as {voice} would say it \
as a navigation voice. Keep every street name, route number, exit number, distance and direction exactly \
as written (same spelling, including ʻokina and macrons). Vary the sentence structure a lot from line to \
line: sometimes the distance first, sometimes last, sometimes a question, sometimes two sentences, \
sometimes a remark before or after. Most lines should still be clear, usable instructions.

{lines}

Requirements:
{common}
- Output exactly {n} lines, in the same order."""


class LimitReached(Exception):
    """The account's usage limit; every further call would fail the same way."""


USAGE = {'calls': 0, 'input': 0, 'cache_read': 0, 'cache_write': 0, 'output': 0}
_usage_lock = threading.Lock()


def _count(usage: Dict) -> None:
    with _usage_lock:
        USAGE['calls'] += 1
        USAGE['input'] += usage.get('input_tokens', 0)
        USAGE['cache_read'] += usage.get('cache_read_input_tokens', 0)
        USAGE['cache_write'] += usage.get('cache_creation_input_tokens', 0)
        USAGE['output'] += usage.get('output_tokens', 0)


def _ask_claude_code(prompt: str, model: str, timeout: int = 900) -> Optional[str]:
    exe = shutil.which('claude')
    if not exe:
        raise SystemExit('claude CLI not found; install Claude Code or use --backend api')
    proc = subprocess.run(
        [exe, '-p', prompt, '--model', model, '--output-format', 'json',
         '--system-prompt', SYSTEM, '--tools', '', '--strict-mcp-config',
         '--setting-sources', '', '--no-session-persistence'],
        capture_output=True, text=True, timeout=timeout,
        env={**os.environ, 'MAX_THINKING_TOKENS': '0'})   # plain writing: no thinking tokens
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        print(f'claude -p failed (exit {proc.returncode}): {proc.stderr.strip()[:300]}')
        return None
    _count(out.get('usage') or {})
    if out.get('is_error'):
        msg = str(out.get('result'))
        if re.search(r'(session|usage|weekly) limit', msg, re.I):
            raise LimitReached(msg)
        print(f"claude -p error: {msg[:300]}")
        return None
    return out.get('result', '')


def _ask_api(prompt: str, model: str, effort: str = 'medium') -> Optional[str]:
    import anthropic

    client = anthropic.Anthropic()
    try:
        response = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=SYSTEM,
            output_config={'effort': effort},
            # on a policy decline, re-run on a fallback model chosen server-side
            betas=['server-side-fallback-2026-07-01'],
            fallbacks='default',
            messages=[{'role': 'user', 'content': prompt}],
        )
    except anthropic.RateLimitError as e:
        raise LimitReached(str(e))
    except anthropic.APIStatusError as e:
        print(f'API error {e.status_code}: {e.message}')
        return None
    _count(response.usage.model_dump())
    if response.stop_reason == 'refusal':
        return None
    return ''.join(block.text for block in response.content if block.type == 'text')


def _weighted(rng: random.Random, pairs):
    x = rng.random() * sum(w for w, _ in pairs)
    for w, v in pairs:
        x -= w
        if x < 0:
            return v
    return pairs[-1][1]


def _nav_instructions(work: Path, rng: random.Random, k: int) -> List[str]:
    """A random sample of real terse/verbal instructions from the harvested routes."""
    from tools.corpus.instructions import render_route
    from tools.corpus.routes import read_routes
    pool = []
    for path in sorted(work.glob('regions/*/routes.jsonl')):
        for i, route in enumerate(read_routes(path)):
            pool += [it['text'] for it in render_route(route, rng, path.parent.name, i)
                     if it['category'] in ('nav_terse', 'nav_verbal')]
    if not pool:
        raise SystemExit(f'no routes under {work}/regions; run `python -m tools.corpus osm` first')
    return rng.sample(pool, min(k, len(pool)))


def _jobs(mode: str, rng: random.Random, batches: int, n: int, work: Path) -> List[Dict]:
    """One prompt per batch: {'prompt', 'label', 'ctx'}."""
    out = []
    if mode == 'nav-rewrite':
        lines = _nav_instructions(work, rng, batches * n)
        for b in range(0, len(lines), n):
            chunk = lines[b:b + n]
            out.append({'label': 'rewrite', 'prompt': REWRITE_PROMPT.format(
                n=len(chunk), voice=GLADOS, lines='\n'.join(chunk), common=COMMON)})
        return out
    for _ in range(batches):
        if mode == 'nav-asides':
            ctx = rng.choice(list(NAV_CONTEXTS))
            out.append({'label': ctx, 'ctx': ctx, 'prompt': ASIDES_PROMPT.format(
                n=n, voice=GLADOS, when=NAV_CONTEXTS[ctx], common=COMMON)})
            continue
        topics, shapes, voice = {
            'glados': (GLADOS_TOPICS, GLADOS_SHAPES, GLADOS + ' (she is narrating, not assisting)'),
            'home': (HOME_TOPICS, HOME_SHAPES, GLADOS + ', acting as a voice-controlled home assistant'),
            'agent': (AGENT_TOPICS, AGENT_SHAPES, None),
            'internet': (INTERNET_TOPICS, INTERNET_SHAPES, 'ordinary people and websites writing on the internet '
                         '(not a character, no jokes required); each line is one or a few sentences of that text'),
            'hard-text': (HARD_TOPICS, HARD_SHAPES, 'a text-to-speech test suite (lines that are hard to read aloud '
                          'correctly; write the numbers and abbreviations exactly as printed text would, in digits)'),
            'simple': (SIMPLE_TOPICS, SIMPLE_SHAPES, GLADOS + ' (very short utterances only)'),
            'vocoder-stress': (VOCODER_TOPICS, VOCODER_SHAPES, 'a text-to-speech audio stress test'),
        }[mode]
        voice = voice or _weighted(rng, AGENT_VOICES)
        topic, shape = rng.choice(topics), rng.choice(shapes)
        out.append({'label': f'{topic} / {shape}', 'prompt': PROMPT.format(
            n=n, voice=voice, topic=topic, shape=shape, common=COMMON)})
    return out


MODES = {  # mode -> (file stem, category, tags)
    'glados': ('prose_llm', 'prose', 'glados, llm'),
    'home': ('home_llm', 'home', 'glados, home, llm'),
    'agent': ('agent_llm', 'agent', 'agent, llm'),
    'internet': ('internet_llm', 'internet', 'internet, llm'),
    'nav-rewrite': ('nav_llm', 'nav_glados', 'nav, glados, llm'),
    'nav-asides': ('nav_asides', None, None),
    'hard-text': ('hard_text_llm', 'hard_text', 'hard_text, llm'),
    'simple': ('simple_llm', 'simple', 'short, llm'),
    'vocoder-stress': ('vocoder_llm', 'vocoder_stress', 'vocoder, llm'),
}


def generate(out_dir: Path, batches: int = 20, per_batch: int = 80, seed: int = 0,
             backend: str = 'claude-code', model: Optional[str] = None, jobs: int = 2,
             mode: str = 'glados', work: Path = Path('corpus_work')) -> Path:
    model = model or DEFAULT_MODEL[backend]
    ask: Callable = _ask_claude_code if backend == 'claude-code' else _ask_api
    rng = random.Random(f'{mode}:{seed}')
    out_dir.mkdir(parents=True, exist_ok=True)
    stem, category, tags = MODES[mode]
    path = out_dir / (f'{stem}_{seed}.tsv' if mode == 'nav-asides' else f'{stem}_{seed}.txt')
    seen = set()
    if path.exists():
        seen = {l.rstrip('\n').split('\t')[-1].strip() for l in open(path, encoding='utf-8')
                if l.strip() and not l.startswith('#')}
    specs = _jobs(mode, rng, batches, per_batch, work)

    stop = threading.Event()

    def run(spec):
        if stop.is_set():
            return spec, None
        try:
            return spec, ask(spec['prompt'], model)
        except LimitReached as e:
            if not stop.is_set():
                print(f'stopping: {e}')
            stop.set()
            return spec, None

    with open(path, 'a', encoding='utf-8') as f, ThreadPoolExecutor(max_workers=jobs) as pool:
        if not seen:
            if category:
                f.write(f'# category: {category}\n# tags: {tags}\n')
            else:
                f.write('# context<TAB>line, written by `prose-llm --mode nav-asides`\n')
        for b, (spec, text) in enumerate(pool.map(run, specs)):
            if text is None:
                if not stop.is_set():
                    print(f'batch {b + 1}/{len(specs)}: no output ({spec["label"]})')
                continue
            new = 0
            for line in _clean(text):
                if line not in seen:
                    seen.add(line)
                    f.write(f"{spec['ctx']}\t{line}\n" if mode == 'nav-asides' else line + '\n')
                    new += 1
            f.flush()
            print(f'batch {b + 1}/{len(specs)}: {spec["label"]}: +{new}')
    if stop.is_set():
        print('usage limit reached; re-run the same command after it resets (finished lines are kept '
              'and exact duplicates are dropped)')
    u = USAGE
    total = u['input'] + u['cache_read'] + u['cache_write'] + u['output']
    print(f"tokens: {u['output']} output, {u['input'] + u['cache_read'] + u['cache_write']} input "
          f"({u['cache_read']} cache reads) over {u['calls']} calls; output is {100 * u['output'] / max(1, total):.0f}%")
    return path


def _clean(text: str) -> List[str]:
    out = []
    for line in text.splitlines():
        line = re.sub(r'^\s*(?:[-*•]|\d+[.)])\s*', '', line).strip()
        if len(line) > 1 and line[0] in '"“' and line[-1] in '"”':     # whole line quoted
            line = line[1:-1].strip()
        if line and not line.startswith('#') and not re.search(r'[*_<>\[\]{}|\t]', line):
            out.append(line)
    return out
