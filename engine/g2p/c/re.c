// A backtracking regex engine for the Python `re` subset glados-tts tools/corpus/normalize.py and specifics.py use,
// on UTF-16 (BMP) text: literals, '.', classes (ranges, negation, \d \w \s inside), \d \D \w \W \s \S \b \B, ^ $,
// groups (capturing, (?:), (?P<name>)), alternation, * + ? {m} {m,} {m,n} (greedy), lookahead / lookbehind (fixed
// width, as Python requires), and re.I. Leftmost-first like Python's. \w, \s and case folding are Unicode (espeak's
// ucd tables); \d is ASCII (no other digits in the inputs). Patterns come from the Python modules (G2P.BIN), compiled at
// init into the G2P heap.
#include "libc.h"
#include <ucd/ucd.h>
#include "re.h"

enum { CHAR, ANY, CLASS, SPLIT, JMP, SAVE, BOL, EOL, WORDB, NWORDB, LOOK, REP, MATCH };
enum { LK_AHEAD = 0, LK_NEG = 1, LK_BEHIND = 2 };

typedef struct { uint8_t op, f; uint16_t a; int32_t x; } Ins;   // jumps / lengths are relative
// CHAR: a = char (lowercased when f); CLASS: a = class index; SPLIT: x = the second choice; JMP: x;
// SAVE: a = slot; LOOK: f = kind, a = width, x = sub length (MATCH included); REP: a = min, x = max, next = the atom

struct Re {
	Ins *code;
	int n, groups, icase;
	uint16_t *cls;      // per class: n_items, negate, then items (lo, hi) or (0xFFFF, class letter)
	int ncls;
};

// ---- character tests (Python str semantics)
int rx_isspace(uint16_t c)
{
	return c == ' ' || (c >= 9 && c <= 13) || (c >= 0x1C && c <= 0x1F) || c == 0x85 || c == 0xA0 || c == 0x1680 ||
	       (c >= 0x2000 && c <= 0x200A) || c == 0x2028 || c == 0x2029 || c == 0x202F || c == 0x205F || c == 0x3000;
}
int rx_isword(uint16_t c) { return c == '_' || (c < 0x80 ? ((c | 32) - 'a' < 26u || c - '0' < 10u) : ucd_isalnum(c)); }
static int isdig(uint16_t c) { return c - '0' < 10u; }
static uint16_t fold(uint16_t c) { return c < 0x80 ? ((c - 'A' < 26u) ? c | 32 : c) : (uint16_t)ucd_tolower(c); }

static int esc_class(uint16_t e, uint16_t c)
{
	switch (e) {
	case 'd': return isdig(c);
	case 'D': return !isdig(c);
	case 'w': return rx_isword(c);
	case 'W': return !rx_isword(c);
	case 's': return rx_isspace(c);
	case 'S': return !rx_isspace(c);
	}
	return 0;
}

static int in_class(const Re *r, int k, uint16_t c)
{
	const uint16_t *p = r->cls;
	for (int i = 0; i < k; i++) p += 2 + 2 * p[0];
	int n = p[0], neg = p[1], hit = 0;
	uint16_t f = r->icase ? fold(c) : c, u = r->icase ? (uint16_t)ucd_toupper(c) : c;
	for (int i = 0; i < n && !hit; i++) {
		uint16_t lo = p[2 + 2 * i], hi = p[3 + 2 * i];
		if (lo == 0xFFFF) hit = esc_class(hi, c);
		else hit = (c >= lo && c <= hi) || (r->icase && ((f >= lo && f <= hi) || (u >= lo && u <= hi)));
	}
	return hit != neg;
}

// ---- compiler: recursive descent over the pattern (UTF-16), emitting into a growing buffer
typedef struct {
	const uint16_t *p; int n, i;
	Ins *code; int nc, cap;
	uint16_t *cls; int ncl, clcap, nclass;
	int groups, icase, err;
	const char *names[16]; int name_len[16], name_grp[16], nnames;
	char namebuf[256]; int nb;
} C;

// compiling happens in a scratch area (init only: G2P.BIN's staging buffer on the device); each program is then copied
// into the heap at its exact size
static unsigned char *scratch;
static size_t scratch_n;
void rx_scratch(void *p, size_t n) { scratch = p, scratch_n = n; }

static void emit(C *c, Ins in)
{
	if (c->nc == c->cap) { c->err = 1; return; }
	c->code[c->nc++] = in;
}

static void insert(C *c, int at, Ins in)
{
	emit(c, in);
	if (c->err) return;
	memmove(c->code + at + 1, c->code + at, sizeof(Ins) * (c->nc - 1 - at));
	c->code[at] = in;
}

static void cls_put(C *c, uint16_t v)
{
	if (c->ncl == c->clcap) { c->err = 1; return; }
	c->cls[c->ncl++] = v;
}

