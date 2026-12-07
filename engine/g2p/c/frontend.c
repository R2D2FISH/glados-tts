// glados-tts tools/corpus/frontend.py (Frontend.batch, espeak alphabet) on normalized text, for the device: spelled
// letters and pronunciation overrides spliced into a whole-sentence espeak pass (stand-in "Zarvox"), phonemizer's
// punctuation preserve / restore around espeak (one line at a time), the symbol filter and punctuation tokens, then
// StyleTTS2 token ids. Not ported: the Hawaiian G2P (navigation text only). Its tables are files in G2P.BIN
// (tools/k210/g2p_check.py writes them from the Python): "symbols", "letters", "overrides", "ascii".
#include "libc.h"

typedef uint16_t u16;
#define N 1024            // characters per line and per intermediate string
#define N_CHUNKS 64
#define LETTER 0x2060     // the normalizer's mark after a spelled letter
#define OKINA 0x02BB

const char *g2p_clause(const void **text);

typedef struct { u16 c[N]; int n; } Str;
typedef struct { u16 c[48]; int n; } Short;     // a letter's or an override's IPA

static int overflow;      // a string hit N: the line is too long for the device (the caller splits it)
static void put(Str *s, u16 c) { if (s->n < N) s->c[s->n++] = c; else overflow = 1; }
static void puts_(Str *s, const u16 *c, int n) { for (int i = 0; i < n; i++) put(s, c[i]); }
static void puta(Str *s, const char *a) { while (*a) put(s, (unsigned char)*a++); }

static int utf8_dec(const char *p, Str *s)
{
	const unsigned char *u = (const unsigned char *)p;
	s->n = 0;
	while (*u) {
		uint32_t c = *u++;
		int k = c >= 0xF0 ? 3 : c >= 0xE0 ? 2 : c >= 0xC0 ? 1 : 0;
		if (k) c &= 0x3F >> k;
		while (k-- && (*u & 0xC0) == 0x80) c = c << 6 | (*u++ & 0x3F);
		put(s, c > 0xFFFF ? 0xFFFD : c);
	}
	return s->n;
}

static char *utf8_enc(const Str *s, char *out, int cap)
{
	int k = 0;
	for (int i = 0; i < s->n && k + 4 < cap; i++) {
		u16 c = s->c[i];
		if (c < 0x80) out[k++] = c;
		else if (c < 0x800) out[k++] = 0xC0 | c >> 6, out[k++] = 0x80 | (c & 0x3F);
		else out[k++] = 0xE0 | c >> 12, out[k++] = 0x80 | (c >> 6 & 0x3F), out[k++] = 0x80 | (c & 0x3F);
	}
	out[k] = 0;
	return out;
}

// Python str.isspace / re's \s
static int is_ws(u16 c)
{
	return c == ' ' || (c >= 9 && c <= 13) || (c >= 0x1C && c <= 0x1F) || c == 0x85 || c == 0xA0 || c == 0x1680 ||
	       (c >= 0x2000 && c <= 0x200A) || c == 0x2028 || c == 0x2029 || c == 0x202F || c == 0x205F || c == 0x3000;
}
static int is_az(u16 c) { return (c | 32) - 'a' < 26u; }
static int is_dig(u16 c) { return c - '0' < 10u; }

// ---- tables from G2P.BIN
static u16 sym_c[256]; static uint8_t sym_id[256]; static int n_sym;   // symbol -> token (a repeat keeps its last id)
static Short letter_ipa[26];
#define N_OVR 128
static struct { char word[32]; Short ipa; } *ovr; static int n_ovr;
static const uint8_t *asc; static const uint32_t *asc_rng; static int asc_n;  // unidecode for ranges

static char *slurp(const char *name, size_t *n)
{
	FILE *f = fopen(name, "rb");
	if (!f) return NULL;
	struct stat st;
	stat(name, &st);
	char *p = malloc(st.st_size + 1);
	if (p) fread(p, 1, st.st_size, f), p[st.st_size] = 0;
	fclose(f);
	if (n) *n = st.st_size;
	return p;
}

