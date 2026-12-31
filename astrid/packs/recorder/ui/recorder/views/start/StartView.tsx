/**
 * The start view: nothing is written down yet, so this is the whole panel —
 * one paste box, the cue-file import, and one line about the agent.
 *
 * "Make script" turns the pasted text into cards (the pack's own `parseScriptText`)
 * and creates the script with them. "Import cue files" reads the two files the
 * prototype recorder left behind and shows what would be made, card by card, with
 * everything that cannot come across, before anything is created: Create or
 * Cancel. The files are only read.
 *
 * Once the files have been read the form is behind us: the panel shows what the
 * import would make — with Create and Cancel at the top of it, where they can be
 * pressed — and no longer offers a paste box nobody is going to use.
 *
 * What cannot come across is said the way a person would say it, worst first, and
 * only the details that matter to them are on show. The field names and the pack's
 * own reasons for dropping them are folded away underneath, there for whoever
 * needs them and in nobody's way otherwise.
 *
 * The pasted text and the files are held here, so a refusal keeps them: nothing
 * a person typed or chose is lost because the pack said no.
 */
import { useId, useState } from 'react';
import type { CueDrop, CueDropKind } from '../../cueImport';
import { useTyped } from '../../TypedContext';

/** What an import will make, card by card, before any of it is created. */
export interface ImportPreview {
  readonly title: string;
  readonly cards: readonly { readonly label: string; readonly title: string; readonly lines: number }[];
  readonly pickups: number;
  readonly dropped: readonly CueDrop[];
}

export interface StartViewProps {
  /** True while the panel is creating the script, so a second click is ignored. */
  readonly busy: boolean;
  /** The import waiting on Create or Cancel, or `null` when none has been read. */
  readonly preview: ImportPreview | null;
  /** The script that was open before this view, when there is one to go back to. */
  readonly back: { readonly title: string } | null;
  /** Put the script that was open back in front of the person. */
  readonly onBack: () => void;
  /** Make a script from this text. Empty means it was made; anything else is why not. */
  readonly onMakeScript: (text: string) => Promise<readonly string[]>;
  /** The two files' text and names. They are only read; the panel creates nothing yet. */
  readonly onFiles: (cues: string, pickups: string | null) => void;
  readonly onCreate: () => void;
  readonly onCancel: () => void;
}

/**
 * What a person loses, in their words, per kind of thing the pack dropped. Only the
 * first three are news; the rest are the mechanics of the format and are folded away.
 */
const LOSS: Record<CueDropKind, { readonly text: string; readonly minor: boolean }> = {
  cuts: { text: 'Cuts, and the long and short versions of a stage, are not carried over', minor: false },
  order: { text: 'The order the sections are read in is not carried over', minor: false },
  section: { text: 'Section headings and the notes on a section are not carried over', minor: false },
  stage: { text: 'Stage details a card has no field for are dropped', minor: true },
  pickup: { text: 'Pickup ids and phrases are dropped — each pickup is given its own', minor: true },
  unknown: { text: 'Fields nothing here recognises are dropped', minor: true },
};

/** The order the losses are read in, worst first. */
const LOSS_ORDER: readonly CueDropKind[] = ['cuts', 'order', 'section', 'stage', 'pickup', 'unknown'];

