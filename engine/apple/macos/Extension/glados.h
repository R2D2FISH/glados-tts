// The Rust voice (glados-k210/apple/src/ffi.rs), linked as rust/libglados_apple.a
#include <stddef.h>
#include <stdint.h>
typedef struct Synth GladosSynth;
GladosSynth *glados_open(const char *voice_path, int32_t units); // units: -1 Rust only, else MLComputeUnits (3: CPU + Neural Engine)
void glados_speak(GladosSynth *s, const char *utf8, int32_t preset);
size_t glados_read(GladosSynth *s, float *out, size_t n, int32_t *done);
void glados_set_realtime(GladosSynth *s, int32_t on); // the player pulls ahead of playback: pace by the wall clock
void glados_cancel(GladosSynth *s);
void glados_close(GladosSynth *s);
int32_t glados_sample_rate(void);
