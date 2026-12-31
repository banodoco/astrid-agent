/**
 * The two live pieces of the Record view: what the camera sees, and how loud the
 * microphone is hearing.
 *
 * Neither is redrawn by React as it changes. The preview is the engine's own
 * stream attached to a video element; the level moves a bar and one number
 * directly, because it changes many times a second and the panel has nothing
 * else to redraw for it.
 */
import { useEffect, useRef, type CSSProperties } from 'react';
import type { RecorderEngine } from '../../engine';

/** A level above this, on the meter's 0 to 1, is a voice and not the room. */
const HEARD = 0.25;

/**
 * The camera, mirrored. The mirror is only here: the recording is not mirrored,
 * and the setup says so once.
 */
export function LivePreview({
  engine,
  className,
  label,
  style,
}: {
  readonly engine: RecorderEngine;
  readonly className: string;
  readonly label: string;
  readonly style?: CSSProperties;
}) {
  const video = useRef<HTMLVideoElement | null>(null);
  // Read while drawing: the stream changes only when the engine's phase does, and so does this.
  const stream = engine.liveStream();
  useEffect(() => {
    const element = video.current;
    if (element === null) return;
    element.srcObject = stream as unknown as MediaStream | null;
    // A preview is never paused by anyone: when the page moves the element (full screen, lens
    // view) the browser can pause it, and it plays on again.
    const resume = (): void => {
      if (element.srcObject !== null && element.paused) void element.play()?.catch(() => undefined);
    };
    element.addEventListener('pause', resume);
    return () => {
      element.removeEventListener('pause', resume);
      element.srcObject = null;
    };
  }, [stream]);
  return (
    <video
      ref={video}
      muted
      playsInline
      autoPlay
      aria-label={label}
      className={className}
      style={{ transform: 'scaleX(-1)', ...style }}
      data-testid="astrid-recorder-preview"
    />
  );
}

/** The microphone's level as a bar, with the number a screen reader reads. */
export function LevelMeter({
  engine,
  onHeard,
}: {
  readonly engine: RecorderEngine;
  /** Called once each time a voice has been heard since the last level of nothing. */
  readonly onHeard?: () => void;
}) {
  const bar = useRef<HTMLDivElement | null>(null);
  const meter = useRef<HTMLDivElement | null>(null);
  const heard = useRef(onHeard);
  heard.current = onHeard;
  useEffect(() => {
    const show = (level: number): void => {
      if (bar.current !== null) bar.current.style.transform = `scaleX(${level})`;
      meter.current?.setAttribute('aria-valuenow', String(Math.round(level * 100)));
      if (level > HEARD) heard.current?.();
    };
    show(engine.level());
    return engine.onLevel(show);
  }, [engine]);
  return (
    <div
      ref={meter}
      role="meter"
      aria-label="Microphone level"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={0}
      className="h-2 w-full overflow-hidden rounded-full bg-muted"
      data-testid="astrid-recorder-level"
    >
      <div ref={bar} className="h-full origin-left bg-primary" style={{ transform: 'scaleX(0)' }} />
    </div>
  );
}
