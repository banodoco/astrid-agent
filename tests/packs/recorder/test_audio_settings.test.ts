/**
 * The Recorder's device settings: what is asked for, what is chosen, and what the
 * browser is then believed to have said.
 *
 * Two rules are held here, because both are easy to get wrong in a way nobody
 * notices until a take is wrong:
 *
 * - A chosen input is asked for exactly, and a voice-only take never asks for a
 *   camera at all. The four microphone processing switches are off, which is the
 *   card's requirement and the difference between a voice and a voice an editor
 *   has to un-process.
 * - A report is only what the browser reported. A bit rate that differs from the
 *   256 kbps that was asked for is kept as reported, and anything the browser did
 *   not report — a bit rate, a sample rate, a channel count, a device label — is
 *   `unavailable`, never the requested value. `UNAVAILABLE` is imported rather
 *   than written out, so the module's own word is the one asserted.
 *
 * The format order is pinned to what the App imports and plays best: WebM with
 * Opus first, VP9 before VP8, the browser's own choice inside WebM next, and MP4
 * last as the fallback for a browser that cannot write WebM. Device listing is
 * held to both halves of its rule: labels the browser gives are kept, and the
 * blank labels it gives before permission become plain names rather than empty
 * rows. Choosing a device is held to the remembered-device rule: a device that is
 * still listed is used, and one that is gone falls back to the browser's default
 * and says so.
 */
import { describe, expect, it } from 'vitest';
import {
  AUDIO_BITS_PER_SECOND,
  IDEAL_CAMERA,
  IDEAL_SAMPLE_RATE,
  RECORDING_FORMATS,
  UNAVAILABLE,
  VIDEO_BITS_PER_SECOND,
  cameraConstraints,
  captureConstraints,
  chooseDevice,
  chooseRecordingFormat,
  describeRecording,
  listInputDevices,
  microphoneConstraints,
  recorderOptions,
  type InputDevice,
  type MediaDevicesLike,
  type StreamLike,
  type TrackLike,
  type TrackSettingsLike,
} from '../../../astrid/packs/recorder/ui/recorder/audioSettings';

function audioTrack(label: string, settings: TrackSettingsLike): TrackLike {
  return { kind: 'audio', label, getSettings: () => settings };
}

function videoTrack(label: string, settings: TrackSettingsLike): TrackLike {
  return { kind: 'video', label, getSettings: () => settings };
}

function stream(audio: TrackLike | null, video: TrackLike | null = null): StreamLike {
  return {
    getAudioTracks: () => (audio ? [audio] : []),
    getVideoTracks: () => (video ? [video] : []),
  };
}

describe('microphone and camera constraints', () => {
  it('asks for the chosen microphone exactly, 48 kHz ideally, with the four processing switches off', () => {
    const constraints = microphoneConstraints('mic-blue-yeti');

    expect(constraints.deviceId).toEqual({ exact: 'mic-blue-yeti' });
    expect(constraints.sampleRate).toEqual({ ideal: IDEAL_SAMPLE_RATE });
    expect(constraints.echoCancellation).toBe(false);
    expect(constraints.noiseSuppression).toBe(false);
    expect(constraints.autoGainControl).toBe(false);
    expect(constraints.voiceIsolation).toBe(false);
  });

  it('names no microphone at all when none was chosen, so no browser default is pinned', () => {
    expect(Object.keys(microphoneConstraints(null))).not.toContain('deviceId');
    expect(Object.keys(microphoneConstraints())).not.toContain('deviceId');
  });

  it('asks the chosen camera exactly for 1080p30 ideals', () => {
    const constraints = cameraConstraints('cam-facetime');

    expect(constraints.deviceId).toEqual({ exact: 'cam-facetime' });
    expect(constraints.width).toEqual({ ideal: IDEAL_CAMERA.width });
    expect(constraints.height).toEqual({ ideal: IDEAL_CAMERA.height });
    expect(constraints.frameRate).toEqual({ ideal: IDEAL_CAMERA.frameRate });
  });

  it('never asks for a camera on a voice-only take, even with a camera chosen', () => {
    const voice = captureConstraints('voice', { microphoneId: 'mic-1', cameraId: 'cam-1' });

    expect(voice.video).toBe(false);
    expect(voice.audio).toEqual(microphoneConstraints('mic-1'));

    const camera = captureConstraints('camera', { microphoneId: 'mic-1', cameraId: 'cam-1' });
    expect(camera.video).toEqual(cameraConstraints('cam-1'));
  });
});

