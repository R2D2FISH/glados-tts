// The freestanding libc subset (include/libc.h): enough for espeak-ng's text -> phoneme core, nothing more.
#include "libc.h"
#include <ucd/ucd.h>

int errno;
static FILE err_file;
FILE *stderr = &err_file, *stdout = &err_file;

// ---- files: in-memory blobs, matched by the tail of the path espeak builds ("<path_home>/en_dict", "/lang/gmw/en-US")
#define N_FILES 16
static struct { const char *name; const unsigned char *p; size_t n; } files[N_FILES];
static FILE open_files[4];

void g2p_file(const char *name, const void *data, size_t n)
{
	for (int i = 0; i < N_FILES; i++)
		if (!files[i].name || !strcmp(files[i].name, name)) {
			files[i].name = name, files[i].p = data, files[i].n = n;
			return;
		}
}

// after init: the blobs' memory is reused, so later opens (a language espeak switches to) find nothing, as on the host
void g2p_files_clear(void) { memset(files, 0, sizeof files); }

static int find(const char *path)
{
	size_t lp = strlen(path);
	for (int i = 0; i < N_FILES && files[i].name; i++) {
		size_t ln = strlen(files[i].name);
		if (lp >= ln + 1 && path[lp - ln - 1] == '/' && !strcmp(path + lp - ln, files[i].name))
			return i;
	}
	return -1;
}

FILE *fopen(const char *path, const char *mode)
{
	int i = find(path);
	if (i < 0 || mode[0] != 'r') { errno = ENOENT; return NULL; }
	for (int k = 0; k < 4; k++)
		if (!open_files[k].p) {
			open_files[k] = (FILE){ files[i].p, files[i].n, 0 };
			return &open_files[k];
		}
	errno = ENOMEM;
	return NULL;
}

int fclose(FILE *f) { if (f && f != stderr) f->p = NULL; return 0; }
int fgetc(FILE *f) { return f->p && f->pos < f->n ? f->p[f->pos++] : EOF; }

char *fgets(char *s, int n, FILE *f)
{
	int k = 0;
	if (!f->p || f->pos >= f->n) return NULL;
	while (k < n - 1 && f->pos < f->n) {
		char c = f->p[f->pos++];
		s[k++] = c;
		if (c == '\n') break;
	}
	s[k] = 0;
	return s;
}

size_t fread(void *p, size_t size, size_t n, FILE *f)
{
	if (!f->p || !size) return 0;
	size_t k = (f->n - f->pos) / size;
	if (k > n) k = n;
	memcpy(p, f->p + f->pos, k * size);
	f->pos += k * size;
	return k;
}

size_t fwrite(const void *p, size_t size, size_t n, FILE *f) { (void)p; (void)size; (void)f; return n; }
int fputc(int c, FILE *f) { (void)f; return c; }
int remove(const char *path) { (void)path; return -1; }

int stat(const char *path, struct stat *st)
{
	int i = find(path);
	if (i < 0) { errno = ENOENT; return -1; }
	st->st_mode = S_IFREG, st->st_size = files[i].n;
	return 0;
}

DIR *opendir(const char *path) { (void)path; return NULL; }
struct dirent *readdir(DIR *d) { (void)d; return NULL; }
int closedir(DIR *d) { (void)d; return 0; }

// ---- heap: a bump arena; free / realloc of the last block give it back / grow it in place
static unsigned char *heap, *heap_top, *heap_end, *last;
static size_t heap_peak;

void g2p_heap(void *base, size_t n) { heap = heap_top = base, heap_end = heap + n, last = NULL, heap_peak = 0; }
size_t g2p_heap_used(void) { return heap_peak; }

#define HDR 16
static size_t *hdr(void *p) { return (size_t *)((unsigned char *)p - HDR); }

