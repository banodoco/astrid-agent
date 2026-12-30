/**
 * The one file a take is played, downloaded and added to Astrid as.
 *
 * It is decided once and the same way everywhere: the repaired copy when there
 * is one, otherwise what was saved (voice pieces are headerless sound, so they
 * are given a WAV header). Adding a take stores which of the two it sent, so a
 * retry sends the same file or stops; it never picks again.
 */
import type { LocalTake, LocalTakes } from './localTakes';
import { parsePcmMime, wavFile } from './voiceCapture';

/** Which file: the repaired copy, or the pieces as they were saved. */
export type FileSource = 'repaired' | 'saved';

/**
 * A stamp that changes whenever the bytes of one source could have: the pieces' count and size,
 * or when the repaired copy was written. `null` when the take has no such source.
 */
export function stampOf(take: LocalTake, source: FileSource): string | null {
  if (source === 'saved') return `pieces:${take.pieces.count}:${take.pieces.bytes}`;
  return take.repaired === null ? null : `repaired:${take.repaired.saved_at}:${take.repaired.bytes}`;
}

/** The source a take is added as, decided once: the repaired copy when there is one. */
export function chooseSource(take: LocalTake): FileSource {
  return take.repaired === null ? 'saved' : 'repaired';
}

/** The bytes of one source, or `null` when the take has none of that kind. */
export async function readSource(takes: LocalTakes, take: LocalTake, source: FileSource): Promise<Blob | null> {
  if (source === 'repaired') return takes.readRepaired(take.id);
  const raw = await takes.read(take.id);
  const pcm = parsePcmMime(take.mime);
  return pcm === null ? raw : wavFile(pcm, raw);
}

/** The bytes to play or download: the repaired copy when there is one, otherwise what was saved. */
export async function playable(takes: LocalTakes, take: LocalTake): Promise<Blob> {
  const repaired = await takes.readRepaired(take.id);
  if (repaired !== null) return repaired;
  return (await readSource(takes, take, 'saved')) as Blob;
}