static Str tmp;

static void short_dec(const char *p, Short *s)
{
	utf8_dec(p, &tmp);
	s->n = tmp.n < 48 ? tmp.n : 48;
	memcpy(s->c, tmp.c, 2 * s->n);
}

int g2p_frontend_init(void)
{
	char *s = slurp("/symbols", NULL), *l, *line;
	if (!s) return -1;
	utf8_dec(s, &tmp);
	free(s);
	for (int i = 0; i < tmp.n && n_sym < 256; i++) {
		int k = 0;
		while (k < n_sym && sym_c[k] != tmp.c[i]) k++;
		sym_c[k] = tmp.c[i], sym_id[k] = i;
		if (k == n_sym) n_sym++;
	}
	if (!(l = slurp("/letters", NULL))) return -2;
	line = l;
	for (int i = 0; i < 26 && *line; i++) {
		char *e = strchr(line, '\n');
		if (e) *e = 0;
		short_dec(line, &letter_ipa[i]);
		line = e ? e + 1 : line + strlen(line);
	}
	free(l);
	if (!(l = slurp("/overrides", NULL))) return -3;
	ovr = malloc(sizeof(*ovr) * N_OVR);
	for (line = l; *line && n_ovr < N_OVR;) {
		char *e = strchr(line, '\n'), *t;
		if (e) *e = 0;
		if ((t = strchr(line, '\t'))) {
			*t = 0;
			strncpy(ovr[n_ovr].word, line, 31);
			ovr[n_ovr].word[31] = 0;
			short_dec(t + 1, &ovr[n_ovr].ipa);
			n_ovr++;
		}
		line = e ? e + 1 : line + strlen(line);
	}
	// "ascii": u32 n_ranges, (u32 lo, u32 n) per range, then per range u16 offsets [n + 1] into the string pool
	size_t na;
	if (!(asc = (const uint8_t *)slurp("/ascii", &na))) return -4;
	asc_rng = (const uint32_t *)asc;
	asc_n = asc_rng[0];
	return 0;
}

// unidecode of one character, appended (characters outside the table's ranges: dropped)
static void ascii_one(Str *out, u16 c)
{
	if (c < 0x80) { put(out, c); return; }
	const uint8_t *p = asc + 4 + 8 * asc_n;
	for (int r = 0; r < asc_n; r++) {
		uint32_t lo = asc_rng[1 + 2 * r], n = asc_rng[2 + 2 * r];
		const u16 *off = (const u16 *)p;
		const uint8_t *pool = p + 2 * (n + 1) + (2 * (n + 1) & 2);
		if (c >= lo && c < lo + n) {
			for (int k = off[c - lo]; k < off[c - lo + 1]; k++) put(out, pool[k]);
			return;
		}
		p = pool + ((off[n] + 3) & ~3);
	}
}

// frontend._ascii: unidecode, except em dashes
static void to_ascii(const u16 *s, int n, Str *out)
{
	out->n = 0;
	for (int i = 0; i < n; i++)
		if (s[i] == 0x2014) put(out, s[i]);
		else ascii_one(out, s[i]);
}

// ---- espeak through phonemizer (EspeakBackend, preserve_punctuation, with_stress), one line
static char ebuf[4 * N];

