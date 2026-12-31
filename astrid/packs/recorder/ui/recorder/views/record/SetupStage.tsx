/**
 * Before recording: what to record with, what to record, a live preview and a mic
 * level that make it obvious the mic works, and one main button.
 *
 * Nothing is asked of the browser until the button is pressed: the camera is
 * never requested on opening this view, and never in voice only. The button turns
 * on the camera (or the microphone), and then becomes Record. Devices are chosen
 * by name and remembered per person in this browser by device id only. Problems
 * are said in plain words with what to do about them, and low space is said before
 * starting, with roughly how many minutes fit.
 */
import { useEffect, useId, useRef, useState } from 'react';
import { chooseDevice, type CaptureKind, type ChosenInputs, type InputDeviceList } from '../../audioSettings';
import { InLensBar, LensEnterButton, useLens } from '../../lens';
import type { Script } from '../../script';
import type { RecorderServices } from '../../services';
import { LevelMeter, LivePreview } from './Widgets';
import { LOW_MINUTES, minutesThatFit, scopeSummary, type ScopeChoice } from './run';
import type { RecorderState } from './useRecorder';

const BUTTON =
  'rounded-sm border border-border px-3 py-1.5 text-sm text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50';
const PRIMARY =
  'rounded-sm bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50';
const FIELD =
  'min-w-0 rounded-sm border border-border bg-background px-1.5 py-1 text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export interface SetupProps {
  readonly recorder: RecorderState;
  readonly script: Script;
  readonly person: string | undefined;
  readonly capture: CaptureKind;
  readonly onCapture: (capture: CaptureKind) => void;
  readonly choice: ScopeChoice;
  readonly onChoice: (choice: ScopeChoice) => void;
  /** What the person chose, remembered; what was asked of the devices is this with any missing one dropped. */
  readonly inputs: ChosenInputs;
  readonly onInputs: (inputs: ChosenInputs) => void;
  /** Record, with the devices that are on. */
  readonly onRecord: (devices: ChosenInputs) => void;
  readonly big: boolean;
}

