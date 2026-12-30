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
 * The pasted text and the files are held here, so a refusal keeps them: nothing
 * a person typed or chose is lost because the pack said no.
 */
import { useId, useState } from 'react';
import type { CueDrop } from '../../cueImport';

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

export function StartView({ busy, preview, back, onBack, onMakeScript, onFiles, onCreate, onCancel }: StartViewProps) {
  const pasteField = useId();
  const [text, setText] = useState('');
  const [refused, setRefused] = useState<readonly string[]>([]);
  const [cues, setCues] = useState<string | null>(null);
  const [pickups, setPickups] = useState<string | null>(null);
  const [names, setNames] = useState<{ readonly cues: string | null; readonly pickups: string | null }>({
    cues: null,
    pickups: null,
  });

  async function make(): Promise<void> {
    if (busy) return;
    const outcome = await onMakeScript(text);
    setRefused(outcome);
    if (outcome.length === 0) setText('');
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

  return (
    <div className="flex flex-col gap-3 px-3 py-3" data-testid="astrid-recorder-start">
      {back === null ? null : (
        <button
          type="button"
          onClick={onBack}
          className="self-start rounded-sm px-1 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          Back to {back.title === '' ? 'the script' : `“${back.title}”`}
        </button>
      )}
      <label className="text-xs" htmlFor={pasteField}>
        Paste a script
      </label>
      <textarea
        id={pasteField}
        rows={7}
        value={text}
        onChange={(event) => setText(event.target.value)}
        placeholder={'## 1 Open on the bench\nOne line per row under the heading.'}
        className="w-full rounded-sm border border-border bg-background p-1.5 text-xs leading-snug focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
      <button
        type="button"
        onClick={() => void make()}
        className="self-start rounded-sm bg-primary px-2 py-1 text-[11px] font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        Make script
      </button>

      <div className="flex flex-col gap-1 border-t border-border pt-3 text-[11px] text-muted-foreground">
        <p>Import cue files</p>
        <label className="flex items-center gap-2">
          <span className="w-14 shrink-0">Cues</span>
          <input
            type="file"
            accept="application/json,.json"
            aria-label="Cue file"
            onChange={(event) => void choseCues(event.target.files?.[0])}
            className="w-full text-[11px] file:mr-2 file:rounded-sm file:border file:border-border file:bg-background file:px-1 file:text-[11px] file:text-foreground"
          />
        </label>
        <label className="flex items-center gap-2">
          <span className="w-14 shrink-0">Pickups</span>
          <input
            type="file"
            accept="application/json,.json"
            aria-label="Pickups file"
            onChange={(event) => void chosePickups(event.target.files?.[0])}
            className="w-full text-[11px] file:mr-2 file:rounded-sm file:border file:border-border file:bg-background file:px-1 file:text-[11px] file:text-foreground"
          />
        </label>
        <p>
          {names.cues === null && names.pickups === null
            ? 'Both files are read only. Nothing is created until you say so.'
            : `Read ${[names.cues, names.pickups].filter((name) => name !== null).join(' and ')}. Nothing is created until you say so.`}
        </p>
      </div>

      <p className="text-[11px] leading-relaxed text-muted-foreground">
        Your agent can write this script too — ask it to fill in the cards, or to change them later.
      </p>

      {said.length > 0 ? (
        <ul className="list-disc pl-4 text-[11px] text-destructive">
          {said.map((problem) => (
            <li key={problem}>{problem}</li>
          ))}
        </ul>
      ) : null}

      {preview === null ? null : (
        <section className="rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-import-preview">
          <p className="text-xs">This will make one script: {preview.title}</p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            {preview.cards.length} card{preview.cards.length === 1 ? '' : 's'} · {preview.pickups} pickup
            {preview.pickups === 1 ? '' : 's'}
          </p>
          <ul className="mt-2 flex flex-col gap-0.5 text-[11px]">
            {preview.cards.map((card, index) => (
              <li key={`${card.label}-${index}`}>
                <span className="text-muted-foreground">{card.label}</span> {card.title}
                {' — '}
                {card.lines} line{card.lines === 1 ? '' : 's'}
              </li>
            ))}
          </ul>

          <div className="mt-2 text-[11px] text-muted-foreground">
            <p>{preview.dropped.length === 0 ? 'Nothing was left out.' : 'Left out:'}</p>
            <ul className="mt-0.5 list-disc pl-4">
              {preview.dropped.map((drop, index) => (
                <li key={`${drop.path}-${index}`}>
                  {drop.count > 1 ? `${drop.count} × ` : ''}
                  {drop.reason} <span className="opacity-70">{drop.path}</span>
                </li>
              ))}
            </ul>
          </div>

          <div className="mt-2 flex items-center gap-2">
            <button
              type="button"
              onClick={onCreate}
              className="rounded-sm bg-primary px-2 py-1 text-[11px] font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Create
            </button>
            <button
              type="button"
              onClick={onCancel}
              className="rounded-sm border border-border px-2 py-1 text-[11px] hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Cancel
            </button>
          </div>
        </section>
      )}
    </div>
  );
}
