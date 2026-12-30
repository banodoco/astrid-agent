/**
 * The Recorder panel: one script at a time, read three ways.
 *
 * Script, Rehearse and Pickups are three views of the same stored document. The
 * panel owns no format: every read and every write goes through `records.ts`,
 * and everything it remembers lives in `session.ts` — the open script, the words
 * typed into it, the conflict rule and the messages. This file is the surface:
 * the header, the view tabs, and the boxes that say what happened.
 *
 * There is no recording in this version: no camera, no microphone, no takes, and
 * nothing here offers or promises any.
 */
import type { ReactNode } from 'react';
import type { PanelRenderProps } from '@astrid/editor-sdk';
import { ConflictBox } from './ConflictBox';
import { useRecorderSession, type RecorderSession, type View } from './session';
import type { ScriptDocuments } from './records';
import { PickupsView } from './views/pickups/PickupsView';
import { RehearseView } from './views/rehearse/RehearseView';
import { ScriptView } from './views/script/ScriptView';
import { StartView } from './views/start/StartView';

// Semantic Astrid tokens only: this panel ships inside the editor surface and
// must follow the app's light and dark themes without its own palette.
const ICON_BUTTON = 'flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const QUIET_BUTTON = 'rounded-sm px-1.5 py-0.5 text-[11px] text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const FIELD = 'rounded-sm border border-border bg-background px-1 py-0.5 text-[11px] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

const VIEWS: readonly { readonly key: View; readonly label: string }[] = [
  { key: 'script', label: 'Script' },
  { key: 'rehearse', label: 'Rehearse' },
  { key: 'pickups', label: 'Pickups' },
];

/**
 * What the host must hand the panel: the documents surface and a way to name the
 * project, both read at call time rather than once, because the editor can change
 * project while this panel stays mounted. The panel render props carry neither,
 * so `extension.tsx` passes the accessors through.
 */
export interface RecorderPanelProps extends PanelRenderProps {
  readonly documents?: () => ScriptDocuments | undefined;
  readonly projectId?: () => string | null;
}

export function RecorderPanel({ documents, projectId, fullscreen, visible }: RecorderPanelProps) {
  const session = useRecorderSession({ documents, projectId, visible });
  const inFullscreen = fullscreen?.active === true;

  return (
    <div
      className="flex h-full min-h-0 w-full flex-col bg-background text-foreground"
      data-testid="astrid-recorder-panel"
      data-fullscreen={inFullscreen ? 'true' : undefined}
    >
      <Header session={session} fullscreen={fullscreen} inFullscreen={inFullscreen} />
      <main className="flex min-h-0 flex-1 flex-col overflow-y-auto">
        {session.documents === undefined ? (
          <p className="px-3 py-3 text-xs leading-relaxed text-muted-foreground">
            This editor has not given the Recorder anywhere to keep scripts, so there is nothing to read or
            write here.
          </p>
        ) : (
          <>
            <Messages session={session} />
            {session.broken === null ? null : (
              <section className="m-3 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-broken">
                <p className="text-xs">
                  {session.broken.title === '' ? 'That script' : `“${session.broken.title}”`} cannot be opened.
                </p>
                <ul className="mt-1 list-disc pl-4 text-[11px] text-muted-foreground">
                  {session.broken.problems.map((problem) => (
                    <li key={problem}>{problem}</li>
                  ))}
                </ul>
                <p className="mt-1 text-[11px] text-muted-foreground">
                  It has been left exactly as it is: nothing here writes over a script it cannot read.
                </p>
              </section>
            )}
            {session.conflict === null ? null : (
              <ConflictBox
                conflict={session.conflict}
                onKeepMine={() => void session.keepMine()}
                onUseTheirs={() => void session.useTheirs()}
              />
            )}
            <Content session={session} />
          </>
        )}
      </main>
    </div>
  );
}