// phonemizer's _phonemize_aux + _postprocess_line for one chunk: words with a trailing space, or nothing
static void espeak_chunk(const u16 *s, int n, Str *out)
{
	Str *in = &tmp;
	in->n = 0;
	puts_(in, s, n);
	utf8_enc(in, ebuf, sizeof ebuf);
	static Str raw;
	raw.n = 0;
	const void *p = ebuf;
	int first = 1;
	while (p) {
		const char *ph = g2p_clause(&p);
		if (ph && *ph) {
			if (!first) put(&raw, ' ');
			Str t;
			utf8_dec(ph, &t);
			puts_(&raw, t.c, t.n);
			first = 0;
		}
	}
	// strip, \n -> ' ', '  ' -> ' ' (one pass), _+ -> _, '_ ' -> ' '
	int a = 0, b = raw.n;
	while (a < b && is_ws(raw.c[a])) a++;
	while (b > a && is_ws(raw.c[b - 1])) b--;
	static Str t;
	t.n = 0;
	for (int i = a; i < b; i++) {
		u16 c = raw.c[i] == '\n' ? ' ' : raw.c[i];
		if (c == ' ' && i + 1 < b && (raw.c[i + 1] == ' ' || raw.c[i + 1] == '\n')) { put(&t, ' '); i++; continue; }
		put(&t, c);
	}
	static Str v;
	v.n = 0;
	for (int i = 0; i < t.n; i++) {
		if (t.c[i] == '_' && v.n && v.c[v.n - 1] == '_') continue;
		put(&v, t.c[i]);
	}
	t.n = 0;
	for (int i = 0; i < v.n; i++) {
		if (v.c[i] == '_' && i + 1 < v.n && v.c[i + 1] == ' ') continue;
		put(&t, v.c[i]);
	}
	out->n = 0;
	if (!t.n) return;
	// per word (split on ' '): strip, drop the phone separators '_', then the word separator ' '
	for (int i = 0; i <= t.n; i++) {
		int j = i;
		while (j < t.n && t.c[j] != ' ') j++;
		int x = i, y = j;
		while (x < y && is_ws(t.c[x])) x++;
		while (y > x && is_ws(t.c[y - 1])) y--;
		for (int k = x; k < y; k++) if (t.c[k] != '_') put(out, t.c[k]);
		put(out, ' ');
		i = j;
	}
}

static int is_mark(const u16 *s, int n, int i)
{
	u16 c = s[i];
	if (c == ',' || c == '.') return !(i > 0 && is_dig(s[i - 1]) && i + 1 < n && is_dig(s[i + 1]));
	static const u16 marks[] = { ';', ':', '!', '?', 0xA1, 0xBF, 0x2014, 0x2026, '"', 0xAB, 0xBB, 0x201C, 0x201D,
	                             '(', ')', '{', '}', '[', ']' };
	for (unsigned k = 0; k < sizeof marks / sizeof *marks; k++) if (c == marks[k]) return 1;
	return 0;
}

static int find(const u16 *h, int nh, const u16 *nd, int nn)
{
	for (int i = 0; i + nn <= nh; i++) {
		int k = 0;
		while (k < nn && h[i + k] == nd[k]) k++;
		if (k == nn) return i;
	}
	return -1;
}

static int ends_sp(const Str *s) { return s->n && s->c[s->n - 1] == ' '; }

