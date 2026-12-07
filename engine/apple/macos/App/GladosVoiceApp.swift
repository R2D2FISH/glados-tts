// The container app: registers the GLaDOS voices with the system and tries them through AVSpeechSynthesizer (the same
// path VoiceOver, Spoken Content and other apps use).
import AVFoundation
import SwiftUI

@main
struct GladosVoiceApp: App {
    var body: some Scene {
        WindowGroup("GLaDOS Voice") { ContentView().frame(minWidth: 520, minHeight: 300) }
    }
}

final class Speaker: ObservableObject {
    let synth = AVSpeechSynthesizer()
    @Published var voices: [AVSpeechSynthesisVoice] = []

    func refresh() {
        AVSpeechSynthesisProviderVoice.updateSpeechVoices()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
            self.voices = AVSpeechSynthesisVoice.speechVoices().filter { $0.identifier.hasPrefix("com.r2d2fish.glados") }
        }
    }

    func say(_ text: String, voice: String, volume: Float) {
        synth.stopSpeaking(at: .immediate)
        let u = AVSpeechUtterance(string: text)
        u.voice = AVSpeechSynthesisVoice(identifier: voice)
        u.volume = volume
        synth.speak(u)
    }
}

struct ContentView: View {
    @StateObject var sp = Speaker()
    @State var text = "Hello, and again, welcome to the Aperture Science computer-aided enrichment center."
    @State var voice = "com.r2d2fish.glados.sarcasm"
    @State var volume: Float = 0.03 // -30 dB to start: raise it once it sounds right

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if sp.voices.isEmpty {
                Text("No GLaDOS voices registered yet. Keep this app in /Applications, press Refresh; see README if they never appear.")
                    .foregroundStyle(.secondary)
            }
            Picker("Voice", selection: $voice) {
                ForEach(sp.voices, id: \.identifier) { Text($0.name).tag($0.identifier) }
            }
            TextEditor(text: $text).font(.body).frame(minHeight: 120)
            HStack {
                Text("Volume")
                Slider(value: $volume, in: 0...1)
                Text(String(format: "%.0f dB", 20 * log10(max(volume, 0.001)))).monospacedDigit().frame(width: 60)
            }
            HStack {
                Button("Speak") { sp.say(text, voice: voice, volume: volume) }.keyboardShortcut(.return)
                Button("Stop") { sp.synth.stopSpeaking(at: .immediate) }
                Spacer()
                Button("Refresh voices") { sp.refresh() }
            }
        }
        .padding()
        .onAppear { sp.refresh() }
    }
}
