// espeak-ng 1.52.0's text -> IPA exactly as phonemizer calls it (espeak_TextToPhonemes, UTF-8 input, IPA output with
// '_' between phonemes), audio-free. The data files (phontab, phonindex, phondata's 8-byte header, intonations,
// en_dict, the voice) are registered with g2p_file first; the heap is g2p_heap's arena.
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <espeak-ng/espeak_ng.h>
#include <espeak-ng/encoding.h>
#include "readclause.h"
#include "synthdata.h"
#include "translate.h"
#include "voice.h"
#include "dictionary.h"

extern char path_home[];
extern espeak_ng_TEXT_DECODER *p_decoder;

// 0, or < 0: which step failed
int g2p_init(const char *voice)
{
	int srate = 22050;
	path_home[0] = 0;
	if (LoadPhData(&srate, NULL) != ENS_OK) return -1;
	SetVoiceStack(NULL, "");
	if (LoadVoice(voice, 1) == NULL) return -2;
	if ((p_decoder = create_text_decoder()) == NULL) return -3;
	return 0;
}

// one clause of UTF-8 text per call -> its phonemes (NUL-terminated, valid until the next call); *text advances,
// NULL after the last clause
const char *g2p_clause(const void **text)
{
	if (text_decoder_decode_string_multibyte(p_decoder, *text, translator->encoding, espeakCHARS_UTF8) != ENS_OK)
		return NULL;
	TranslateClause(translator, NULL, NULL);
	*text = text_decoder_get_buffer(p_decoder);
	return GetTranslatedPhonemeString('_' << 8 | 0x02);
}