function Header({
  session,
  fullscreen,
  inFullscreen,
}: {
  readonly session: RecorderSession;
  readonly fullscreen: PanelRenderProps['fullscreen'];
  readonly inFullscreen: boolean;
}) {
  const choices = pickerChoices(session);
  const saveWord = session.save.kind === 'saving' ? 'Saving…' : session.save.kind === 'saved' ? 'Saved' : '';
  return (
    <header className="flex shrink-0 flex-col gap-2 border-b border-border px-3 py-2">
      <div className="flex items-center gap-2">
        {choices.length > 1 ? (
          <select
            aria-label="Script"
            className={`${FIELD} min-w-0 flex-1`}
            value={session.script === null ? '' : choices.find((choice) => choice.title === session.openTitle)?.documentId ?? ''}
            onChange={(event) => {
              const chosen = choices.find((summary) => summary.documentId === event.target.value);
              session.openScript(event.target.value, chosen?.title ?? '');
            }}
          >
            {choices.map((summary) => (
              <option key={summary.documentId} value={summary.documentId}>
                {summary.title === '' ? 'Untitled script' : summary.title}
              </option>
            ))}
          </select>
        ) : (
          <h2 className="min-w-0 truncate text-xs font-medium">Recorder</h2>
        )}
        {session.documents === undefined || session.starting ? null : (
          <button type="button" className={`${QUIET_BUTTON} shrink-0`} onClick={session.startScript}>
            New script
          </button>
        )}
        {/* The host owns full screen; the panel only asks for it. In full screen the
            frame's own control is the way back, so this button is not repeated. */}
        {fullscreen && !inFullscreen ? (
          <button
            type="button"
            className={`${ICON_BUTTON} ml-auto`}
            aria-label="Full screen Recorder"
            title="Full screen"
            onClick={() => fullscreen.enter()}
          >
            <svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7" />
            </svg>
          </button>
        ) : null}
      </div>

      {session.script === null ? null : (
        <div className="flex items-center gap-1">
          <nav className="flex items-center gap-1" aria-label="Views">
            {VIEWS.map(({ key, label }) => (
              <button
                key={key}
                type="button"
                aria-current={session.view === key ? 'true' : undefined}
                onClick={() => session.showView(key)}
                className={
                  session.view === key
                    ? 'rounded-sm bg-accent px-1.5 py-0.5 text-[11px] text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'
                    : QUIET_BUTTON
                }
              >
                {key === 'pickups' && session.openCount > 0 ? `${label} (${session.openCount})` : label}
              </button>
            ))}
          </nav>
          <p className="ml-auto text-[11px] text-muted-foreground" data-testid="astrid-recorder-save">
            {saveWord}
          </p>
        </div>
      )}
    </header>
  );
}

function Messages({ session }: { readonly session: RecorderSession }) {
  return (
    <>
      {session.notice === null ? null : (
        <p className="px-3 pt-2 text-[11px] leading-relaxed text-muted-foreground" data-testid="astrid-recorder-notice">
          {session.notice}
        </p>
      )}
      {session.problems.length > 0 ? (
        <ProblemBox problems={session.problems} onRetry={() => void session.refresh()} />
      ) : null}
      {session.save.kind === 'failed' ? (
        <ProblemBox
          problems={session.save.problems}
          said="Your words are still here — nothing was written."
          onRetry={session.retrySave}
        />
      ) : null}
    </>
  );
}

function Content({ session }: { readonly session: RecorderSession }): ReactNode {
  if (session.starting || session.script === null) {
    return (
      <StartView
        busy={session.creating}
        preview={session.preview}
        back={session.script === null || !session.starting ? null : { title: session.openTitle }}
        onBack={session.backToScript}
        onMakeScript={session.makeScript}
        onFiles={session.readFiles}
        onCreate={() => void session.createImported()}
        onCancel={session.cancelImport}
      />
    );
  }
  if (session.view === 'rehearse') {
    return (
      <RehearseView script={session.script} visible={session.visible} spot={session.spot} onSpot={session.showSpot} />
    );
  }
  if (session.view === 'pickups') {
    return (
      <PickupsView
        script={session.script}
        onEdit={session.edit}
        focused={session.focusedPickup}
      />
    );
  }
  return (
    <ScriptView
      script={session.script}
      onEdit={session.edit}
      onPaste={session.paste}
      onPickup={session.pickup}
    />
  );
}

/**
 * The scripts the picker offers: everything that is not put away, most recently
 * written first, together with the one that is open so the picker always shows
 * where the person is.
 */
function pickerChoices(session: RecorderSession) {
  const all = session.summaries ?? [];
  const open = all.find((summary) => session.openTitle !== '' && summary.title === session.openTitle);
  const choices = all
    .filter((summary) => summary.archivedAt === null)
    .sort((left, right) => right.updatedAt.localeCompare(left.updatedAt));
  if (open !== undefined && !choices.includes(open)) choices.push(open);
  return choices;
}

function ProblemBox({
  problems,
  said,
  onRetry,
}: {
  readonly problems: readonly string[];
  readonly said?: string;
  readonly onRetry: () => void;
}) {
  return (
    <section className="m-3 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-problem">
      {said === undefined ? null : <p className="text-[11px] text-muted-foreground">{said}</p>}
      <ul className="list-disc pl-4 text-[11px] text-destructive">
        {problems.map((problem) => (
          <li key={problem}>{problem}</li>
        ))}
      </ul>
      <button type="button" className={`${QUIET_BUTTON} mt-1`} onClick={onRetry}>
        Try again
      </button>
    </section>
  );
}
