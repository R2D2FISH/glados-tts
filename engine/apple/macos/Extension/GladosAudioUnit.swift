// The macOS system voice: a speech synthesizer audio unit (type 'ausp') over the Rust voice. The system hands it SSML,
// it hands back 24 kHz mono float audio. Its voices appear in System Settings > Accessibility > Spoken Content and in
// any app that uses AVSpeechSynthesizer.
import AVFoundation
import AudioToolbox
import os

let log = Logger(subsystem: "com.r2d2fish.GladosVoice", category: "extension")

// (identifier suffix, display name, F0Net cluster): the board's five voices
let presets: [(key: String, name: String, cluster: Int32)] = [
    ("sarcasm", "Sarcasm", 0), ("deadpan", "Deadpan", 1), ("announcer", "Announcer", 2), ("taunt", "Taunt", 4), ("rant", "Rant", 5),
]

@objc(GladosAudioUnit)
public final class GladosAudioUnit: AVSpeechSynthesisProviderAudioUnit {
    private let bus: AUAudioUnitBus
    private var busses: AUAudioUnitBusArray!
    private let synth: OpaquePointer?

    public override init(componentDescription: AudioComponentDescription, options: AudioComponentInstantiationOptions = []) throws {
        let fmt = AVAudioFormat(standardFormatWithSampleRate: Double(glados_sample_rate()), channels: 1)!
        bus = try AUAudioUnitBus(format: fmt)
        if let path = Bundle(for: GladosAudioUnit.self).path(forResource: "voice", ofType: "bin") {
            synth = glados_open(path, 3) // Core ML on the CPU + Neural Engine
            // the speech service pulls a whole utterance at ~35x real time and plays it from its own buffer: let the
            // voice pace itself by the wall clock (later pieces on the efficiency cores, just in time)
            if let s = synth { glados_set_realtime(s, 1) }
        } else {
            synth = nil
        }
        if synth == nil { log.error("glados: voice did not load") } else { log.info("glados: voice loaded") }
        try super.init(componentDescription: componentDescription, options: options)
        busses = AUAudioUnitBusArray(audioUnit: self, busType: .output, busses: [bus])
    }

    deinit { glados_close(synth) }

    public override var outputBusses: AUAudioUnitBusArray { busses }

    public override var speechVoices: [AVSpeechSynthesisProviderVoice] {
        get {
            presets.map {
                AVSpeechSynthesisProviderVoice(name: "GLaDOS (\($0.name))", identifier: "com.r2d2fish.glados.\($0.key)",
                                               primaryLanguages: ["en-US"], supportedLanguages: ["en-US"])
            }
        }
        set {}
    }

    public override func synthesizeSpeechRequest(_ request: AVSpeechSynthesisProviderRequest) {
        let text = AVSpeechUtterance(ssmlRepresentation: request.ssmlRepresentation)?.speechString ?? request.ssmlRepresentation
        let key = request.voice.identifier.components(separatedBy: ".").last ?? ""
        let cluster = presets.first { $0.key == key }?.cluster ?? 0
        log.info("glados: speak \(text.count) chars, cluster \(cluster)")
        glados_speak(synth, text, cluster)
    }

    public override func cancelSpeechRequest() {
        glados_cancel(synth)
    }

    public override var internalRenderBlock: AUInternalRenderBlock {
        let s = synth
        return { flags, _, frames, _, data, _, _ in
            let abl = UnsafeMutableAudioBufferListPointer(data)
            guard let p = abl[0].mData?.assumingMemoryBound(to: Float.self) else { return noErr }
            // The system pulls far faster than real time, so padding a short read with zeros would put seconds of
            // silence into the speech while the worker prepares or paces itself. Wait for samples instead (until the
            // request is done or cancelled; bounded at 30 s against a stuck worker).
            var done: Int32 = 1
            var n = 0
            if let s = s {
                var waited = 0
                while true {
                    n += glados_read(s, p + n, Int(frames) - n, &done)
                    if n == Int(frames) || done != 0 || waited >= 30000 { break }
                    usleep(1000); waited += 1
                }
            }
            if n < Int(frames) { (p + n).initialize(repeating: 0, count: Int(frames) - n) }
            abl[0].mDataByteSize = frames * 4
            if done != 0 { flags.pointee = .offlineUnitRenderAction_Complete }
            return noErr
        }
    }
}

@objc(GladosAudioUnitFactory)
public final class GladosAudioUnitFactory: NSObject, AUAudioUnitFactory {
    public func beginRequest(with context: NSExtensionContext) {}

    public func createAudioUnit(with componentDescription: AudioComponentDescription) throws -> AUAudioUnit {
        try GladosAudioUnit(componentDescription: componentDescription, options: [])
    }
}