export function StartView({ busy, preview, back, onBack, onMakeScript, onFiles, onCreate, onCancel }: StartViewProps) {
  const pasteField = useId();
  const { typed } = useTyped();
  // Kept above this view: leaving it, or a refusal, never takes the words away.
  const text = typed.paste(null);
  const [refused, setRefused] = useState<readonly string[]>([]);
  const [cues, setCues] = useState<string | null>(null);
  const [pickups, setPickups] = useState<string | null>(null);
  const [names, setNames] = useState<{ readonly cues: string | null; readonly pickups: string | null }>({
    cues: null,
    pickups: null,
  });

  async function make(): Promise<void> {
    if (busy) return;
    const sent = text;
    const outcome = await onMakeScript(sent);
    setRefused(outcome);
    // Emptied only once the script is stored, and never over what was typed since.
    if (outcome.length === 0) typed.clearPaste(null, sent);
  }

  async function choseCues(file: File | undefined): Promise<void> {
    if (!file) return;
    const read = await file.text();
    setCues(read);
    setNames((previous) => ({ ...previous, cues: file.name }));
    onFiles(read, pickups);
  }

  async function chosePickups(file: File | undefined): Promise<void> {
    if (!file) return;
    const read = await file.text();
    setPickups(read);
    setNames((previous) => ({ ...previous, pickups: file.name }));
    if (cues !== null) onFiles(cues, read);
  }

  const said = refused;
  const read = [names.cues, names.pickups].filter((name) => name !== null);

  return (
    <div
      className={`mx-auto flex w-full flex-col gap-3 px-3 py-3 ${preview === null ? '' : 'max-w-[48rem]'}`}
      data-testid="astrid-recorder-start"
    >
      {back === null ? null : (
        <button
          type="button"
          onClick={onBack}
          className="self-start rounded-sm px-1 text-xs text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Back to {back.title === '' ? 'the script' : `“${back.title}”`}
        </button>
      )}

      {preview === null ? (
        <>
          <label className="text-xs" htmlFor={pasteField}>
            Paste a script
          </label>
          <textarea
            id={pasteField}
            rows={7}
            value={text}
            onChange={(event) => typed.setPaste(null, event.target.value)}
            placeholder={'## 1 Open on the bench\nOne line per row under the heading.'}
            className="w-full rounded-sm border border-border bg-background p-1.5 text-xs leading-snug focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          />
          <button
            type="button"
            onClick={() => void make()}
            className="self-start rounded-sm bg-primary px-2 py-1 text-xs font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            Make script
          </button>

          <div className="flex flex-col gap-1 border-t border-border pt-3 text-xs text-muted-foreground">
            <p>Import cue files</p>
            <label className="flex items-center gap-2">
              <span className="w-14 shrink-0">Cues</span>
              <input
                type="file"
                accept="application/json,.json"
                aria-label="Cue file"
                onChange={(event) => void choseCues(event.target.files?.[0])}
                className="w-full text-xs file:mr-2 file:rounded-sm file:border file:border-border file:bg-background file:px-1 file:text-xs file:text-foreground"
              />
            </label>
            <label className="flex items-center gap-2">
              <span className="w-14 shrink-0">Pickups</span>
              <input
                type="file"
                accept="application/json,.json"
                aria-label="Pickups file"
                onChange={(event) => void chosePickups(event.target.files?.[0])}
                className="w-full text-xs file:mr-2 file:rounded-sm file:border file:border-border file:bg-background file:px-1 file:text-xs file:text-foreground"
              />
            </label>
            <p>
              {read.length === 0
                ? 'Both files are read only. Nothing is created until you say so.'
                : `Read ${read.join(' and ')}. Nothing is created until you say so.`}
            </p>
          </div>

          <p className="text-xs leading-relaxed text-muted-foreground">
            Your agent can write this script too — ask it to fill in the cards, or to change them later.
          </p>
        </>
      ) : null}

      {said.length > 0 ? (
        <ul className="list-disc pl-4 text-xs text-muted-foreground">
          {said.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      ) : null}

      {preview === null ? null : (
        <section className="rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-import-preview">
          <p className="text-xs">This will make one script: {preview.title}</p>
          <p className="mt-1 text-xs text-muted-foreground">
            {preview.cards.length} card{preview.cards.length === 1 ? '' : 's'} · {preview.pickups} pickup
            {preview.pickups === 1 ? '' : 's'}
            {read.length === 0 ? '' : ` · read from ${read.join(' and ')}`}
          </p>

          {/* Above the lists on purpose: the decision comes first, the detail after. */}
          <div className="mt-2 flex items-center gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={onCreate}
              className="rounded-sm bg-primary px-2 py-1 text-xs font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Create
            </button>
            <button
              type="button"
              onClick={onCancel}
              className="rounded-sm border border-border px-2 py-1 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Cancel
            </button>
            <p className="ml-auto text-xs text-muted-foreground">Nothing is created until you say so.</p>
          </div>

          {/* The pickups file is the optional one and is often chosen second, so the
              preview keeps a way to add it rather than making the person cancel. */}
          {names.pickups === null ? (
            <label className="mt-2 flex items-center gap-2 text-xs text-muted-foreground">
              <span className="w-14 shrink-0">Pickups</span>
              <input
                type="file"
                accept="application/json,.json"
                aria-label="Pickups file"
                onChange={(event) => void chosePickups(event.target.files?.[0])}
                className="w-full text-xs file:mr-2 file:rounded-sm file:border file:border-border file:bg-background file:px-1 file:text-xs file:text-foreground"
              />
            </label>
          ) : null}

          <ul className="mt-3 flex flex-col gap-0.5 text-xs">
            {preview.cards.map((card, index) => (
              <li key={`${card.label}-${index}`}>
                <span className="text-muted-foreground">{card.label}</span> {card.title}
                {' — '}
                {card.lines} line{card.lines === 1 ? '' : 's'}
              </li>
            ))}
          </ul>

          <LeftOut dropped={preview.dropped} />
        </section>
      )}
    </div>
  );
}

/**
 * What the import leaves behind, worst first, in a person's words. The field names
 * and the pack's own reasons are folded away underneath: they are why the code did
 * it, not what the person is losing.
 */
function LeftOut({ dropped }: { readonly dropped: readonly CueDrop[] }) {
  const counted = LOSS_ORDER.map((kind) => ({
    kind,
    ...LOSS[kind],
    count: dropped.filter((drop) => drop.kind === kind).reduce((total, drop) => total + drop.count, 0),
  })).filter((loss) => loss.count > 0);
  const news = counted.filter((loss) => !loss.minor);
  const small = counted.filter((loss) => loss.minor);
  if (counted.length === 0) {
    return <p className="mt-2 text-xs text-muted-foreground">Everything in the file comes across.</p>;
  }
  return (
    <div className="mt-2 text-xs text-muted-foreground" data-testid="astrid-recorder-import-left-out">
      <p>Not carried over:</p>
      <ul className="mt-0.5 list-disc pl-4">
        {news.map((loss) => (
          <li key={loss.kind}>
            {loss.text}
            {loss.count > 1 ? ` (${loss.count})` : ''}
          </li>
        ))}
      </ul>
      {small.length === 0 ? null : (
        <details className="mt-1">
          <summary className="cursor-pointer rounded-sm px-1 text-xs hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            Show {small.length} smaller detail{small.length === 1 ? '' : 's'}
          </summary>
          <ul className="mt-0.5 list-disc pl-4">
            {small.map((loss) => (
              <li key={loss.kind}>
                {loss.text}
                {loss.count > 1 ? ` (${loss.count})` : ''}
                <ul className="pl-4 opacity-80">
                  {dropped
                    .filter((drop) => drop.kind === loss.kind)
                    .map((drop, index) => (
                      <li key={`${drop.path}-${index}`}>
                        {drop.path} — {drop.reason}
                      </li>
                    ))}
                </ul>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
