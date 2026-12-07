// The synthesis-side symbols the text-to-phoneme core references; never used for phoneme output.
#include <stdint.h>
#include <stdio.h>
#include <stdbool.h>
#include <wchar.h>
#include <espeak-ng/espeak_ng.h>
#include "readclause.h"
#include "synthdata.h"
#include "wavegen.h"
#include "synthesize.h"
#include "translate.h"
#include "voice.h"
#include "soundicon.h"
#include "intonation.h"
#include "speech.h"
#include "ssml.h"

char path_home[N_PATH_HOME];
PHONEME_LIST phoneme_list[N_PHONEME_LIST+1];
int n_phoneme_list = 0;
SPEED_FACTORS speed;
int embedded_value[N_EMBEDDED_VALUES];
SOUND_ICON soundicon_tab[N_SOUNDICON_TAB];
int n_soundicon_tab = 0;
int samplerate = 22050;
const unsigned char *const envelope_data[N_ENVELOPE_DATA] = { 0 };
const int embedded_default[N_EMBEDDED_VALUES] = { 0, 50, espeakRATE_NORMAL, 100, 50, 0, 0, 0, espeakRATE_NORMAL, 0, 0, 0, 0, 0, 0 };

espeak_ng_STATUS DoVoiceChange(voice_t *v) { (void)v; return ENS_OK; }
void SetLengthMods(Translator *tr, int value) { (void)tr; (void)value; }
void SetSpeed(int control) { (void)control; }
void InitBreath(void) {}
int LookupSoundicon(int c) { (void)c; return -1; }
int FormantTransition2(frameref_t *seq, int *n_frames, unsigned int data1, unsigned int data2, PHONEME_TAB *other_ph, int which)
{ (void)seq; (void)n_frames; (void)data1; (void)data2; (void)other_ph; (void)which; return 0; }
const char *WordToString(char buf[5], unsigned int word) { (void)word; buf[0] = 0; return buf; }
void print_dictionary_flags(unsigned int *flags, char *buf, int buf_len) { (void)flags; (void)buf_len; buf[0] = 0; }
char *DecodeRule(const char *group_chars, int group_length, char *rule, int control, char *output)
{ (void)group_chars; (void)group_length; (void)rule; (void)control; output[0] = 0; return output; }
int ProcessSsmlTag(wchar_t *xml_buf, char *outbuf, int *outix, int n_outbuf, const char *xmlbase, bool *audio_text, char *current_voice_id, espeak_VOICE *base_voice, char *base_voice_variant_name, bool *ignore_text, bool *clear_skipping_text, int *sayas_mode, int *sayas_start, SSML_STACK *ssml_stack, int *n_ssml_stack, int *n_param_stack, int *speech_parameters)
{ return 0; }
int ParseSsmlReference(char *ref, int *c1, int *c2) { return 0; }
