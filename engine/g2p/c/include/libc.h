// The libc subset espeak-ng's text -> phoneme core uses, freestanding (libc.c): every standard header the core
// includes is this file. Files are in-memory blobs registered by name (g2p_file), the heap is a bump arena.
#ifndef G2P_LIBC_H
#define G2P_LIBC_H

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdarg.h>
#include <limits.h>

#define LIBC __attribute__((visibility("hidden")))

typedef int wint_t;
#define WEOF (-1)
#define EOF (-1)

// errno.h
LIBC extern int errno;
#define ENOENT 2
#define EIO 5
#define ENOMEM 12
#define EACCES 13
#define EISDIR 21
#define EINVAL 22

// assert.h
#define assert(x) ((void)0)

// stdio.h
typedef struct { const unsigned char *p; size_t n, pos; } FILE;
LIBC extern FILE *stderr, *stdout;
LIBC FILE *fopen(const char *path, const char *mode);
LIBC int fclose(FILE *f);
LIBC int fgetc(FILE *f);
#define getc fgetc
LIBC char *fgets(char *s, int n, FILE *f);
LIBC size_t fread(void *p, size_t size, size_t n, FILE *f);
LIBC size_t fwrite(const void *p, size_t size, size_t n, FILE *f);
LIBC int fputc(int c, FILE *f);
LIBC int fprintf(FILE *f, const char *fmt, ...);
LIBC int printf(const char *fmt, ...);
LIBC int sprintf(char *s, const char *fmt, ...);
LIBC int snprintf(char *s, size_t n, const char *fmt, ...);
LIBC int vsnprintf(char *s, size_t n, const char *fmt, va_list ap);
LIBC int sscanf(const char *s, const char *fmt, ...);
LIBC int remove(const char *path);

// stdlib.h
LIBC void *malloc(size_t n);
LIBC void *calloc(size_t n, size_t size);
LIBC void *realloc(void *p, size_t n);
LIBC void free(void *p);
LIBC long strtol(const char *s, char **end, int base);
LIBC int atoi(const char *s);
LIBC int abs(int x);
LIBC void qsort(void *base, size_t n, size_t size, int (*cmp)(const void *, const void *));
LIBC char *getenv(const char *name);
LIBC void exit(int code);

// string.h, strings.h
LIBC void *memcpy(void *d, const void *s, size_t n);
LIBC void *memmove(void *d, const void *s, size_t n);
LIBC void *memset(void *d, int c, size_t n);
LIBC int memcmp(const void *a, const void *b, size_t n);
LIBC void *memchr(const void *s, int c, size_t n);
LIBC size_t strlen(const char *s);
LIBC char *strcpy(char *d, const char *s);
LIBC char *strncpy(char *d, const char *s, size_t n);
LIBC char *strcat(char *d, const char *s);
LIBC int strcmp(const char *a, const char *b);
LIBC int strncmp(const char *a, const char *b, size_t n);
LIBC int strcasecmp(const char *a, const char *b);
LIBC char *strchr(const char *s, int c);
LIBC char *strrchr(const char *s, int c);
LIBC char *strstr(const char *h, const char *n);
LIBC char *strdup(const char *s);
LIBC char *strtok(char *s, const char *delim);
LIBC char *strerror(int e);
LIBC int strerror_r(int e, char *buf, size_t n);

// ctype.h: the C locale
static inline int isdigit(int c) { return (unsigned)c - '0' < 10; }
static inline int isupper(int c) { return (unsigned)c - 'A' < 26; }
static inline int islower(int c) { return (unsigned)c - 'a' < 26; }
static inline int isalpha(int c) { return isupper(c) || islower(c); }
static inline int isalnum(int c) { return isalpha(c) || isdigit(c); }
static inline int isspace(int c) { return c == ' ' || (unsigned)c - '\t' < 5; }
static inline int isxdigit(int c) { return isdigit(c) || (unsigned)(c | 32) - 'a' < 6; }
static inline int ispunct(int c) { return (unsigned)c - 33 < 94 && !isalnum(c); }
static inline int isprint(int c) { return (unsigned)c - 32 < 95; }
LIBC int tolower(int c);
LIBC int toupper(int c);

// wctype.h, wchar.h: Unicode classes from espeak's own ucd tables (what it uses where the platform's are missing)
LIBC int iswalpha(wint_t c);
LIBC int iswalnum(wint_t c);
LIBC int iswdigit(wint_t c);
LIBC int iswlower(wint_t c);
LIBC int iswupper(wint_t c);
LIBC int iswspace(wint_t c);
LIBC int iswpunct(wint_t c);
LIBC wint_t towlower(wint_t c);
LIBC wint_t towupper(wint_t c);
LIBC size_t wcslen(const wchar_t *s);
LIBC wchar_t *wcschr(const wchar_t *s, wchar_t c);

// locale.h
#define LC_CTYPE 0
#define LC_ALL 6
LIBC char *setlocale(int cat, const char *loc);

// sys/stat.h, dirent.h, unistd.h
struct stat { unsigned st_mode; long st_size; };
#define S_IFMT 0170000
#define S_IFDIR 0040000
#define S_IFREG 0100000
#define S_ISDIR(m) (((m) & S_IFMT) == S_IFDIR)
#define S_ISREG(m) (((m) & S_IFMT) == S_IFREG)
LIBC int stat(const char *path, struct stat *st);
typedef struct DIR DIR;
struct dirent { char d_name[256]; };
LIBC DIR *opendir(const char *path);
LIBC struct dirent *readdir(DIR *d);
LIBC int closedir(DIR *d);

// endian.h: little-endian RISC-V / x86
#define le16toh(x) (x)
#define le32toh(x) (x)

// the device side: register a file, give the heap
void g2p_file(const char *name, const void *data, size_t n);
void g2p_files_clear(void);
void g2p_heap(void *base, size_t n);
size_t g2p_heap_used(void);

#endif
