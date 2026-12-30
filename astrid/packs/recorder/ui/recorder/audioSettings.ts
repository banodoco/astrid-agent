/**
 * What the Recorder asks the browser's devices for, and what the browser says it
 * did — the two halves of one recording's settings.
 *
 * Asking is a set of constraints, and the browser is free to answer with
 * something else: the default microphone instead of the chosen one, a different
 * sample rate, or its own choice of codecs inside the container it was given. So
 * a request is never read back as a fact. {@link describeRecording} reports only
 * what the browser actually reported, and says `unavailable` where it reported
 * nothing: a missing sample rate is not 48 kHz, and a missing bit rate is not the
 * 256 kbps that was asked for. That report is what owner decision D5 needs — what
 * camera takes really carry — and it is what the panel shows beside a take.
 *
 * Everything the browser owns arrives as an argument: `isTypeSupported`,
 * `mediaDevices`, the recorder and the stream. Nothing here opens a device, holds
 * state between calls, or touches a global, so the panel and the pack's own tests
 * get their answers without a camera, a microphone or a real recorder.
 *
 * ## The microphone
 *
 * The chosen input is asked for with `exact`, so a take can never be recorded
 * from a different microphone than the one the creator sees selected. Nothing is
 * pinned as the browser's `default` alias: that alias can point at any input, so
 * an unchosen microphone is simply not constrained. 48 kHz is asked for as an
 * ideal, because it is what Opus, the browser's audio graph and Astrid's media
 * all keep natively, and the browser is left to answer with its own rate rather
 * than being refused. The four processing switches are off — echo cancellation,
 * noise suppression, automatic gain, voice isolation — because this is a
 * person's voice for editing: those four change the words' level and timbre, and
 * a voice isolate is something an editor chooses afterwards, not before capture.
 * Channel count is deliberately left unconstrained, so a mono microphone stays
 * mono rather than being upmixed.
 *
 * `voiceIsolation` is a real dictionary member that TypeScript's DOM types do
 * not carry yet, hence {@link MicrophoneConstraints}.
 *
 * ## The camera
 *
 * The chosen device, again with `exact`, ideally 1920x1080 at 30 fps: the size
 * contemporary source footage arrives at, and a frame rate that is smooth for a
 * talking head while keeping a 20-minute take to a sensible size. Ideals rather
 * than exact values, so a camera that only offers 720p records at 720p instead
 * of refusing.
 *
 * ## The format
 *
 * {@link chooseRecordingFormat} asks the browser, and the order is:
 *
 * 1. `video/webm;codecs=vp9,opus`
 * 2. `video/webm;codecs=vp8,opus`
 * 3. `video/webm`
 * 4. `video/mp4`
 *
 * WebM first because that is the container Astrid reads best end to end. It is
 * imported as `video/webm` (`.webm` is a first-class video type in the App's
 * media map and in the Runtime's), it is played by the Chromium renderer the
 * editor runs on, and a MediaRecorder WebM is the one browser recording whose
 * missing length the pack repairs (`webmLength.ts`, RP-8). WebM also carries
 * Opus, which is the audio the card asks 256 kbps of and what the App's own
 * voice recordings already use. VP9 comes before VP8 because at the same bit
 * rate it gives the better picture, and the App's own recorder negotiates VP8
 * only after it; the plain `video/webm` entry is the browser's own choice of
 * codecs inside a container Astrid reads. `video/mp4` is last: a browser that
 * cannot write WebM (a Safari-family one) writes a fragmented MP4, whose length
 * the pack cannot repair and whose duration the App's own probe often cannot
 * read, so an MP4 take may have to be downloaded as it is. It is a fallback
 * that records something rather than nothing, and the panel shows the format it
 * used. A browser that supports none of the four
 * returns `null`; the pack says so instead of starting a recorder nothing writes.
 *
 * A voice-only take is not a MediaRecorder recording at all — it is the pack's
 * own WAV, which is what the release-under-test asks for. So
 * {@link chooseRecordingFormat} and {@link recorderOptions} are the camera path,
 * and the WAV writer reports itself to {@link describeRecording} as
 * `{ mimeType: 'audio/wav' }`, keeping its own bit rate `unavailable` because
 * uncompressed PCM has no such setting to report.
 */

