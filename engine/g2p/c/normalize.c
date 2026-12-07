// glados-tts tools/corpus/normalize.py (nav=False) after hawaiian.normalize_okina (without its NFC step), for the
// device: the steps and their patterns come from G2P.BIN's "normalize" (written by tools/k210/g2p_check.py from the
// Python modules, in their order), the lexical tables from "ntables"; the replacement functions are here, ported one
// for one from normalize.py / specifics.py.
#include "libc.h"
#include <ucd/ucd.h>
#include "re.h"

typedef uint16_t u16;
#define N 1024
typedef struct { u16 c[N]; int n; } S;

static int err; int g2p_normalize_err_line;  // a line the normalizer can't handle on the device (too long, a number too big, ...)

static void put(S *o, u16 c) { if (o->n < N) o->c[o->n++] = c; else (err = 1, g2p_normalize_err_line = __LINE__); }
static void seg(S *o, const u16 *p, int n) { for (int i = 0; i < n; i++) put(o, p[i]); }

// append UTF-8
static void sa(S *o, const char *a)
{
	const unsigned char *u = (const unsigned char *)a;
	while (*u) {
		uint32_t c = *u++;
		int k = c >= 0xE0 ? 2 : c >= 0xC0 ? 1 : 0;
		if (k) c &= 0x3F >> k;
		while (k-- && (*u & 0xC0) == 0x80) c = c << 6 | (*u++ & 0x3F);
		put(o, (u16)c);
	}
}

static int isdig(u16 c) { return c - '0' < 10u; }
static int isup(u16 c) { return c < 0x80 ? c - 'A' < 26u : ucd_isupper(c); }
static int islow(u16 c) { return c < 0x80 ? c - 'a' < 26u : ucd_islower(c); }

// int(s) for an ASCII digit run (commas skipped when asked)
static long long num(const u16 *p, int n, int commas)
{
	long long v = 0;
	int any = 0;
	for (int i = 0; i < n; i++) {
		if (commas && p[i] == ',') continue;
		if (!isdig(p[i]) || v > 100000000000000000LL) { (err = 1, g2p_normalize_err_line = __LINE__); return 0; }
		v = v * 10 + p[i] - '0', any = 1;
	}
	if (!any) (err = 1, g2p_normalize_err_line = __LINE__);
	return v;
}

static int eqa(const u16 *p, int n, const char *a)
{
	int i = 0;
	for (; i < n && a[i]; i++) if (p[i] != (unsigned char)a[i]) return 0;
	return i == n && !a[i];
}

// ---- tables ("ntables": "[NAME]" lines, then key<TAB>value lines; values UTF-8)
#define N_TAB 24
static struct { const char *name; char **kv; int n; } tabs[N_TAB];
static int ntab;

static int keyeq(const char *k, const u16 *p, int n)
{
	S t; t.n = 0;
	sa(&t, k);
	if (t.n != n) return 0;
	for (int i = 0; i < n; i++) if (t.c[i] != p[i]) return 0;
	return 1;
}

static const char *tget(const char *table, const u16 *p, int n)
{
	for (int t = 0; t < ntab; t++)
		if (!strcmp(tabs[t].name, table)) {
			for (int i = 0; i < tabs[t].n; i++)
				if (keyeq(tabs[t].kv[2 * i], p, n)) return tabs[t].kv[2 * i + 1];
			return NULL;
		}
	return NULL;
}

// value field k of "a|b|c"
static void field(S *o, const char *v, int k)
{
	while (k-- && v) { v = strchr(v, '|'); if (v) v++; }
	if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	char buf[64];
	int i = 0;
	while (v[i] && v[i] != '|' && i < 63) buf[i] = v[i], i++;
	buf[i] = 0;
	sa(o, buf);
}

// ---- numbers (normalize.cardinal, ordinal, digits, paired, _decimal; specifics.number, plural_word, spell, fraction)
static const char *ONES[] = { "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
	"eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen" };
