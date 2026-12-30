/**
 * The two versions of a script side by side, and the two ways out of them.
 *
 * This is shown when a save found the stored script changed under an edit: both
 * versions are laid out where they differ, word by word, so either can be
 * copied, and nothing is written until the person picks. "Keep mine" writes these
 * words over the stored ones; "Use theirs" puts the stored script back.
 *
 * The same two choices are offered for a single piece of text that changed while
 * it was being typed (`views/script/InPlaceText.tsx`), so the words live here.
 */
import type { Conflict } from './session';
import type { Script } from './script';

export const KEEP_MINE_LABEL = 'Keep mine';
export const USE_THEIRS_LABEL = 'Use theirs';

const PRIMARY_BUTTON = 'rounded-sm bg-primary px-1.5 py-0.5 text-[11px] font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const QUIET_BUTTON = 'rounded-sm px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export interface ConflictBoxProps {
  readonly conflict: Conflict;
  readonly onKeepMine: () => void;
  readonly onUseTheirs: () => void;
}

export function ConflictBox({ conflict, onKeepMine, onUseTheirs }: ConflictBoxProps) {
  const pairs = differentWords(conflict.mine, conflict.theirs);
  return (
    <section className="m-3 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-conflict">
      <p className="text-xs">This script changed while you were editing it. Nothing has been written.</p>
      {conflict.problems.length > 0 ? (
        <ul className="mt-1 list-disc pl-4 text-[11px] text-muted-foreground">
          {conflict.problems.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      ) : null}
      {pairs.length === 0 ? null : (
        <ul className="mt-2 flex flex-col gap-1.5">
          {pairs.map((pair) => (
            <li key={pair.what} className="text-[11px]">
              <span className="text-muted-foreground">{pair.what}</span>
              <p>Yours: {pair.mine}</p>
              <p>Stored: {pair.theirs}</p>
            </li>
          ))}
        </ul>
      )}
      <div className="mt-2 flex items-center gap-2">
        <button type="button" className={PRIMARY_BUTTON} onClick={onKeepMine}>
          {KEEP_MINE_LABEL}
        </button>
        <button type="button" className={`${QUIET_BUTTON} border border-border`} onClick={onUseTheirs}>
          {USE_THEIRS_LABEL}
        </button>
      </div>
    </section>
  );
}

/** One place where the two versions of a script say different words. */
interface WordPair {
  readonly what: string;
  readonly mine: string;
  readonly theirs: string;
}

/** As many differences as are worth showing before the list itself becomes the problem. */
const MAX_PAIRS = 12;

function differentWords(mine: Script, theirs: Script): readonly WordPair[] {
  const pairs: WordPair[] = [];
  const add = (what: string, left: string | null, right: string | null): void => {
    if (pairs.length >= MAX_PAIRS || left === right) return;
    pairs.push({
      what,
      mine: left === null || left === '' ? '—' : left,
      theirs: right === null || right === '' ? '—' : right,
    });
  };

  add('Script title', mine.title, theirs.title);

  for (const card of mine.cards) {
    const name = card.label === '' ? 'card' : `card ${card.label}`;
    const other = theirs.cards.find((candidate) => candidate.id === card.id);
    if (other === undefined) {
      add(`Card ${card.label}`, card.title === '' ? 'the card' : card.title, 'not in the stored script');
      continue;
    }
    add(`${name}: title`, card.title, other.title);
    add(`${name}: direction`, card.direction, other.direction);
    add(`${name}: on screen`, card.visual?.note ?? null, other.visual?.note ?? null);
    for (const line of card.lines) {
      const elsewhere = other.lines.find((candidate) => candidate.id === line.id);
      add(`Line ${line.label}`, line.text, elsewhere?.text ?? null);
    }
    for (const point of card.points) {
      const elsewhere = other.points.find((candidate) => candidate.id === point.id);
      add(`${name}: point`, point.text, elsewhere?.text ?? null);
    }
  }
  for (const card of theirs.cards) {
    if (!mine.cards.some((candidate) => candidate.id === card.id)) {
      add(`Card ${card.label}`, 'not in your words', card.title === '' ? 'the card' : card.title);
    }
  }
  for (const pickup of mine.pickups) {
    const other = theirs.pickups.find((candidate) => candidate.id === pickup.id);
    const name = pickup.title === '' ? 'a pickup' : `pickup “${pickup.title}”`;
    if (other === undefined) {
      add(`The ${name}`, 'in your words', 'not in the stored script');
      continue;
    }
    add(`${name}: words`, pickup.text_override, other.text_override);
    add(`${name}: state`, pickup.status, other.status);
  }
  return pairs;
}
