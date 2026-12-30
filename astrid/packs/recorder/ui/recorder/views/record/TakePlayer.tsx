/**
 * One take playing where it is read from this device, with its cards as jump
 * points. Nothing is uploaded: the bytes come out of the browser's own database
 * and are played from a temporary address that is released as soon as the player
 * goes away.
 */
import { useEffect, useRef, useState } from 'react';
import type { LocalTake, LocalTakes } from '../../localTakes';
import type { Script } from '../../script';
import type { FileSink } from '../../services';
import { parsePcmMime, wavFile } from '../../voiceCapture';
import { length, visitName } from './run';

/**
 * The bytes to play or download: the repaired copy when there is one, otherwise
 * what was saved. Voice pieces are headerless sound, so they are given a WAV header.
 */
export async function playable(takes: LocalTakes, take: LocalTake): Promise<Blob> {
  const repaired = await takes.readRepaired(take.id);
  if (repaired !== null) return repaired;
  const raw = await takes.read(take.id);
  const pcm = parsePcmMime(take.mime);
  return pcm === null ? raw : wavFile(pcm, raw);
}

const JUMP =
  'rounded-sm border border-border px-1.5 py-0.5 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export function TakePlayer({
  take,
  takes,
  files,
  script,
}: {
  readonly take: LocalTake;
  readonly takes: LocalTakes;
  readonly files: FileSink;
  /** The script the take was read from, when it is still here, so its cards can be named. */
  readonly script: Script | null;
}) {
  const [source, setSource] = useState<{ readonly url: string } | { readonly error: string } | null>(null);
  const picture = useRef<HTMLVideoElement | null>(null);
  const sound = useRef<HTMLAudioElement | null>(null);
  const video = take.capture === 'camera';

  useEffect(() => {
    let live = true;
    let url: string | null = null;
    setSource(null);
    playable(takes, take).then(
      (blob) => {
        if (!live) return;
        url = files.createUrl(blob);
        setSource({ url });
      },
      (error: unknown) => {
        if (live) setSource({ error: error instanceof Error ? error.message : String(error) });
      },
    );
    return () => {
      live = false;
      // The address is let go as soon as nothing is playing from it.
      if (url !== null) files.revokeUrl(url);
    };
    // The take is read again only when it is a different take or was changed since.
  }, [takes, files, take.id, take.updated_at]);

  const jump = (seconds: number): void => {
    const element = picture.current ?? sound.current;
    if (element === null) return;
    element.currentTime = seconds;
    void element.play?.()?.catch(() => undefined);
  };

  return (
    <div className="mt-2 flex flex-col gap-2" data-testid="astrid-recorder-player">
      {source === null ? (
        <p className="text-xs text-muted-foreground">Opening the take…</p>
      ) : 'error' in source ? (
        <p className="text-xs text-foreground" role="alert">
          This take could not be opened: {source.error}
        </p>
      ) : video ? (
        <video
          ref={picture}
          src={source.url}
          controls
          playsInline
          aria-label="Take"
          className="w-full rounded-md bg-muted"
        />
      ) : (
        <audio
          ref={sound}
          src={source.url}
          controls
          aria-label="Take"
          className="w-full"
        />
      )}
      {take.marks.length === 0 ? (
        take.cards_note === null ? null : (
          <p className="text-xs leading-relaxed text-muted-foreground">{take.cards_note}</p>
        )
      ) : (
        <ul className="flex flex-wrap gap-1" aria-label="Jump to a card">
          {take.marks.map((mark) => {
            const prompt = take.prompts.find((candidate) => candidate.id === mark.prompt_id);
            const name = prompt === undefined ? 'Card' : visitName(prompt, script);
            return (
              <li key={mark.id}>
                <button type="button" className={JUMP} onClick={() => jump(mark.start)}>
                  {`${name} · ${length(mark.start)}`}
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