static const char *TENS[] = { "", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety" };
static const char *MONTHS[] = { "January", "February", "March", "April", "May", "June", "July", "August", "September",
	"October", "November", "December" };

static void cardinal(S *o, long long n)
{
	if (n < 0) { sa(o, "minus "); cardinal(o, -n); return; }
	if (n < 20) { sa(o, ONES[n]); return; }
	if (n < 100) { sa(o, TENS[n / 10]); if (n % 10) sa(o, " "), sa(o, ONES[n % 10]); return; }
	if (n < 1000) { sa(o, ONES[n / 100]); sa(o, " hundred"); if (n % 100) sa(o, " "), cardinal(o, n % 100); return; }
	static const long long div[] = { 1000000000LL, 1000000, 1000 };
	static const char *name[] = { " billion", " million", " thousand" };
	for (int k = 0; k < 3; k++)
		if (n >= div[k]) {
			cardinal(o, n / div[k]);
			sa(o, name[k]);
			if (n % div[k]) sa(o, " "), cardinal(o, n % div[k]);
			return;
		}
}

static void ordinal(S *o, long long n)
{
	S t; t.n = 0;
	cardinal(&t, n);
	int ls = t.n;
	while (ls > 0 && t.c[ls - 1] != ' ') ls--;
	seg(o, t.c, ls);
	const u16 *w = t.c + ls;
	int wn = t.n - ls;
	static const char *irr[][2] = { { "one", "first" }, { "two", "second" }, { "three", "third" }, { "five", "fifth" },
		{ "eight", "eighth" }, { "nine", "ninth" }, { "twelve", "twelfth" } };
	for (int k = 0; k < 7; k++) if (eqa(w, wn, irr[k][0])) { sa(o, irr[k][1]); return; }
	if (wn && w[wn - 1] == 'y') { seg(o, w, wn - 1); sa(o, "ieth"); return; }
	seg(o, w, wn);
	sa(o, "th");
}

static void digits(S *o, const u16 *p, int n, const char *zero)
{
	for (int i = 0; i < n; i++) {
		if (i) sa(o, " ");
		if (!isdig(p[i])) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
		sa(o, p[i] == '0' ? zero : ONES[p[i] - '0']);
	}
}

static void paired(S *o, const u16 *p, int n)
{
	while (n > 1 && p[0] == '0') p++, n--;       // s.lstrip('0') or '0'
	if (n == 1 && p[0] == '0') { sa(o, "zero"); return; }
	long long v = num(p, n, 0);
	if (v < 100) { cardinal(o, v); return; }
	if (n == 3) {
		long long r = num(p + 1, 2, 0);
		if (r == 0) { cardinal(o, v); return; }
		sa(o, ONES[p[0] - '0']); sa(o, " ");
		if (r < 10) sa(o, "oh "), sa(o, ONES[r]); else cardinal(o, r);
		return;
	}
	if (n == 4) {
		long long hi = num(p, 2, 0), lo = num(p + 2, 2, 0);
		if (v % 1000 == 0 || (hi % 10 == 0 && lo < 10)) { cardinal(o, v); return; }
		if (lo == 0) { cardinal(o, hi); sa(o, " hundred"); return; }
		cardinal(o, hi); sa(o, " ");
		if (lo < 10) sa(o, "oh "), sa(o, ONES[lo]); else cardinal(o, lo);
		return;
	}
	if (n == 5) { sa(o, ONES[p[0] - '0']); sa(o, " "); paired(o, p + 1, 4); return; }
	digits(o, p, n, "oh");
}

// normalize._decimal("12.5" / ".5")
static void decimal(S *o, const u16 *p, int n)
{
	int d = 0;
	while (d < n && p[d] != '.') d++;
	if (d && !(d == 1 && p[0] == '0')) { cardinal(o, num(p, d, 0)); sa(o, " "); }
	sa(o, "point ");
	digits(o, p + d + 1, n - d - 1, "zero");
}

// specifics.number: '1,250', '3.5', '-5'
static void number(S *o, const u16 *p, int n)
{
	int neg = n && p[0] == '-';
	while (n && p[0] == '-') p++, n--;
	S t; t.n = 0;
	for (int i = 0; i < n; i++) if (p[i] != ',') put(&t, p[i]);
	int dot = 0;
	for (int i = 0; i < t.n; i++) dot |= t.c[i] == '.';
	if (neg) sa(o, "minus ");
	if (dot) decimal(o, t.c, t.n); else cardinal(o, num(t.c, t.n, 0));
}

static void plural_word(S *o, const S *w)
{
	if (w->n && w->c[w->n - 1] == 'y') { seg(o, w->c, w->n - 1); sa(o, "ies"); }
	else { seg(o, w->c, w->n); sa(o, "s"); }
}

static void spell(S *o, const u16 *p, int n)
{
	for (int i = 0; i < n; i++) {
		if (i) sa(o, " ");
		put(o, p[i] < 0x80 ? (islow(p[i]) ? p[i] & ~32 : p[i]) : (u16)ucd_toupper(p[i]));
		put(o, 0x2060);
	}
}

static void fraction(S *o, long long nu, long long de)
{
	if (nu == 1 && de != 8 && de != 11 && de != 18) sa(o, "a");
	else if (nu == 1) sa(o, "an");
	else cardinal(o, nu);
	sa(o, " ");
	if (de == 2) sa(o, nu == 1 ? "half" : "halves");
	else if (de == 4) sa(o, nu == 1 ? "quarter" : "quarters");
	else { ordinal(o, de); if (nu != 1) sa(o, "s"); }
}

// ---- patterns
#define N_STEPS 96
static struct { char kind; const char *name, *repl; Re *re; } steps[N_STEPS];
static int nsteps;

static Re *helper(const char *name)
{
	for (int i = 0; i < nsteps; i++) if (steps[i].kind == 'H' && !strcmp(steps[i].name, name)) return steps[i].re;
	(err = 1, g2p_normalize_err_line = __LINE__);
	return NULL;
}

static int hcaps[2 * RE_MAX_GROUPS + 2];
static int hsearch(const char *name, const u16 *s, int n) { Re *r = helper(name); return r && rx_search(r, s, n, 0, hcaps); }
static int hmatch(const char *name, const u16 *s, int n) { Re *r = helper(name); return r && rx_match(r, s, n, 0, hcaps); }

// ---- the replacement functions: (pass string, its length, match groups) -> appended to o
typedef struct { const u16 *s; int n; int *c; } M;
#define GS(k) (m->s + m->c[2 * (k)])
#define GN(k) (m->c[2 * (k)] < 0 ? 0 : m->c[2 * (k) + 1] - m->c[2 * (k)])
#define HAS(k) (m->c[2 * (k)] >= 0)
#define G0 seg(o, GS(0), GN(0))
#define START (m->c[0])
#define END (m->c[1])

static void keep_period(S *o, const M *m) { if (hmatch("ws_end", m->s + END, m->n - END)) sa(o, "."); }

static void cb_date(S *o, M *m)
{
	long long mo = num(GS(1), GN(1), 0), d = num(GS(2), GN(2), 0);
	if (!(mo >= 1 && mo <= 12 && d >= 1 && d <= 31)) { G0; return; }
	u16 y[4];
	int yn = GN(3);
	if (yn == 2) {
		long long v = num(GS(3), 2, 0);
		y[0] = v < 50 ? '2' : '1', y[1] = v < 50 ? '0' : '9', y[2] = GS(3)[0], y[3] = GS(3)[1], yn = 4;
	} else memcpy(y, GS(3), 2 * 4);
	sa(o, MONTHS[mo - 1]); sa(o, " "); ordinal(o, d); sa(o, ", "); paired(o, y, yn);
}

static void cb_ordinal(S *o, M *m) { ordinal(o, num(GS(1), GN(1), 0)); }
static void cb_247(S *o, M *m) { (void)m; sa(o, "twenty four seven"); }
static void cb_911(S *o, M *m) { (void)m; sa(o, "nine one one"); }

static void cb_phone(S *o, M *m)
{
	if (HAS(1)) sa(o, "one, ");
	static const char *toll[] = { "800", "888", "877", "866", "855", "844", "833" };
	int tf = 0;
	for (int k = 0; k < 7; k++) tf |= eqa(GS(2), GN(2), toll[k]);
	if (tf && GS(2)[1] == '0' && GS(2)[2] == '0') { cardinal(o, GS(2)[0] - '0'); sa(o, " hundred"); }
	else digits(o, GS(2), GN(2), "oh");
	sa(o, ", "); digits(o, GS(3), GN(3), "oh");
	sa(o, ", "); digits(o, GS(4), GN(4), "oh");
	if (HAS(5)) { sa(o, ", extension "); cardinal(o, num(GS(5), GN(5), 0)); }
}

static void cb_phone7(S *o, M *m) { digits(o, GS(1), GN(1), "oh"); sa(o, ", "); digits(o, GS(2), GN(2), "oh"); }

static void cb_state(S *o, M *m)
{
	const char *v = tget("STATES", GS(1), GN(1));
	if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	sa(o, v); sa(o, " "); digits(o, GS(2), GN(2), "zero");
}

static void sub(S *o, const S *in, Re *r, void (*fn)(S *, M *), const char *repl);

// normalize._route, on the text a hyphenated-route match covers
static void cb_route_inner(S *o, M *m)
{
	u16 letter = HAS(4) ? (u16)(GS(4)[0] & ~32) : 0;
	const u16 *card = GS(5);
	int cn = GN(5);
	if (HAS(2) || eqa(GS(1), GN(1), "H")) { sa(o, "H "); }
	else {
		const char *v = tget("ROUTE_PREFIX", GS(1), GN(1));
		if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
		sa(o, v); sa(o, " ");
	}
	paired(o, GS(3), GN(3));
	u16 lc;
	if (letter && strchr("NSEW", letter) && !cn) lc = letter | 32, card = &lc, cn = 1;
	else if (letter) { sa(o, " "); spell(o, &letter, 1); }
	if (cn) {
		u16 low[4];
		for (int i = 0; i < cn && i < 4; i++) low[i] = card[i] | 32;
		const char *v = tget("DIRECTIONS", low, cn);
		if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
		sa(o, " "); sa(o, v);
	}
}

static void cb_route(S *o, M *m)
{
	static S t;
	t.n = 0;
	seg(&t, GS(0), GN(0));
	Re *r = helper("ROUTE_RE");
	if (r) sub(o, &t, r, cb_route_inner, NULL);
}

static void cb_iso(S *o, M *m)
{
	long long mo = num(GS(2), GN(2), 0), d = num(GS(3), GN(3), 0);
	if (!(mo >= 1 && mo <= 12 && d >= 1 && d <= 31)) { G0; return; }
	sa(o, MONTHS[mo - 1]); sa(o, " "); ordinal(o, d); sa(o, ", "); paired(o, GS(1), GN(1));
}

static void cb_time(S *o, M *m)
{
	u16 ap[8];
	int an = 0;
	for (int i = 0; i < GN(3) && an < 8; i++) if (!rx_isspace(GS(3)[i]) && GS(3)[i] != '.') ap[an++] = GS(3)[i];
	cardinal(o, num(GS(1), GN(1), 0));
	const u16 *mi = GS(2);
	if (mi[0] == '0' && mi[1] == '0') { if (!an) sa(o, " o'clock"); }
	else if (mi[0] == '0') { sa(o, " oh "); sa(o, ONES[mi[1] - '0']); }
	else { sa(o, " "); cardinal(o, num(mi, 2, 0)); }
	if (an) {
		sa(o, " "); spell(o, ap, an);
		if (GN(3) && GS(3)[GN(3) - 1] == '.' && hmatch("ws_end_or_cap", m->s + END, m->n - END)) sa(o, ".");
	}
	if (HAS(4)) {
		const char *v = tget("TIMEZONES", GS(4), GN(4));
		if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
		sa(o, " "); sa(o, v);
	}
}

static void military_parts(S *o, const u16 *h, const u16 *mi, const u16 *suf, int sn)
{
	if (h[0] == '0') { sa(o, "oh "); sa(o, ONES[h[1] - '0']); }
	else cardinal(o, num(h, 2, 0));
	if (mi[0] == '0' && mi[1] == '0') sa(o, " hundred");
	else if (mi[0] == '0') { sa(o, " oh "); sa(o, ONES[mi[1] - '0']); }
	else { sa(o, " "); cardinal(o, num(mi, 2, 0)); }
	seg(o, suf, sn);
}

static void cb_military(S *o, M *m) { military_parts(o, GS(1), GS(2), GS(3), GN(3)); }
static void cb_at(S *o, M *m) { seg(o, GS(1), GN(1)); sa(o, " "); military_parts(o, GS(2), GS(3), NULL, 0); }

static void cb_month(S *o, M *m)
{
	const char *v = tget("MONTH_ABBR", GS(1), GN(1));
	if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	sa(o, v);
	if (HAS(2)) keep_period(o, m);
}

static void cb_unit(S *o, M *m)
{
	const char *v = tget("UNITS_S", GS(4), GN(4));
	if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	number(o, GS(1), GN(1));
	if (HAS(2)) {
		sa(o, " and "); fraction(o, num(GS(2), GN(2), 0), num(GS(3), GN(3), 0)); sa(o, " "); field(o, v, 1);
		return;
	}
	const u16 *p = GS(1);
	int n = GN(1);
	while (n && p[0] == '-') p++, n--;
	sa(o, " "); field(o, v, n == 1 && p[0] == '1' ? 0 : 1);
}

static void cb_frac_unit(S *o, M *m)
{
	const char *v = tget("UNITS_S", GS(3), GN(3));
	if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	u16 key[8];
	int kn = 0;
	for (int i = 0; i < GN(1) && kn < 7; i++) key[kn++] = GS(1)[i];
	key[kn++] = '/';
	for (int i = 0; i < GN(2) && kn < 8; i++) key[kn++] = GS(2)[i];
	const char *ph = tget("FRAC_PHRASE", key, kn);
	if (ph) { sa(o, ph); sa(o, " "); field(o, v, 0); return; }
	fraction(o, num(GS(1), GN(1), 0), num(GS(2), GN(2), 0)); sa(o, " of a "); field(o, v, 0);
}

static void cb_short_date(S *o, M *m)
{
	long long mo = num(GS(1), GN(1), 0), d = num(GS(2), GN(2), 0);
	int cue = hsearch("date_cue", m->s, START);
	if ((GS(1)[0] == '0' || GS(2)[0] == '0' || cue) && mo >= 1 && mo <= 12 && d >= 1 && d <= 31) {
		sa(o, MONTHS[mo - 1]); sa(o, " "); ordinal(o, d);
	} else G0;
}

static void version(S *o, int v, const u16 *p, int n)
{
	if (v) sa(o, "version ");
	int a = 0;
	for (int i = 0; i <= n; i++)
		if (i == n || p[i] == '.') {
			if (a) sa(o, " point ");
			cardinal(o, num(p + a, i - a, 0));
			a = i + 1;
		}
}

static void cb_v(S *o, M *m) { version(o, 1, GS(1), GN(1)); }
static void cb_version(S *o, M *m) { version(o, GN(1) > 0, GS(2), GN(2)); }

static void cb_money(S *o, M *m)
{
	const char *cur = tget("CURRENCY", GS(1), GN(1));
	if (!cur) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	int adj = HAS(5), scale = GN(4) > 0;
	if (scale) {
		S t; t.n = 0;
		seg(&t, GS(2), GN(2));
		if (GN(3)) { put(&t, '.'); seg(&t, GS(3), GN(3)); }
		number(o, t.c, t.n);
		const char *sc = tget("SCALE", GS(4), GN(4));
		if (!sc) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
		sa(o, " "); sa(o, sc); sa(o, " "); field(o, cur, adj ? 0 : 1);
		if (adj && GN(5)) sa(o, " ");
		return;
	}
	long long n = num(GS(2), GN(2), 1);
	cardinal(o, n); sa(o, " "); field(o, cur, n == 1 ? 0 : 1);
	if (GN(3)) {
		int c = (GS(3)[0] - '0') * 10 + (GN(3) > 1 ? GS(3)[1] - '0' : 0);
		if (c) { sa(o, " and "); cardinal(o, c); sa(o, " "); field(o, cur, c == 1 ? 2 : 3); }
	}
	if (adj) seg(o, GS(5), GN(5));
}

static void cb_cent(S *o, M *m) { cardinal(o, num(GS(1), GN(1), 0)); sa(o, eqa(GS(1), GN(1), "1") ? " cent" : " cents"); }

static void cb_temp(S *o, M *m)
{
	const u16 *p = GS(1);
	int n = GN(1);
	number(o, p, n);
	while (n && p[0] == '-') p++, n--;
	sa(o, n == 1 && p[0] == '1' ? " degree" : " degrees");
	if (HAS(2) && GN(2)) sa(o, GS(2)[0] == 'F' ? " Fahrenheit" : GS(2)[0] == 'C' ? " Celsius" : " Kelvin");
}

static void cb_mixed(S *o, M *m)
{
	number(o, GS(1), GN(1)); sa(o, " and "); fraction(o, num(GS(2), GN(2), 0), num(GS(3), GN(3), 0));
}

static void cb_fraction(S *o, M *m)
{
	long long nu = num(GS(1), GN(1), 0), de = num(GS(2), GN(2), 0);
	if (de == 0 || de > 16) { G0; return; }
	fraction(o, nu, de);
}

static int year_like(const u16 *p, int n)        // 1[1-9]\d\d|20\d\d
{
	return n == 4 && isdig(p[2]) && isdig(p[3]) && ((p[0] == '1' && p[1] >= '1' && p[1] <= '9') || (p[0] == '2' && p[1] == '0'));
}

static void cb_range(S *o, M *m)
{
	int eq = 0;
	for (int i = 0; i < m->n; i++) eq |= m->s[i] == '=';
	if (eq) { number(o, GS(1), GN(1)); sa(o, " minus "); number(o, GS(2), GN(2)); }
	else {
		if (year_like(GS(1), GN(1))) paired(o, GS(1), GN(1)); else number(o, GS(1), GN(1));
		sa(o, " to ");
		if (year_like(GS(2), GN(2))) paired(o, GS(2), GN(2)); else number(o, GS(2), GN(2));
	}
	if (HAS(3)) sa(o, " percent");
}

static void cb_decade(S *o, M *m)
{
	S t; t.n = 0;
	if (HAS(1)) paired(&t, GS(1), GN(1)); else cardinal(&t, num(GS(2), GN(2), 0));
	plural_word(o, &t);
}

static void cb_number_sign(S *o, M *m) { (void)m; sa(o, "number "); }

static void cb_title(S *o, M *m)
{
	const char *v = tget("TITLES", GS(1), GN(1));
	if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	sa(o, v);
}

static void cb_suffix(S *o, M *m)
{
	int b = START;
	while (b > 0 && rx_isspace(m->s[b - 1])) b--;
	int a = b;
	while (a > 0 && !rx_isspace(m->s[a - 1])) a--;
	if (a == b || !(isup(m->s[a]) || isdig(m->s[a]))) { G0; return; }
	const char *v = tget("SUFFIX_SAFE", GS(1), GN(1));
	if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	sa(o, v);
	if (GN(0) && GS(0)[GN(0) - 1] == '.') keep_period(o, m);
}

static void cb_latin(S *o, M *m) { sa(o, GS(1)[0] == 'e' ? "for example" : "that is"); keep_period(o, m); }

static void cb_word_abbr(S *o, M *m)
{
	const u16 *k = GS(1);
	int kn = GN(1);
	if (tget("BEFORE_NUMBER", k, kn) && !hmatch("abbr_next", m->s + END, m->n - END)) { G0; return; }
	int after = tget("AFTER_NAME", k, kn) != NULL;
	if (after && !hsearch("abbr_before", m->s, START)) { G0; return; }
	if (eqa(k, kn, "vs") || eqa(k, kn, "etc") || eqa(k, kn, "approx") || HAS(2) || after) {
		const char *v = tget("WORD_ABBR", k, kn);
		if (!v) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
		sa(o, v);
		if (HAS(2)) keep_period(o, m);
		return;
	}
	G0;
}

static void digit_run(S *o, const u16 *p, int n)
{
	if (n <= 2) cardinal(o, num(p, n, 0));
	else if (n <= 4) paired(o, p, n);
	else digits(o, p, n, "oh");
}

static int asc_alpha(u16 c) { return (c | 32) - 'a' < 26u; }

static void code_part(S *o, const u16 *p, int n)
{
	int first = 1;
	for (int i = 0; i < n;) {
		int j = i;
		if (asc_alpha(p[i])) while (j < n && asc_alpha(p[j])) j++;
		else if (isdig(p[i])) while (j < n && isdig(p[j])) j++;
		else { i++; continue; }
		if (!first) sa(o, " ");
		first = 0;
		if (isdig(p[i])) digit_run(o, p + i, j - i);
		else if (j - i <= 3) spell(o, p + i, j - i);
		else seg(o, p + i, j - i);
		i = j;
	}
}

static void cb_code(S *o, M *m)
{
	const u16 *t = GS(0);
	int n = GN(0), hy = 0, caps = 0;
	for (int i = 0; i < n; i++) hy |= t[i] == '-';
	// [A-Z]{2,}-\d+
	int i = 0;
	while (i < n && t[i] - 'A' < 26u) i++;
	if (i >= 2 && i < n && t[i] == '-') {
		int j = i + 1;
		while (j < n && isdig(t[j])) j++;
		caps = j == n && j > i + 1;
	}
	const char *sep = hy && !caps ? ", " : " ";
	int a = 0;
	for (int k = 0; k <= n; k++)
		if (k == n || t[k] == '-') {
			if (a) sa(o, sep);
			code_part(o, t + a, k - a);
			a = k + 1;
		}
}

static void cb_letters_number(S *o, M *m) { spell(o, GS(1), GN(1)); sa(o, " "); digit_run(o, GS(2), GN(2)); }

static int roman_value(const u16 *p, int n)
{
	int total = 0;
	for (int i = 0; i < n; i++) {
		int v = 0, w = 0;
		const char *ks = "IVXLCDM";
		static const int vs[] = { 1, 5, 10, 50, 100, 500, 1000 };
		for (int k = 0; k < 7; k++) { if (p[i] == ks[k]) v = vs[k]; if (i + 1 < n && p[i + 1] == ks[k]) w = vs[k]; }
		total += i + 1 < n && w > v ? -v : v;
	}
	return total;
}

static void cb_roman(S *o, M *m)
{
	const u16 *r = GS(1);
	int rn = GN(1), v = roman_value(r, rn);
	if (hsearch("roman_cue", m->s, START) || hsearch("roman_range", m->s, START)) { cardinal(o, v); return; }
	int ivx = rn >= 2 && rn <= 6;
	for (int i = 0; i < rn; i++) ivx &= r[i] == 'I' || r[i] == 'V' || r[i] == 'X';
	if (hsearch("roman_name", m->s, START) && ivx && v >= 2 && v <= 39) { sa(o, "the "); ordinal(o, v); return; }
	seg(o, r, rn);
}

static void cb_letter(S *o, M *m) { seg(o, GS(1), GN(1)); sa(o, " "); spell(o, GS(2), GN(2)); }

static void cb_distance(S *o, M *m)
{
	u16 low[8];
	int ln = GN(2) < 8 ? GN(2) : 8;
	for (int i = 0; i < ln; i++) low[i] = GS(2)[i] < 0x80 && (GS(2)[i] - 'A' < 26u) ? GS(2)[i] | 32 : GS(2)[i];
	const char *u = tget("UNITS_N", low, ln);
	if (!u) { (err = 1, g2p_normalize_err_line = __LINE__); return; }
	const char *fr = tget("FRACTIONS", GS(1), GN(1));
	if (fr) { sa(o, fr); sa(o, " "); field(o, u, 0); return; }
	int dot = 0;
	for (int i = 0; i < GN(1); i++) dot |= GS(1)[i] == '.';
	if (dot) { decimal(o, GS(1), GN(1)); sa(o, " "); field(o, u, 1); return; }
	long long n = num(GS(1), GN(1), 1);
	cardinal(o, n); sa(o, " "); field(o, u, n == 1 ? 0 : 1);
}

static void cb_percent(S *o, M *m)
{
	int dot = 0;
	for (int i = 0; i < GN(1); i++) dot |= GS(1)[i] == '.';
	if (dot) decimal(o, GS(1), GN(1)); else cardinal(o, num(GS(1), GN(1), 0));
	sa(o, " percent");
}

static void cb_decimal(S *o, M *m) { decimal(o, GS(0), GN(0)); }

static void cb_year(S *o, M *m)
{
	const u16 *y = GS(1);
	long long v = num(y, 4, 0);
	int cue = hsearch("year_cue", m->s, START);
	int clause_end = hmatch("clause_end", m->s + END, m->n - END);
	int lower_noun = hmatch("lower_noun", m->s + END, m->n - END);
	if (GN(2) || cue || (clause_end && v >= 1100) || (v >= 1900 && !lower_noun)) {
		if (v < 1100 && y[1] == '0' && y[2] != '0') { cardinal(o, num(y, 2, 0)); sa(o, " "); cardinal(o, num(y + 2, 2, 0)); }
		else paired(o, y, 4);
		if (GN(2)) {
			const u16 *e = GS(2);
			int en = GN(2);
			while (en && rx_isspace(e[0])) e++, en--;
			while (en && rx_isspace(e[en - 1])) en--;
			sa(o, " "); spell(o, e, en);
		}
		return;
	}
	G0;
}

static void cb_cardinal(S *o, M *m) { cardinal(o, num(GS(0), GN(0), 1)); }
static void cb_group1(S *o, M *m) { seg(o, GS(1), GN(1)); }
static void cb_group1_space(S *o, M *m) { seg(o, GS(1), GN(1)); sa(o, " "); }

static const struct { const char *name; void (*fn)(S *, M *); } CBS[] = {
	{ "date", cb_date }, { "ordinal", cb_ordinal }, { "247", cb_247 }, { "911", cb_911 }, { "phone", cb_phone },
	{ "phone7", cb_phone7 }, { "state", cb_state }, { "route", cb_route }, { "iso_date", cb_iso }, { "time", cb_time },
	{ "military", cb_military }, { "at", cb_at }, { "month_abbr", cb_month }, { "unit", cb_unit },
	{ "frac_unit", cb_frac_unit }, { "short_date", cb_short_date }, { "v", cb_v }, { "version", cb_version },
	{ "money", cb_money }, { "cent", cb_cent }, { "temp", cb_temp }, { "mixed", cb_mixed }, { "fraction", cb_fraction },
	{ "range", cb_range }, { "decade", cb_decade }, { "number_sign", cb_number_sign }, { "title", cb_title },
	{ "suffix", cb_suffix }, { "latin", cb_latin }, { "word_abbr", cb_word_abbr }, { "code", cb_code },
	{ "letters_number", cb_letters_number }, { "roman", cb_roman }, { "letter", cb_letter }, { "distance", cb_distance },
	{ "percent", cb_percent }, { "decimal", cb_decimal }, { "year", cb_year }, { "cardinal", cb_cardinal },
	{ "group1", cb_group1 }, { "group1_space", cb_group1_space },
};

// regex.sub: the replacement function sees the whole pass string; empty matches step over one character
static void sub(S *o, const S *in, Re *r, void (*fn)(S *, M *), const char *repl)
{
	int caps[2 * RE_MAX_GROUPS + 2];
	int pos = 0;
	while (pos <= in->n && !err) {
		if (!rx_search(r, in->c, in->n, pos, caps)) break;
		seg(o, in->c + pos, caps[0] - pos);
		M m = { in->c, in->n, caps };
		if (fn) fn(o, &m); else sa(o, repl);
		pos = caps[1];
		if (caps[1] == caps[0]) {
			if (pos < in->n) put(o, in->c[pos]);
			pos++;
		}
	}
	if (pos < in->n) seg(o, in->c + pos, in->n - pos);
	if (rx_overflow) (err = 1, g2p_normalize_err_line = __LINE__);
}

static char *slurp(const char *name)
{
	FILE *f = fopen(name, "rb");
	if (!f) return NULL;
	struct stat st;
	stat(name, &st);
	char *p = malloc(st.st_size + 1);
	if (p) fread(p, 1, st.st_size, f), p[st.st_size] = 0;
	fclose(f);
	return p;
}

// "normalize": per step kind ('P' pass with a function, 'L' literal replacement, 'H' helper pattern, 'X' special),
// name, re.I flag, pattern, replacement, each NUL-terminated
int g2p_normalize_init(void *scratch, size_t n)
{
	rx_scratch(scratch, n);
	char *p = slurp("/normalize"), *t;
	if (!p) return -1;
	while (*p && nsteps < N_STEPS) {
		char kind = *p; p += strlen(p) + 1;
		const char *name = p; p += strlen(p) + 1;
		int icase = *p == '1'; p += strlen(p) + 1;
		const char *pat = p; p += strlen(p) + 1;
		const char *repl = p; p += strlen(p) + 1;
		Re *r = NULL;
		if (kind != 'X' && !(r = rx_compile(pat, icase))) return -100 - nsteps;
		steps[nsteps].kind = kind, steps[nsteps].name = name, steps[nsteps].repl = repl, steps[nsteps++].re = r;
		if (kind == 'P') {
			unsigned k = 0;
			while (k < sizeof CBS / sizeof *CBS && strcmp(CBS[k].name, name)) k++;
			if (k == sizeof CBS / sizeof *CBS) return -2;
		}
	}
	if (!(t = slurp("/ntables"))) return -3;
	int rows = 0;                                      // one pointer array for all tables, at its exact size
	for (char *q = t; *q; q++) rows += *q == '\t';
	char **kv = malloc(sizeof(char *) * 2 * (rows + 1));
	if (!kv) return -4;
	while (*t && ntab < N_TAB) {
		char *e = strchr(t, '\n');
		if (e) *e = 0;
		if (*t == '[') {
			tabs[ntab].name = t + 1;
			t[strlen(t) - 1] = 0;
			tabs[ntab].kv = kv;
			tabs[ntab++].n = 0;
		} else if (ntab) {
			char *tab = strchr(t, '\t');
			if (tab) {
				*tab = 0;
				tabs[ntab - 1].kv[2 * tabs[ntab - 1].n] = t;
				tabs[ntab - 1].kv[2 * tabs[ntab - 1].n++ + 1] = tab + 1;
				kv += 2;
			}
		}
		if (!e) break;
		t = e + 1;
	}
	return 0;
}

static S buf_a, buf_b;
int g2p_normalize_failed_step;      // for tests: the step that refused the last line
static char out_utf8[4 * N];

// hawaiian.normalize_okina + normalize(text, nav=False): UTF-8 in, UTF-8 out (NULL when the device can't: too long)
const char *g2p_normalize(const char *text)
{
	err = 0, rx_overflow = 0;
	S *a = &buf_a, *b = &buf_b;
	a->n = 0;
	sa(a, text);
	for (int i = 0; i < nsteps && !err; i++) {
		if (steps[i].kind == 'H') continue;
		if (steps[i].kind == 'X') {
			if (!strcmp(steps[i].name, "strip")) {
				int x = 0, y = a->n;
				while (x < y && rx_isspace(a->c[x])) x++;
				while (y > x && rx_isspace(a->c[y - 1])) y--;
				b->n = 0;
				seg(b, a->c + x, y - x);
			} else {                                   // capitalize: text[:1].upper() + text[1:]
				*b = *a;
				if (b->n) b->c[0] = b->c[0] < 0x80 ? (islow(b->c[0]) ? b->c[0] & ~32 : b->c[0]) : (u16)ucd_toupper(b->c[0]);
			}
		} else {
			void (*fn)(S *, M *) = NULL;
			if (steps[i].kind == 'P')
				for (unsigned k = 0; k < sizeof CBS / sizeof *CBS; k++) if (!strcmp(CBS[k].name, steps[i].name)) fn = CBS[k].fn;
			b->n = 0;
			sub(b, a, steps[i].re, fn, steps[i].repl);
		}
		S *t = a; a = b; b = t;
		if (err) g2p_normalize_failed_step = i;
	}
	if (err) {
		return NULL;
	}
	int k = 0;
	for (int i = 0; i < a->n && k + 4 < (int)sizeof out_utf8; i++) {
		u16 c = a->c[i];
		if (c < 0x80) out_utf8[k++] = c;
		else if (c < 0x800) out_utf8[k++] = 0xC0 | c >> 6, out_utf8[k++] = 0x80 | (c & 0x3F);
		else out_utf8[k++] = 0xE0 | c >> 12, out_utf8[k++] = 0x80 | (c >> 6 & 0x3F), out_utf8[k++] = 0x80 | (c & 0x3F);
	}
	out_utf8[k] = 0;
	return out_utf8;
}

// for tests: step i's pattern searched over UTF-16 text
int g2p_normalize_step_search(int i, const uint16_t *s, int n, int *caps) { return rx_search(steps[i].re, s, n, 0, caps); }
