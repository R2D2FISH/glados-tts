// re.c: the Python `re` subset normalize.py / specifics.py use, on UTF-16 text
#ifndef G2P_RE_H
#define G2P_RE_H
#include <stdint.h>
#include <stddef.h>

#define RE_MAX_GROUPS 12
typedef struct Re Re;
void rx_scratch(void *p, size_t n);                   // compile-time work area (init only)
Re *rx_compile(const char *pattern, int icase);       // UTF-8 pattern; NULL if unsupported
int rx_groups(const Re *r);
int rx_search(const Re *r, const uint16_t *s, int n, int from, int *caps);
int rx_match(const Re *r, const uint16_t *s, int n, int at, int *caps);
int rx_isspace(uint16_t c);
int rx_isword(uint16_t c);
extern int rx_overflow;                                 // the backtrack stack ran out (the line is refused)
#endif