/** What the browser did not report. Never the value that was asked for. */
export const UNAVAILABLE = 'unavailable';

/** The one value a report uses for something the browser never reported. */
export type Unavailable = typeof UNAVAILABLE;

/** A value the browser reported, or `unavailable` when it reported none. */
export type Reported<T> = T | Unavailable;

/** The rate asked of the microphone: what Opus and Astrid's media keep natively. */
export const IDEAL_SAMPLE_RATE = 48_000;

/** The audio bit rate a camera take asks for, as the card requires. */
export const AUDIO_BITS_PER_SECOND = 256_000;

/**
 * The video bit rate a camera take asks for. 1080p30 VP9/VP8 is covered
 * comfortably at 8 Mbps — about 60 MB a minute, so roughly 1.2 GB for the
 * 20-minute take release qualification records — while spending the picture
 * badly below it on motion, and nothing worth the disk above it.
 */
export const VIDEO_BITS_PER_SECOND = 8_000_000;

/** What a camera take asks of the chosen camera. */
export const IDEAL_CAMERA = { width: 1920, height: 1080, frameRate: 30 } as const;

/**
 * The formats a camera take asks for, best first. See the module comment for why
 * this order, and {@link chooseRecordingFormat} for how it is used.
 */
export const RECORDING_FORMATS = [
  'video/webm;codecs=vp9,opus',
  'video/webm;codecs=vp8,opus',
  'video/webm',
  'video/mp4',
] as const;

/** The two kinds of take this pack records. */
export type CaptureKind = 'camera' | 'voice';

/** What the creator chose, per take. An absent or `null` id means the default input. */
export interface ChosenInputs {
  readonly microphoneId?: string | null;
  readonly cameraId?: string | null;
}

/** The microphone constraint set, with `voiceIsolation`, which the DOM types lack. */
export type MicrophoneConstraints = MediaTrackConstraints & { voiceIsolation: boolean };

/**
 * The microphone constraints: the chosen input exactly, 48 kHz ideally, the four
 * processing switches off.
 */
export function microphoneConstraints(deviceId?: string | null): MicrophoneConstraints {
  return {
    ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
    sampleRate: { ideal: IDEAL_SAMPLE_RATE },
    echoCancellation: false,
    noiseSuppression: false,
    autoGainControl: false,
    voiceIsolation: false,
  };
}

/** The camera constraints: the chosen device exactly, 1080p30 ideally. */
export function cameraConstraints(deviceId?: string | null): MediaTrackConstraints {
  return {
    ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
    width: { ideal: IDEAL_CAMERA.width },
    height: { ideal: IDEAL_CAMERA.height },
    frameRate: { ideal: IDEAL_CAMERA.frameRate },
  };
}

/**
 * What {@link captureConstraints} is handed to open: one call's constraints for
 * either kind of take. A voice-only take asks for `video: false`, so it never
 * turns a camera light on and never prompts for one.
 */
export function captureConstraints(kind: CaptureKind, chosen: ChosenInputs = {}): MediaStreamConstraints {
  return {
    audio: microphoneConstraints(chosen.microphoneId),
    video: kind === 'camera' ? cameraConstraints(chosen.cameraId) : false,
  };
}

/**
 * The first recording format this browser supports, best first, or `null` when it
 * supports none of {@link RECORDING_FORMATS}.
 */
export function chooseRecordingFormat(isTypeSupported: (format: string) => boolean): string | null {
  for (const format of RECORDING_FORMATS) {
    if (isTypeSupported(format)) return format;
  }
  return null;
}