describe('the format a camera take is recorded as', () => {
  it('takes the first format the browser supports, in the declared order', () => {
    const asked: string[] = [];
    const format = chooseRecordingFormat((type) => {
      asked.push(type);
      return type === 'video/webm;codecs=vp8,opus';
    });

    expect(format).toBe('video/webm;codecs=vp8,opus');
    expect(asked).toEqual(['video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8,opus']);
  });

  it('prefers VP9 inside WebM, then plain WebM, and only then MP4', () => {
    expect(chooseRecordingFormat((type) => type === 'video/webm;codecs=vp9,opus'))
      .toBe('video/webm;codecs=vp9,opus');
    expect(chooseRecordingFormat((type) => type === 'video/webm' || type === 'video/mp4'))
      .toBe('video/webm');
    expect(chooseRecordingFormat((type) => type === 'video/mp4')).toBe('video/mp4');
    expect(RECORDING_FORMATS.at(-1)).toBe('video/mp4');
  });

  it('reports no format at all when the browser supports none of them', () => {
    expect(chooseRecordingFormat(() => false)).toBeNull();
  });

  it('asks the recorder for 256 kbps of audio and a sound video bit rate, in the chosen format', () => {
    const options = recorderOptions('video/webm;codecs=vp9,opus');

    expect(options.mimeType).toBe('video/webm;codecs=vp9,opus');
    expect(options.audioBitsPerSecond).toBe(AUDIO_BITS_PER_SECOND);
    expect(options.videoBitsPerSecond).toBe(VIDEO_BITS_PER_SECOND);
    expect(AUDIO_BITS_PER_SECOND).toBe(256_000);
  });
});

describe('the report of what the browser actually used', () => {
  it('keeps a reported bit rate that differs from the one that was asked for', () => {
    const report = describeRecording(
      { mimeType: 'video/webm;codecs=vp9,opus', audioBitsPerSecond: 128_000, videoBitsPerSecond: 4_000_000 },
      stream(
        audioTrack('Blue Yeti', { deviceId: 'mic-1', sampleRate: 44_100, channelCount: 1 }),
        videoTrack('FaceTime HD', { width: 1280, height: 720, frameRate: 25 }),
      ),
    );

    expect(report.format).toBe('video/webm;codecs=vp9,opus');
    expect(report.audio.bitsPerSecond).toBe(128_000);
    expect(report.video?.bitsPerSecond).toBe(4_000_000);
    expect(report.video?.width).toBe(1280);
    expect(report.video?.height).toBe(720);
    expect(report.video?.frameRate).toBe(25);
  });

  it('reports what it was told, and unavailable — never the request — where the browser said nothing', () => {
    const report = describeRecording({}, stream(audioTrack('', {})));

    expect(report.format).toBe(UNAVAILABLE);
    expect(report.audio.bitsPerSecond).toBe(UNAVAILABLE);
    expect(report.audio.sampleRate).toBe(UNAVAILABLE);
    expect(report.audio.channels).toBe(UNAVAILABLE);
    expect(report.audio.deviceLabel).toBe(UNAVAILABLE);
    expect(report.audio.bitsPerSecond).not.toBe(AUDIO_BITS_PER_SECOND);
    expect(report.audio.sampleRate).not.toBe(IDEAL_SAMPLE_RATE);
  });

  it('reports a format, rate, count or frame rate only when it is a real one', () => {
    const report = describeRecording(
      { mimeType: '   ', audioBitsPerSecond: 0 },
      stream(
        audioTrack('Blue Yeti', { sampleRate: 0, channelCount: Number.NaN }),
        videoTrack('FaceTime HD', { width: 1920, height: 1080, frameRate: 0 }),
      ),
    );

    expect(report.format).toBe(UNAVAILABLE);
    expect(report.audio.bitsPerSecond).toBe(UNAVAILABLE);
    expect(report.audio.sampleRate).toBe(UNAVAILABLE);
    expect(report.audio.channels).toBe(UNAVAILABLE);
    expect(report.video?.frameRate).toBe(UNAVAILABLE);
    expect(report.video?.width).toBe(1920);
  });

  it('keeps the device name the browser gave, and leaves video out of a voice-only take', () => {
    const report = describeRecording(
      { mimeType: 'audio/wav' },
      stream(audioTrack('Blue Yeti', { sampleRate: 48_000, channelCount: 1 })),
    );

    expect(report.audio.deviceLabel).toBe('Blue Yeti');
    expect(report.audio.sampleRate).toBe(48_000);
    expect(report.audio.channels).toBe(1);
    expect(report.video).toBeNull();
  });
});