void *malloc(size_t n)
{
	n = (n + 15) & ~(size_t)15;
	if (!heap || (size_t)(heap_end - heap_top) < n + HDR) { errno = ENOMEM; return NULL; }
	unsigned char *p = heap_top + HDR;
	*hdr(p) = n;
	heap_top = p + n, last = p;
	if ((size_t)(heap_top - heap) > heap_peak) heap_peak = heap_top - heap;
	return p;
}

void *calloc(size_t n, size_t size)
{
	void *p = malloc(n * size);
	if (p) memset(p, 0, n * size);
	return p;
}

void free(void *p)
{
	if (p && p == last) heap_top = (unsigned char *)p - HDR, last = NULL;
}

void *realloc(void *p, size_t n)
{
	if (!p) return malloc(n);
	size_t old = *hdr(p);
	if (p == last) {
		size_t m = (n + 15) & ~(size_t)15;
		if ((size_t)(heap_end - (unsigned char *)p) < m) { errno = ENOMEM; return NULL; }
		*hdr(p) = m, heap_top = (unsigned char *)p + m;
		if ((size_t)(heap_top - heap) > heap_peak) heap_peak = heap_top - heap;
		return p;
	}
	void *q = malloc(n);
	if (q) memcpy(q, p, old < n ? old : n);
	return q;
}

// ---- strings
void *memcpy(void *d, const void *s, size_t n) { unsigned char *a = d; const unsigned char *b = s; while (n--) *a++ = *b++; return d; }
void *memset(void *d, int c, size_t n) { unsigned char *a = d; while (n--) *a++ = c; return d; }

void *memmove(void *d, const void *s, size_t n)
{
	unsigned char *a = d; const unsigned char *b = s;
	if (a < b) while (n--) *a++ = *b++;
	else while (n--) a[n] = b[n];
	return d;
}

int memcmp(const void *x, const void *y, size_t n)
{
	const unsigned char *a = x, *b = y;
	for (; n; n--, a++, b++) if (*a != *b) return *a - *b;
	return 0;
}
int bcmp(const void *x, const void *y, size_t n) { return memcmp(x, y, n); }

void *memchr(const void *s, int c, size_t n)
{
	const unsigned char *a = s;
	for (; n; n--, a++) if (*a == (unsigned char)c) return (void *)a;
	return NULL;
}

size_t strlen(const char *s) { const char *e = s; while (*e) e++; return e - s; }
char *strcpy(char *d, const char *s) { char *r = d; while ((*d++ = *s++)); return r; }
char *strcat(char *d, const char *s) { strcpy(d + strlen(d), s); return d; }

char *strncpy(char *d, const char *s, size_t n)
{
	size_t i = 0;
	for (; i < n && s[i]; i++) d[i] = s[i];
	for (; i < n; i++) d[i] = 0;
	return d;
}

int strcmp(const char *a, const char *b)
{
	while (*a && *a == *b) a++, b++;
	return (unsigned char)*a - (unsigned char)*b;
}

int strncmp(const char *a, const char *b, size_t n)
{
	for (; n; n--, a++, b++)
		if (*a != *b || !*a) return (unsigned char)*a - (unsigned char)*b;
	return 0;
}

int tolower(int c) { return isupper(c) ? c | 32 : c; }
int toupper(int c) { return islower(c) ? c & ~32 : c; }

int strcasecmp(const char *a, const char *b)
{
	while (*a && tolower((unsigned char)*a) == tolower((unsigned char)*b)) a++, b++;
	return tolower((unsigned char)*a) - tolower((unsigned char)*b);
}

char *strchr(const char *s, int c)
{
	for (;; s++) {
		if (*s == (char)c) return (char *)s;
		if (!*s) return NULL;
	}
}

char *strrchr(const char *s, int c)
{
	const char *r = NULL;
	for (;; s++) {
		if (*s == (char)c) r = s;
		if (!*s) return (char *)r;
	}
}

