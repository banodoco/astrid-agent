/**
 * The Record view: set up, count in, record, then play the take back.
 *
 * It decides which of the four screens is showing from what the engine and the
 * flow say (`flow.ts` keeps the frozen words, the engine keeps the take) and keeps
 * only what the person has chosen for the next take: camera or voice, what to
 * record, and which devices. Below the setup and the playback are the takes on
 * this device.
 *
 * Leaving this view without recording turns the camera off. Leaving it with a
 * finished take on screen is the same as Done. A take under way is never touched
 * by anything here going away: the view is not what is recording.
 *
 * In lens view (`lens.tsx`) the setup sits below the first card's words, so the person can
 * settle in front of the camera before pressing Record, and Record from the sidebar opens
 * lens view when that is how the panel was last used.
 *
 * The state of a recording is told to a screen reader once, when it begins and
 * when it ends, by a status line that does not change in between; the clocks are
 * not read out.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import type { CaptureKind, ChosenInputs } from '../../audioSettings';
import type { RecorderSession } from '../../session';
import type { PanelScope } from '@astrid/editor-sdk';
import type { AstridHost } from '../../addToAstrid';
import { LensStage, LensWords, useLens } from '../../lens';
import { AfterStage } from './AfterStage';
import { LiveStage, type LiveKind } from './LiveStage';
import { SetupStage } from './SetupStage';
import { TakesList } from './TakesList';
import { buildRun, type ScopeChoice } from './run';
import type { RecorderState } from './useRecorder';

export interface RecordViewProps {
  readonly recorder: RecorderState;
  readonly session: RecorderSession;
  readonly scope: PanelScope | undefined;
  /** What the editor offers for adding takes to Astrid and placing them. */
  readonly host: AstridHost;
  readonly big: boolean;
  readonly visible: boolean;
}

export function RecordView({ recorder, session, scope, host, big, visible }: RecordViewProps) {
  const { services, engine, flow } = recorder;
  const script = session.script;
  const [capture, setCapture] = useState<CaptureKind>('camera');
  const [choice, setChoice] = useState<ScopeChoice>({ kind: 'whole', cardId: null });
  const [inputs, setInputs] = useState<ChosenInputs>({});
  const person = scope?.person;
  const lens = useLens();
  const area = useRef<HTMLDivElement | null>(null);

  // What was chosen last time, for this person, in this browser.
  useEffect(() => {
    setInputs(person === undefined ? {} : services.prefs.load(person));
  }, [services, person]);

  // The card "this card" means: the one the reader was last on, until another is picked.
  const here = script === null ? null : script.cards[session.spot.mode === 'script' ? session.spot.index : 0]?.id ?? null;
  const cardId =
    script !== null && script.cards.some((card) => card.id === choice.cardId) ? choice.cardId : (here ?? script?.cards[0]?.id ?? null);

  // Leaving without recording: the camera goes off, and a finished take is done with.
  useEffect(
    () => () => {
      const now = services.engine.getSnapshot();
      if (now.phase === 'asking' || now.phase === 'preview') {
        if (services.flow.getSnapshot().run === null) void services.engine.stop();
      } else if (now.phase === 'finished') {
        services.flow.finish();
      }
    },
    [services],
  );

  const titles = useMemo(
    () =>
      new Map((session.summaries ?? []).map((summary) => [summary.documentId, summary.title === '' ? 'Untitled script' : summary.title])),
    [session.summaries],
  );

  const kind: LiveKind | null =
    flow.count !== null
      ? 'countdown'
      : flow.run === null
        ? null
        : engine.phase === 'recording'
          ? 'recording'
          : engine.phase === 'stopping'
            ? 'stopping'
            : engine.phase === 'asking' || engine.phase === 'starting'
              ? 'starting'
              : null;
  const done = kind === null && engine.phase === 'finished' && engine.result !== null;
  const stage = kind ?? (done ? 'after' : 'setup');
  const scopeIds =
    scope === undefined ? null : { personId: scope.person, workspaceId: scope.workspace, projectId: scope.project };

  const lensSetup = lens.bare && kind === null && !done;
  // What the first take would read, shown for the person to settle in front of the camera.
  const first = useMemo(
    () =>
      script === null
        ? null
        : (buildRun(script, { ...choice, cardId }, { documentId: '', version: 0 }, capture)?.cards[0] ?? null),
    [script, choice, cardId, capture],
  );
  const setup =
    script === null ? null : (
      <SetupStage
        recorder={recorder}
        script={script}
        person={person}
        capture={capture}
        onCapture={setCapture}
        choice={{ ...choice, cardId }}
        onChoice={setChoice}
        inputs={inputs}
        onInputs={(next) => {
          setInputs(next);
          if (person !== undefined) services.prefs.save(person, next);
        }}
        big={big && !lens.bare}
        onRecord={(devices) => {
          // Lens view is how the panel was last used: it opens from this click, before anything is awaited.
          if (lens.wanted && lens.canEnter && !lens.bare) lens.enter();
          void services.flow.begin({
            capture,
            devices,
            choice: { ...choice, cardId },
            ready: session.readyToRecord,
          });
        }}
      />
    );
  const takes =
    kind === null && scopeIds !== null ? (
      <TakesList
        services={services}
        host={host}
        scope={scopeIds}
        scriptId={session.openId}
        script={script}
        titles={titles}
        refresh={`${engine.phase}:${engine.recovered.length}:${flow.run === null ? 'idle' : 'run'}`}
      />
    ) : null;

  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="astrid-recorder-record" data-stage={stage}>
      <p role="status" className="sr-only" data-testid="astrid-recorder-announce">
        {stage === 'countdown'
          ? 'Recording starts after a count of three. Press Cancel to stop it.'
          : stage === 'recording'
            ? 'Recording.'
            : stage === 'after'
              ? 'Recording stopped.'
              : ''}
      </p>

      {kind !== null && flow.run !== null ? (
        <LiveStage recorder={recorder} run={flow.run} kind={kind} big={big} visible={visible} />
      ) : done && engine.result !== null ? (
        <AfterStage
          recorder={recorder}
          host={host}
          result={engine.result}
          session={session}
          onDone={() => services.flow.finish()}
          onAgain={() => {
            services.flow.finish();
            // The same devices again: one more click to the browser, which has already said yes.
            void services.engine.openPreview({ capture, devices: { microphoneId: inputs.microphoneId ?? null, cameraId: capture === 'camera' ? inputs.cameraId ?? null : null } });
          }}
        />
      ) : lensSetup && script !== null ? (
        // The first card's words at the top, with what to set up below them.
        <LensStage
          engine={capture === 'camera' && engine.phase === 'preview' ? services.engine : null}
          cardKey={first?.promptId ?? ''}
          label="What to read"
          testId="astrid-recorder-lens-setup"
          areaRef={area}
          bar={null}
        >
          {first === null ? null : <LensWords card={first} />}
          <div className="mx-auto flex w-full max-w-[40rem] flex-col gap-4">
            {setup}
            {takes}
          </div>
        </LensStage>
      ) : (
        setup
      )}

      {lensSetup ? null : takes}
    </div>
  );
}