// phonemizer's phonemize([line]): Punctuation.preserve, espeak per chunk, Punctuation.restore
static void phonemize(const u16 *line, int n, Str *out)
{
	static int ms[N_CHUNKS], me[N_CHUNKS], cs[N_CHUNKS + 1], ce[N_CHUNKS + 1];
	static char pos[N_CHUNKS];
	int nm = 0, nc = 0;
	// (\s*(?:marks)+\s*)+: a maximal run of spaces and marks holding a mark
	for (int i = 0; i < n;) {
		if (!is_ws(line[i]) && !is_mark(line, n, i)) { i++; continue; }
		int j = i, has = 0;
		while (j < n && (is_ws(line[j]) || is_mark(line, n, j))) has |= is_mark(line, n, j), j++;
		if (has && nm < N_CHUNKS) ms[nm] = i, me[nm] = j, nm++;
		i = j;
	}
	out->n = 0;
	if (!nm) cs[0] = 0, ce[0] = n, nc = 1;
	else if (nm == 1 && ms[0] == 0 && me[0] == n) pos[0] = 'A';
	else {
		for (int k = 0; k < nm; k++) {
			int len = me[k] - ms[k];
			pos[k] = 'I';
			if (k == 0 && find(line, len < n ? len : n, line + ms[k], len) == 0) pos[k] = 'B';
			else if (k == nm - 1 && n >= len && find(line + n - len, len, line + ms[k], len) == 0) pos[k] = 'E';
		}
		// line.split(mark): the prefix up to the mark's first occurrence in what is left
		int at = 0;
		for (int k = 0; k < nm; k++) {
			int f = find(line + at, n - at, line + ms[k], me[k] - ms[k]);
			if (f < 0) cs[nc] = at, ce[nc++] = n, at = n;
			else cs[nc] = at, ce[nc++] = at + f, at += f + me[k] - ms[k];
		}
		cs[nc] = at, ce[nc++] = n;
	}
	int k = 0;                                  // drop the empty chunks
	for (int i = 0; i < nc; i++) if (ce[i] > cs[i]) cs[k] = cs[i], ce[k++] = ce[i];
	nc = k;
	// restore (one line, word separator ' ', no strip): marks apply while pos == 0
	static Str cur, nxt;
	int ci = 0, mi = 0, have = 0, p = 0;
	if (ci < nc) espeak_chunk(line + cs[ci], ce[ci] - cs[ci], &cur), ci++, have = 1;
	for (;;) {
		if (!have && mi >= nm) break;
		if (mi >= nm) {
			for (;;) {
				puts_(out, cur.c, cur.n);
				if (!ends_sp(&cur)) put(out, ' ');
				if (ci >= nc) break;
				espeak_chunk(line + cs[ci], ce[ci] - cs[ci], &cur), ci++;
			}
			have = 0;
		} else if (!have) {
			for (; mi < nm; mi++) puts_(out, line + ms[mi], me[mi] - ms[mi]);
		} else if (p == 0) {
			const u16 *m = line + ms[mi];
			int ml = me[mi] - ms[mi], mend = m[ml - 1] == ' ';
			char ps = pos[mi++];
			if (ends_sp(&cur)) cur.n--;
			if (ps == 'B') {
				nxt.n = 0; puts_(&nxt, m, ml); puts_(&nxt, cur.c, cur.n); cur = nxt;
			} else if (ps == 'E' || ps == 'A') {
				if (ps == 'E') puts_(out, cur.c, cur.n);
				puts_(out, m, ml);
				if (!mend) put(out, ' ');
				p++;
				if (ps == 'E') {
					if (ci < nc) espeak_chunk(line + cs[ci], ce[ci] - cs[ci], &cur), ci++;
					else have = 0;
				}
			} else if (ci >= nc) {
				puts_(&cur, m, ml);
			} else {
				puts_(&cur, m, ml);
				espeak_chunk(line + cs[ci], ce[ci] - cs[ci], &nxt), ci++;
				puts_(&cur, nxt.c, nxt.n);
			}
		} else {
			puts_(out, cur.c, cur.n);
			p++;
			if (ci < nc) espeak_chunk(line + cs[ci], ce[ci] - cs[ci], &cur), ci++;
			else have = 0;
		}
	}
}

// ---- Frontend.segments / _whole_sentences / batch
static struct { int ipa; int a, b; const Short *s; } seg[N_CHUNKS];
static int n_seg;