export function SetupStage(props: SetupProps) {
  const { recorder, script, capture, choice, inputs } = props;
  const { services, flow } = recorder;
  const { engine } = services;
  const state = recorder.engine;
  const ids = useId();
  const [devices, setDevices] = useState<InputDeviceList | null>(null);
  const [minutes, setMinutes] = useState<number | null>(null);
  const [heard, setHeard] = useState(false);
  const asked = useRef(false);
  // In lens view the picture is behind the words, so it is not drawn here as well.
  const lens = useLens();

  const on = state.phase === 'preview';
  const asking = state.phase === 'asking';
  const summary = scopeSummary(script, choice);
  const idle = state.phase === 'idle';

  // The names of the inputs: read when this opens, when something is plugged in, and once
  // the browser has allowed them, which is when it first gives the names.
  useEffect(() => {
    let live = true;
    const read = (): void => {
      services.devices.list().then(
        (list) => live && setDevices(list),
        () => undefined,
      );
    };
    read();
    const stop = services.devices.onChange(read);
    return () => {
      live = false;
      stop();
    };
  }, [services, on]);

  // Room left: read when this opens, and again when a take has finished.
  useEffect(() => {
    let live = true;
    services.takes.freeSpace().then(
      (space) => live && setMinutes(minutesThatFit(space, capture)),
      () => live && setMinutes(null),
    );
    return () => {
      live = false;
    };
  }, [services, capture, idle]);

  useEffect(() => {
    if (!on) setHeard(false);
  }, [on]);

  const mic = chooseDevice(devices?.microphones ?? [], inputs.microphoneId);
  const camera = chooseDevice(devices?.cameras ?? [], inputs.cameraId);
  const request: ChosenInputs = { microphoneId: mic.deviceId, cameraId: capture === 'camera' ? camera.deviceId : null };

  function turnOn(next: CaptureKind, chosen: ChosenInputs): void {
    if (!asked.current) {
      asked.current = true;
      // A quiet request that the browser keep recordings; whatever it answers, recording goes on.
      void Promise.resolve()
        .then(() => services.takes.requestPersistence())
        .catch(() => undefined);
    }
    void engine.openPreview({ capture: next, devices: chosen });
  }

  function chooseInput(change: ChosenInputs): void {
    const next = { ...inputs, ...change };
    props.onInputs(next);
    // The camera that is on is changed to the one just chosen.
    if (on) {
      turnOn(capture, {
        microphoneId: change.microphoneId === undefined ? request.microphoneId : change.microphoneId,
        cameraId: capture === 'camera' ? (change.cameraId === undefined ? request.cameraId : change.cameraId) : null,
      });
    }
  }

  const cards = script.cards;
  const label = capture === 'camera' ? 'Turn on camera' : 'Turn on microphone';

  return (
    <section
      className={`mx-auto flex w-full flex-col gap-4 px-3 py-3 ${props.big ? 'max-w-[40rem] py-6' : ''}`}
      data-testid="astrid-recorder-setup"
    >
      <fieldset className="flex flex-col gap-1">
        <legend className="text-xs font-medium text-muted-foreground">Record with</legend>
        <div className="flex flex-wrap gap-3">
          {(['camera', 'voice'] as const).map((kind) => (
            <label key={kind} className="flex items-center gap-1.5 text-sm">
              <input
                type="radio"
                name={`${ids}-capture`}
                aria-label={kind === 'camera' ? 'Camera' : 'Voice only'}
                checked={capture === kind}
                disabled={asking}
                onChange={() => {
                  if (kind === capture) return;
                  // The devices that are on are for the other kind: they go off, and nothing is asked until the button.
                  if (on) void engine.stop();
                  props.onCapture(kind);
                }}
              />
              {kind === 'camera' ? 'Camera' : 'Voice only'}
            </label>
          ))}
        </div>
      </fieldset>

      <fieldset className="flex flex-col gap-1">
        <legend className="text-xs font-medium text-muted-foreground">What to record</legend>
        {(
          [
            ['whole', `The whole script (${scopeSummary(script, { kind: 'whole', cardId: null }).count} cards)`],
            ['from', 'From this card on'],
            ['only', 'Only this card'],
            ['pickups', `Open pickups (${scopeSummary(script, { kind: 'pickups', cardId: null }).count})`],
          ] as const
        ).map(([kind, text]) => (
          <label key={kind} className="flex items-center gap-1.5 text-sm">
            <input
              type="radio"
              name={`${ids}-scope`}
              checked={choice.kind === kind}
              disabled={kind === 'pickups' && scopeSummary(script, { kind: 'pickups', cardId: null }).count === 0}
              onChange={() => props.onChoice({ kind, cardId: choice.cardId ?? cards[0]?.id ?? null })}
            />
            {text}
          </label>
        ))}
        {choice.kind === 'from' || choice.kind === 'only' ? (
          <select
            aria-label="Card"
            className={`${FIELD} mt-1 w-full`}
            value={choice.cardId ?? ''}
            onChange={(event) => props.onChoice({ ...choice, cardId: event.target.value })}
          >
            {cards.map((card) => (
              <option key={card.id} value={card.id}>
                {`Card ${card.label}${card.title === '' ? '' : ` — ${card.title}`}`}
              </option>
            ))}
          </select>
        ) : null}
        {summary.reason === null ? (
          summary.skipped > 0 ? (
            <p className="text-xs text-muted-foreground">
              {`${summary.skipped} card${summary.skipped === 1 ? ' has' : 's have'} no lines, so ${summary.skipped === 1 ? 'it is' : 'they are'} left out.`}
            </p>
          ) : null
        ) : (
          <p className="text-xs leading-relaxed text-muted-foreground" data-testid="astrid-recorder-nothing">
            {summary.reason}
          </p>
        )}
      </fieldset>

      <div className="flex flex-col gap-2">
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">
          Microphone
          <select
            aria-label="Microphone to use"
            className={FIELD}
            value={mic.deviceId ?? ''}
            disabled={asking}
            onChange={(event) => chooseInput({ microphoneId: event.target.value === '' ? null : event.target.value })}
          >
            {(devices?.microphones ?? []).map((device) => (
              <option key={device.deviceId ?? 'default'} value={device.deviceId ?? ''}>
                {device.label}
              </option>
            ))}
          </select>
        </label>
        {mic.fellBack ? (
          <p className="text-xs text-muted-foreground">Your usual microphone is not connected, so the default one is chosen.</p>
        ) : null}
        {capture === 'camera' ? (
          <>
            <label className="flex flex-col gap-1 text-xs text-muted-foreground">
              Camera
              <select
                aria-label="Camera to use"
                className={FIELD}
                value={camera.deviceId ?? ''}
                disabled={asking}
                onChange={(event) => chooseInput({ cameraId: event.target.value === '' ? null : event.target.value })}
              >
                {(devices?.cameras ?? []).map((device) => (
                  <option key={device.deviceId ?? 'default'} value={device.deviceId ?? ''}>
                    {device.label}
                  </option>
                ))}
              </select>
            </label>
            {camera.fellBack ? (
              <p className="text-xs text-muted-foreground">Your usual camera is not connected, so the default one is chosen.</p>
            ) : null}
          </>
        ) : null}
      </div>

      {on || asking ? (
        <div className="flex flex-col gap-2" data-testid="astrid-recorder-check">
          {capture === 'camera' && on && !lens.bare ? (
            <>
              <LivePreview
                engine={engine}
                label="Your camera, mirrored"
                className="aspect-video w-full max-w-sm rounded-md bg-muted object-cover"
              />
              <p className="text-xs text-muted-foreground">
                This preview is mirrored, like a mirror. Your recording is not mirrored.
              </p>
            </>
          ) : null}
          {on ? (
            <>
              <LevelMeter engine={engine} onHeard={() => setHeard(true)} />
              <p className="text-xs text-muted-foreground" role="status" data-testid="astrid-recorder-heard">
                {!state.meter
                  ? 'This browser cannot show the microphone level, but the recording still works.'
                  : heard
                    ? 'We can hear you.'
                    : 'Say something. The bar moves when the microphone hears you.'}
              </p>
            </>
          ) : (
            <p className="text-xs text-muted-foreground" role="status">
              {`Waiting for your browser to allow the ${capture === 'camera' ? 'camera and microphone' : 'microphone'}…`}
            </p>
          )}
        </div>
      ) : null}

      {minutes === null ? null : (
        <p
          className={`text-xs leading-relaxed ${minutes < LOW_MINUTES ? 'rounded-md border border-destructive/60 p-2 text-foreground' : 'text-muted-foreground'}`}
          data-testid="astrid-recorder-space"
        >
          {minutes < LOW_MINUTES
            ? `Space on this computer is low: room for about ${minutes} minute${minutes === 1 ? '' : 's'} of ${capture === 'camera' ? 'camera' : 'voice'} recording. Free some space before a long take.`
            : `Room for about ${minutes} minutes of ${capture === 'camera' ? 'camera' : 'voice'} recording on this computer.`}
        </p>
      )}

      {state.blocked === null ? null : (
        <p className="rounded-md border border-destructive/60 p-2 text-xs leading-relaxed" role="alert" data-testid="astrid-recorder-blocked">
          {state.blocked.message}
        </p>
      )}
      {state.problem === null || state.problem === state.blocked ? null : (
        <p className="rounded-md border border-destructive/60 p-2 text-xs leading-relaxed" role="alert" data-testid="astrid-recorder-trouble">
          {state.problem.message}
        </p>
      )}
      {flow.refused === null ? null : (
        <div className="rounded-md border border-destructive/60 p-2" role="alert" data-testid="astrid-recorder-refused">
          <p className="text-xs font-medium">Recording did not start.</p>
          <ul className="mt-1 list-disc pl-4 text-xs leading-relaxed text-muted-foreground">
            {flow.refused.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </div>
      )}

      <InLensBar className="flex flex-wrap items-center gap-2">
        {on ? (
          <>
            <button
              type="button"
              className={PRIMARY}
              disabled={summary.count === 0 || flow.saving || state.blocked !== null}
              onClick={() => props.onRecord(request)}
            >
              {flow.saving ? 'Saving the script…' : 'Record'}
            </button>
            <button type="button" className={BUTTON} onClick={() => void engine.stop()}>
              {capture === 'camera' ? 'Turn off camera' : 'Turn off microphone'}
            </button>
          </>
        ) : asking ? (
          <>
            <button type="button" className={PRIMARY} disabled>
              Waiting…
            </button>
            <button type="button" className={BUTTON} onClick={() => void engine.stop()}>
              Cancel
            </button>
          </>
        ) : (
          <button
            type="button"
            className={PRIMARY}
            disabled={state.blocked !== null}
            onClick={() => turnOn(capture, request)}
          >
            {label}
          </button>
        )}
        <LensEnterButton />
      </InLensBar>
    </section>
  );
}
