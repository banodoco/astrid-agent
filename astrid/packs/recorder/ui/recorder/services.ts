/**
 * Everything the Recorder panel uses that belongs to the editor session or the
 * browser, made once when the panel is first drawn, and the one place that names
 * a browser global for it.
 *
 * The engine and the flow are outside any view (see `engine.ts` and
 * `views/record/flow.ts`): hiding the panel, going full screen or drawing it
 * again never touches a take under way. Everything else is here so a test hands
 * in stand-ins for exactly these parts and the rest of the pack runs as it does
 * in a browser.
 */
import { createDocumentSchemaChecker, type ExtensionContext } from '@astrid/editor-sdk';
import takeSchema from '../../schemas/take.v1.json';
import { createAdder, type TakeAdder } from './addToAstrid';
import { listInputDevices, type ChosenInputs, type InputDeviceList } from './audioSettings';
import { browserDeps } from './engineDeps';
import { createRecorderEngine, type RecorderEngine } from './engine';
import { openLocalTakes, type LocalTakes } from './localTakes';
import { DEFAULT_LENS_CHOICE, type LensChoice } from './lens';
import { createRecordFlow, type RecordFlow } from './views/record/flow';

/** The cameras and microphones the browser lists. Names appear once the browser has allowed them. */
export interface DeviceSource {
  list(): Promise<InputDeviceList>;
  /** Called when something is plugged in or out. Returns what stops listening. */
  onChange(listener: () => void): () => void;
}

/** The inputs a person chose, kept in this browser by device id and nothing else. */
export interface InputPrefs {
  load(person: string): ChosenInputs;
  save(person: string, inputs: ChosenInputs): void;
}

/** What a person chose for lens view, kept in this browser (not per person: it is how this screen is used). */
export interface LensPrefs {
  load(): LensChoice;
  save(choice: LensChoice): void;
}

/** Playing and downloading what is on this device. Nothing here leaves it. */
export interface FileSink {
  createUrl(blob: Blob): string;
  revokeUrl(url: string): void;
  download(blob: Blob, filename: string): void;
}

export interface RecorderServices {
  readonly engine: RecorderEngine;
  readonly takes: LocalTakes;
  /** Adding takes to Astrid and putting them on the timeline; outside any view, like the engine. */
  readonly adder: TakeAdder;
  readonly flow: RecordFlow;
  readonly devices: DeviceSource;
  readonly prefs: InputPrefs;
  readonly lens: LensPrefs;
  readonly files: FileSink;
}

/** What a test supplies in place of the browser's own. Anything left out is the real one. */
export type RecorderOverrides = Partial<Pick<RecorderServices, 'engine' | 'takes' | 'adder' | 'devices' | 'prefs' | 'lens' | 'files'>>;

const PREFS_KEY = 'astrid.recorder.inputs.v1';

const browserPrefs: InputPrefs = {
  load(person) {
    try {
      const saved: unknown = JSON.parse(window.localStorage.getItem(`${PREFS_KEY}:${person}`) ?? 'null');
      if (typeof saved !== 'object' || saved === null) return {};
      const { microphoneId, cameraId } = saved as Record<string, unknown>;
      return {
        microphoneId: typeof microphoneId === 'string' ? microphoneId : null,
        cameraId: typeof cameraId === 'string' ? cameraId : null,
      };
    } catch {
      // A browser that will not read its storage simply has nothing remembered.
      return {};
    }
  },
  save(person, inputs) {
    try {
      window.localStorage.setItem(
        `${PREFS_KEY}:${person}`,
        JSON.stringify({ microphoneId: inputs.microphoneId ?? null, cameraId: inputs.cameraId ?? null }),
      );
    } catch {
      // The choice still holds for this visit; it is only not remembered for the next.
    }
  },
};

const LENS_KEY = 'astrid.recorder.lens.v1';

const browserLens: LensPrefs = {
  load() {
    try {
      const saved: unknown = JSON.parse(window.localStorage.getItem(LENS_KEY) ?? 'null');
      if (typeof saved !== 'object' || saved === null) return DEFAULT_LENS_CHOICE;
      const { lens, visibility } = saved as Record<string, unknown>;
      return {
        lens: lens === true,
        visibility:
          typeof visibility === 'number' && visibility >= 0 && visibility <= 100
            ? Math.round(visibility)
            : DEFAULT_LENS_CHOICE.visibility,
      };
    } catch {
      return DEFAULT_LENS_CHOICE;
    }
  },
  save(choice) {
    try {
      window.localStorage.setItem(LENS_KEY, JSON.stringify(choice));
    } catch {
      // The choice still holds for this visit; it is only not remembered for the next.
    }
  },
};

const browserDevices: DeviceSource = {
  list: () => listInputDevices(browserDeps().mediaDevices),
  onChange(listener) {
    const devices = navigator.mediaDevices;
    devices?.addEventListener?.('devicechange', listener);
    return () => devices?.removeEventListener?.('devicechange', listener);
  },
};

const browserFiles: FileSink = {
  createUrl: (blob) => URL.createObjectURL(blob),
  revokeUrl: (url) => URL.revokeObjectURL(url),
  download(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.click();
    // Let the browser start the download before the address goes.
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  },
};

export function createServices(ctx: ExtensionContext, overrides: RecorderOverrides = {}): RecorderServices {
  const takes =
    overrides.takes ?? openLocalTakes({ indexedDB: window.indexedDB, storage: navigator.storage });
  // The editor's service is read when work begins, not now: this runs when the panel is first drawn.
  const engine =
    overrides.engine ??
    createRecorderEngine({ takes, pendingWork: { begin: (work) => ctx.creative.pendingWork.begin(work) } });
  const adder =
    overrides.adder ??
    createAdder({
      takes,
      locks: browserDeps().locks,
      pendingWork: { begin: (work) => ctx.creative.pendingWork.begin(work) },
      check: createDocumentSchemaChecker(takeSchema).check,
    });
  return {
    engine,
    takes,
    adder,
    flow: createRecordFlow(engine),
    devices: overrides.devices ?? browserDevices,
    prefs: overrides.prefs ?? browserPrefs,
    lens: overrides.lens ?? browserLens,
    files: overrides.files ?? browserFiles,
  };
}