static int peek(C *c) { return c->i < c->n ? c->p[c->i] : -1; }

static int alt(C *c, int *wmin, int *wmax);

// one class item at the cursor (after '['): appends (lo, hi) or (0xFFFF, letter)
static void class_item(C *c, int *count)
{
	uint16_t lo = c->p[c->i++];
	if (lo == '\\') {
		uint16_t e = c->p[c->i++];
		if (e < 0x80 && strchr("dDwWsS", e)) { cls_put(c, 0xFFFF), cls_put(c, e), (*count)++; return; }
		lo = e == 'n' ? '\n' : e == 't' ? '\t' : e;
	}
	uint16_t hi = lo;
	if (peek(c) == '-' && c->i + 1 < c->n && c->p[c->i + 1] != ']') {
		c->i++;
		hi = c->p[c->i++];
		if (hi == '\\') { uint16_t e = c->p[c->i++]; hi = e == 'n' ? '\n' : e == 't' ? '\t' : e; }
	}
	cls_put(c, lo), cls_put(c, hi), (*count)++;
}

// an atom -> its code appended; its width range
static int atom(C *c, int *wmin, int *wmax)
{
	int ch = c->p[c->i++];
	*wmin = *wmax = 1;
	if (ch == '(') {
		int kind = -1, grp = -1;
		if (peek(c) == '?') {
			c->i++;
			int k = c->p[c->i++];
			if (k == ':') kind = -2;
			else if (k == '=') kind = LK_AHEAD;
			else if (k == '!') kind = LK_NEG;
			else if (k == '<' && (peek(c) == '=' || peek(c) == '!')) kind = LK_BEHIND | (c->p[c->i++] == '!' ? LK_NEG : 0);
			else if (k == 'P' && peek(c) == '<') {
				c->i++;
				int s = c->i;
				while (peek(c) != '>' && peek(c) >= 0) c->i++;
				if (c->nnames < 16 && c->nb + c->i - s + 1 < (int)sizeof c->namebuf) {
					c->names[c->nnames] = c->namebuf + c->nb;
					for (int q = s; q < c->i; q++) c->namebuf[c->nb++] = (char)c->p[q];
					c->namebuf[c->nb++] = 0;
					c->name_len[c->nnames] = c->i - s;
					c->name_grp[c->nnames++] = c->groups + 1;
				}
				c->i++;
				kind = -1;
			} else { c->err = 2; return 0; }
		}
		if (kind == -1) grp = ++c->groups;
		int start = c->nc;
		if (grp >= 0) emit(c, (Ins){ SAVE, 0, 2 * grp, 0 });
		int a, b;
		alt(c, &a, &b);
		if (peek(c) != ')') { c->err = 3; return 0; }
		c->i++;
		if (grp >= 0) { emit(c, (Ins){ SAVE, 0, 2 * grp + 1, 0 }); *wmin = a, *wmax = b; }
		else if (kind == -2) *wmin = a, *wmax = b;
		else {
			emit(c, (Ins){ MATCH, 0, 0, 0 });
			if ((kind & LK_BEHIND) && a != b) { c->err = 4; return 0; }
			insert(c, start, (Ins){ LOOK, (uint8_t)kind, (uint16_t)a, c->nc - start });
			*wmin = *wmax = 0;
		}
		return 1;
	}
	if (ch == '[') {
		int at = c->ncl, count = 0, neg = 0;
		cls_put(c, 0), cls_put(c, 0);
		if (peek(c) == '^') neg = 1, c->i++;
		if (peek(c) == ']') class_item(c, &count);        // a leading ']' is literal
		while (peek(c) >= 0 && peek(c) != ']') class_item(c, &count);
		c->i++;
		c->cls[at] = count, c->cls[at + 1] = neg;
		emit(c, (Ins){ CLASS, 0, (uint16_t)c->nclass++, 0 });
		return 1;
	}
	if (ch == '.') { emit(c, (Ins){ ANY, 0, 0, 0 }); return 1; }
	if (ch == '^') { emit(c, (Ins){ BOL, 0, 0, 0 }); *wmin = *wmax = 0; return 1; }
	if (ch == '$') { emit(c, (Ins){ EOL, 0, 0, 0 }); *wmin = *wmax = 0; return 1; }
	if (ch == '\\') {
		int e = c->p[c->i++];
		if (e == 'b' || e == 'B') { emit(c, (Ins){ e == 'b' ? WORDB : NWORDB, 0, 0, 0 }); *wmin = *wmax = 0; return 1; }
		if (e < 0x80 && strchr("dDwWsS", e)) {
			int at = c->ncl;
			cls_put(c, 1), cls_put(c, 0), cls_put(c, 0xFFFF), cls_put(c, (uint16_t)e);
			(void)at;
			emit(c, (Ins){ CLASS, 0, (uint16_t)c->nclass++, 0 });
			return 1;
		}
		ch = e == 'n' ? '\n' : e == 't' ? '\t' : e;
	}
	emit(c, (Ins){ CHAR, (uint8_t)c->icase, c->icase ? fold(ch) : (uint16_t)ch, 0 });
	return 1;
}