describe('listing the browser inputs', () => {
  it('gives plain names before permission, when both the labels and the ids are hidden', async () => {
    const mediaDevices: MediaDevicesLike = {
      enumerateDevices: async () => [
        { kind: 'audioinput', deviceId: '', label: '' },
        { kind: 'videoinput', deviceId: '', label: '' },
      ],
    };

    const devices = await listInputDevices(mediaDevices);

    expect(devices.microphones).toEqual([{ deviceId: null, label: 'Default microphone' }]);
    expect(devices.cameras).toEqual([{ deviceId: null, label: 'Default camera' }]);
  });

  it('keeps the names the browser gives, numbers the ones it hides, and keeps the kinds apart', async () => {
    const mediaDevices: MediaDevicesLike = {
      enumerateDevices: async () => [
        { kind: 'audioinput', deviceId: 'mic-blue', label: 'Blue Yeti' },
        { kind: 'videoinput', deviceId: 'cam-face', label: 'FaceTime HD' },
        { kind: 'audioinput', deviceId: 'mic-two', label: '' },
        { kind: 'audiooutput', deviceId: 'speakers', label: 'MacBook Speakers' },
      ],
    };

    const devices = await listInputDevices(mediaDevices);

    expect(devices.microphones).toEqual([
      { deviceId: 'mic-blue', label: 'Blue Yeti' },
      { deviceId: 'mic-two', label: 'Microphone 2' },
    ]);
    expect(devices.cameras).toEqual([{ deviceId: 'cam-face', label: 'FaceTime HD' }]);
  });
});

describe('choosing the microphone or camera to record from', () => {
  const devices: readonly InputDevice[] = [
    { deviceId: 'mic-blue', label: 'Blue Yeti' },
    { deviceId: 'mic-built-in', label: 'MacBook Pro Microphone' },
  ];

  it('records from the remembered device while the browser still lists it', () => {
    expect(chooseDevice(devices, 'mic-blue')).toEqual({
      deviceId: 'mic-blue',
      remembered: 'mic-blue',
      fellBack: false,
    });
  });

  it('falls back to the browser default, and says so, when the remembered device is gone', () => {
    expect(chooseDevice(devices, 'mic-usb-unplugged')).toEqual({
      deviceId: null,
      remembered: 'mic-usb-unplugged',
      fellBack: true,
    });
  });

  it('asks for the browser default when nothing was remembered', () => {
    expect(chooseDevice(devices, null)).toEqual({ deviceId: null, remembered: null, fellBack: false });
    expect(chooseDevice(devices)).toEqual({ deviceId: null, remembered: null, fellBack: false });
  });
});