static void segments(const Str *t)
{
	int pos = 0, n = t->n;
	n_seg = 0;
#define SEG(i, x, y, str) do { if (n_seg < N_CHUNKS && ((str) || (y) > (x))) seg[n_seg].ipa = i, seg[n_seg].a = x, seg[n_seg].b = y, seg[n_seg++].s = str; } while (0)
	for (int i = 0; i < n;) {
		u16 c = t->c[i];
		int word = is_az(c) || (c >= 0xC0 && c <= 0x24F) || c == OKINA;
		if (!word) { i++; continue; }
		int j = i + 1;
		if (!(is_az(c) && j < n && t->c[j] == LETTER))
			while (j < n && (is_az(t->c[j]) || (t->c[j] >= 0xC0 && t->c[j] <= 0x24F) || t->c[j] == OKINA)) j++;
		if (j < n && t->c[j] == LETTER) {
			if (j - i == 1 && is_az(c)) {
				SEG(0, pos, i, NULL);
				SEG(1, 0, 0, &letter_ipa[(c | 32) - 'a']);
				pos = j + 1;
			}
			i = j;
			continue;
		}
		char w[32];
		int k = 0, ok = j - i < 32;
		for (int x = i; ok && x < j; x++) ok = t->c[x] < 0x80, w[k++] = t->c[x] | (is_az(t->c[x]) ? 32 : 0);
		w[k] = 0;
		for (int o = 0; ok && o < n_ovr; o++)
			if (!strcmp(w, ovr[o].word)) {
				SEG(0, pos, i, NULL);
				SEG(1, 0, 0, &ovr[o].ipa);
				pos = j;
				break;
			}
		i = j;
	}
	SEG(0, pos, n, NULL);
#undef SEG
}

static int has_az(const u16 *s, int n) { for (int i = 0; i < n; i++) if (is_az(s[i])) return 1; return 0; }

// z[ˈˌ]?ɑːɹv[ˈˌ]?ɑːks at i -> its length, or 0
static int stand_in_at(const Str *s, int i)
{
	static const u16 a[] = { 0x251, 0x2D0, 0x279, 'v' }, b[] = { 0x251, 0x2D0, 'k', 's' };
	int k = i;
	if (k >= s->n || s->c[k++] != 'z') return 0;
	if (k < s->n && (s->c[k] == 0x2C8 || s->c[k] == 0x2CC)) k++;
	for (int x = 0; x < 4; x++) if (k >= s->n || s->c[k++] != a[x]) return 0;
	if (k < s->n && (s->c[k] == 0x2C8 || s->c[k] == 0x2CC)) k++;
	for (int x = 0; x < 4; x++) if (k >= s->n || s->c[k++] != b[x]) return 0;
	return k - i;
}

static int sym_tok(u16 c) { for (int k = 0; k < n_sym; k++) if (sym_c[k] == c) return sym_id[k]; return -1; }

static Str in, whole, asc_s, ps, parts, ipa2;
static char ipa_out[4 * N];