char *strstr(const char *h, const char *n)
{
	size_t k = strlen(n);
	for (; *h; h++) if (!strncmp(h, n, k)) return (char *)h;
	return k ? NULL : (char *)h;
}

char *strdup(const char *s)
{
	char *d = malloc(strlen(s) + 1);
	return d ? strcpy(d, s) : NULL;
}

char *strtok(char *s, const char *delim)
{
	static char *next;
	if (s) next = s;
	if (!next) return NULL;
	while (*next && strchr(delim, *next)) next++;
	if (!*next) return next = NULL;
	char *t = next;
	while (*next && !strchr(delim, *next)) next++;
	if (*next) *next++ = 0;
	else next = NULL;
	return t;
}

char *strerror(int e) { (void)e; return "error"; }
int strerror_r(int e, char *buf, size_t n) { (void)e; if (n) strncpy(buf, "error", n), buf[n - 1] = 0; return 0; }
char *getenv(const char *name) { (void)name; return NULL; }
char *setlocale(int cat, const char *loc) { (void)cat; (void)loc; return "C.UTF-8"; }
int abs(int x) { return x < 0 ? -x : x; }
void exit(int code) { (void)code; for (;;); }

long strtol(const char *s, char **end, int base)
{
	const char *p = s;
	long v = 0;
	int neg = 0, any = 0;
	while (isspace((unsigned char)*p)) p++;
	if (*p == '+' || *p == '-') neg = *p++ == '-';
	if ((base == 0 || base == 16) && p[0] == '0' && (p[1] | 32) == 'x' && isxdigit((unsigned char)p[2])) p += 2, base = 16;
	else if (base == 0) base = *p == '0' ? 8 : 10;
	for (;; p++, any = 1) {
		int d = isdigit((unsigned char)*p) ? *p - '0' : isalpha((unsigned char)*p) ? (*p | 32) - 'a' + 10 : 99;
		if (d >= base) break;
		v = v * base + d;
	}
	if (end) *end = (char *)(any ? p : s);
	return neg ? -v : v;
}

int atoi(const char *s) { return (int)strtol(s, NULL, 10); }

void qsort(void *base, size_t n, size_t size, int (*cmp)(const void *, const void *))
{
	unsigned char *a = base, t;
	for (size_t i = 1; i < n; i++)
		for (size_t j = i; j > 0 && cmp(a + (j - 1) * size, a + j * size) > 0; j--)
			for (size_t k = 0; k < size; k++)
				t = a[(j - 1) * size + k], a[(j - 1) * size + k] = a[j * size + k], a[j * size + k] = t;
}

// ---- wide characters
int iswalpha(wint_t c) { return ucd_isalpha(c); }
int iswalnum(wint_t c) { return ucd_isalnum(c); }
int iswdigit(wint_t c) { return (unsigned)c - '0' < 10; }
int iswlower(wint_t c) { return ucd_islower(c); }
int iswupper(wint_t c) { return ucd_isupper(c); }
int iswspace(wint_t c) { return ucd_isspace(c); }
int iswpunct(wint_t c) { return ucd_ispunct(c); }
wint_t towlower(wint_t c) { return ucd_tolower(c); }
wint_t towupper(wint_t c) { return ucd_toupper(c); }
size_t wcslen(const wchar_t *s) { const wchar_t *e = s; while (*e) e++; return e - s; }

wchar_t *wcschr(const wchar_t *s, wchar_t c)
{
	for (;; s++) {
		if (*s == c) return (wchar_t *)s;
		if (!*s) return NULL;
	}
}