/**
 * The MediaRecorder options for a camera take: the chosen format, 256 kbps of
 * audio, and the video bit rate above. The browser may write at another bit rate
 * regardless; {@link describeRecording} reports what it actually used.
 */
export function recorderOptions(format: string): MediaRecorderOptions {
  return {
    mimeType: format,
    audioBitsPerSecond: AUDIO_BITS_PER_SECOND,
    videoBitsPerSecond: VIDEO_BITS_PER_SECOND,
  };
}

/** What the browser reported about the audio it wrote. */
export interface AudioReport {
  /** `MediaRecorder.audioBitsPerSecond`. */
  readonly bitsPerSecond: Reported<number>;
  /** The audio track's own rate, in Hz. */
  readonly sampleRate: Reported<number>;
  readonly channels: Reported<number>;
  /** The device's own name, empty until the browser has permission to show it. */
  readonly deviceLabel: Reported<string>;
}

/** What the browser reported about the video it wrote. Absent for a voice-only take. */
export interface VideoReport {
  /** `MediaRecorder.videoBitsPerSecond`. */
  readonly bitsPerSecond: Reported<number>;
  readonly width: Reported<number>;
  readonly height: Reported<number>;
  readonly frameRate: Reported<number>;
  readonly deviceLabel: Reported<string>;
}

/** One take, as the browser reported it. Nothing here is a request read back. */
export interface RecordingReport {
  /** The container and codecs the recorder reported it wrote. */
  readonly format: Reported<string>;
  readonly audio: AudioReport;
  /** `null` when the take has no picture. */
  readonly video: VideoReport | null;
}

/** The part of `MediaRecorder` a report reads. */
export interface RecorderLike {
  readonly mimeType?: string | null;
  readonly audioBitsPerSecond?: number | null;
  readonly videoBitsPerSecond?: number | null;
}

/** The part of `MediaStreamTrack` a report reads. */
export interface TrackLike {
  readonly kind: string;
  readonly label: string;
  getSettings(): TrackSettingsLike;
}

/** The subset of `MediaTrackSettings` this pack reports. */
export interface TrackSettingsLike {
  readonly deviceId?: string;
  readonly sampleRate?: number;
  readonly channelCount?: number;
  readonly width?: number;
  readonly height?: number;
  readonly frameRate?: number;
}

/** The part of `MediaStream` a report reads. */
export interface StreamLike {
  getAudioTracks(): readonly TrackLike[];
  getVideoTracks(): readonly TrackLike[];
}

/**
 * What one finished (or stopped) take really was: the recorder's own format and
 * bit rates, and the two tracks' own settings and labels, all as reported. A
 * value the browser did not report is `unavailable`, never the value that was
 * asked for.
 *
 * The voice-only WAV writer has no recorder to hand over, so it passes
 * `{ mimeType: 'audio/wav' }`: its bit rate then reads `unavailable`, which is
 * what uncompressed PCM has to report.
 */
export function describeRecording(recorder: RecorderLike, stream: StreamLike): RecordingReport {
  const video = stream.getVideoTracks()[0];
  return {
    format: reportedText(recorder.mimeType),
    audio: audioReport(stream.getAudioTracks()[0], recorder.audioBitsPerSecond),
    video: video ? videoReport(video, recorder.videoBitsPerSecond) : null,
  };
}

function audioReport(track: TrackLike | undefined, bitsPerSecond: number | null | undefined): AudioReport {
  const settings = track?.getSettings() ?? {};
  return {
    bitsPerSecond: reportedNumber(bitsPerSecond),
    sampleRate: reportedNumber(settings.sampleRate),
    channels: reportedNumber(settings.channelCount),
    deviceLabel: reportedText(track?.label),
  };
}