static int number(C *c)
{
	int v = -1;
	while (peek(c) >= '0' && peek(c) <= '9') v = (v < 0 ? 0 : v * 10) + c->p[c->i++] - '0';
	return v;
}

// an atom and its quantifier
static void piece(C *c, int *wmin, int *wmax)
{
	int start = c->nc;
	atom(c, wmin, wmax);
	int lo, hi, q = peek(c);
	if (q == '*') lo = 0, hi = -1;
	else if (q == '+') lo = 1, hi = -1;
	else if (q == '?') lo = 0, hi = 1;
	else if (q == '{') {
		int save = c->i++;
		lo = number(c), hi = lo;
		if (peek(c) == ',') { c->i++; hi = number(c); }
		if (lo < 0 || peek(c) != '}') { c->i = save; return; }   // not a quantifier: a literal '{'
	} else return;
	c->i++;
	if (peek(c) == '?') { c->err = 5; return; }                // lazy: not used
	int len = c->nc - start;
	*wmin *= lo;
	*wmax = hi < 0 ? 1 << 20 : *wmax * hi;
	if (len == 1 && (c->code[start].op == CHAR || c->code[start].op == CLASS || c->code[start].op == ANY)) {
		insert(c, start, (Ins){ REP, 0, (uint16_t)lo, hi });
		return;
	}
	// a group: copies of its code (relative jumps survive copying); the body is kept past the end of the code
	if (c->nc + len > c->cap) { c->err = 1; return; }
	Ins *body = c->code + c->cap - len;
	memmove(body, c->code + start, sizeof(Ins) * len);
	c->cap -= len;
	c->nc = start;
	for (int k = 0; k < lo; k++) for (int j = 0; j < len; j++) emit(c, body[j]);
	if (hi < 0) {                       // L0: SPLIT L3; body; JMP L0; L3:
		emit(c, (Ins){ SPLIT, 0, 0, len + 2 });
		for (int j = 0; j < len; j++) emit(c, body[j]);
		emit(c, (Ins){ JMP, 0, 0, -(len + 1) });
	} else
		for (int k = lo; k < hi; k++) {  // nested optionals: SPLIT end; body; ...
			emit(c, (Ins){ SPLIT, 0, 0, (hi - k) * (len + 1) });
			for (int j = 0; j < len; j++) emit(c, body[j]);
		}
	c->cap += len;
}

static void seq(C *c, int *wmin, int *wmax)
{
	*wmin = *wmax = 0;
	while (peek(c) >= 0 && peek(c) != '|' && peek(c) != ')' && !c->err) {
		int a, b;
		piece(c, &a, &b);
		*wmin += a, *wmax += b;
	}
}

static int alt(C *c, int *wmin, int *wmax)
{
	int start = c->nc;
	seq(c, wmin, wmax);
	while (peek(c) == '|' && !c->err) {
		c->i++;
		// SPLIT next-alternative; <first>; JMP end; <rest>
		int first = c->nc - start;
		insert(c, start, (Ins){ SPLIT, 0, 0, first + 2 });
		int jmp = c->nc;
		emit(c, (Ins){ JMP, 0, 0, 0 });
		int a, b;
		alt(c, &a, &b);
		c->code[jmp].x = c->nc - jmp;
		if (a < *wmin) *wmin = a;
		if (b > *wmax) *wmax = b;
		break;
	}
	return 0;
}

static uint16_t pbuf[2048];

Re *rx_compile(const char *pattern, int icase)
{
	const unsigned char *u = (const unsigned char *)pattern;
	int n = 0;
	while (*u && n < 2048) {
		uint32_t ch = *u++;
		int k = ch >= 0xE0 ? 2 : ch >= 0xC0 ? 1 : 0;
		if (k) ch &= 0x3F >> k;
		while (k-- && (*u & 0xC0) == 0x80) ch = ch << 6 | (*u++ & 0x3F);
		pbuf[n++] = (uint16_t)ch;
	}
	static C c;
	memset(&c, 0, sizeof c);
	c.p = pbuf, c.n = n, c.icase = icase;
	if (!scratch) return NULL;
	c.cap = (int)(scratch_n * 3 / 4 / sizeof(Ins));
	c.code = (Ins *)scratch;
	c.cls = (uint16_t *)(scratch + c.cap * sizeof(Ins)), c.clcap = (int)((scratch_n - c.cap * sizeof(Ins)) / 2);
	emit(&c, (Ins){ SAVE, 0, 0, 0 });
	int a, b;
	alt(&c, &a, &b);
	emit(&c, (Ins){ SAVE, 0, 1, 0 });
	emit(&c, (Ins){ MATCH, 0, 0, 0 });
	if (c.err || c.i != n || c.groups > RE_MAX_GROUPS) return NULL;
	Re *r = malloc(sizeof *r + sizeof(Ins) * c.nc + 2 * c.ncl);
	if (!r) return NULL;
	r->code = (Ins *)(r + 1), r->cls = (uint16_t *)(r->code + c.nc);
	memcpy(r->code, c.code, sizeof(Ins) * c.nc);
	memcpy(r->cls, c.cls, 2 * c.ncl);
	r->n = c.nc, r->groups = c.groups, r->icase = icase, r->ncls = c.nclass;
	return r;
}

