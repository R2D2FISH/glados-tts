// Where to split a raw sentence too long for one line (more than the line's token limit): after the strongest
// punctuation near the middle, so each part still ends at a pause. phonemizer splits at punctuation anyway, so espeak's
// output for each part is the same as within the whole (only the frontend's final '.' is new).
#include "libc.h"

// the class of a split after byte i (the next byte a space): 3 . ! ? (a closing quote may follow), 2 ; : and an em
// dash, 1 a comma, 0 a plain space
static int split_class(const char *t, int i)
{
	unsigned char c = t[i];
	if (c == '"' || c == '\'' || c == ')') c = i > 0 ? t[i - 1] : 0;
	if (c == '.' || c == '!' || c == '?') return 3;
	if (c == ';' || c == ':' || (i >= 2 && (unsigned char)t[i - 2] == 0xE2 && (unsigned char)t[i - 1] == 0x80 && c == 0x94)) return 2;
	if (c == ',') return 1;
	return 0;
}

// byte offset of the split (the first part is text[0..at), the caller skips the spaces after it), or -1 (nothing
// to split at: one word)
int g2p_split(const char *text)
{
	int n = strlen(text), best = -1, best_class = -1, best_dist = 0;
	for (int i = 1; i + 1 < n; i++) {
		if (text[i] != ' ' || text[i - 1] == ' ') continue;
		int k = split_class(text, i - 1);
		int dist = abs(2 * i - n);
		int central = 4 * i >= n && 4 * i <= 3 * n;  // in the middle half
		// a stronger mark in the middle half wins; otherwise the one nearest the middle
		int score_k = central ? k : -1;
		if (score_k > best_class || (score_k == best_class && dist < best_dist)) best = i, best_class = score_k, best_dist = dist;
	}
	return best;
}
