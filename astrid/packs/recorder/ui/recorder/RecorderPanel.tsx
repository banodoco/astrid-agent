/**
 * The Recorder panel: one script at a time, read three ways.
 *
 * Script, Rehearse and Pickups are three views of the same stored document. The
 * panel owns no format: every read and every write goes through `records.ts`,
 * and everything it remembers lives in `session.ts` — the open script, the words
 * typed into it, the conflict rule and the messages. This file is the surface:
 * the header, the view tabs, and the boxes that say what happened.
 *
 * Record is the fourth view, between Rehearse and Pickups. While a take is being
 * recorded — from the click on Record until it is stopped and saved — it is the
 * only view: the other three are closed, the script picker is held, and nothing
 * can be edited. Everything about recording itself lives in `views/record/`.
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { ExtensionPendingWorkService, PanelRenderProps } from '@astrid/editor-sdk';
import type { AstridHost } from './addToAstrid';
import { ConflictBox } from './ConflictBox';
import { LensContext, type LensChoice, type LensValue } from './lens';
import { TypedContext } from './TypedContext';
import { useRecorderSession, type RecorderSession, type View } from './session';
import type { ScriptDocuments } from './records';
import type { RecorderServices } from './services';
import { PickupsView } from './views/pickups/PickupsView';
import { RecordView } from './views/record/RecordView';
import { RecoveryNotice } from './views/record/RecoveryNotice';
import { useRecorder, type RecorderState } from './views/record/useRecorder';
import { RehearseView } from './views/rehearse/RehearseView';
import { ScriptView } from './views/script/ScriptView';
import { StartView } from './views/start/StartView';

// Semantic Astrid tokens only: this panel ships inside the editor surface and
// must follow the app's light and dark themes without its own palette.
const ICON_BUTTON = 'flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';
const QUIET_BUTTON = 'rounded-sm px-1.5 py-0.5 text-xs text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50 disabled:hover:bg-transparent';
const FIELD = 'rounded-sm border border-border bg-background px-1 py-0.5 text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

const VIEWS: readonly { readonly key: View; readonly label: string }[] = [
  { key: 'script', label: 'Script' },
  { key: 'rehearse', label: 'Rehearse' },
  { key: 'record', label: 'Record' },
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
  /** The editor's pending-work service, so unsaved and writing work guards leaving. */
  readonly pendingWork?: () => ExtensionPendingWorkService | undefined;
  /** The engine and what goes with it: made once for the editor session, not by this panel. */
  readonly services: () => RecorderServices;
}