int rx_groups(const Re *r) { return r->groups; }

// ---- matcher
typedef struct { int kind, a, b, c; } Bt;     // 0 branch (pc, sp) | 1 capture restore (slot, old) | 2 repeat (pc, sp0, k)
#define N_BT 768
static Bt bt_stack[N_BT];
int rx_overflow;

static int one(const Re *r, const Ins *in, const uint16_t *s, int n, int sp)
{
	if (sp >= n) return 0;
	switch (in->op) {
	case CHAR: return in->f ? fold(s[sp]) == in->a : s[sp] == in->a;
	case ANY: return s[sp] != '\n';
	default: return in_class(r, in->a, s[sp]);
	}
}

static int run(const Re *r, int pc, const uint16_t *s, int n, int sp, int *caps, int base)
{
	int top = base;
#define PUSH(k, x, y, z) do { if (top >= N_BT) { rx_overflow = 1; goto fail; } bt_stack[top++] = (Bt){ k, x, y, z }; } while (0)
	for (;;) {
		const Ins *in = r->code + pc;
		switch (in->op) {
		case CHAR: case ANY: case CLASS:
			if (!one(r, in, s, n, sp)) goto fail;
			pc++, sp++;
			continue;
		case REP: {
			int k = 0, max = in->x < 0 ? n - sp : in->x;
			while (k < max && one(r, in + 1, s, n, sp + k)) k++;
			if (k < in->a) goto fail;
			if (k > in->a) PUSH(2, pc + 2, sp, k);
			pc += 2, sp += k;
			continue;
		}
		case SPLIT: PUSH(0, pc + in->x, sp, 0); pc++; continue;
		case JMP: pc += in->x; continue;
		case SAVE: PUSH(1, in->a, caps[in->a], 0); caps[in->a] = sp; pc++; continue;
		case BOL: if (sp != 0) goto fail; pc++; continue;
		case EOL: if (sp != n && !(sp == n - 1 && s[sp] == '\n')) goto fail; pc++; continue;
		case WORDB: case NWORDB: {
			int b = (sp > 0 && rx_isword(s[sp - 1])) != (sp < n && rx_isword(s[sp]));
			if (b != (in->op == WORDB)) goto fail;
			pc++;
			continue;
		}
		case LOOK: {
			int at = (in->f & LK_BEHIND) ? sp - in->a : sp, ok = 0;
			if (at >= 0) {
				int tmp[2 * RE_MAX_GROUPS + 2];
				memcpy(tmp, caps, sizeof tmp);
				ok = run(r, pc + 1, s, n, at, tmp, top);
			}
			if (ok == !!(in->f & LK_NEG)) goto fail;
			pc += 1 + in->x;
			continue;
		}
		case MATCH:
			return 1;
		}
	fail:
		for (;;) {
			if (top == base) return 0;
			Bt *b = &bt_stack[--top];
			if (b->kind == 1) { caps[b->a] = b->b; continue; }
			if (b->kind == 0) { pc = b->a, sp = b->b; break; }
			// repeat: one fewer
			int k = b->c - 1;
			const Ins *rep = r->code + b->a - 2;
			if (k > rep->a) { b->c = k; top++; }
			pc = b->a, sp = b->b + k;
			break;
		}
	}
#undef PUSH
}

// the leftmost match in s[from..n) -> caps[0..2 groups + 1] (-1 for groups that didn't take part)
int rx_search(const Re *r, const uint16_t *s, int n, int from, int *caps)
{
	for (int st = from; st <= n; st++) {
		for (int k = 0; k < 2 * r->groups + 2; k++) caps[k] = -1;
		if (run(r, 0, s, n, st, caps, 0)) return 1;
	}
	return 0;
}

// a match starting exactly at `at`
int rx_match(const Re *r, const uint16_t *s, int n, int at, int *caps)
{
	for (int k = 0; k < 2 * r->groups + 2; k++) caps[k] = -1;
	return run(r, 0, s, n, at, caps, 0);
}