function videoReport(track: TrackLike, bitsPerSecond: number | null | undefined): VideoReport {
  const settings = track.getSettings();
  return {
    bitsPerSecond: reportedNumber(bitsPerSecond),
    width: reportedNumber(settings.width),
    height: reportedNumber(settings.height),
    frameRate: reportedNumber(settings.frameRate),
    deviceLabel: reportedText(track.label),
  };
}

/** A reported number, or `unavailable`: no rate, count or bit rate is ever zero or negative. */
function reportedNumber(value: number | null | undefined): Reported<number> {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : UNAVAILABLE;
}

/** A reported name, or `unavailable`: an empty label is a label the browser did not give. */
function reportedText(value: string | null | undefined): Reported<string> {
  const text = value?.trim() ?? '';
  return text ? text : UNAVAILABLE;
}

/** One input the browser listed. */
export interface InputDevice {
  /** The id to request with `exact`, or `null` for the browser's own default input. */
  readonly deviceId: string | null;
  /** The device's own name, or a plain name while the browser hides labels. */
  readonly label: string;
}

/** The inputs the browser listed, one list per kind of take. */
export interface InputDeviceList {
  readonly microphones: readonly InputDevice[];
  readonly cameras: readonly InputDevice[];
}

/** The part of `MediaDevices` a listing reads. */
export interface MediaDevicesLike {
  enumerateDevices(): Promise<readonly MediaDeviceLike[]>;
}

/** The part of `MediaDeviceInfo` a listing reads. */
export interface MediaDeviceLike {
  readonly kind: string;
  readonly deviceId?: string;
  readonly label?: string;
}

/**
 * The microphones and cameras this browser lists, from one `enumerateDevices`.
 *
 * Before permission is granted the browser hides labels, and usually hides ids
 * with them, so an unnamed device is given a plain name — `Microphone 2` by its
 * place in the browser's own list — and an id-less one is named `Default
 * microphone`, because asking with no id is what selecting it means. Ids the
 * browser does give are handed on untouched; nothing here invents, stores or
 * compares a device id.
 */
export async function listInputDevices(mediaDevices: MediaDevicesLike): Promise<InputDeviceList> {
  const devices = await mediaDevices.enumerateDevices();
  return {
    microphones: namedDevices(devices, 'audioinput', 'Microphone'),
    cameras: namedDevices(devices, 'videoinput', 'Camera'),
  };
}

function namedDevices(
  devices: readonly MediaDeviceLike[],
  kind: string,
  plainName: string,
): InputDevice[] {
  const listed: InputDevice[] = [];
  for (const device of devices) {
    if (device.kind !== kind) continue;
    const deviceId = (device.deviceId ?? '').trim();
    const label = (device.label ?? '').trim();
    listed.push({
      deviceId: deviceId || null,
      label: label || (deviceId ? `${plainName} ${listed.length + 1}` : `Default ${plainName.toLowerCase()}`),
    });
  }
  return listed;
}

/** Which input a take should ask for, and whether a remembered one had to be given up. */
export interface DeviceChoice {
  /** The id to request with `exact`, or `null` for the browser's own default input. */
  readonly deviceId: string | null;
  /** The id that was remembered for this kind, or `null` when none was. */
  readonly remembered: string | null;
  /** True when a remembered device is not in the list any more, so the default input is used. */
  readonly fellBack: boolean;
}

/**
 * The device to record from: the remembered one while the browser still lists
 * it, otherwise the browser's default input, with `fellBack` telling the panel to
 * say that the remembered device is gone rather than silently recording from
 * another one.
 */
export function chooseDevice(devices: readonly InputDevice[], remembered?: string | null): DeviceChoice {
  const wanted = (remembered ?? '').trim() || null;
  if (!wanted) return { deviceId: null, remembered: null, fellBack: false };
  const found = devices.find((device) => device.deviceId === wanted);
  return found
    ? { deviceId: found.deviceId, remembered: wanted, fellBack: false }
    : { deviceId: null, remembered: wanted, fellBack: true };
}