export function RecorderPanel({ documents, projectId, pendingWork, services, scope, fullscreen, visible, video }: RecorderPanelProps) {
  const session = useRecorderSession({ documents, projectId, pendingWork, visible });
  const recorder = useRecorder(services(), scope, visible);
  // What adding a take to Astrid and placing it needs. The surfaces are read when they are used and the
  // video adapter is the newest one the editor gave this panel, so the host itself stays the same object
  // and what is listed in Astrid is not read again every time the adapter is rebuilt.
  const latestVideo = useRef(video);
  latestVideo.current = video;
  const host = useMemo<AstridHost>(
    () => ({
      documents: () => documents?.(),
      projectId: () => projectId?.() ?? null,
      get video() {
        return latestVideo.current;
      },
    }),
    [documents, projectId],
  );
  const inFullscreen = fullscreen?.active === true;
  const bare = fullscreen?.bare === true;
  const lens = useLensView(recorder, fullscreen, bare);
  const panel = useRef<HTMLDivElement | null>(null);
  // Where the keyboard was before full screen. The host fills the page with this
  // panel and focuses its first control — usually "New script", which nobody asked
  // for — so the panel puts the focus back where the person left it.
  const wasFocused = useRef<HTMLElement | null>(null);
  // A take under way is the Record view, whatever the panel was showing when it was drawn
  // again: it is the screen the take ends on, and leaving it would put the result away unseen.
  useEffect(() => {
    if (recorder.busy && session.view !== 'record') session.showView('record');
  }, [recorder.busy, session.view, session.showView]);

  // The views that put the keyboard on their own area when full screen opens.
  const reading =
    recorder.holding || (session.script !== null && !session.starting && (session.view === 'rehearse' || session.view === 'record'));

  useEffect(() => {
    if (!inFullscreen) return;
    const previous = wasFocused.current;
    if (previous === null) return;
    if (!previous.isConnected || panel.current?.contains(previous) === false) return;
    previous.focus({ preventScroll: true });
  }, [inFullscreen]);

  // What the panel has to say about itself. Above the words in the sidebar and in full screen; in
  // lens view nothing is above the words, so it is above the bar at the bottom. While a take is
  // under way only a problem is said, and the rest waits for the stop.
  const notices: ReactNode = recorder.busy ? (
    bare ? <Messages session={session} problemsOnly /> : null
  ) : (
    <>
      <Messages session={session} />
      <RecoveryNotice
        recovered={recorder.flow.recovered}
        flow={recorder.services.flow}
        onShow={() => session.showView('record')}
      />
      {session.broken === null ? null : (
        <section className="m-3 rounded-md border border-border bg-card p-2" data-testid="astrid-recorder-broken">
          <p className="text-xs">
            {session.broken.title === '' ? 'That script' : `“${session.broken.title}”`} cannot be opened.
          </p>
          <ul className="mt-1 list-disc pl-4 text-xs text-muted-foreground">
            {session.broken.problems.map((problem) => (
              <li key={problem}>{problem}</li>
            ))}
          </ul>
          <p className="mt-1 text-xs text-muted-foreground">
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
      <Orphans session={session} />
    </>
  );

  return (
    <div
      ref={panel}
      onFocusCapture={(event) => {
        // Only remembered outside full screen: the host's own focus on entering is
        // not where the person was.
        if (!inFullscreen) wasFocused.current = event.target as HTMLElement;
      }}
      className="flex h-full min-h-0 w-full flex-col bg-background font-sans text-foreground"
      data-testid="astrid-recorder-panel"
      data-fullscreen={inFullscreen ? 'true' : undefined}
      data-lens={bare ? 'true' : undefined}
    >
     <LensContext.Provider value={lens.value}>
      {/* Lens view puts nothing above the words: the header goes to the bar at the bottom. */}
      {bare ? null : <Header session={session} recorder={recorder} fullscreen={fullscreen} inFullscreen={inFullscreen} />}
      <main
        tabIndex={-1}
        // Full screen: the host looks for this first, so it lands on the page rather
        // than on a button. Rehearse names its own area, which is the useful answer there.
        data-autofocus={inFullscreen && !reading ? 'true' : undefined}
        className="flex min-h-0 flex-1 flex-col overflow-y-auto focus-visible:outline-none"
      >
        {session.documents === undefined ? (
          <p className="px-3 py-3 text-xs leading-relaxed text-muted-foreground">
            This editor has not given the Recorder anywhere to keep scripts, so there is nothing to read or
            write here.
          </p>
        ) : (
          <>
            {/* While a take is under way nothing is added above the words: a message there would
                push them down in the middle of a read. What it would say waits for the stop.
                In lens view none of it is above them, ever: it is at the bottom. */}
            {bare ? null : notices}
            <TypedContext.Provider value={{ typed: session.typed, documentId: session.openId }}>
              <Content session={session} recorder={recorder} scope={scope} host={host} big={inFullscreen} />
            </TypedContext.Provider>
          </>
        )}
      </main>
      {bare ? (
        <LensBar
          session={session}
          recorder={recorder}
          fullscreen={fullscreen}
          notices={session.documents === undefined ? null : notices}
          setSlot={lens.setSlot}
        />
      ) : null}
     </LensContext.Provider>
    </div>
  );
}

function Header({
  session,
  recorder,
  fullscreen,
  inFullscreen,
}: {
  readonly session: RecorderSession;
  readonly recorder: RecorderState;
  readonly fullscreen: PanelRenderProps['fullscreen'];
  readonly inFullscreen: boolean;
}) {
  const choices = pickerChoices(session);
  // Recording closes the other views and holds the script where it is.
  const locked = recorder.busy;
  return (
    <header className="flex shrink-0 flex-col gap-2 border-b border-border px-3 py-2">
      <div className="flex items-center gap-2">
        {choices.length > 1 ? (
          <ScriptPicker session={session} recorder={recorder} className="min-w-0 flex-1" />
        ) : inFullscreen ? null : (
          // The editor's full-screen frame already names the panel, so the panel's own
          // title is not repeated there. It is a paragraph and not a heading because
          // the editor styles its headings in a reading face; this is interface text.
          <p className="min-w-0 truncate font-sans text-xs font-medium">Recorder</p>
        )}
        <NewScriptButton session={session} recorder={recorder} />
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

      {session.script === null && !locked ? null : (
        <div className="flex flex-wrap items-center gap-1">
          <ViewTabs session={session} recorder={recorder} />
          <SaveWord session={session} />
        </div>
      )}
    </header>
  );
}

/** The scripts to choose between; nothing when there is only the one. */
function ScriptPicker({
  session,
  recorder,
  className,
}: {
  readonly session: RecorderSession;
  readonly recorder: RecorderState;
  readonly className: string;
}) {
  const choices = pickerChoices(session);
  if (choices.length <= 1) return null;
  return (
    <select
      aria-label="Script"
      disabled={recorder.busy}
      className={`${FIELD} ${className}`}
      value={session.script === null ? '' : session.openId ?? ''}
      onChange={(event) => {
        const chosen = choices.find((summary) => summary.documentId === event.target.value);
        recorder.services.flow.finish();
        session.openScript(event.target.value, chosen?.title ?? '');
      }}
    >
      {choices.map((summary) => (
        <option key={summary.documentId} value={summary.documentId}>
          {summary.title === '' ? 'Untitled script' : summary.title}
        </option>
      ))}
    </select>
  );
}

function NewScriptButton({ session, recorder }: { readonly session: RecorderSession; readonly recorder: RecorderState }) {
  if (session.documents === undefined || session.starting || recorder.busy) return null;
  return (
    <button
      type="button"
      className={`${QUIET_BUTTON} shrink-0`}
      onClick={() => {
        recorder.services.flow.finish();
        session.startScript();
      }}
    >
      New script
    </button>
  );
}

function ViewTabs({ session, recorder }: { readonly session: RecorderSession; readonly recorder: RecorderState }) {
  // Recording closes the other views and holds the script where it is.
  const locked = recorder.busy;
  const current = recorder.holding ? 'record' : session.view;
  return (
    <nav className="flex items-center gap-1" aria-label="Views">
      {VIEWS.map(({ key, label }) => (
        <button
          key={key}
          type="button"
          aria-current={current === key ? 'true' : undefined}
          disabled={locked && key !== 'record'}
          title={locked && key !== 'record' ? 'Stop the recording first' : undefined}
          onClick={() => {
            // Leaving a take that has stopped is the same as Done.
            if (key !== 'record') recorder.services.flow.finish();
            session.showView(key);
          }}
          // The tab you are on is underlined, and the others fill on hover: a
          // filled tab and a hovered tab are the same rectangle, so a pointer
          // left resting on the next one reads as if it were the open view.
          className={
            current === key
              ? 'rounded-sm px-1.5 py-0.5 text-xs font-medium text-foreground underline decoration-primary decoration-2 underline-offset-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'
              : QUIET_BUTTON
          }
        >
          {key === 'pickups' && session.openCount > 0 ? `${label} (${session.openCount})` : label}
        </button>
      ))}
    </nav>
  );
}

function SaveWord({ session }: { readonly session: RecorderSession }) {
  const saveWord = session.save.kind === 'saving' ? 'Saving…' : session.save.kind === 'saved' ? 'Saved' : '';
  return (
    <p className="ml-auto text-xs text-muted-foreground" data-testid="astrid-recorder-save">
      {saveWord}
    </p>
  );
}

/**
 * Lens view's one bar at the bottom. The stage on screen puts its own controls into the slot
 * (status and times, Previous, Next, Stop, the picture's buttons); after them come the
 * script, the views, New script and the save word, which are left out while a take is under
 * way, and the way out, which never is. What the panel has to say sits above the bar.
 */
function LensBar({
  session,
  recorder,
  fullscreen,
  notices,
  setSlot,
}: {
  readonly session: RecorderSession;
  readonly recorder: RecorderState;
  readonly fullscreen: PanelRenderProps['fullscreen'];
  readonly notices: ReactNode;
  readonly setSlot: (slot: HTMLElement | null) => void;
}) {
  const busy = recorder.busy;
  return (
    <footer className="flex shrink-0 flex-col border-t border-border bg-background" data-testid="astrid-recorder-lens-bar">
      {notices === null ? null : <div className="max-h-[28vh] shrink-0 overflow-y-auto">{notices}</div>}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 px-3 py-2">
        <div ref={setSlot} className="contents" />
        {busy ? null : (
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1" style={{ order: 3 }}>
            <ScriptPicker session={session} recorder={recorder} className="min-w-0 max-w-[16rem]" />
            <NewScriptButton session={session} recorder={recorder} />
            {session.script === null ? null : <ViewTabs session={session} recorder={recorder} />}
            <SaveWord session={session} />
          </div>
        )}
        <button
          type="button"
          style={{ order: 4 }}
          className="ml-auto rounded-sm border border-border px-3 py-1.5 text-sm text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => fullscreen?.exit()}
        >
          Leave lens view
        </button>
      </div>
    </footer>
  );
}

/**
 * What lens view needs from the panel: whether the host can give one, whether the panel is in it,
 * what the person chose last time, and where the stage's controls go. Leaving it any way but the
 * button, between takes, is a choice too; leaving it in the middle of a take is not.
 */
function useLensView(
  recorder: RecorderState,
  fullscreen: PanelRenderProps['fullscreen'],
  bare: boolean,
): { readonly value: LensValue; readonly setSlot: (slot: HTMLElement | null) => void } {
  const store = recorder.services.lens;
  const [choice, setChoice] = useState<LensChoice>(() => store.load());
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  const latest = useRef({ choice, fullscreen });
  latest.current = { choice, fullscreen };

  const remember = useCallback(
    (change: Partial<LensChoice>) => {
      const next = { ...latest.current.choice, ...change };
      latest.current = { ...latest.current, choice: next };
      setChoice(next);
      store.save(next);
    },
    [store],
  );

  const enter = useCallback(() => {
    remember({ lens: true });
    latest.current.fullscreen?.enter({ bare: true });
  }, [remember]);
  const leave = useCallback(() => {
    remember({ lens: false });
    latest.current.fullscreen?.exit();
  }, [remember]);
  const setVisibility = useCallback((visibility: number) => remember({ visibility }), [remember]);

  const wasBare = useRef(false);
  const busy = recorder.busy;
  useEffect(() => {
    if (wasBare.current && !bare && !busy && latest.current.choice.lens) remember({ lens: false });
    wasBare.current = bare;
  }, [bare, busy, remember]);

  const canEnter = fullscreen !== undefined;
  const value = useMemo<LensValue>(
    () => ({ bare, canEnter, wanted: choice.lens, enter, leave, visibility: choice.visibility, setVisibility, slot: bare ? slot : null }),
    [bare, canEnter, choice, enter, leave, setVisibility, slot],
  );
  return { value, setSlot };
}

/**
 * Words typed for something that is no longer in the script — a line an agent
 * took out while they were being typed. They are kept here, readable and
 * selectable, until the person copies them or lets them go.
 */
function Orphans({ session }: { readonly session: RecorderSession }) {
  if (session.orphans.length === 0) return null;
  return (
    <>
      {session.orphans.map((draft) => (
        <section
          key={draft.key}
          className="m-3 rounded-md border border-border bg-card p-2"
          data-testid="astrid-recorder-orphan"
        >
          <p className="text-xs">
            {draft.label} is no longer in the script. These are the words you were typing for it:
          </p>
          <textarea
            readOnly
            rows={3}
            aria-label={`Words for ${draft.label}`}
            value={draft.text}
            className="mt-1 w-full rounded-sm border border-border bg-background p-1.5 text-xs leading-snug"
          />
          <button
            type="button"
            className="mt-1 rounded-sm border border-border px-1.5 py-0.5 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            onClick={() => session.discardOrphan(draft)}
          >
            Let go of these words
          </button>
        </section>
      ))}
    </>
  );
}

function Messages({ session, problemsOnly = false }: { readonly session: RecorderSession; readonly problemsOnly?: boolean }) {
  // Nothing was read at all, so the person is told that the editor is not answering
  // rather than left with the panel's own vocabulary for it.
  const notAnswering = session.summaries === null && session.problems.length > 0;
  return (
    <>
      {problemsOnly || session.notice === null ? null : (
        <p className="px-3 pt-2 text-xs leading-relaxed text-muted-foreground" data-testid="astrid-recorder-notice">
          {session.notice}
        </p>
      )}
      {session.problems.length === 0 ? null : (
        <ProblemBox
          problems={session.problems}
          {...(notAnswering ? { headline: 'Astrid is not answering.' } : {})}
          onRetry={() => void session.refresh()}
        />
      )}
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

function Content({
  session,
  recorder,
  scope,
  host,
  big,
}: {
  readonly session: RecorderSession;
  readonly recorder: RecorderState;
  readonly scope: PanelRenderProps['scope'];
  readonly host: AstridHost;
  readonly big: boolean;
}): ReactNode {
  // A take under way, or one just stopped and not yet put away with Done, is on screen whatever
  // else the panel was showing, even if the panel was drawn again and has not found its script
  // yet: the words and the result are the run's own. Going anywhere else is Done.
  if (recorder.holding) {
    return <RecordView recorder={recorder} session={session} scope={scope} host={host} big={big} visible={session.visible} />;
  }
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
      <RehearseView
        recorder={recorder}
        person={scope?.person}
        script={session.script}
        visible={session.visible}
        big={big}
        spot={session.spot}
        onSpot={session.showSpot}
      />
    );
  }
  if (session.view === 'record') {
    return <RecordView recorder={recorder} session={session} scope={scope} host={host} big={big} visible={session.visible} />;
  }
  if (session.view === 'pickups') {
    return (
      <PickupsView
        script={session.script}
        big={big}
        onEdit={session.edit}
        focused={session.focusedPickup}
      />
    );
  }
  return (
    <ScriptView
      script={session.script}
      big={big}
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
  const open = all.find((summary) => summary.documentId === session.openId);
  const choices = all
    .filter((summary) => summary.archivedAt === null)
    .sort((left, right) => right.updatedAt.localeCompare(left.updatedAt));
  if (open !== undefined && !choices.includes(open)) choices.push(open);
  return choices;
}

/**
 * What went wrong, in the order a person reads it: the plain fact first, then the
 * detail quietly, so the panel never opens on a wall of red — red on a dark theme
 * is the hardest text on the page to read.
 */
function ProblemBox({
  problems,
  headline,
  said,
  onRetry,
}: {
  readonly problems: readonly string[];
  readonly headline?: string;
  readonly said?: string;
  readonly onRetry: () => void;
}) {
  return (
    <section
      className="m-3 rounded-md border border-destructive/60 bg-card p-2"
      data-testid="astrid-recorder-problem"
    >
      {said === undefined ? null : <p className="text-xs text-muted-foreground">{said}</p>}
      {headline === undefined ? null : <p className="text-xs font-medium text-foreground">{headline}</p>}
      <ul className="mt-0.5 list-disc pl-4 text-xs text-muted-foreground">
        {problems.map((problem) => (
          <li key={problem}>{problem}</li>
        ))}
      </ul>
      <button
        type="button"
        className="mt-2 rounded-sm border border-border px-1.5 py-0.5 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        onClick={onRetry}
      >
        Try again
      </button>
    </section>
  );
}