// ---- formatted output: %[-0][width][.prec][l|z](d i u x X c s), %%
int vsnprintf(char *s, size_t n, const char *fmt, va_list ap)
{
	size_t k = 0;
#define PUT(ch) do { if (k + 1 < n) s[k] = (ch); k++; } while (0)
	for (; *fmt; fmt++) {
		if (*fmt != '%') { PUT(*fmt); continue; }
		fmt++;
		int left = 0, zero = 0, width = 0, prec = -1, lng = 0;
		for (;; fmt++)
			if (*fmt == '-') left = 1;
			else if (*fmt == '0') zero = 1;
			else break;
		while (isdigit((unsigned char)*fmt)) width = width * 10 + *fmt++ - '0';
		if (*fmt == '.') { prec = 0; fmt++; while (isdigit((unsigned char)*fmt)) prec = prec * 10 + *fmt++ - '0'; }
		while (*fmt == 'l' || *fmt == 'z') lng = 1, fmt++;
		char buf[24], *b = buf + sizeof buf;
		const char *str;
		int len;
		switch (*fmt) {
		case 'd': case 'i': case 'u': case 'x': case 'X': {
			unsigned long v;
			int neg = 0;
			if (*fmt == 'd' || *fmt == 'i') {
				long x = lng ? va_arg(ap, long) : va_arg(ap, int);
				neg = x < 0, v = neg ? -(unsigned long)x : (unsigned long)x;
			} else
				v = lng ? va_arg(ap, unsigned long) : va_arg(ap, unsigned);
			unsigned base = *fmt == 'x' || *fmt == 'X' ? 16 : 10;
			const char *dig = *fmt == 'X' ? "0123456789ABCDEF" : "0123456789abcdef";
			do *--b = dig[v % base]; while (v /= base);
			while (buf + sizeof buf - b < prec) *--b = '0';
			if (zero && !left && prec < 0) while (buf + sizeof buf - b < width - neg) *--b = '0';
			if (neg) *--b = '-';
			str = b, len = buf + sizeof buf - b;
			break;
		}
		case 'c': buf[0] = (char)va_arg(ap, int); str = buf, len = 1; break;
		case 's':
			str = va_arg(ap, const char *);
			if (!str) str = "(null)";
			len = strlen(str);
			if (prec >= 0 && len > prec) len = prec;
			break;
		case '%': str = "%", len = 1; break;
		default: str = "", len = 0; if (!*fmt) fmt--; break;
		}
		if (!left) for (int i = len; i < width; i++) PUT(' ');
		for (int i = 0; i < len; i++) PUT(str[i]);
		if (left) for (int i = len; i < width; i++) PUT(' ');
	}
	if (n) s[k < n ? k : n - 1] = 0;
	return (int)k;
#undef PUT
}

int snprintf(char *s, size_t n, const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	int r = vsnprintf(s, n, fmt, ap);
	va_end(ap);
	return r;
}

int sprintf(char *s, const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	int r = vsnprintf(s, (size_t)-1 >> 1, fmt, ap);
	va_end(ap);
	return r;
}

int fprintf(FILE *f, const char *fmt, ...) { (void)f; (void)fmt; return 0; }
int printf(const char *fmt, ...) { (void)fmt; return 0; }

// ---- sscanf: %d %s %c and literal characters, as the voice / language files use it
int sscanf(const char *s, const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	int n = 0;
	for (; *fmt; fmt++) {
		if (isspace((unsigned char)*fmt)) { while (isspace((unsigned char)*s)) s++; continue; }
		if (*fmt != '%') {
			if (*s != *fmt) break;
			s++;
			continue;
		}
		fmt++;
		if (*fmt == 'c') {
			if (!*s) break;
			*va_arg(ap, char *) = *s++;
		} else {
			while (isspace((unsigned char)*s)) s++;
			if (!*s) break;
			if (*fmt == 'd') {
				char *e;
				long v = strtol(s, &e, 10);
				if (e == s) break;
				*va_arg(ap, int *) = (int)v, s = e;
			} else if (*fmt == 's') {
				char *d = va_arg(ap, char *);
				while (*s && !isspace((unsigned char)*s)) *d++ = *s++;
				*d = 0;
			} else break;
		}
		n++;
	}
	va_end(ap);
	return n ? n : (*s ? 0 : EOF);
}