// normalized UTF-8 text -> token ids ([0] + ...), returns their count, or -1 when the line is too long (N characters
// at some stage, or more than max tokens); *ipa (if given): the frontend's IPA string
int g2p_text(const char *text, u16 *tok, int max, const char **ipa)
{
	overflow = 0;
	utf8_dec(text, &in);
	segments(&in);
	int n_ipa = 0;
	parts.n = 0;
	// _whole_sentences: the sentence with the stand-in where each IPA segment goes
	whole.n = 0;
	for (int s = 0; s < n_seg; s++)
		if (seg[s].ipa) puta(&whole, "Zarvox"), n_ipa++;
		else puts_(&whole, in.c + seg[s].a, seg[s].b - seg[s].a);
	int done = 0;
	if (has_az(whole.c, whole.n)) {
		to_ascii(whole.c, whole.n, &asc_s);
		phonemize(asc_s.c, asc_s.n, &ps);
		int found = 0;
		for (int i = 0; i < ps.n;) { int l = stand_in_at(&ps, i); found += l > 0; i += l ? l : 1; }
		if (found == n_ipa) {
			int s = 0;
			for (int i = 0; i < ps.n;) {
				int l = stand_in_at(&ps, i);
				if (l) {
					while (!seg[s].ipa) s++;
					puts_(&parts, seg[s].s->c, seg[s].s->n), s++, i += l;
				} else put(&parts, ps.c[i++]);
			}
			done = 1;
		}
	}
	if (!done)
		for (int s = 0; s < n_seg; s++) {
			if (seg[s].ipa) { puts_(&parts, seg[s].s->c, seg[s].s->n); continue; }
			const u16 *c = in.c + seg[s].a;
			int n = seg[s].b - seg[s].a;
			to_ascii(c, n, &asc_s);
			int a = 0, b = asc_s.n;
			while (a < b && is_ws(asc_s.c[a])) a++;
			while (b > a && is_ws(asc_s.c[b - 1])) b--;
			if (has_az(asc_s.c + a, b - a)) phonemize(asc_s.c + a, b - a, &ps);
			else ps.n = 0, puts_(&ps, asc_s.c + a, b - a);
			int x = 0, y = ps.n;
			while (x < y && is_ws(ps.c[x])) x++;
			while (y > x && is_ws(ps.c[y - 1])) y--;
			if (n && is_ws(c[0])) put(&parts, ' ');
			puts_(&parts, ps.c + x, y - x);
			if (n && is_ws(c[n - 1])) put(&parts, ' ');
		}
	// the symbol filter, whitespace runs -> ' ', strip, no space before , . ; : ! ?, a final '.', then punctuation as
	// its own word
	ipa2.n = 0;
	for (int i = 0; i < parts.n; i++) {
		u16 c = parts.c[i];
		if (c == '$' || sym_tok(c) < 0) continue;
		if (is_ws(c)) { if (ipa2.n && ipa2.c[ipa2.n - 1] != ' ') put(&ipa2, ' '); continue; }
		if ((c == ',' || c == '.' || c == ';' || c == ':' || c == '!' || c == '?') && ipa2.n && ipa2.c[ipa2.n - 1] == ' ') ipa2.n--;
		put(&ipa2, c);
	}
	while (ipa2.n && ipa2.c[0] == ' ') { for (int i = 1; i < ipa2.n; i++) ipa2.c[i - 1] = ipa2.c[i]; ipa2.n--; }
	while (ipa2.n && ipa2.c[ipa2.n - 1] == ' ') ipa2.n--;
	if (ipa2.n && ipa2.c[ipa2.n - 1] != '.' && ipa2.c[ipa2.n - 1] != '?' && ipa2.c[ipa2.n - 1] != '!') put(&ipa2, '.');
	parts.n = 0;
	for (int i = 0; i < ipa2.n; i++) {
		u16 c = ipa2.c[i];
		int p = c == ',' || c == '.' || c == ';' || c == ':' || c == '!' || c == '?' || c == 0x2014 || c == 0x2026 || c == '"';
		if (p) {
			while (parts.n && parts.c[parts.n - 1] == ' ') parts.n--;
			if (parts.n) put(&parts, ' ');
			put(&parts, c), put(&parts, ' ');
			while (i + 1 < ipa2.n && ipa2.c[i + 1] == ' ') i++;
		} else put(&parts, c);
	}
	while (parts.n && parts.c[parts.n - 1] == ' ') parts.n--;
	int k = 0;
	if (k < max) tok[k++] = 0;
	for (int i = 0; i < parts.n; i++) {
		int t = sym_tok(parts.c[i]);
		if (t < 0) continue;
		if (k == max) overflow = 1;
		else tok[k++] = t;
	}
	if (ipa) *ipa = utf8_enc(&parts, ipa_out, sizeof ipa_out);
	return overflow ? -1 : k;
}

// the text as the screen shows it (ASCII): frontend._ascii's unidecode table, the em dash as "--"
static char disp[4 * N];
const char *g2p_display(const char *text)
{
	utf8_dec(text, &in);
	to_ascii(in.c, in.n, &asc_s);
	int k = 0;
	for (int i = 0; i < asc_s.n && k + 2 < (int)sizeof disp; i++) {
		if (asc_s.c[i] == 0x2014) disp[k++] = '-';
		disp[k++] = asc_s.c[i] == 0x2014 ? '-' : (char)asc_s.c[i];
	}
	disp[k] = 0;
	return disp;
}
